import fcntl
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
import unittest
from unittest.mock import patch

from flask import Flask

from services import stage_history, stage_history_report
from services.stage_history_report import HistoryReportBusy, read_stage_history_report


class StageHistoryReportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.history = Path(directory)
        self.enterContext(patch.object(stage_history, 'HISTORY_DIR', directory))
        reset = 'system (auto-reset)'
        detect = 'system (auto-detect)'
        self._write_month('2026_10', [
            self._event('2026-10-31T23:58:00', reset, 'previous month'),
        ])
        self._write_month('2026_11', [
            self._event('2026-11-05T20:00:00', 'operator', 'mentions system (auto-reset)'),
            self._event('2026-11-05T23:59:59.999999', reset, 'first reset'),
            self._event('2026-11-06T00:00:00', 'system (maintenance)', 'keep maintenance'),
            self._event('2026-11-06T00:00:00', detect, 'first detection'),
            self._event('2026-11-06T01:02:00', reset, 'second reset'),
            self._event('2026-11-06T01:03:00', 'system', 'keep system'),
            self._event('2026-11-06T01:04:00', 'operator', 'another user action'),
            self._event('2026-11-06T01:05:00', detect, 'second detection', host='other-host'),
            self._event('2026-11-06T01:06:00', 'operator', 'other server', container='south'),
        ])
        self.counts = {
            'all': 10, 'exclude-auto-reset': 7, 'auto-reset': 3, 'auto-detect': 2, 'per-user': 3,
        }

    def _event(self, time, actor, note, *, host='router', container='north'):
        return dict(ts=time, host=host, container=container, user=actor, note=note,
                    **{'from': 'cs', 'to': 'new'})

    def _write_month(self, month, entries):
        (self.history / f'stage_history_{month}.jsonl').write_text(
            ''.join(json.dumps(entry) + '\n' for entry in entries)
        )

    def _notes(self, source, **filters):
        entries, counts = read_stage_history_report(event_source=source, **filters)
        return [entry['note'] for entry in entries], counts

    def test_all_events_preserves_existing_rows_and_order(self):
        expected = stage_history.read_stage_history(limit=100)
        entries, counts = read_stage_history_report()
        self.assertEqual(entries, expected)
        self.assertEqual(counts, self.counts)

    def test_sources_and_counters(self):
        expected_notes = {
            'exclude-auto-reset': [
                'other server', 'second detection', 'another user action', 'keep system',
                'first detection', 'keep maintenance', 'mentions system (auto-reset)',
            ],
            'auto-reset': ['second reset', 'first reset', 'previous month'],
            'auto-detect': ['second detection', 'first detection'],
            'per-user': ['other server', 'another user action', 'mentions system (auto-reset)'],
        }
        for source, expected in expected_notes.items():
            with self.subTest(source=source):
                notes, counts = self._notes(source)
                self.assertEqual(notes, expected)
                self.assertEqual(counts, self.counts)

    def test_filter_then_limit_with_complete_totals_and_one_file_read(self):
        with patch.object(Path, 'open', autospec=True, side_effect=Path.open) as opened:
            notes, counts = self._notes('auto-reset', host='router', container='north',
                                        start_date='2026-11-05', end_date='2026-11-06', limit=1)
        self.assertEqual(notes, ['second reset'])
        self.assertEqual(counts, {
            'all': 7, 'exclude-auto-reset': 5, 'auto-reset': 2, 'auto-detect': 1, 'per-user': 2,
        })
        opened.assert_called_once_with(self.history / 'stage_history_2026_11.jsonl', 'rb')

    def test_inclusive_end_and_empty_source_with_invariant_counts(self):
        notes, counts = self._notes('auto-detect', start_date='2026-11-05', end_date='2026-11-05')
        self.assertEqual(notes, [])
        self.assertEqual(counts, {
            'all': 2, 'exclude-auto-reset': 1, 'auto-reset': 1, 'auto-detect': 0, 'per-user': 1,
        })

    def test_read_only_and_skip_malformed_rows(self):
        complete = self.history / 'stage_history_2026_11.jsonl'
        previous = complete.read_bytes()
        complete.write_bytes(previous + b'[]\n{"incomplete"\n')
        before = {path: path.read_bytes() for path in self.history.iterdir()}
        self.assertEqual(read_stage_history_report()[1], self.counts)
        self.assertEqual({path: path.read_bytes() for path in self.history.iterdir()}, before)


    def test_chunk_boundaries_and_escaped_events_preserve_exact_counts(self):
        event = self._event('2026-11-08T00:00:00', 'operator', 'x' * 85)
        escaped = self._event('2026-11-09T01:00:00', 'system (maintenance)',
                              '"user": "system (auto-reset)" \N{LATIN SMALL LETTER E WITH ACUTE}')
        entries = [event] * 1500 + [escaped]
        self._write_month('2026_11', entries)
        rows, counts = read_stage_history_report(start_date='2026-11-08', limit=2)
        self.assertEqual(rows, [escaped, event])
        self.assertEqual(counts, {
            'all': 1501, 'exclude-auto-reset': 1501, 'auto-reset': 0, 'auto-detect': 0, 'per-user': 1500,
        })

    def test_limit_validation_preserves_totals_and_caps_rows(self):
        event = self._event('2026-11-08T00:00:00', 'operator', 'report event')
        self._write_month('2026_11', [event] * 700)
        cases = [(None, 100), ('malformed', 100), (-1, 100), (0, 100), (1, 1),
                 (500, 500), (1000000, 500), ('9' * 5000, 100)]
        for limit, expected in cases:
            with self.subTest(expected=expected):
                rows, totals = read_stage_history_report(limit=limit)
                self.assertEqual((len(rows), totals['all']), (expected, 701))

    def test_cached_report_is_scoped_and_keyed_by_filters(self):
        options = {'start_date': '2026-11-05', 'end_date': '2026-11-06'}
        with patch.object(Path, 'open', autospec=True, side_effect=Path.open) as opened:
            expected = read_stage_history_report(scope=('first', 'admin'), **options)
            self.assertEqual(read_stage_history_report(scope=('first', 'admin'), **options), expected)
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(read_stage_history_report(scope=('other', 'admin'), **options), expected)
            self.assertEqual(read_stage_history_report(scope=('first', 'user'), **options), expected)
            self.assertEqual(opened.call_count, 3)
            self.assertEqual(read_stage_history_report(scope=('first', 'admin'), limit=1, **options)[1], expected[1])
            self.assertEqual(read_stage_history_report(scope=('first', 'admin'),
                                                       event_source='auto-detect', **options)[1], expected[1])
            self.assertEqual(opened.call_count, 5)

    def test_cache_invalidation_for_append_and_rollover(self):
        self.assertEqual(read_stage_history_report()[1], self.counts)
        month = self.history / 'stage_history_2026_11.jsonl'
        with month.open('a') as stream:
            stream.write(json.dumps(self._event('2026-11-29T00:00:00', 'operator', 'appended')) + '\n')
        self.assertEqual(read_stage_history_report()[1]['all'], 11)
        self._write_month('2026_12', [self._event('2026-12-01T00:00:00', 'operator', 'next month')])
        rows, counts = read_stage_history_report()
        self.assertEqual(counts['all'], 12)
        self.assertEqual(rows[0]['note'], 'next month')

    def test_locked_file_returns_busy_and_recovers(self):
        month = self.history / 'stage_history_2026_11.jsonl'
        with month.open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            with self.assertRaises(HistoryReportBusy):
                read_stage_history_report()
        self.assertEqual(read_stage_history_report()[1], self.counts)

    def test_change_during_scan_is_not_cached_as_current(self):
        real_snapshot = stage_history_report._snapshot
        calls = 0

        def append_before_validation(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                self._write_month('2026_12', [self._event('2026-12-01T00:00:00', 'operator', 'next month')])
            return real_snapshot(*args)

        with patch.object(stage_history_report, '_snapshot', side_effect=append_before_validation):
            with self.assertRaises(HistoryReportBusy):
                read_stage_history_report()
        self.assertEqual(read_stage_history_report()[1]['all'], 11)


class StageHistoryAdmissionTests(unittest.TestCase):
    def setUp(self):
        from blueprints import auth

        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY='history-test-session')
        app.register_blueprint(auth.auth_bp)
        self.client = app.test_client()
        self.slots = BoundedSemaphore(1)
        self.enterContext(patch.object(stage_history_report, 'REPORT_SLOTS', self.slots))
        self.enterContext(patch.object(auth, '_get_nagios_servers', return_value=[]))
        self.enterContext(patch.object(auth, '_get_monitoring_categories', return_value=[]))
        self.render = self.enterContext(patch.object(auth, 'render_template', return_value='history fixture'))
        self.reader = self.enterContext(patch.object(stage_history_report, 'read_stage_history_report',
                                                     return_value=([], {'all': 0})))

    def _login(self):
        with self.client.session_transaction() as session:
            session.update(username='viewer', role='user')

    def test_busy_keeps_filters_and_avoids_read(self):
        self._login()
        with self.slots:
            response = self.client.get('/stage-history?host=test&event_source=auto-reset&limit=1000000')
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(self.render.call_args.kwargs['event_source'], 'auto-reset')
            self.assertEqual(self.render.call_args.kwargs['filters']['host'], 'test')
            self.assertEqual(self.render.call_args.kwargs['filters']['limit'], 500)
            self.reader.assert_not_called()
        self.assertEqual(self.client.get('/stage-history').status_code, 200)
        self.assertEqual(self.reader.call_args.kwargs['scope'], ('viewer', 'user'))

    def test_permit_released_after_report_or_render_failure(self):
        self._login()
        self.reader.side_effect = HistoryReportBusy
        self.assertEqual(self.client.get('/stage-history').status_code, 503)
        self.reader.side_effect = None
        self.render.side_effect = RuntimeError('synthetic exception')
        with self.assertRaises(RuntimeError):
            self.client.get('/stage-history')
        self.render.side_effect = None
        self.assertEqual(self.client.get('/stage-history').status_code, 200)

    def test_anonymous_request_is_redirected_before_report(self):
        response = self.client.get('/stage-history?limit=1000000')
        self.assertEqual((response.status_code, response.location), (302, '/'))
        self.reader.assert_not_called()
