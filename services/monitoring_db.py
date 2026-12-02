from __future__ import annotations

from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
import threading

from services import poller_db, stage_db

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
ALARM_PAGE_SIZE = 1000
SORT_COLUMNS = {
    'container': 'h.container', 'host_name': "COALESCE(NULLIF(h.name, ''), h.hostname)",
    'ip_address': "COALESCE(NULLIF(h.address, ''), 'N/A')", 'status': 'h.status_code',
    'stage': "COALESCE(s.stage, 'new')", 'duration_str': 'h.last_state_change_ms',
    'last_check': 'h.last_check_ms', 'status_information': 'detail',
    'last_state_change': 'h.last_state_change_ms',
}

_lock = threading.Lock()
_conn = None
_paths = None
_versions = None
_summaries = OrderedDict()
_alarms = OrderedDict()


@dataclass(frozen=True)
class Filters:
    server: str = ''
    status: str = ''
    stage: str = ''
    detail: str = ''
    keyword: str = ''


def _connect(paths: tuple[str, str]) -> sqlite3.Connection:
    snapshot, stages = (Path(path).absolute().as_uri() + '?mode=ro' for path in paths)
    conn = sqlite3.connect(snapshot, uri=True, timeout=5, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('ATTACH DATABASE ? AS stages', (stages,))
        conn.execute('PRAGMA query_only=ON')
        conn.create_function('casefold', 1, str.casefold, deterministic=True)
    except BaseException:
        conn.close()
        raise
    return conn


def _db_paths() -> tuple[str, str]:
    return poller_db.DEFAULT_DB_PATH, stage_db.DEFAULT_DB_PATH


@contextmanager
def _read():
    global _conn, _paths, _versions
    with _lock:
        paths = _db_paths()
        if _conn is None or paths != _paths:
            poller_db.init_db()
            stage_db.init_db()
            if _conn is not None:
                _conn.close()
                _conn = None
            _conn = _connect(paths)
            _paths = paths
            _versions = None
        with _conn:
            _conn.execute('BEGIN')
            versions = tuple(_conn.execute(f'PRAGMA {schema}.data_version').fetchone()[0]
                             for schema in ('main', 'stages'))
            if versions != _versions:
                _summaries.clear()
                _alarms.clear()
                _versions = versions
            yield _conn


def _remember(cache, key, lookup, limit):
    if key not in cache:
        cache[key] = lookup()
        if len(cache) > limit:
            cache.popitem(last=False)
    cache.move_to_end(key)
    return cache[key]


_JOIN = (
    ' FROM host_snapshot AS h LEFT JOIN stages.host_stages AS s'
    ' ON s.container = h.container AND s.hostname = h.hostname'
)
_STAGE = "COALESCE(s.stage, 'new')"
_NAME = SORT_COLUMNS['host_name']
_ADDRESS = SORT_COLUMNS['ip_address']


def _scope(containers: tuple[str, ...], cr_only: bool) -> tuple[str, tuple[str, ...]]:
    marks = ','.join('?' * len(containers))
    where = f' WHERE h.container IN ({marks}) AND h.status_code IN (4,8) AND h.acknowledged = 0'
    if cr_only:
        where += " AND s.stage = 'cs'"
    return where, containers


def _detail(use_service_plugin: bool) -> str:
    if use_service_plugin:
        return "COALESCE(NULLIF(h.service_plugin_output, ''), h.plugin_output, '')"
    return "COALESCE(h.plugin_output, '')"


def _filters(filters: Filters, detail: str) -> tuple[str, list]:
    terms, params = [], []
    if filters.server:
        terms.append('h.container = ?')
        params.append(filters.server)
    if filters.status:
        terms.append('h.status_code = ?')
        params.append({'DOWN': 4, 'UNREACHABLE': 8}[filters.status])
    if filters.stage:
        terms.append(f'{_STAGE} = ?')
        params.append(filters.stage)
    if filters.detail:
        terms.append(f'instr(casefold({detail}), ?) > 0')
        params.append(filters.detail.casefold())
    if filters.keyword:
        terms.append(f"instr(casefold({_NAME} || ' ' || {_ADDRESS} || ' ' || {detail}"
                     " || ' ' || COALESCE(s.note, '') || ' ' || h.container), ?) > 0")
        params.append(filters.keyword.casefold())
    return ''.join(f' AND {term}' for term in terms), params


def _summary(conn, containers, cr_only, where, params):
    def count():
        result = {'down': 0, 'unreachable': 0, 'stages': {}, 'new': {'down': 0, 'unreachable': 0}}
        for status, stage, count in conn.execute(
            f'SELECT h.status_code, {_STAGE}, COUNT(*) {_JOIN}{where} GROUP BY 1, 2', params,
        ):
            label = 'down' if status == 4 else 'unreachable'
            result[label] += count
            stage = stage if stage in ('new', 'cs', 'watchlist', 'escalated', 'resolved') else 'other'
            result['stages'][stage] = result['stages'].get(stage, 0) + count
            if stage == 'new':
                result['new'][label] += count
        return result

    return _remember(_summaries, (containers, cr_only), count, 32)


def _errors(conn, containers):
    health = {row['container']: poller_db._row_to_health(row)
              for row in poller_db._health_rows(conn, containers)}
    return list(poller_db.container_fetch_error_map(containers, health_map=health).values())


def _ordering(sort: str, direction: str, detail: str) -> str:
    ordering = direction.upper()
    if sort == 'duration_str':
        ordering = 'DESC' if ordering == 'ASC' else 'ASC'
    column = detail if sort == 'status_information' else SORT_COLUMNS[sort]
    return f'{column} {ordering}, h.container, h.hostname'


def _projection(detail: str) -> str:
    return (
        f'SELECT h.container, h.hostname, {_NAME} AS name, {_ADDRESS} AS address, h.status_code,'
        ' h.last_check_ms, h.last_state_change_ms, h.port,'
        f" {detail} AS detail, {_STAGE} AS stage, COALESCE(s.note, '') AS note,"
        ' s.updated_by AS stage_updated_by, s.updated_at AS stage_updated_at'
    )


def _rows_sql(query: str, detail: str, sort: str, direction: str) -> str:
    return f'{_projection(detail)}{_JOIN}{query} ORDER BY {_ordering(sort, direction, detail)}'


def _paged_rows_sql(query: str, detail: str, sort: str, direction: str, needs_stage: bool) -> str:
    if needs_stage:
        return _rows_sql(query, detail, sort, direction) + ' LIMIT ? OFFSET ?'
    ordering = _ordering(sort, direction, detail)
    return (
        f'{_projection(detail)} FROM ('
        f'SELECT h.rowid FROM host_snapshot AS h{query} ORDER BY {ordering} LIMIT ? OFFSET ?'
        ') AS page JOIN host_snapshot AS h ON h.rowid = page.rowid'
        ' LEFT JOIN stages.host_stages AS s ON s.container = h.container AND s.hostname = h.hostname'
        f' ORDER BY {ordering}'
    )


def read_page(
    containers: tuple[str, ...],
    cr_only: bool,
    use_service_plugin: bool,
    filters: Filters,
    page: int,
    size: int,
    sort: str,
    direction: str,
) -> tuple[list[sqlite3.Row], dict]:
    where, params = _scope(containers, cr_only)
    detail = _detail(use_service_plugin)
    extra, values = _filters(filters, detail)
    with _read() as conn:
        summary = _summary(conn, containers, cr_only, where, params)
        total = summary['down'] + summary['unreachable']
        if filters == Filters(stage='new'):
            matched = sum(summary['new'].values())
        elif extra:
            source = _JOIN if cr_only or filters.stage or filters.keyword else ' FROM host_snapshot AS h'
            matched = conn.execute(f'SELECT COUNT(*) {source}{where}{extra}', (*params, *values)).fetchone()[0]
        else:
            matched = total
        page_count = (matched + size - 1) // size
        page = min(page, max(1, page_count))
        needs_stage = bool(cr_only or filters.stage or filters.keyword or sort == 'stage')
        rows = conn.execute(
            _paged_rows_sql(where + extra, detail, sort, direction, needs_stage),
            (*params, *values, size, (page - 1) * size),
        ).fetchall()
        errors = _errors(conn, containers)
    return rows, {
        'total_down': total, 'counts': summary, 'servers': containers,
        'pagination': {'page': page, 'page_size': size, 'total_matching': matched, 'total_pages': page_count},
        'errors': errors, 'incomplete': bool(errors),
    }


def read_alarms(
    containers: tuple[str, ...], cr_only: bool, revision: str, offset: int,
) -> dict | None:
    where, params = _scope(containers, cr_only)

    def read_identities():
        join = _JOIN if cr_only else ' FROM host_snapshot AS h'
        identities = [tuple(row) for row in conn.execute(
            f'SELECT h.container, h.hostname, {_NAME}{join}{where} ORDER BY h.container, h.hostname', params,
        )]
        fingerprint = hashlib.sha256(json.dumps(identities, separators=(',', ':')).encode()).hexdigest()
        return fingerprint, identities

    with _read() as conn:
        current, identities = _remember(_alarms, (containers, cr_only), read_identities, 4)
        if offset and revision != current:
            return None
        incomplete = bool(_errors(conn, containers))
        if not offset and revision == current:
            return {'revision': current, 'unchanged': True, 'incomplete': incomplete}
        end = offset + ALARM_PAGE_SIZE
        return {'revision': current, 'hosts': identities[offset:end], 'incomplete': incomplete,
                'next_offset': end if end < len(identities) else None}


@contextmanager
def export_rows(
    containers: tuple[str, ...], cr_only: bool, use_service_plugin: bool,
    filters: Filters, sort: str, direction: str,
):
    paths = _db_paths()
    poller_db.init_db()
    stage_db.init_db()
    where, params = _scope(containers, cr_only)
    detail = _detail(use_service_plugin)
    extra, values = _filters(filters, detail)
    with closing(_connect(paths)) as conn, conn:
        conn.execute('BEGIN')
        yield conn.execute(_rows_sql(where + extra, detail, sort, direction), (*params, *values))
