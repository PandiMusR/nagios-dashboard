"""Measure the collector and Waitress using temporary databases and loopback CGI."""
import argparse
import asyncio
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from base64 import b64decode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import time

import aiohttp
import requests
from waitress import create_server


def distribution(values):
    values = sorted(values)
    if not values:
        return {}
    return {label: round(values[math.ceil(len(values) * p) - 1], 3)
            for label, p in [('p50', .5), ('p95', .95), ('p99', .99), ('max', 1)]}


def proc_sample(pid):
    stat = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    return ((int(stat[11]) + int(stat[12])) / os.sysconf('SC_CLK_TCK'),
            int(stat[21]) * os.sysconf('SC_PAGE_SIZE') / 2**20)


def build_payloads(size, down_every, outage, servers):
    payloads = {}
    now = int(time.time() * 1000)
    for index, server in enumerate(servers):
        statuses, objects, services = {}, {}, {}
        for i in range(index, size, len(servers)):
            host = f'fixture-host-{i:05d}'
            down = i % 10 != 0 if outage else i % down_every == 0
            statuses[host] = {
                'name': host, 'status': 8 if down and i % 11 == 0 else 4 if down else 2,
                'last_check': now, 'last_state_change': now - i * 1000,
                'problem_has_been_acknowledged': down and i % 20 == 1,
                'plugin_output': 'PING timeout' if down else 'PING OK',
            }
            objects[host] = {'address': f'10.{i // 65536}.{i // 256 % 256}.{i % 256}',
                             'alias': host, 'check_command': 'check-host-alive'}
            services[host] = {name: {'status': 16 if down else 2, 'plugin_output': statuses[host]['plugin_output']}
                              for name in ('PING', 'HTTP')}
        for path, key, data in [('hosts', 'hostlist', statuses), ('objects', 'hostlist', objects),
                                ('services', 'servicelist', services)]:
            payloads[server, path] = json.dumps({'result': {'type_code': 0}, 'data': {key: data}}).encode()
    return payloads


def fixture(payloads, delay):
    events = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_GET(self):
            started = time.perf_counter()
            server = self.headers['Authorization'].removeprefix('Basic ')
            kind = ('objects' if 'objectjson' in self.path else
                    'services' if 'servicelist' in self.path else 'hosts')
            payload = payloads[server, kind]
            time.sleep(delay)
            self.send_response(200)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            events.append((kind, self.client_address[1], len(payload),
                           (time.perf_counter() - started) * 1000))

        def log_message(self, *args):
            pass

    class FixtureServer(ThreadingHTTPServer):
        request_queue_size = 32

    return FixtureServer(('127.0.0.1', 0), Handler), events


def setup(directory, servers):
    from unittest.mock import patch
    from services import ldap_service, nagios_poller, poller_db, stage_db, stage_history, scheduler
    from services import shared_helpers
    from blueprints import monitoring, monitoring_settings

    mappings = directory / 'mappings.json'
    mappings.write_text(json.dumps({'prioritas': servers}))
    config = directory / 'monitoring_config.json'
    config.write_text(json.dumps({'refresh_interval': 30, 'category_settings':
                                 {'prioritas': {'use_service_plugin': True}}}))
    poller_db.DEFAULT_DB_PATH = str(directory / 'snapshot.db')
    stage_db.DEFAULT_DB_PATH = str(directory / 'stages.db')
    stage_history.HISTORY_DIR = str(directory / 'history')
    poller_db._CONFIG_DIR = str(directory)
    nagios_poller.MAPPINGS_PATH = str(mappings)
    nagios_poller.MONITORING_CONFIG_PATH = str(config)
    nagios_poller.auth_header_for = lambda server: f'Basic {server}'
    nagios_poller.log = lambda message: None
    monitoring.MONITORING_SERVER_MAPPINGS_PATH = str(mappings)
    monitoring.MONITORING_CONFIG_PATH = str(config)
    monitoring_settings.MONITORING_CONFIG_PATH = str(config)
    monitoring.get_nagios_servers = lambda: servers
    monitoring.log_activity = lambda *args: None
    shared_helpers.get_nagios_servers = lambda: servers
    with (patch.object(ldap_service, 'check_ldap_server', return_value='fixture'),
          patch.object(scheduler, 'start_cr_reset_scheduler'),
          patch('services.encryption.load_or_create_secret_key', return_value='fixture-secret')):
        from app import app
    return app, nagios_poller, poller_db, stage_db


