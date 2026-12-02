from collections import deque
from datetime import datetime
import fcntl
from functools import lru_cache
import json
import os
from pathlib import Path
from threading import BoundedSemaphore
from time import sleep

import orjson

from services import stage_history


EVENT_SOURCES = {
    'all': 'All Events',
    'exclude-auto-reset': 'Exclude Auto-reset',
    'auto-reset': 'System Auto-reset Only',
    'auto-detect': 'System Auto-detect Only',
    'per-user': 'Per user Only',
}
DEFAULT_ROWS = 100
MAX_ROWS = 500
REPORT_SLOTS = BoundedSemaphore(1)


class HistoryReportBusy(Exception):
    pass


def normalize_limit(value: str | int | None) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_ROWS
    return min(limit, MAX_ROWS) if limit > 0 else DEFAULT_ROWS


def _event_source(actor: object) -> str:
    if actor == 'system (auto-reset)':
        return 'auto-reset'
    if actor == 'system (auto-detect)':
        return 'auto-detect'
    if not isinstance(actor, str) or actor == 'system' or actor.startswith('system (') or not actor.strip():
        return 'other'
    return 'per-user'


def _local_time(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone().replace(tzinfo=None)
    return value


def _date_bound(raw: str | None, *, end_of_day: bool = False) -> datetime | None:
    value = stage_history._parse_date_bound(raw, end_of_day=end_of_day)
    try:
        return _local_time(value) if value is not None else None
    except (OverflowError, ValueError):
        return None


def _fingerprint(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _snapshot(directory: Path, start: datetime | None, end: datetime | None) -> tuple:
    if start and end and end < start:
        return ()
    first_month = (start.year, start.month) if start else None
    last_month = (end.year, end.month) if end else None
    selected = []
    for path in sorted(directory.glob('stage_history_*.jsonl')):
        match = stage_history._FILE_MONTH_RE.fullmatch(path.name)
        if match:
            month = int(match[1]), int(match[2])
            if (first_month and month < first_month) or (last_month and month > last_month):
                continue
        selected.append((path, _fingerprint(path.stat())))
    return tuple(selected)


def _snapshot_blocks(history, remaining: int):
    while remaining and (block := history.read(min(remaining, 256 * 1024))):
        remaining -= len(block)
        if remaining and not block.endswith(b'\n'):
            tail = history.readline(remaining)
            remaining -= len(tail)
            block += tail
        yield block
        sleep(0)


@lru_cache(maxsize=8)
def _report(
    directory: Path,
    files: tuple,
    scope: tuple[str, str | None] | None,
    host: str | None,
    container: str | None,
    start: datetime | None,
    end: datetime | None,
    limit: int,
    event_source: str,
) -> tuple[tuple[dict, ...], dict[str, int]]:
    rows: list[bytes] = []
    counts = dict.fromkeys(('auto-reset', 'auto-detect', 'per-user', 'other'), 0)
    decode = json.JSONDecoder().decode
    dated = start is not None or end is not None
    decode_event = orjson.loads
    for path, fingerprint in reversed(files):
        remaining_rows = limit - len(rows)
        latest: deque[bytes] | None = deque(maxlen=remaining_rows) if remaining_rows else None
        with path.open('rb') as history:
            fcntl.flock(history, fcntl.LOCK_SH | fcntl.LOCK_NB)
            try:
                if _fingerprint(os.fstat(history.fileno())) != fingerprint:
                    raise HistoryReportBusy
            finally:
                fcntl.flock(history, fcntl.LOCK_UN)
            for block in _snapshot_blocks(history, fingerprint[2]):
                for line in block.split(b'\n'):
                    if not line:
                        continue
                    try:
                        entry = decode_event(line)
                    except orjson.JSONDecodeError:
                        try:
                            entry = decode(line.decode('utf-8'))
                        except (ValueError, RecursionError):
                            continue
                    if not isinstance(entry, dict) or not isinstance(ts := entry.get('ts'), str):
                        continue
                    if (host and entry.get('host') != host) or (container and entry.get('container') != container):
                        continue
                    source = _event_source(entry.get('user'))
                    if dated:
                        try:
                            timestamp = datetime.fromisoformat(ts)
                            if timestamp.tzinfo is not None:
                                timestamp = _local_time(timestamp)
                        except (ValueError, OverflowError):
                            continue
                        if (start and timestamp < start) or (end and timestamp > end):
                            continue
                    counts[source] += 1
                    if latest is not None and (event_source in ('all', source)
                                               or (event_source == 'exclude-auto-reset' and source != 'auto-reset')):
                        latest.append(line)
        if latest:
            rows.extend(reversed(latest))
    if _snapshot(directory, start, end) != files:
        raise HistoryReportBusy

    total = sum(counts.values())
    return tuple(decode(row.decode('utf-8')) for row in rows), {
        'all': total,
        'exclude-auto-reset': total - counts['auto-reset'],
        'auto-reset': counts['auto-reset'],
        'auto-detect': counts['auto-detect'],
        'per-user': counts['per-user'],
    }


def read_stage_history_report(
    *,
    host: str | None = None,
    container: str | None = None,
    limit: str | int | None = DEFAULT_ROWS,
    start_date: str | None = None,
    end_date: str | None = None,
    event_source: str = 'all',
    scope: tuple[str, str | None] | None = None,
) -> tuple[list[dict], dict[str, int]]:
    start = _date_bound(start_date)
    end = _date_bound(end_date, end_of_day=True)
    directory = Path(stage_history.HISTORY_DIR)
    try:
        files = _snapshot(directory, start, end)
        rows, counts = _report(directory, files, scope, host, container, start, end,
                               normalize_limit(limit), event_source)
    except OSError as exc:
        raise HistoryReportBusy from exc
    return list(rows), counts.copy()
