from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from services import nagios_poller, stage_db, stage_history


def host(name, status, acknowledged=False):
    return {'hostname': name, 'status_code': status, 'acknowledged': acknowledged}


class BatchStagesTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(stage_db, 'DEFAULT_DB_PATH', str(root / 'stages.db')))
        self.enterContext(patch.object(stage_history, 'HISTORY_DIR', str(root / 'history')))
        self.addCleanup(self.close_db)
        self.started = datetime.now() - timedelta(seconds=1)
        self.stamp = self.started.isoformat()

    def close_db(self):
        if stage_db._conn is not None:
            stage_db._conn.close()
            stage_db._conn = None

    def put(self, name, stage, up_since=None, updated_at=None):
        stage_db.upsert_stage('alpha', name, stage, updated_at=updated_at or self.stamp,
                              updated_by='operator', note='note', host_up_since=up_since)
        stage_db.append_comment('alpha', name, 'operator', self.stamp, stage, 'note')

    def reconcile(self, hosts):
        nagios_poller.reconcile_container('alpha', hosts, self.started)

    def test_matches_existing_up_down_ack_and_watchlist_transitions(self):
        expired = (datetime.now() - timedelta(minutes=35)).isoformat()
        self.put('recovered', 'cs')
        self.put('first-up', 'watchlist')
        self.put('waiting', 'watchlist', self.stamp)
        self.put('expired', 'watchlist', expired)
        self.put('invalid', 'watchlist', 'invalid')
        self.put('ack', 'escalated')
        self.put('flap', 'watchlist', self.stamp)
        self.put('pending', 'cs')
        sequence = [
            host('recovered', 2), host('first-up', 2), host('waiting', 2),
            host('expired', 2), host('invalid', 2), host('ack', 8, True),
            host('flap', 4), host('fresh', 8), host('pending', 1),
        ]
        self.reconcile(sequence)
        for name in ('recovered', 'expired', 'invalid', 'ack'):
            self.assertIsNone(stage_db.select_stage('alpha', name))
            self.assertEqual(stage_db.list_comments('alpha', name), [])
        self.assertEqual(stage_db.select_stage('alpha', 'waiting')['host_up_since'], self.stamp)
        self.assertIsNotNone(stage_db.select_stage('alpha', 'first-up')['host_up_since'])
        self.assertIsNone(stage_db.select_stage('alpha', 'flap')['host_up_since'])
        self.assertEqual(stage_db.select_stage('alpha', 'fresh')['stage'], 'new')
        self.assertEqual(stage_db.select_stage('alpha', 'pending')['stage'], 'cs')
        for name in ('first-up', 'waiting', 'flap', 'pending'):
            self.assertEqual(stage_db.list_comments('alpha', name)[0]['text'], 'note')
        events = list(reversed(stage_history.read_stage_history(container='alpha')))
        self.assertEqual([(row['host'], row['from'], row['to']) for row in events],
                         [('recovered', 'cs', 'up'), ('first-up', 'watchlist', 'up'),
                          ('expired', 'watchlist', 'up'), ('invalid', 'watchlist', 'up'),
                          ('flap', 'up', 'watchlist'), ('fresh', 'up', 'new')])

    def test_mass_outage_uses_bounded_transactions_and_records_history_once(self):
        hosts = [host(f'fixture-{i}', 4) for i in range(420)]
        conn = stage_db.init_db()
        queries = []
        conn.set_trace_callback(queries.append)
        try:
            self.reconcile(hosts)
        finally:
            conn.set_trace_callback(None)
        self.assertEqual(sum(sql.startswith('SELECT') for sql in queries), 4)
        self.assertEqual(queries.count('BEGIN IMMEDIATE'), 4)
        self.assertEqual(stage_db.count_stages(), 420)
        nagios_poller.reconcile_container('alpha', hosts)
        self.assertEqual(len(stage_history.read_stage_history(container='alpha', limit=1000)), 420)

    def test_preserves_operator_updates_newer_than_observation(self):
        for name, state in [('recovered', 2), ('acked', 4), ('flap', 8)]:
            self.put(name, 'watchlist', self.stamp, datetime.now().isoformat())
            self.reconcile([host(name, state, name == 'acked')])
            row = stage_db.select_stage('alpha', name)
            self.assertEqual(row['updated_by'], 'operator')
            self.assertEqual(row['host_up_since'], self.stamp)
            self.assertEqual(stage_db.list_comments('alpha', name)[0]['text'], 'note')
        self.assertEqual(stage_history.read_stage_history(container='alpha'), [])

    def test_manual_writer_serializes_after_batch(self):
        self.put('recovering', 'cs')
        conn = stage_db.init_db()
        entered, release, attempting = threading.Event(), threading.Event(), threading.Event()
        errors = []

        def pause():
            entered.set()
            if not release.wait(4):
                raise TimeoutError
            return 0

        conn.create_function('pause_reconcile', 0, pause)
        conn.execute('CREATE TEMP TRIGGER pause_batch BEFORE DELETE ON host_stages '
                     'BEGIN SELECT pause_reconcile(); END')

        def collector():
            try:
                self.reconcile([host('recovering', 2)])
            except Exception as exc:
                errors.append(exc)

        def operator():
            try:
                with closing(sqlite3.connect(stage_db.DEFAULT_DB_PATH, timeout=3)) as other, other:
                    attempting.set()
                    other.execute(
                        'INSERT INTO host_stages(container, hostname, stage, updated_at, updated_by, note) '
                        'VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(container, hostname) DO UPDATE '
                        'SET stage=excluded.stage, updated_at=excluded.updated_at, note=excluded.note',
                        ('alpha', 'recovering', 'watchlist', datetime.now().isoformat(), 'operator', 'newer'),
                    )
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=collector)
        manual = threading.Thread(target=operator)
        worker.start()
        try:
            self.assertTrue(entered.wait(4))
            manual.start()
            self.assertTrue(attempting.wait(4))
        finally:
            release.set()
            worker.join(4)
            if manual.ident is not None:
                manual.join(4)
        self.assertEqual(errors, [])
        self.assertEqual(stage_db.select_stage('alpha', 'recovering')['note'], 'newer')

    def test_rolls_back_whole_failed_batch_and_can_retry(self):
        self.put('recovering', 'cs')
        conn = stage_db.init_db()
        conn.execute("""
            CREATE TEMP TRIGGER fail_batch BEFORE INSERT ON host_stages WHEN NEW.hostname = 'fail'
            BEGIN SELECT RAISE(ABORT, 'injected'); END
        """)
        hosts = [host('recovering', 2), host('inserted', 4), host('fail', 4)]
        with self.assertRaises(sqlite3.IntegrityError):
            self.reconcile(hosts)
        self.assertFalse(conn.in_transaction)
        self.assertEqual(stage_db.select_stage('alpha', 'recovering')['stage'], 'cs')
        self.assertEqual(len(stage_db.list_comments('alpha', 'recovering')), 1)
        self.assertIsNone(stage_db.select_stage('alpha', 'inserted'))
        self.assertEqual(stage_history.read_stage_history(container='alpha'), [])
        conn.execute('DROP TRIGGER fail_batch')
        self.reconcile(hosts)
        self.assertEqual(stage_db.count_stages(), 2)
        self.assertEqual(len(stage_history.read_stage_history(container='alpha')), 3)
