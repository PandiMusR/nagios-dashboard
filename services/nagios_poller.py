#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)
os.chdir(APP_ROOT)

from services.observability import runtime, start  # noqa: E402

if __name__ == '__main__':
    start('collector')

import requests  # noqa: E402

from services.operational_health import publish_cycle  # noqa: E402

from services.poller_db import (  # noqa: E402
    commit_successful_fetch,
    get_container_health,
    manual_ack_revision,
    manual_acks_since,
    record_fetch_error,
)
from services.stage_db import reconcile_snapshot_stages  # noqa: E402
from services.stage_history import append_stage_histories  # noqa: E402

CONFIG_DIR = os.path.join(APP_ROOT, 'config')
MAPPINGS_PATH = os.path.join(CONFIG_DIR, 'monitoring_server_mappings.json')
MONITORING_CONFIG_PATH = os.path.join(CONFIG_DIR, 'monitoring_config.json')
SECRET_KEY_PATH = os.path.join(CONFIG_DIR, 'secret_key')
ENCRYPTED_MARKER = '__ENC__'

STAGE_RETAIN_MINUTES = 30
CGI_TIMEOUT = float(os.environ.get('MONITORING_CGI_TIMEOUT', '15'))
DEFAULT_INTERVAL = 30
MAX_WORKERS = 10
CIRCUIT_FAILURES = 3
HOST_STATES = (1, 2, 4, 8)
SERVICE_STATES = {1: 'unknown', 2: 'ok', 4: 'warning', 8: 'unknown', 16: 'critical'}
MAX_CHECK_TIMESTAMP_MS = 253402214400000

_fernet = None
_thread_local = threading.local()
_logger = logging.getLogger('nagios_poller')


def log(message: str) -> None:
    if runtime() is None:
        print(f'[{datetime.now().isoformat(timespec="seconds")}] {message}', flush=True)


def _init_fernet():
    global _fernet
    if _fernet is not None:
        return _fernet
    if not os.path.exists(SECRET_KEY_PATH):
        return None
    try:
        from cryptography.fernet import Fernet
        with open(SECRET_KEY_PATH) as f:
            secret_key = f.read().strip()
        key = base64.urlsafe_b64encode(hashlib.sha256(secret_key.encode()).digest())
        _fernet = Fernet(key)
    except Exception:
        _fernet = None
    return _fernet


