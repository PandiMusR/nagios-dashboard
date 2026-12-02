from contextlib import closing
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from flask import Flask
import requests

from services import nagios_poller as poller, poller_db as db, stage_db, stage_history


def listing(key, value):
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps({'result': {'type_code': 0}, 'data': {key: value}}).encode()
    return response


def host(status=4):
    return {'status': status, 'last_check': 1700000000000, 'last_state_change': 1700000000000,
            'problem_has_been_acknowledged': False, 'plugin_output': 'Host check'}


def objects(*hosts):
    return listing('hostlist', {name: {'address': '192.0.2.1'} for name in hosts})


def services(*hosts):
    return listing('servicelist', {name: {'PING': {'status': 16, 'plugin_output': 'Service check'}}
                                   for name in hosts})


class CollectorTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / 'snapshot.db'
        self.enterContext(patch.object(db, 'DEFAULT_DB_PATH', str(self.path)))
        self.enterContext(patch.object(stage_db, 'DEFAULT_DB_PATH', str(Path(directory) / 'stages.db')))
        self.enterContext(patch.object(stage_history, 'HISTORY_DIR', str(Path(directory) / 'history')))
        self.enterContext(patch.object(poller, 'auth_header_for', return_value='Basic fixture'))
        self.enterContext(patch.object(poller, 'log'))
        self.http = self.enterContext(patch.object(poller, '_session')).return_value
        self.addCleanup(self.close_databases)

    def close_databases(self):
        for module in (db, stage_db):
            if module._conn is not None:
                module._conn.close()
                module._conn = None

    def collect(self, *responses, container='a', plugins=True):
        self.http.get.side_effect = responses
        poller.process_container(container, '1234', plugins)

    def seed(self):
        self.collect(listing('hostlist', {'router': host()}), objects('router'), services('router'))
        return db.get_container_health('a')

    def snapshot(self):
        return {row['hostname']: row for row in db.list_snapshot_hosts(['a'], down_only=False)}

    def test_object_failure_preserves_addresses_and_unconfirmed_removals(self):
        self.collect(listing('hostlist', {'router': host(), 'old': host()}),
                     objects('router', 'old'), services('router'))
        before = db.get_container_health('a')
        old_row = self.snapshot()['old']
        response = requests.Response()
        response.status_code = 503
        self.collect(listing('hostlist', {'router': host(2), 'new': host()}), response, services('new'))

        rows = self.snapshot()
        self.assertEqual(rows['router']['address'], '192.0.2.1')
        self.assertEqual(rows['router']['status_code'], 2)
        self.assertEqual(rows['new']['address'], 'N/A')
        self.assertEqual(rows['old'], old_row)
        self.assertIsNone(stage_db.select_stage('a', 'router'))
        self.assertEqual(db.get_container_health('a')['last_success_at'], before['last_success_at'])
        self.assertEqual(db.get_container_health('a')['host_count'], 3)
        self.assertIn('objectjson.cgi hostlist: HTTP 503', db.container_fetch_errors(['a'])[0])

        self.collect(listing('hostlist', {'router': host(2), 'new': host()}),
                     objects('router', 'new'), services('new'))
        self.assertEqual(set(self.snapshot()), {'router', 'new'})
        self.assertIsNone(db.get_container_health('a')['last_error'])

    def test_service_failure_preserves_counts_and_output_until_recovery(self):
        before = self.seed()
        broken_services = listing('servicelist', {
            'router': {'PING': {'status': 2, 'plugin_output': 'Would overwrite old output'},
                       'other': {'plugin_output': 'Missing state'}},
        })
        self.collect(listing('hostlist', {'router': host(8), 'new': host()}),
                     objects('router', 'new'), broken_services)
        health = db.get_container_health('a')
        self.assertIn('malformed service details', health['last_error'])
        self.assertEqual(health['last_success_at'], before['last_success_at'])
        self.assertEqual(health['services_critical'], 1)
        self.assertEqual(health['services_ok'], 0)
        self.assertEqual(health['consecutive_failures'], 0)
        self.assertEqual(self.snapshot()['router']['status_code'], 8)
        self.assertEqual(self.snapshot()['router']['service_plugin_output'], 'Service check')
        self.assertEqual(self.snapshot()['new']['service_plugin_output'], '')

        self.collect(listing('hostlist', {'router': host(8)}), objects('router'), services())
        self.assertEqual(db.get_container_health('a')['services_critical'], 0)
        self.assertIsNone(db.get_container_health('a')['last_error'])
        self.assertEqual(self.snapshot()['router']['service_plugin_output'], '')

    def test_first_partial_poll_has_no_complete_timestamp(self):
        self.collect(listing('hostlist', {'router': host()}), requests.ConnectionError(),
                     requests.Timeout())
        health = db.get_container_health('a')
        self.assertIsNone(health['last_success_at'])
        self.assertIn('connection error', health['last_error'])
        self.assertIn('timeout', health['last_error'])
        self.assertEqual(health['consecutive_failures'], 0)
        self.assertEqual(self.snapshot()['router']['status_code'], 4)

    def test_bad_status_envelopes_and_rows_preserve_previous_snapshot(self):
        before = self.seed()
        original = self.snapshot()
        invalid_payloads = [
            b'{"data":',
            b'[]',
            b'{"data":null}',
            b'{"data":{}}',
            b'{"data":{"hostlist":null}}',
            b'{"result":{"type_code":1},"data":{"hostlist":{}}}',
            json.dumps({'data': {'hostlist': {'router': host(2), 'broken': 4}}}).encode(),
            json.dumps({'data': {'hostlist': {'router': host(True)}}}).encode(),
            json.dumps({'data': {'hostlist': {'router': host(99)}}}).encode(),
            json.dumps({'data': {'hostlist': {'router': dict(host(2), last_check=10**20)}}}).encode(),
        ]
        for i, payload in enumerate(invalid_payloads, start=1):
            with self.subTest(payload=payload):
                response = requests.Response()
                response.status_code = 200
                response._content = payload
                self.http.get.side_effect = [response]
                with patch.object(poller, '_circuit_open', return_value=False):
                    poller.process_container('a', '1234', True)
                self.assertEqual(self.snapshot(), original)
                health = db.get_container_health('a')
                self.assertEqual(health['last_success_at'], before['last_success_at'])
                self.assertEqual(health['consecutive_failures'], i)
                self.assertIn('hostlist', health['last_error'])

    def test_hostlist_cannot_remove_configured_host_but_can_publish_empty(self):
        self.seed()
        self.collect(listing('hostlist', {}), objects('router'))
        self.assertIn('missing status for configured hosts', db.get_container_health('a')['last_error'])
        self.assertIn('router', self.snapshot())
        self.collect(listing('hostlist', {}), objects(), services())
        self.assertEqual(self.snapshot(), {})
        self.assertIsNone(db.get_container_health('a')['last_error'])

    def test_timeout_opens_circuit_isolates_instances_and_recovers(self):
        original = self.seed()
        for _ in range(poller.CIRCUIT_FAILURES):
            self.collect(requests.Timeout())
        calls = self.http.get.call_count
        self.collect()
        self.assertEqual(self.http.get.call_count, calls)
        self.assertIn('timeout', db.get_container_health('a')['last_error'])
        self.assertEqual(db.get_container_health('a')['last_success_at'], original['last_success_at'])
        self.assertIn('router', self.snapshot())

        self.collect(listing('hostlist', {}), objects(), services(), container='b')
        self.assertIsNone(db.get_container_health('b')['last_error'])

        db.init_db().execute('UPDATE container_health SET last_attempt_at = ? WHERE container = ?',
                             ((datetime.now() - timedelta(seconds=61)).isoformat(), 'a'))
        db.init_db().commit()
        self.collect(listing('hostlist', {'router': host(2)}), objects('router'), services())
        self.assertEqual(self.snapshot()['router']['status_code'], 2)
        self.assertEqual(db.get_container_health('a')['consecutive_failures'], 0)

    def test_stage_failure_keeps_valid_publication_healthy(self):
        with patch.object(poller, 'reconcile_container', side_effect=sqlite3.OperationalError):
            health = self.seed()
        self.assertIsNotNone(health['last_success_at'])
        self.assertIsNone(health['last_error'])
        poller.log.assert_any_call('a: stage reconciliation failed')

    def test_duplicate_command_is_rejected(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'nagios_poller.lock'
            with path.open('wb') as lock:
                poller.fcntl.flock(lock, poller.fcntl.LOCK_EX | poller.fcntl.LOCK_NB)
                command = (
                    'import sys; from services import nagios_poller as poller; '
                    'poller.CONFIG_DIR = sys.argv.pop(1); poller.main()'
                )
                result = subprocess.run([sys.executable, '-B', '-c', command, directory, '--once'],
                                        capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn('another collector is already running', result.stderr)

    def test_write_failure_does_not_leak_into_health_write(self):
        before = self.seed()
        original = self.snapshot()
        conn = db.init_db()
        conn.execute("""
            CREATE TRIGGER reject_publication BEFORE UPDATE ON container_health
            WHEN NEW.last_error IS NULL BEGIN SELECT RAISE(ABORT, 'injected failure'); END
        """)
        self.collect(listing('hostlist', {'replacement': host(2)}),
                     objects('replacement'), services())
        self.assertFalse(conn.in_transaction)
        self.assertEqual(self.snapshot(), original)
        health = db.get_container_health('a')
        self.assertEqual(health['last_success_at'], before['last_success_at'])
        self.assertEqual(health['services_critical'], before['services_critical'])
        self.assertEqual(health['last_error'], 'snapshot write failed')
        self.assertEqual(health['consecutive_failures'], 0)
        with closing(sqlite3.connect(self.path)) as reader:
            self.assertEqual(reader.execute('SELECT hostname FROM host_snapshot').fetchall(), [('router',)])
            self.assertEqual(reader.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_wal_reader_sees_previous_generation_until_read_transaction_ends(self):
        prior = self.seed()
        conn = db.init_db()
        paused = threading.Event()
        release = threading.Event()
        errors = []

        def pause():
            paused.set()
            if not release.wait(5):
                raise TimeoutError('writer not released')
            return None

        conn.create_function('pause_publish', 0, pause)
        conn.execute("""
            CREATE TEMP TRIGGER pause_publication BEFORE UPDATE ON container_health
            BEGIN SELECT pause_publish(); END
        """)

        def write():
            try:
                db.commit_successful_fetch('a', [{'hostname': 'new', 'status_code': 8}], 3, '1234')
            except Exception as exc:
                errors.append(exc)

        writer = threading.Thread(target=write)
        writer.start()
        try:
            self.assertTrue(paused.wait(5))
            with closing(sqlite3.connect(self.path, timeout=1)) as reader:
                reader.execute('BEGIN')
                self.assertEqual(reader.execute('SELECT hostname FROM host_snapshot').fetchone()[0], 'router')
                self.assertEqual(reader.execute('SELECT last_success_at FROM container_health').fetchone()[0],
                                 prior['last_success_at'])
                release.set()
                writer.join(5)
                self.assertFalse(writer.is_alive())
                self.assertEqual(reader.execute('SELECT hostname FROM host_snapshot').fetchone()[0], 'router')
                reader.commit()
                self.assertEqual(reader.execute('SELECT hostname FROM host_snapshot').fetchone()[0], 'new')
        finally:
            release.set()
            writer.join(5)
        self.assertEqual(errors, [])

    def test_monitoring_reads_health_and_hosts_from_same_generation(self):
        self.seed()
        conn = db.init_db()

        def publish_mid_read(sql):
            if 'FROM host_snapshot' in sql:
                with closing(sqlite3.connect(self.path, timeout=1)) as writer, writer:
                    writer.execute('DELETE FROM host_snapshot')
                    writer.execute("UPDATE container_health SET last_error='new generation'")

        conn.set_trace_callback(publish_mid_read)
        try:
            hosts, errors = db.monitoring_snapshot(['a'])
        finally:
            conn.set_trace_callback(None)
        self.assertEqual([row['hostname'] for row in hosts], ['router'])
        self.assertEqual(errors, [])
        self.assertEqual(db.monitoring_snapshot(['a'])[0], [])
        self.assertIn('new generation', db.monitoring_snapshot(['a'])[1][0])

    def test_snapshot_cleanup_works_with_legacy_sqlite_variable_limit(self):
        conn = db.init_db()
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        hosts = [{'hostname': f'host-{i}', 'status_code': 4} for i in range(1200)]
        db.commit_successful_fetch('a', hosts, 1, '1234')
        db.commit_successful_fetch('b', [hosts[-1]], 1, '1234')
        db.commit_successful_fetch('a', hosts[:-1], 1, '1234')
        self.assertEqual(len(db.list_snapshot_hosts(['a'])), 1199)
        self.assertEqual(db.list_snapshot_hosts(['b'])[0]['hostname'], hosts[-1]['hostname'])

    def test_bulk_stage_lookup_keeps_container_identity_and_filters(self):
        stage_db.upsert_stage('a', 'router', 'cs', note='waiting on customer')
        stage_db.upsert_stage('b', 'router', 'watchlist', note='observe')
        self.assertEqual(stage_db.list_stage_rows(containers=[]), [])
        self.assertEqual(stage_db.list_stage_rows(stage='cs', containers=['b']), [])
        rows = stage_db.list_stage_rows(containers=['a'])
        self.assertEqual([(row['container'], row['hostname'], row['note']) for row in rows],
                         [('a', 'router', 'waiting on customer')])

    def test_loopback_http_timeout_keeps_last_snapshot(self):
        self.seed()
        original = self.snapshot()
        release = threading.Event()

        class SlowCGI(BaseHTTPRequestHandler):
            def do_GET(self):
                release.wait(3)

        with ThreadingHTTPServer(('127.0.0.1', 0), SlowCGI) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with requests.Session() as session:
                    session.trust_env = False
                    with (patch.object(poller, '_session', return_value=session),
                          patch.object(poller, 'CGI_TIMEOUT', .1)):
                        poller.process_container('a', str(server.server_port), True)
            finally:
                release.set()
                server.shutdown()
                thread.join(3)
        self.assertEqual(self.snapshot(), original)
        self.assertIn('timeout after 0.1s', db.get_container_health('a')['last_error'])

    def test_monitoring_and_csv_keep_cr_filter_and_stage_notes(self):
        with patch.dict(os.environ, {'LDAP_ADMIN_PASSWORD': 'synthetic-tests'}):
            from blueprints import dashboard, monitoring

        self.seed()
        self.collect(listing('hostlist', {'router': host()}), objects('router'), services('router'),
                     container='b')
        stage_db.upsert_stage('a', 'router', 'cs', note='customer ticket')
        stage_db.upsert_stage('b', 'router', 'watchlist', note='keep private')
        db.record_fetch_error('a', 'fixture outage')
        db.record_fetch_error('b', 'other container')
        mappings = self.path.with_name('mappings.json')
        mappings.write_text(json.dumps({'ops': ['a', 'b']}))
        self.enterContext(patch.object(monitoring, 'MONITORING_SERVER_MAPPINGS_PATH', str(mappings)))
        self.enterContext(patch.object(monitoring, 'MONITORING_CONFIG_PATH', str(self.path.with_suffix('.json'))))
        self.enterContext(patch.object(dashboard, 'get_nagios_servers', return_value=['a', 'b']))
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY='synthetic-tests')
        app.register_blueprint(monitoring.monitoring_bp)
        app.register_blueprint(dashboard.dashboard_bp)
        client = app.test_client()
        self.assertEqual(client.get('/monitoring/ops/data').status_code, 401)

        with client.session_transaction() as session:
            session.update(username='fixture', role='user', permissions={
                'monitoring': True, 'cr_view_only': True, 'nagios_a': True,
            })
        data = client.get('/monitoring/ops/data').get_json()
        self.assertTrue(data['incomplete'])
        self.assertIn('fixture outage', data['errors'][0])
        self.assertEqual([(row['container'], row['stage_note']) for row in data['hosts']],
                         [('a', 'customer ticket')])
        csv_data = client.get('/monitoring/ops/export-csv').get_data(as_text=True)
        self.assertIn('customer ticket', csv_data)
        self.assertNotIn('keep private', csv_data)
        summary = client.get('/dashboard/stats').get_json()
        self.assertEqual([row['name'] for row in summary['servers']], ['a'])
        self.assertIn('fixture outage', summary['errors'][0])
        self.assertEqual(len(summary['errors']), 1)