def serve(app, pipe, connection_limit):
    logging.getLogger('waitress.queue').setLevel(logging.ERROR)
    server = create_server(app, host='127.0.0.1', port=0, threads=8, backlog=1024, connection_limit=connection_limit)
    pipe.send(server.effective_port)
    pipe.close()
    server.run()


def profile_routes(app, snapshot, stages, monitoring_path):
    results = {}
    monitoring_reader = None
    if monitoring_path.endswith('v=2'):
        from services import monitoring_db
        with monitoring_db._read() as monitoring_reader:
            pass
    paths = [monitoring_path, '/dashboard/stats', '/dashboard']
    if monitoring_reader is not None:
        paths.insert(1, monitoring_path + '&keyword=fixture-host-000')
    for path in paths:
        queries = []
        snapshot.init_db().set_trace_callback(queries.append)
        stages.init_db().set_trace_callback(queries.append)
        if monitoring_reader is not None:
            monitoring_reader.set_trace_callback(queries.append)
        timings = defaultdict(list)
        original_dumps = app.json.dumps

        def timed_dumps(value, *args, **kwargs):
            if not isinstance(value, dict) or 'incomplete' not in value:
                return original_dumps(value, *args, **kwargs)
            start = time.perf_counter()
            result = original_dumps(value, *args, **kwargs)
            timings['json_ms'].append((time.perf_counter() - start) * 1000)
            return result

        with app.test_client() as client:
            with client.session_transaction() as session:
                session.update(username='fixture', role='admin')
            fs = []
            app.json.dumps = timed_dumps
            try:
                for _ in range(5):
                    started = time.perf_counter()
                    response = client.get(path)
                    fs.append((time.perf_counter() - started) * 1000)
            finally:
                app.json.dumps = original_dumps
        snapshot.init_db().set_trace_callback(None)
        stages.init_db().set_trace_callback(None)
        if monitoring_reader is not None:
            monitoring_reader.set_trace_callback(None)
        results[path] = {'latency_ms': distribution(fs), 'json_ms': distribution(timings['json_ms']),
                         'selects_per_request': sum(q.lstrip().upper().startswith('SELECT') for q in queries) / 5,
                         'response_bytes': len(response.data), 'status': response.status_code}
        if monitoring_reader is not None and path.startswith(monitoring_path):
            statements = dict.fromkeys(sql for sql in queries if sql.startswith('SELECT') and 'host_snapshot AS h' in sql)
            results[path]['query_plans'] = [[row[3] for row in monitoring_reader.execute('EXPLAIN QUERY PLAN ' + sql)]
                                           for sql in statements]
    return results


def freshness(path):
    with closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)) as conn:
        rows = conn.execute('SELECT last_success_at FROM container_health').fetchall()
    now = datetime.now()
    return max((now - datetime.fromisoformat(row[0])).total_seconds() for row in rows if row[0])


