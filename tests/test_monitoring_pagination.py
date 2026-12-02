import csv
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from flask import Flask

with patch.dict(os.environ, {'LDAP_ADMIN_PASSWORD': 'synthetic-tests'}):
    from blueprints import monitoring

from services import monitoring_db, poller_db, stage_db


def host(i, *, status=4, acknowledged=False):
    name = f'fixture-{i:04d}'
    return {'hostname': name, 'name': name, 'address': '192.0.2.1', 'status_code': status,
            'acknowledged': acknowledged, 'plugin_output': 'PING timeout',
            'service_plugin_output': 'FIBER LOS', 'last_check_ms': 1700000000000,
            'last_state_change_ms': 1700000000000}


class MonitoringPaginationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(poller_db, 'DEFAULT_DB_PATH', str(root / 'snapshot.db')))
        self.enterContext(patch.object(stage_db, 'DEFAULT_DB_PATH', str(root / 'stages.db')))
        self.enterContext(patch.object(poller_db, '_CONFIG_DIR', str(root)))
        config = root / 'monitoring_config.json'
        config.write_text(json.dumps({'category_settings': {'ops': {'use_service_plugin': True}}}))
        mappings = root / 'mappings.json'
        mappings.write_text(json.dumps({'ops': ['beta', 'alpha', 'gamma', 'alpha']}))
        self.enterContext(patch.object(monitoring, 'MONITORING_SERVER_MAPPINGS_PATH', str(mappings)))
        self.enterContext(patch.object(monitoring, 'MONITORING_CONFIG_PATH', str(config)))
        self.addCleanup(self.close_databases)

        app = Flask(__name__)
        app.config.update(SECRET_KEY='synthetic-test', TESTING=True)
        app.register_blueprint(monitoring.monitoring_bp)
        self.client = app.test_client()
        self.login()
        poller_db.commit_successful_fetch(
            'alpha', [host(i, status=4 if i % 2 == 0 else 8) for i in range(75)],
            1, '1234',
        )
        poller_db.commit_successful_fetch('beta', [host(0), host(80), host(81, acknowledged=True)], 1, '2345')
        poller_db.commit_successful_fetch('gamma', [host(99, status=2)], 1, '3456')
        stage_db.upsert_stage('alpha', 'fixture-0074', 'cs', note='Ticket Äquator 42')
        stage_db.upsert_stage('beta', 'fixture-0000', 'watchlist', note='check with field team')

    def close_databases(self):
        for module in (monitoring_db, poller_db, stage_db):
            if module._conn is not None:
                module._conn.close()
                module._conn = None

    def login(self, role='admin', **permissions):
        with self.client.session_transaction() as session:
            session.update(username='fixture', role=role, permissions={'monitoring': True, **permissions})

    def read(self, **args):
        return self.client.get('/monitoring/ops/data', query_string={'v': '2', **args})

    def test_default_page_and_stable_order_on_equal_timestamps(self):
        pages = [self.read(page=i, page_size=25).get_json() for i in range(1, 5)]
        result = pages[0]
        self.assertEqual(self.read().get_json()['pagination'],
                         {'page': 1, 'page_size': 50, 'total_matching': 77, 'total_pages': 2})
        self.assertEqual([len(item['hosts']) for item in pages], [25, 25, 25, 2])
        self.assertEqual(len(self.read(page_size=2).get_json()['hosts']), 2)
        self.assertEqual(result['counts'], {'down': 40, 'unreachable': 37,
                                           'stages': {'new': 75, 'cs': 1, 'watchlist': 1},
                                           'new': {'down': 38, 'unreachable': 37}})
        identities = [(row['container'], row['hostname']) for item in pages for row in item['hosts']]
        self.assertEqual(len(set(identities)), 77)
        self.assertEqual(identities, sorted(identities))
        self.assertEqual(self.read(page=999, page_size=25).get_json()['pagination']['page'], 4)

    def test_invalid_arguments_and_empty_matches(self):
        for args in ({'page_size': 0}, {'page_size': 101}, {'page_size': 'bad'}, {'page': '0'},
                     {'page': 2**31}, {'status': 'up'}, {'stage': 'made-up'}, {'sort': 'h.address;'},
                     {'direction': 'random'}, {'keyword': 'x' * 257}):
            with self.subTest(args=args):
                self.assertEqual(self.read(**args).status_code, 400)
        result = self.read(keyword='absent', page=20).get_json()
        self.assertEqual(result['total_down'], 77)
        self.assertEqual(result['hosts'], [])
        self.assertEqual(result['pagination'], {'page': 1, 'page_size': 50, 'total_matching': 0, 'total_pages': 0})

    def test_search_stage_status_detail_compose_before_pagination(self):
        result = self.read(server='alpha', keyword='äQUATOR', stage='cs', detail='los', status='DOWN').get_json()
        self.assertEqual(result['pagination']['total_matching'], 1)
        self.assertEqual(result['hosts'][0]['hostname'], 'fixture-0074')
        self.assertEqual(result['hosts'][0]['status_information'], 'FIBER LOS')
        self.assertEqual(result['counts']['stages']['cs'], 1)
        self.assertEqual(result['total_down'], 77)
        self.assertEqual(self.read(keyword='%').get_json()['hosts'], [])
        result = self.read(sort='host_name', direction='desc', page_size=25).get_json()
        self.assertEqual(result['hosts'][0]['host_name'], 'fixture-0080')

    def test_scope_and_cr_filter_applied_before_rows_counts_and_alarms(self):
        self.login('user', monitoring_ops=True, nagios_alpha=True, cr_view_only=True)
        poller_db.record_fetch_error('beta', 'outside scope')
        result = self.read().get_json()
        self.assertEqual(result['servers'], ['alpha'])
        self.assertEqual(result['total_down'], 1)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['counts']['stages'], {'cs': 1})
        self.assertEqual(self.read(server='beta').get_json()['pagination']['total_matching'], 0)
        alarms = self.client.get('/monitoring/ops/alarm-state').get_json()
        self.assertEqual(alarms['hosts'], [['alpha', 'fixture-0074', 'fixture-0074']])
        self.login('user', nagios_alpha=True)
        self.assertEqual(self.read().status_code, 403)
        self.assertEqual(self.client.get('/monitoring/ops/alarm-state').status_code, 403)
        self.assertEqual(self.client.get('/monitoring/ops/export-csv?v=2').status_code, 403)

    def test_versioned_csv_exports_all_authorized_filtered_rows(self):
        self.login('user', monitoring_ops=True, nagios_alpha=True)
        response = self.client.get('/monitoring/ops/export-csv?v=2&page_size=25&keyword=LOS&status=DOWN')
        self.assertEqual(response.status_code, 200)
        result = list(csv.DictReader(io.StringIO(response.get_data(as_text=True).lstrip('\ufeff'))))
        self.assertEqual(len(result), 38)
        self.assertEqual({row['Server'] for row in result}, {'alpha'})
        self.assertEqual(result[-1]['Stage Note'], 'Ticket Äquator 42')
        self.login()
        legacy = self.client.get('/monitoring/ops/data').get_json()
        self.assertEqual(len(legacy['hosts']), 77)
        self.assertNotIn('pagination', legacy)

    def test_alarm_paging_includes_off_page_changes_and_rejects_mixed_revisions(self):
        poller_db.commit_successful_fetch('alpha', [host(i) for i in range(1100)], 1, '1234')
        first = self.client.get('/monitoring/ops/alarm-state').get_json()
        self.assertEqual(len(first['hosts']), monitoring_db.ALARM_PAGE_SIZE)
        second = self.client.get('/monitoring/ops/alarm-state',
                                 query_string={'revision': first['revision'], 'offset': first['next_offset']}).get_json()
        self.assertIn(['alpha', 'fixture-1099', 'fixture-1099'], second['hosts'])
        same = self.client.get('/monitoring/ops/alarm-state', query_string={'revision': first['revision']}).get_json()
        self.assertTrue(same['unchanged'])
        poller_db.set_host_acknowledged('alpha', 'fixture-1099')
        conflict = self.client.get('/monitoring/ops/alarm-state',
                                   query_string={'revision': first['revision'], 'offset': first['next_offset']})
        self.assertEqual(conflict.status_code, 409)
        changed = self.client.get('/monitoring/ops/alarm-state', query_string={'revision': first['revision']}).get_json()
        self.assertNotEqual(changed['revision'], first['revision'])
        poller_db.record_fetch_error('alpha', 'timed out')
        self.assertTrue(self.client.get('/monitoring/ops/alarm-state').get_json()['incomplete'])

    def test_paged_rows_and_counts_use_pinned_wal_snapshots(self):
        self.read()
        conn = monitoring_db._conn
        writes = []

        def commit_during_read(sql):
            if ' LIMIT ' in sql and not writes:
                with closing(sqlite3.connect(poller_db.DEFAULT_DB_PATH)) as writer, writer:
                    writer.execute("UPDATE host_snapshot SET status_code=2 WHERE hostname='fixture-0002'")
                stage_db.upsert_stage('alpha', 'fixture-0004', 'cs')
                writes.append(True)

        conn.set_trace_callback(commit_during_read)
        try:
            first = self.read().get_json()
        finally:
            conn.set_trace_callback(None)
        self.assertEqual(writes, [True])
        self.assertEqual(first['total_down'], 77)
        self.assertEqual(first['counts']['stages']['cs'], 1)
        self.assertEqual(first['hosts'][2]['hostname'], 'fixture-0002')
        current = self.read().get_json()
        self.assertEqual(current['total_down'], 76)
        self.assertEqual(current['counts']['stages']['cs'], 2)
        self.assertEqual(current['hosts'][2]['hostname'], 'fixture-0003')


    def test_failed_read_rolls_back_and_recovers(self):
        self.read()
        conn = monitoring_db._conn

        def deny_snapshot(operation, table, *_):
            if operation == sqlite3.SQLITE_READ and table == 'host_snapshot':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(deny_snapshot)
        try:
            with patch.object(monitoring.logger, 'exception'):
                self.assertEqual(self.read().status_code, 503)
            self.assertFalse(conn.in_transaction)
        finally:
            conn.set_authorizer(None)
        result = self.read().get_json()
        self.assertEqual(result['total_down'], 77)
        self.assertEqual(len(result['hosts']), 50)