def _decrypt_maybe(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ''
    if not value.startswith(ENCRYPTED_MARKER):
        return value
    fernet = _init_fernet()
    if fernet is None:
        return ''
    try:
        return fernet.decrypt(value[len(ENCRYPTED_MARKER):].encode()).decode()
    except Exception:
        return ''


def _load_json(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _session() -> requests.Session:
    sess = getattr(_thread_local, 'session', None)
    if sess is None:
        sess = requests.Session()
        _thread_local.session = sess
    return sess


def load_stored_creds(container: str) -> tuple[str, str] | None:
    path = os.path.join(CONFIG_DIR, f'nagios_creds_{container}.json')
    data = _load_json(path)
    if not isinstance(data, dict):
        return None
    username = _decrypt_maybe(data.get('username'))
    password = _decrypt_maybe(data.get('password'))
    if not username or not password:
        return None
    return username, password


def auth_header_for(container: str) -> str | None:
    creds = load_stored_creds(container)
    if not creds:
        return None
    token = base64.b64encode(f'{creds[0]}:{creds[1]}'.encode()).decode()
    return f'Basic {token}'


def poll_interval() -> int:
    data = _load_json(MONITORING_CONFIG_PATH)
    if isinstance(data, dict):
        try:
            value = int(data.get('refresh_interval') or DEFAULT_INTERVAL)
            return max(5, value)
        except (TypeError, ValueError):
            pass
    return DEFAULT_INTERVAL


def load_mapped_containers() -> list[str]:
    data = _load_json(MAPPINGS_PATH)
    names: list[str] = []
    seen: set[str] = set()
    if not isinstance(data, dict):
        return names
    for servers in data.values():
        if not isinstance(servers, list):
            continue
        for name in servers:
            if isinstance(name, str) and name and name not in seen:
                seen.add(name)
                names.append(name)
    return names


def containers_needing_services() -> set[str]:
    mappings = _load_json(MAPPINGS_PATH)
    config = _load_json(MONITORING_CONFIG_PATH)
    needed: set[str] = set()
    if not isinstance(mappings, dict) or not isinstance(config, dict):
        return needed
    settings = config.get('category_settings') or {}
    if not isinstance(settings, dict):
        return needed
    for category, servers in mappings.items():
        if not isinstance(servers, list):
            continue
        cat_cfg = settings.get(category) or {}
        if isinstance(cat_cfg, dict) and cat_cfg.get('use_service_plugin'):
            needed.update(s for s in servers if isinstance(s, str))
    return needed


def discover_running_ports() -> dict[str, str]:
    try:
        result = subprocess.run(
            ['docker', 'ps', '--filter', 'ancestor=nagios-ldap:latest',
             '--format', '{{.Names}}:{{.Ports}}'],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    ports: dict[str, str] = {}
    if not result.stdout.strip():
        return ports
    for line in result.stdout.strip().split('\n'):
        if ':' not in line:
            continue
        name, port_info = line.split(':', 1)
        if '->' not in port_info:
            continue
        try:
            ports[name] = port_info.split(':')[1].split('->')[0]
        except IndexError:
            continue
    return ports


def _circuit_open(container: str) -> bool:
    health = get_container_health(container)
    if not health:
        return False
    failures = health['consecutive_failures']
    if failures < CIRCUIT_FAILURES:
        return False
    last_attempt = health.get('last_attempt_at')
    if not last_attempt:
        return False
    try:
        attempted = datetime.fromisoformat(last_attempt)
    except (ValueError, TypeError):
        return False
    backoff = min(60, 15 * failures)
    return (datetime.now() - attempted).total_seconds() < backoff


class CGIError(ValueError):
    pass


def _read_cgi_listing(
    session: requests.Session, port: str, headers: dict, cgi: str, listing: str,
) -> dict:
    url = f'http://localhost:{port}/nagios/cgi-bin/{cgi}.cgi?query={listing}&details=true'
    source = f'{cgi}.cgi {listing}'
    try:
        response = session.get(url, headers=headers, timeout=CGI_TIMEOUT)
    except requests.Timeout as exc:
        raise CGIError(f'{source}: timeout after {CGI_TIMEOUT:g}s') from exc
    except requests.RequestException as exc:
        raise CGIError(f'{source}: connection error') from exc
    if response.status_code != 200:
        raise CGIError(f'{source}: HTTP {response.status_code}')
    try:
        payload = response.json()
    except ValueError as exc:
        raise CGIError(f'{source}: invalid JSON') from exc
    if isinstance(payload, dict):
        if 'result' in payload:
            result = payload['result']
            if not isinstance(result, dict) or type(result.get('type_code')) is not int or result['type_code'] != 0:
                raise CGIError(f'{source}: CGI reported an error')
        data = payload.get('data')
        if isinstance(data, dict) and isinstance(data.get(listing), dict):
            return data[listing]
    raise CGIError(f'{source}: missing or malformed listing')


def _cgi_int(value: object) -> int:
    if type(value) is int or isinstance(value, str):
        return int(value)
    raise ValueError('expected an integer')


def _parse_hosts(hostlist: dict) -> dict[str, dict]:
    hosts = {}
    for hostname, host in hostlist.items():
        try:
            status = _cgi_int(host['status'])
            last_check = _cgi_int(host['last_check'])
            last_change = _cgi_int(host['last_state_change'])
            acknowledged = host['problem_has_been_acknowledged']
            name = host.get('name') or hostname
            output = host.get('plugin_output')
            if (not hostname or status not in HOST_STATES or type(acknowledged) is not bool
                    or not 0 <= last_check <= MAX_CHECK_TIMESTAMP_MS
                    or not 0 <= last_change <= MAX_CHECK_TIMESTAMP_MS
                    or not isinstance(name, str)
                    or (output is not None and not isinstance(output, str))):
                raise ValueError('invalid host status')
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise CGIError('statusjson.cgi hostlist: malformed host details') from exc
        hosts[hostname] = {
            'hostname': hostname,
            'name': name,
            'status_code': status,
            'last_check_ms': last_check,
            'last_state_change_ms': last_change,
            'acknowledged': acknowledged,
            'plugin_output': output or '',
        }
    return hosts


def _parse_addresses(hostlist: dict) -> dict[str, str]:
    addresses = {}
    for hostname, details in hostlist.items():
        if not hostname or not isinstance(details, dict) or not isinstance(details.get('address'), str):
            raise CGIError('objectjson.cgi hostlist: malformed host address')
        addresses[hostname] = details['address'] or 'N/A'
    return addresses


def _parse_services(servicelist: dict, fetch_plugins: bool) -> tuple[dict[str, int], dict[str, str]]:
    counts = dict.fromkeys(('ok', 'warning', 'critical', 'unknown'), 0)
    plugins = {}
    for hostname, services in servicelist.items():
        if not hostname or not isinstance(services, dict):
            raise CGIError('statusjson.cgi servicelist: malformed service listing')
        for service, details in services.items():
            try:
                state = SERVICE_STATES[_cgi_int(details['status'])]
                output = details.get('plugin_output')
                if not service or (output is not None and not isinstance(output, str)):
                    raise ValueError('invalid service details')
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise CGIError('statusjson.cgi servicelist: malformed service details') from exc
            counts[state] += 1
            if fetch_plugins:
                plugins.setdefault(hostname, output or '')
    return counts, plugins


def fetch_container(
    port: str, auth_header: str, fetch_services: bool,
) -> tuple[list[dict] | None, dict[str, int] | None, str | None, bool]:
    headers = {'Authorization': auth_header}
    session = _session()
    try:
        hosts = _parse_hosts(_read_cgi_listing(session, port, headers, 'statusjson', 'hostlist'))
    except CGIError as exc:
        return None, None, str(exc), False

    errors = []
    addresses = None
    try:
        addresses = _parse_addresses(_read_cgi_listing(session, port, headers, 'objectjson', 'hostlist'))
    except CGIError as exc:
        errors.append(str(exc))
    if addresses is not None:
        if addresses.keys() - hosts.keys():
            return None, None, 'statusjson.cgi hostlist: missing status for configured hosts', False
        if hosts.keys() - addresses.keys():
            errors.append('objectjson.cgi hostlist: missing objects for reported hosts')
            addresses = None

    counts = None
    plugins = {}
    try:
        counts, plugins = _parse_services(
            _read_cgi_listing(session, port, headers, 'statusjson', 'servicelist'), fetch_services,
        )
    except CGIError as exc:
        errors.append(str(exc))

    for hostname, host in hosts.items():
        host['address'] = addresses[hostname] if addresses is not None else None
        host['service_plugin_output'] = None if counts is None else plugins.get(hostname, '')
    return list(hosts.values()), counts, '; '.join(errors) or None, addresses is not None


def reconcile_container(
    container: str, hosts: list[dict], observed_at: datetime | None = None,
    ack_revision: int | None = None,
) -> None:
    now = datetime.now()
    def protected_hosts():
        return manual_acks_since(container, ack_revision) if ack_revision is not None else {}

    for history in reconcile_snapshot_stages(
        container, hosts, observed_at or now, now, STAGE_RETAIN_MINUTES, protected_hosts,
    ):
        append_stage_histories(history)


def process_container(
    container: str,
    port: str | None,
    fetch_services: bool,
) -> dict:
    started = time.monotonic()
    if not port:
        record_fetch_error(container, 'not running or port unavailable')
        log(f'{container}: not running or port unavailable')
        return {'outcome': 'unavailable'}
    if _circuit_open(container):
        log(f'{container}: circuit open, serving stale snapshot')
        return {'outcome': 'backoff'}
    header = auth_header_for(container)
    if not header:
        record_fetch_error(container, 'no stored credentials', port=port)
        log(f'{container}: no stored credentials')
        return {'outcome': 'credentials_missing'}
    observed_at = datetime.now()
    ack_revision = manual_ack_revision()
    hosts, service_counts, error, prune_missing = fetch_container(port, header, fetch_services)
    fetched = time.monotonic()
    duration_ms = int((fetched - started) * 1000)
    metrics = {'fetch': 'failure' if hosts is None else 'success', 'fetch_ms': duration_ms}
    if hosts is None:
        record_fetch_error(container, error, port=port)
        log(f'{container}: {error}')
        return {**metrics, 'outcome': 'fetch_failed', 'duration_ms': duration_ms}

    try:
        commit_successful_fetch(
            container, hosts, duration_ms, port, services=service_counts,
            error=error, prune_missing=prune_missing, ack_revision=ack_revision,
        )
    except sqlite3.Error:
        used = time.monotonic()
        log(f'{container}: snapshot write failed')
        if runtime() is not None:
            _logger.exception('Snapshot publication failed')
        record_fetch_error(container, 'snapshot write failed', port=port, increment_failure=False)
        return {**metrics, 'outcome': 'publication_failed', 'duration_ms': round((used - started) * 1000, 3),
                'sqlite_publication_ms': round((used - fetched) * 1000, 3)}
    published = time.monotonic()
    stage_failed = False
    try:
        reconcile_container(container, hosts, observed_at, ack_revision)
    except Exception:
        stage_failed = True
        log(f'{container}: stage reconciliation failed')
        if runtime() is not None:
            _logger.exception('Stage reconciliation failed')
    reconciled = time.monotonic()
    if error:
        log(f'{container}: {error}; published valid host status')
    log(f'{container}: {len(hosts)} host(s) in {duration_ms}ms')
    return {**metrics, 'outcome': 'partial' if error else 'complete',
            'duration_ms': round((reconciled - started) * 1000, 3),
            'partial_cgi': [source for label, source in (
                ('objectjson.cgi hostlist', 'objects'), ('statusjson.cgi servicelist', 'services'),
            ) if error and label in error],
            'sqlite_publication_ms': round((published - fetched) * 1000, 3),
            'stage_reconciliation_ms': round((reconciled - published) * 1000, 3),
            'stage_failed': stage_failed}


def run_cycle() -> dict[str, dict]:
    mapped = load_mapped_containers()
    running = discover_running_ports()
    names: list[str] = []
    seen: set[str] = set()
    for name in [*mapped, *running.keys()]:
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    if not names:
        log('no containers to poll')
        return {}
    need_services = containers_needing_services()
    results = {}
    with ThreadPoolExecutor(max_workers=min(len(names), MAX_WORKERS)) as executor:
        futures = {
            executor.submit(
                process_container,
                name,
                running.get(name),
                name in need_services,
            ): name
            for name in names
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                results[name] = future.result()
            except Exception:
                results[name] = {'outcome': 'internal_error'}
                log(f'{name}: internal error')
                if runtime() is not None:
                    _logger.exception('Collection failed')
                try:
                    record_fetch_error(name, 'internal error', port=running.get(name), increment_failure=False)
                except sqlite3.Error:
                    log(f'{name}: could not record fetch error')
    return results


def run_loop() -> None:
    log(f'nagios-poller started (cgi_timeout={CGI_TIMEOUT:g}s)')
    while True:
        cycle_start = time.monotonic()
        results = {}
        failed = False
        try:
            results = run_cycle()
        except Exception as exc:
            failed = True
            log(f'cycle failed: {exc}')
            if runtime() is not None:
                _logger.exception('Collection cycle failed')
        interval = poll_interval()
        elapsed = time.monotonic() - cycle_start
        publish_cycle(results, round(elapsed * 1000, 3), interval, failed=failed)
        sleep_for = max(0.0, interval - (time.monotonic() - cycle_start))
        log(f'cycle done in {elapsed:.1f}s, next in {sleep_for:.1f}s')
        time.sleep(sleep_for)


def main() -> None:
    parser = argparse.ArgumentParser(description='Nagios CGI snapshot poller')
    parser.add_argument('--once', action='store_true', help='Run one fetch cycle and exit')
    args = parser.parse_args()
    os.makedirs(CONFIG_DIR, exist_ok=True)
    fd = os.open(
        os.path.join(CONFIG_DIR, 'nagios_poller.lock'),
        os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600,
    )
    with os.fdopen(fd, 'rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, 'nagios-poller: another collector is already running\n')
        if args.once:
            run_cycle()
            return
        try:
            run_loop()
        except KeyboardInterrupt:
            log('stopped')


if __name__ == '__main__':
    main()