async def load_requests(base, cookies, monitoring_path, seconds=0, interval=30):
    gate = asyncio.Event()
    samples = []
    connector = aiohttp.TCPConnector(limit=len(cookies), force_close=True)
    async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=30)) as session:
        async def request(path, cookie):
            started = time.perf_counter()
            raw, status = b'', 0
            try:
                async with session.get(base + path, cookies={'session': cookie}) as response:
                    status = response.status
                    raw = await response.read()
            except (aiohttp.ClientError, TimeoutError):
                pass
            ok = status == 200 and b'"incomplete":false' in raw
            samples.append((path, (time.perf_counter() - started) * 1000, ok, len(raw), status))
            return raw if ok else b''

        async def alarms(cookie, revision):
            offset = 0
            while offset is not None:
                path = '/monitoring/prioritas/alarm-state'
                query = f'?revision={revision}&offset={offset}'
                started = time.perf_counter()
                raw, status = b'', 0
                try:
                    async with session.get(base + path + query, cookies={'session': cookie}) as response:
                        status = response.status
                        raw = await response.read()
                except (aiohttp.ClientError, TimeoutError):
                    pass
                ok = status == 200 and b'"incomplete":false' in raw
                samples.append((path, (time.perf_counter() - started) * 1000, ok, len(raw), status))
                if not ok:
                    return ''
                result = json.loads(raw)
                revision = result['revision']
                offset = result.get('next_offset')
            return revision

        async def visit(i, cookie):
            await gate.wait()
            path = '/dashboard/stats' if i % 5 == 0 else monitoring_path
            if not seconds:
                await request(path, cookie)
                return
            due = started + i * interval / len(cookies)
            revision = ''
            while due < started + seconds:
                await asyncio.sleep(max(0, due - time.perf_counter()))
                await request(path, cookie)
                if path.endswith('v=2'):
                    revision = await alarms(cookie, revision)
                due += interval

        tasks = [asyncio.create_task(visit(i, cookie)) for i, cookie in enumerate(cookies)]
        await asyncio.sleep(0)
        started = time.perf_counter()
        gate.set()
        await asyncio.gather(*tasks)
        if seconds:
            await asyncio.sleep(max(0, started + seconds - time.perf_counter()))
    elapsed = time.perf_counter() - started
    routes = {}
    for path in sorted({p for p, *_ in samples}):
        entries = [(ms, ok, size, status) for p, ms, ok, size, status in samples if p == path]
        routes[path] = {'latency_ms': distribution([ms for ms, *_ in entries]),
                        'bytes': distribution([size for _, ok, size, _ in entries if ok]),
                        'requests': len(entries), 'errors': sum(not ok for _, ok, *_ in entries),
                        'statuses': dict(Counter(status for *_, status in entries))}
    errors = sum(not ok for _, _, ok, *_ in samples)
    return {'users': len(cookies), 'requests': len(samples), 'errors': errors,
            'error_rate': round(errors / len(samples), 5) if samples else 0,
            'successful_rps': round((len(samples) - errors) / elapsed, 2), 'elapsed_s': round(elapsed, 3),
            'routes': routes, 'latency_ms': {path: info['latency_ms'] for path, info in routes.items()}}


