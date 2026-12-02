from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from services.observability import open_directory, open_private, runtime
from services.poller_db import DEFAULT_DB_PATH


MAX_INSTANCES = 128
STATE_DIR = '/run/nagios-observability'
STATE_FILE = 'collector.json'
MAX_STATE_BYTES = 96 * 1024
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')


def state_directory():
    return os.environ.get('NAGIOS_OBSERVABILITY_STATE_DIR', STATE_DIR)


def process_start_ticks(pid):
    proc = Path('/proc') / str(pid)
    fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
    if fields[0] == 'Z' or proc.stat().st_uid != os.geteuid():
        raise ProcessLookupError(pid)
    return int(fields[19])


def publish_cycle(results, elapsed_ms, interval, *, failed=False):
    sink = runtime()
    if sink is None:
        return
    counts = Counter(item['outcome'] for item in results.values())
    totals = {
        'fetch_successes': sum(item.get('fetch') == 'success' for item in results.values()),
        'fetch_failures': sum(item.get('fetch') == 'failure' for item in results.values()),
        'partial_cgi_failures': counts['partial'],
    }
    sink.emit('collector_cycle', duration_ms=elapsed_ms, failed=failed, outcomes=dict(counts), **totals)
    selected = {name: item for name, item in results.items() if NAME.fullmatch(name)}
    truncated = len(selected) != len(results) or len(selected) > MAX_INSTANCES
    selected = dict(list(selected.items())[:MAX_INSTANCES])
    try:
        state = {
            'pid': os.getpid(), 'start_ticks': process_start_ticks(os.getpid()), 'completed_at': time.time(),
            'duration_ms': elapsed_ms, 'interval_seconds': interval, 'failed': failed,
            'truncated': truncated, 'instances': selected, 'outcomes': dict(counts),
            'logging': sink.status(), **totals,
        }
        data = json.dumps(state, separators=(',', ':')).encode()
        if len(data) > MAX_STATE_BYTES:
            raise ValueError('oversized cycle')
        directory = open_directory(state_directory())
        try:
            with os.fdopen(open_private(directory, STATE_FILE + '.tmp', os.O_CREAT | os.O_WRONLY), 'wb') as out:
                out.truncate(0)
                out.write(data)
            os.replace(STATE_FILE + '.tmp', STATE_FILE, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            os.close(directory)
    except (OSError, ValueError, IndexError):
        sink.emit('collector_state_write_failed')


def _age(stamp, now):
    try:
        return round(max(0, now - datetime.fromisoformat(stamp).timestamp()), 3)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _latest_cycle(now):
    directory = os.open(state_directory(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (os.geteuid(), os.getegid(), 0o700):
            raise PermissionError('collector state directory metadata')
        with os.fdopen(open_private(directory, STATE_FILE, os.O_RDONLY), 'rb') as state:
            raw = state.read(MAX_STATE_BYTES + 1)
    finally:
        os.close(directory)
    if len(raw) > MAX_STATE_BYTES:
        raise ValueError('oversized collector state')
    data = json.loads(raw)
    pid = data.pop('pid')
    ticks = data.pop('start_ticks')
    if type(pid) is not int or pid < 2:
        raise ValueError('invalid collector PID')
    try:
        alive = process_start_ticks(pid) == ticks
    except OSError:
        alive = False
    age = round(max(0, now - data['completed_at']), 3)
    data.update(process_alive=alive, cycle_age_seconds=age,
                stale=age > max(120, 2 * data['interval_seconds']))
    return data


def _snapshot_health(path, now, selected, interval):
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=.2)) as conn:
        conn.execute('PRAGMA query_only=ON')
        names = tuple(selected)
        if names:
            placeholders = ','.join('?' for _ in names)
            rows = conn.execute(
                'SELECT container,last_success_at,consecutive_failures,last_error IS NOT NULL,duration_ms '
                f'FROM container_health WHERE container IN ({placeholders}) ORDER BY container', names,
            ).fetchall()
        else:
            rows = []
    result = {}
    for name, success, failures, error, duration in rows:
        age = _age(success, now)
        result[name] = {
            'last_success_at': success if age is not None else None, 'snapshot_age_seconds': age,
            'fetch_issue': bool(error), 'consecutive_failures': int(failures),
            'published_fetch_ms': duration,
            'stale': age is None or age > max(120, 3 * interval),
        }
    return result


def health_report(db_path):
    sink = runtime()
    logging_state = sink.status() if sink else None
    try:
        now = time.time()
        cycle = _latest_cycle(now)
        names = cycle['instances']
        snapshots = _snapshot_health(db_path, now, names, cycle['interval_seconds'])
        ok = (cycle['process_alive'] and not cycle['stale'] and not cycle['failed']
              and not cycle['truncated'] and bool(snapshots) and set(snapshots) == set(names)
              and not any(item['stale'] or item['fetch_issue'] for item in snapshots.values())
              and not any(value in cycle['outcomes'] for value in ('backoff', 'publication_failed', 'internal_error'))
              and not any(item.get('stage_failed') for item in names.values()))
        return {'status': 'healthy' if ok else 'degraded', 'collector': cycle,
                'snapshots': snapshots, 'dashboard_logging': logging_state}
    except (OSError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error):
        return {'status': 'unavailable', 'dashboard_logging': logging_state}


def install_health_endpoint(app):
    from flask import jsonify, session

    @app.get('/ops/health')
    def operational_health():
        if not session.get('username'):
            payload, code = {'status': 'unauthorized'}, 401
        elif session.get('role') != 'admin':
            payload, code = {'status': 'forbidden'}, 403
        else:
            payload = health_report(DEFAULT_DB_PATH)
            code = 200 if payload['status'] == 'healthy' else 503
        response = jsonify(payload)
        response.headers['Cache-Control'] = 'no-store'
        return response, code
