import errno
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import gzip
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from flask import Flask

from services import nagios_poller, observability, operational_health


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def logger(self, **options):
        sink = observability.EventLog(self.root / 'logs', 'dashboard', **options)
        self.addCleanup(sink.close)
        return sink

    def events(self):
        return [json.loads(line) for line in (self.root / 'logs/dashboard.jsonl').read_text().splitlines()]

    def test_routes_and_tracebacks_exclude_untrusted_values(self):
        sink = self.logger()
        app = Flask(__name__)
        app.logger.handlers[:] = [observability.SafeHandler(sink)]
        app.logger.propagate = False
        with patch.object(observability, '_runtime', sink):
            observability.install_request_logging(app)

        @app.post('/sample/<name>')
        def broken(name):
            raise RuntimeError('secret-password customer-detail ' + name)

        headers = {'Authorization': 'secret-api-key', 'Cookie': 'session=secret-cookie',
                   'X-Request-ID': 'untrusted-id'}
        with app.test_client() as client:
            response = client.post('/sample/private-host?secret-query=1', data='secret-body', headers=headers)
            missing = client.get('/private-host?secret-query=1')
        sink.queue.join()
        self.assertEqual(response.status_code, 500)
        self.assertEqual(missing.status_code, 404)
        events = self.events()
        fault, failed, unmatched = events
        self.assertEqual(failed['route'], '/sample/<name>')
        self.assertEqual(unmatched['route'], '<unmatched>')
        self.assertEqual(failed['status'], 500)
        self.assertEqual(failed['method'], 'POST')
        self.assertEqual(fault['request_id'], response.headers['X-Request-ID'])
        self.assertEqual(fault['request_id'], failed['request_id'])
        self.assertEqual(fault['exception'], 'RuntimeError')
        self.assertEqual(fault['frames'][-1]['function'], 'broken')
        self.assertNotRegex(json.dumps(events), r'secret-|private-host|customer-detail|untrusted-id')

    def test_concurrent_requests_have_independent_ids(self):
        sink = self.logger()
        app = Flask(__name__)
        with patch.object(observability, '_runtime', sink):
            observability.install_request_logging(app)
        app.add_url_rule('/fixed', view_func=lambda: 'ok')

        def request(_):
            response = app.test_client().get('/fixed')
            self.assertEqual(response.status_code, 200)
            return response.headers['X-Request-ID']

        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = set(pool.map(request, range(50)))
        sink.queue.join()
        self.assertEqual(len(ids), 50)
        self.assertEqual(ids, {event['request_id'] for event in self.events()})

    def test_waitress_log_event_omits_raw_message(self):
        sink = self.logger()
        logger = logging.getLogger('waitress')
        with patch.object(logger, 'handlers', [observability.SafeHandler(sink)]):
            with patch.object(logger, 'propagate', False):
                logger.error('request with cookie %s', 'private-host')
        sink.queue.join()
        events = self.events()
        self.assertEqual(events[0]['logger'], 'waitress')
        self.assertNotIn('private-host', json.dumps(events))

    def test_startup_exception_is_persistent_and_sanitized(self):
        env = dict(os.environ, NAGIOS_OBSERVABILITY_LOG_DIR=str(self.root / 'logs'))
        env.pop('NAGIOS_OBSERVABILITY_DISABLED', None)
        run = subprocess.run(
            [sys.executable, '-c', 'from services.observability import start; '
             "start('dashboard'); raise ValueError('secret-ldap-password')"],
            capture_output=True, env=env, timeout=10,
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(run.stderr, b'')
        events = self.events()
        self.assertEqual([event['event'] for event in events], ['process_start', 'uncaught_exception'])
        self.assertEqual(events[-1]['exception'], 'ValueError')
        self.assertTrue(events[-1]['frames'])
        self.assertNotIn('secret-ldap-password', json.dumps(events))

    def test_size_rotation_permissions_cleanup_and_reopen(self):
        sink = self.logger(limit=240)
        for index in range(26):
            sink.emit('counter', index=index)
        sink.queue.join()
        sink.close()
        root = self.root / 'logs'
        archives = sorted(root.glob('*.gz'))
        self.assertEqual(len(archives), 7)
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        for file in root.iterdir():
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        for file in archives:
            with gzip.open(file, 'rt') as content:
                self.assertTrue(all('index' in json.loads(line) for line in content))
        before_restart = self.events()
        self.assertEqual(before_restart[-1]['index'], 25)
        scratch = root / 'dashboard.jsonl.gzip-tmp'
        scratch.touch(mode=0o600)
        reopened = self.logger(limit=240)
        reopened.emit('restart', index=26)
        reopened.queue.join()
        self.assertEqual(self.events()[-1]['index'], 26)
        self.assertFalse(scratch.exists())
        self.assertLessEqual((root / 'dashboard.jsonl').stat().st_size, 240)
        self.assertEqual(reopened.status()['write_failures'], 0)

    def test_enospc_does_not_stop_requests_and_writer_recovers(self):
        sink = self.logger(retry_seconds=0)
        app = Flask(__name__)
        with patch.object(observability, '_runtime', sink):
            observability.install_request_logging(app)
        app.add_url_rule('/status', view_func=lambda: 'ok')
        with patch.object(sink.files, 'write', side_effect=OSError(errno.ENOSPC, 'full')):
            self.assertEqual(app.test_client().get('/status').status_code, 200)
            sink.queue.join()
        self.assertEqual(sink.write_failures, 1)
        self.assertEqual(app.test_client().get('/status').status_code, 200)
        sink.queue.join()
        self.assertEqual(self.events()[-1]['route'], '/status')

    def test_full_queue_drops_events_without_waiting(self):
        sink = self.logger(queue_size=1)
        entered, release = Event(), Event()

        def stalled(_data):
            entered.set()
            release.wait(2)

        with patch.object(sink.files, 'write', side_effect=stalled):
            sink.emit('first')
            try:
                self.assertTrue(entered.wait(1))
                sink.emit('queued')
                sink.emit('dropped')
                self.assertEqual(sink.queue_drops, 1)
            finally:
                release.set()
                sink.queue.join()

    def test_unsafe_log_destination_fails_open_and_recovers(self):
        root = self.root / 'logs'
        root.mkdir(mode=0o500)
        sink = self.logger(retry_seconds=0)
        sink.emit('unwritable')
        sink.queue.join()
        self.assertEqual(sink.write_failures, 1)
        root.chmod(0o700)
        target = self.root / 'target'
        target.write_text('untouched')
        active = root / 'dashboard.jsonl'
        active.symlink_to(target)
        sink.emit('symlink')
        sink.queue.join()
        self.assertEqual(sink.write_failures, 2)
        self.assertEqual(target.read_text(), 'untouched')
        active.unlink()
        sink.emit('recovered')
        sink.queue.join()
        self.assertEqual(self.events()[0]['event'], 'recovered')

    def test_health_requires_admin_and_returns_whitelisted_snapshot_metrics(self):
        sink = self.logger()
        app = Flask(__name__)
        app.secret_key = 'isolated-test-secret'
        operational_health.install_health_endpoint(app)
        db = self.root / 'snapshot.db'
        with closing(sqlite3.connect(db)) as conn:
            conn.execute(
                'CREATE TABLE container_health(container,last_success_at,consecutive_failures,last_error,duration_ms)')
            conn.execute('INSERT INTO container_health VALUES(?,?,?,?,?)',
                         ('fixture', datetime.now().isoformat(), 0, None, 23))
            conn.commit()
        client = app.test_client()
        with patch.object(observability, '_runtime', sink), patch.object(operational_health, 'DEFAULT_DB_PATH', str(db)):
            with patch.dict(os.environ, {'NAGIOS_OBSERVABILITY_STATE_DIR': str(self.root / 'run')}):
                operational_health.publish_cycle({'fixture': {
                    'outcome': 'complete', 'fetch': 'success', 'fetch_ms': 23, 'sqlite_publication_ms': 7,
                    'stage_reconciliation_ms': 2, 'stage_failed': False,
                }}, 50, 60)
                self.assertEqual(client.get('/ops/health').status_code, 401)
                with client.session_transaction() as session:
                    session.update(username='fixture', role='user')
                self.assertEqual(client.get('/ops/health').status_code, 403)
                with client.session_transaction() as session:
                    session['role'] = 'admin'
                response = client.get('/ops/health')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                result = response.get_json()
                self.assertTrue(result['collector']['process_alive'])
                self.assertEqual(result['collector']['fetch_successes'], 1)
                self.assertEqual(result['snapshots']['fixture']['published_fetch_ms'], 23)
                self.assertNotIn('pid', result['collector'])
                with patch.object(operational_health, 'process_start_ticks', side_effect=ProcessLookupError):
                    self.assertEqual(client.get('/ops/health').status_code, 503)
                with closing(sqlite3.connect(db)) as conn:
                    conn.execute("UPDATE container_health SET last_error='secret credential in legacy error'")
                    conn.commit()
                response = client.get('/ops/health')
                self.assertEqual(response.status_code, 503)
                self.assertTrue(response.get_json()['snapshots']['fixture']['fetch_issue'])
                self.assertNotIn(b'secret credential', response.data)

    def test_collector_partial_and_backoff_preserve_existing_calls(self):
        with patch.object(nagios_poller, '_circuit_open', return_value=False):
            with patch.object(nagios_poller, 'auth_header_for', return_value='fixture'):
                with patch.object(nagios_poller, 'manual_ack_revision', return_value=1):
                    self._verify_partial()
        with patch.object(nagios_poller, '_circuit_open', return_value=True):
            with patch.object(nagios_poller, 'fetch_container') as fetch:
                self.assertEqual(nagios_poller.process_container('fixture', '80', False), {'outcome': 'backoff'})
                fetch.assert_not_called()

    def _verify_partial(self):
        with patch.object(nagios_poller, 'fetch_container', return_value=(
            [{'hostname': 'a'}], None, 'statusjson.cgi servicelist: sensitive content', False,
        )) as fetch, patch.object(nagios_poller, 'commit_successful_fetch') as publish:
            with patch.object(nagios_poller, 'reconcile_container') as reconcile:
                with patch.object(nagios_poller, 'log'):
                    details = nagios_poller.process_container('fixture', '80', True)
        fetch.assert_called_once()
        publish.assert_called_once()
        reconcile.assert_called_once()
        self.assertEqual(details['outcome'], 'partial')
        self.assertEqual(details['partial_cgi'], ['services'])
        self.assertIn('sqlite_publication_ms', details)
        self.assertIn('stage_reconciliation_ms', details)
        self.assertNotIn('sensitive', json.dumps(details))