async def browser_profile(executable, base, cookie, expected_total, *, legacy=False,
                          screenshot=None, update_alarm_fixture=None):
    expected_rows = expected_total if legacy else min(expected_total, 50)
    with TemporaryDirectory(prefix='nagios-s1-browser-') as raw:
        process = await asyncio.create_subprocess_exec(
            executable, '--headless', '--no-sandbox', '--disable-background-networking',
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
            '--remote-debugging-port=0', f'--user-data-dir={raw}', 'about:blank',
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(30):
                endpoint = Path(raw) / 'DevToolsActivePort'
                while not endpoint.exists() or not endpoint.read_text().strip():
                    if process.returncode is not None:
                        raise RuntimeError('The browser exited before opening its DevTools port')
                    await asyncio.sleep(.05)
                port = endpoint.read_text().splitlines()[0]
                async with aiohttp.ClientSession() as client:
                    async with client.get(f'http://127.0.0.1:{port}/json/list') as response:
                        target = next(item for item in await response.json() if item['type'] == 'page')
                    async with client.ws_connect(target['webSocketDebuggerUrl']) as socket:
                        request_id = 0

                        async def cdp(method, **params):
                            nonlocal request_id
                            request_id += 1
                            await socket.send_json({'id': request_id, 'method': method, 'params': params})
                            while True:
                                result = await socket.receive_json()
                                if result.get('id') == request_id:
                                    if 'error' in result:
                                        raise RuntimeError(result['error'])
                                    return result['result']

                        await cdp('Network.enable')
                        await cdp('Network.setCookie', url=base, name='session', value=cookie)
                        await cdp('Emulation.setDeviceMetricsOverride',
                                  width=1440, height=1100, deviceScaleFactor=1, mobile=False)
                        await cdp('Page.navigate', url=base + '/monitoring/prioritas')
                        expression = """(() => {
                            const request = performance.getEntriesByType('resource')
                                .find(entry => entry.name.includes('/monitoring/prioritas/data'));
                            const table = document.getElementById('hosts_table');
                            if (!request || table?.rows.length !== EXPECTED ||
                                Number(document.getElementById('total_down').textContent) !== TOTAL) {
                                return null;
                            }
                            return new Promise(resolve => requestAnimationFrame(() =>
                                requestAnimationFrame(() => resolve({
                                    rows: table.rows.length,
                                    ttfb_ms: request.responseStart - request.startTime,
                                    download_ms: request.responseEnd - request.responseStart,
                                    body_end_to_frame_ms: performance.now() - request.responseEnd,
                                    navigation_to_frame_ms: performance.now()
                                }))
                            ));
                        })()""".replace('EXPECTED', str(expected_rows)).replace('TOTAL', str(expected_total))
                        async def evaluate(source):
                            result = await cdp('Runtime.evaluate', expression=source,
                                               awaitPromise=True, returnByValue=True)
                            if 'exceptionDetails' in result:
                                raise RuntimeError(result['result'].get('description', result['exceptionDetails']))
                            return result['result'].get('value')

                        async def capture(path):
                            result = await cdp('Page.captureScreenshot', format='png')
                            path.write_bytes(b64decode(result['data']))

                        while not (metrics := await evaluate(expression)):
                            await asyncio.sleep(.02)
                        metrics = {key: round(value, 2) for key, value in metrics.items()}
                        if screenshot:
                            await capture(screenshot)
                        if update_alarm_fixture:
                            source = Path(__file__).resolve().parents[1] / 'tests/fixtures/monitoring/browser.js'
                            await evaluate(source.read_text())
                            metrics['checks'] = await evaluate('verifyMonitoringTable()')
                            update_alarm_fixture()
                            metrics['checks'] += await evaluate('verifyMonitoringAlarmsAndWall()')
                            if screenshot:
                                await capture(screenshot.with_stem(screenshot.stem + '-wall'))
                        return metrics
        finally:
            if process.returncode is None:
                process.terminate()
                await process.wait()



def run_size(size, args):
    servers = [f'fixture-{i:02d}' for i in range(15)]
    with TemporaryDirectory(prefix='nagios-s2-') as raw:
        app, collector, snapshot, stages = setup(Path(raw), servers)
        signer = app.session_interface.get_signing_serializer(app)
        cookie = signer.dumps({'username': 'fixture-browser', 'role': 'admin'})
        cookies = [signer.dumps({'username': f'fixture-user-{i:03d}', 'role': 'admin'})
                   for i in range(max([0, *args.users, *args.sustained_users]))]
        monitoring_path = '/monitoring/prioritas/data' + ('' if args.legacy else '?v=2')
        ctx = multiprocessing.get_context('fork')
        parent, child = ctx.Pipe(duplex=False)
        web = ctx.Process(target=serve, args=(app, child, args.connection_limit), daemon=True)
        web.start()
        child.close()
        base = f'http://127.0.0.1:{parent.recv()}'
        payloads = build_payloads(size, 50, False, servers)
        cgi, events = fixture(payloads, args.cgi_delay_ms / 1000)
        threading.Thread(target=cgi.serve_forever, daemon=True).start()
        collector.discover_running_ports = lambda: dict.fromkeys(servers, str(cgi.server_port))
        timings = defaultdict(list)
        counts = Counter()
        original_functions = []
        http_ms = threading.local()

        def instrument(module, name, label):
            original = getattr(module, name)
            original_functions.append((module, name, original))

            def timed(*args, **kwargs):
                started = time.perf_counter()
                if label == 'fetch':
                    http_ms.total = 0
                try:
                    return original(*args, **kwargs)
                except sqlite3.Error:
                    counts[label + '_sqlite_errors'] += 1
                    raise
                finally:
                    elapsed = (time.perf_counter() - started) * 1000
                    timings[label].append(elapsed)
                    if label == 'http':
                        http_ms.total = getattr(http_ms, 'total', 0) + elapsed
                    if label == 'fetch':
                        timings['fetch_non_http'].append(elapsed - http_ms.total)
            setattr(module, name, timed)

        instrument(requests.Session, 'get', 'http')
        instrument(collector, 'fetch_container', 'fetch')
        instrument(collector, 'process_container', 'instance')
        instrument(collector, 'commit_successful_fetch', 'publish')
        instrument(collector, 'reconcile_container', 'stage_reconcile')

        def collect():
            started = time.perf_counter()
            collector.run_cycle()
            timings['cycle'].append((time.perf_counter() - started) * 1000)

        try:
            collect()
            for outage in (False, True):
                payloads.update(build_payloads(size, 50, outage, servers))
                timings.clear()
                counts.clear()
                events.clear()
                queries = []
                stage_queries = []
                write_started = 0.0

                def trace_snapshot(sql):
                    nonlocal write_started
                    queries.append(sql)
                    if sql.startswith('BEGIN'):
                        write_started = time.perf_counter()
                    if sql == 'COMMIT':
                        timings['snapshot_transaction'].append((time.perf_counter() - write_started) * 1000)

                snapshot.init_db().set_trace_callback(trace_snapshot)
                stages.init_db().set_trace_callback(stage_queries.append)
                cpu_before, _ = proc_sample(os.getpid())
                start = time.perf_counter()
                collect()
                cpu_after, rss_after = proc_sample(os.getpid())
                snapshot.init_db().set_trace_callback(None)
                stages.init_db().set_trace_callback(None)
                result = {'hosts': size, 'outage': outage, 'cgi_requests': len(events),
                          'waitress': {'threads': 8, 'connection_limit': args.connection_limit, 'backlog': 1024},
                          'collector_interval_s': args.collector_interval,
                          'stage_selects': sum(q.lstrip().upper().startswith('SELECT') for q in stage_queries),
                          'stage_transactions': sum(q.lstrip().upper().startswith('BEGIN') for q in stage_queries),
                          'cgi_tcp_connections': len({peer for _, peer, _, _ in events}),
                          'cgi_response_bytes': {kind: sum(n for k, _, n, _ in events if k == kind)
                                                 for kind in ('hosts', 'objects', 'services')},
                          'cgi_fixture_handler_ms': distribution([ms for *_, ms in events]),
                          'collector_fixture_cpu_pct_one_core': round(100 * (cpu_after - cpu_before) /
                                                                      (time.perf_counter() - start), 2),
                          'collector_fixture_rss_mib': round(rss_after, 2),
                          'collector_selects': sum(q.lstrip().upper().startswith('SELECT') for q in queries + stage_queries),
                          'collector_dml': sum(q.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for q in queries + stage_queries),
                          'collector_ms': {k: distribution(v) for k, v in timings.items()},
                          'collector_sqlite_errors': dict(counts), 'snapshot_age_s': round(freshness(snapshot.DEFAULT_DB_PATH), 3),
                          'routes': profile_routes(app, snapshot, stages, monitoring_path),
                          'load': [], 'sustained': []}
                jobs = [(users, 0) for users in args.users]
                if args.sustained_seconds:
                    jobs.extend((users, args.sustained_seconds) for users in args.sustained_users)
                for concurrency, seconds in jobs:
                    done = threading.Event()
                    samples = []

                    def sample_wal():
                        return [path.stat().st_size if path.exists() else 0 for path in
                                (Path(snapshot.DEFAULT_DB_PATH + '-wal'), Path(stages.DEFAULT_DB_PATH + '-wal'))]
                    timings.clear()
                    counts.clear()

                    def background():
                        while not done.is_set():
                            started = time.monotonic()
                            collect()
                            done.wait(max(0, args.collector_interval - (time.monotonic() - started)))

                    def sample():
                        while not done.is_set():
                            samples.append((proc_sample(web.pid)[1], proc_sample(os.getpid())[1],
                                            *sample_wal(), freshness(snapshot.DEFAULT_DB_PATH)))
                            done.wait(.1)

                    cpu, start_rss = proc_sample(web.pid)
                    collector_cpu, _ = proc_sample(os.getpid())
                    with ThreadPoolExecutor(max_workers=2) as executor:
                        collector_future = executor.submit(background)
                        memory_future = executor.submit(sample)
                        try:
                            row = asyncio.run(load_requests(base, cookies[:concurrency], monitoring_path,
                                                            seconds, args.poll_interval))
                        finally:
                            done.set()
                        collector_future.result()
                        memory_future.result()
                    end_cpu, end_rss = proc_sample(web.pid)
                    final_sample = (end_rss, proc_sample(os.getpid())[1], *sample_wal(),
                                    freshness(snapshot.DEFAULT_DB_PATH))
                    peak = list(map(max, zip(*samples, final_sample)))
                    row.update(web_cpu_s=round(end_cpu - cpu, 3), web_rss_start_mib=round(start_rss, 2),
                               web_rss_peak_mib=round(peak[0], 2), web_rss_end_mib=round(end_rss, 2),
                               fixture_and_client_cpu_s=round(proc_sample(os.getpid())[0] - collector_cpu, 3),
                               fixture_and_client_peak_rss_mib=round(peak[1], 2),
                               snapshot_wal_peak_bytes=peak[2], stage_wal_peak_bytes=peak[3],
                               oldest_sampled_snapshot_s=round(peak[4], 3),
                               collector_publication_ms=distribution(timings['publish']),
                               collector_cycles=len(timings['cycle']), sqlite_errors=sum(counts.values()),
                               oldest_snapshot_after_s=round(freshness(snapshot.DEFAULT_DB_PATH), 3))
                    result['sustained' if seconds else 'load'].append(row)
                result['wal_checkpoint_passive'] = {
                    name: list(db.init_db().execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone())
                    for name, db in (('snapshot', snapshot), ('stages', stages))
                }
                if args.browser:
                    expected_rows = sum(
                        (i % 10 != 0 if outage else i % 50 == 0) and i % 20 != 1
                        for i in range(size)
                    )
                    filename = f'{size}-{"outage" if outage else "steady"}'
                    def change_off_page_statuses():
                        conn = snapshot.init_db()
                        with conn:
                            conn.executemany('UPDATE host_snapshot SET status_code = ? WHERE hostname = ?',
                                             ((2, 'fixture-host-09998'), (4, 'fixture-host-09990')))

                    result['browser'] = asyncio.run(browser_profile(
                        args.browser, base, cookie, expected_rows, legacy=args.legacy,
                        screenshot=(args.screenshot_dir / f'{filename}.png' if args.screenshot_dir else None),
                        update_alarm_fixture=change_off_page_statuses if size == 10000 and outage and not args.legacy else None,
                    ))
                print(json.dumps(result), flush=True)
        finally:
            cgi.shutdown()
            cgi.server_close()
            web.terminate()
            web.join()
            snapshot.init_db().close()
            stages.init_db().close()
            stages._conn = snapshot._conn = None
            for module, name, original in original_functions:
                setattr(module, name, original)
            sys.modules.pop('app', None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hosts', nargs='+', type=int, default=[100, 1000, 5000, 10000])
    parser.add_argument('--users', nargs='*', type=int, default=[10, 50, 100, 500])
    parser.add_argument('--cgi-delay-ms', type=float, default=8)
    parser.add_argument('--browser', help='Optional path to a Chromium or Chrome executable')
    parser.add_argument('--screenshot-dir', type=Path)
    parser.add_argument('--legacy', action='store_true', help='Benchmark the unversioned monitoring API')
    parser.add_argument('--connection-limit', type=int, default=100)
    parser.add_argument('--collector-interval', type=float, default=30)
    parser.add_argument('--sustained-seconds', type=int, default=0)
    parser.add_argument('--sustained-users', type=int, nargs='*', default=[50, 100])
    parser.add_argument('--poll-interval', type=float, default=30)
    args = parser.parse_args()
    if (min(args.hosts) < 15 or min(args.users, default=1) < 1 or
            max(args.users, default=1) > 500 or args.cgi_delay_ms < 0 or
            min(args.sustained_users, default=1) < 1 or max(args.sustained_users, default=1) > 500 or
            args.sustained_seconds < 0 or args.poll_interval <= 0 or args.collector_interval <= 0 or
            args.connection_limit < 8):
        parser.error('Expected at least 15 hosts, 1–500 users, a connection limit of at least 8, '
                     'positive intervals, and nonnegative CGI delay and sustained duration')
    if args.screenshot_dir:
        args.screenshot_dir = args.screenshot_dir.absolute()
        args.screenshot_dir.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path.cwd()))
    for size in args.hosts:
        run_size(size, args)


if __name__ == '__main__':
    main()
