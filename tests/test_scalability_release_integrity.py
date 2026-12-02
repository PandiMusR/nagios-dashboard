from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from release_tools.phase_s3.cohorts import S3_SCHEMA
from release_tools.phase_s3.common import ReleaseError
from release_tools.phase_s3.publisher import Publisher, approval_document
from release_tools.phase_s3.runtime import OpenRCServices
from services import nagios_poller, poller_db, stage_db, stage_history


ROOT = Path(__file__).resolve().parents[1]


class OverlappingAckTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(poller_db, 'DEFAULT_DB_PATH', str(directory / 'snapshot.db')))
        self.enterContext(patch.object(stage_db, 'DEFAULT_DB_PATH', str(directory / 'stages.db')))
        self.enterContext(patch.object(stage_history, 'HISTORY_DIR', str(directory / 'history')))
        self.enterContext(patch.object(nagios_poller, 'auth_header_for', return_value='Basic fixture'))
        self.enterContext(patch.object(nagios_poller, 'log'))
        self.addCleanup(self.close_connections)
        poller_db.commit_successful_fetch('alpha', [self.host()], 1, '18000')
        stage_db.upsert_stage('alpha', 'router', 'cs', updated_at=datetime.now().isoformat())
        stage_db.append_comment('alpha', 'router', 'operator', datetime.now().isoformat(), 'cs', 'notes')

    def close_connections(self):
        for module in (poller_db, stage_db):
            if module._conn is not None:
                module._conn.close()
                module._conn = None

    def host(self, acknowledged=False):
        return {'hostname': 'router', 'status_code': 4, 'acknowledged': acknowledged}

    def resolve(self):
        poller_db.set_host_acknowledged('alpha', 'router')
        stage_db.delete_stage('alpha', 'router')
        stage_history.append_stage_history('router', 'alpha', 'cs', 'resolved', 'operator', 'confirmed')

    def assert_resolved(self):
        self.assertEqual(poller_db.list_snapshot_hosts(['alpha']), [])
        self.assertTrue(poller_db.list_snapshot_hosts(['alpha'], include_acked=True)[0]['acknowledged'])
        self.assertIsNone(stage_db.select_stage('alpha', 'router'))
        self.assertEqual(stage_db.list_comments('alpha', 'router'), [])
        self.assertEqual([e['to'] for e in stage_history.read_stage_history(container='alpha')], ['resolved'])

    def test_ack_during_fetch_survives_stale_publication_and_reconciliation(self):
        def stale_fetch(*_):
            self.resolve()
            return [self.host()], None, None, True

        with patch.object(nagios_poller, 'fetch_container', side_effect=stale_fetch):
            nagios_poller.process_container('alpha', '18000', False)
        self.assert_resolved()
        revision = poller_db.manual_ack_revision()
        with patch.object(nagios_poller, 'fetch_container', return_value=([self.host(True)], None, None, True)):
            nagios_poller.process_container('alpha', '18000', False)
        self.assert_resolved()
        self.assertEqual(poller_db.manual_acks_since('alpha', 0), {})
        self.assertEqual(poller_db.manual_ack_revision(), revision)

    def test_ack_after_publication_cannot_resurrect_deleted_stage(self):
        def publish_and_resolve(*args, **kwargs):
            poller_db.commit_successful_fetch(*args, **kwargs)
            self.resolve()

        with (patch.object(nagios_poller, 'fetch_container', return_value=([self.host()], None, None, True)),
              patch.object(nagios_poller, 'commit_successful_fetch', side_effect=publish_and_resolve)):
            nagios_poller.process_container('alpha', '18000', False)
        self.assert_resolved()

    def test_history_flushes_file_and_directory_before_return(self):
        with patch.object(stage_history.os, 'fsync', wraps=stage_history.os.fsync) as sync:
            self.resolve()
        self.assertEqual(sync.call_count, 2)
        self.assert_resolved()


class PublisherCompatibilityTests(unittest.TestCase):
    def setUp(self):
        source = json.loads((ROOT / 'tests/fixtures/release/schema8-manifest.json').read_text())
        self.baseline = source['baseline']
        self.approval = {k: source[k] for k in ('commit', 'cohort', 'artifact_sha256', 'artifact_size', 'files')}
        self.approval.update(schema=S3_SCHEMA, approval_id='a' * 32, not_before=5, expires_at=100,
                             validation={'containers': ['fixture'], 'health_timeout': 5, 'freshness_timeout': 60})

    def test_pins_archive_baseline_and_poller_mode(self):
        self.assertEqual(approval_document(self.approval, 10), self.approval)
        for edit in (
            lambda v: v.update(schema=7),
            lambda v: v.update(artifact_sha256='f' * 64),
            lambda v: v['files']['services/nagios_poller.py'].update(mode=0o644),
            lambda v: v['files']['blueprints/dashboard.py'].update(before=None),
        ):
            candidate = deepcopy(self.approval)
            edit(candidate)
            with self.assertRaises(ReleaseError):
                approval_document(candidate, 10)

    def test_allows_schema6_and_verified_rolled_back_retry_only(self):
        publisher = Publisher.__new__(Publisher)
        publisher._matches = Mock()
        publisher._transition(self.approval, {'phase': 'COMMITTED', 'approval': self.baseline})
        publisher._matches.assert_called_once_with(self.baseline, True)
        publisher._matches.reset_mock()
        publisher._transition(self.approval, {'phase': 'ROLLED_BACK', 'approval': self.approval})
        publisher._matches.assert_called_once_with(self.approval, False)
        for previous in (None, {'phase': 'COMMITTED', 'approval': self.approval},
                         {'phase': 'COMMITTED', 'approval': {**self.baseline, 'schema': 7}}):
            with self.assertRaises(ReleaseError):
                publisher._transition(self.approval, previous)


    def test_partial_service_state_is_not_treated_as_running(self):
        runtime = OpenRCServices(Mock())
        runtime.combined = True
        with patch.object(runtime, '_identity', side_effect=[[101, 1], FileNotFoundError]):
            self.assertFalse(runtime.running())
