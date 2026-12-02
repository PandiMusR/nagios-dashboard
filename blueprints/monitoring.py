from __future__ import annotations

from flask import Blueprint, Response, render_template, request, redirect, session, jsonify, flash
import logging, os, json, subprocess, base64, requests, csv, io
from datetime import datetime

from services.config import (
    MONITORING_CATEGORIES_PATH, MONITORING_SERVER_MAPPINGS_PATH, MONITORING_CONFIG_PATH,
    STAGE_NEW, STAGE_CS, STAGE_RESOLVED, STAGE_LABELS
)
from services import monitoring_db
from services.encryption import decrypt_session_value
from services.ldap_service import log_activity
from services.stage_service import (
    get_host_stage, upsert_host_stage, delete_host_stage,
    list_host_comments, append_host_comment, list_host_stages,
)
from services.poller_db import monitoring_snapshot, set_host_acknowledged
from services.stage_history import append_stage_history
from utils.permissions import check_permission

monitoring_bp = Blueprint('monitoring', __name__)
logger = logging.getLogger(__name__)


def get_nagios_servers() -> list[str]:
    """Return list of running Nagios container names."""
    result = subprocess.run(['docker', 'ps', '--filter', 'ancestor=nagios-ldap:latest', '--format', '{{.Names}}'],
                          capture_output=True, text=True, timeout=10)
    return result.stdout.strip().split('\n') if result.stdout.strip() else []


def get_monitoring_categories() -> list[str]:
    """Collect and return deduplicated monitoring category names from config files."""
    categories = []
    seen = set()

    def add_category(value: object) -> None:
        if not isinstance(value, str):
            return
        normalized = value.strip().lower()
        if normalized and normalized not in seen:
            seen.add(normalized)
            categories.append(normalized)

    for default_category in ['prioritas', 'bhome', 'diskominfo']:
        add_category(default_category)

    try:
        if os.path.exists(MONITORING_CATEGORIES_PATH):
            with open(MONITORING_CATEGORIES_PATH, 'r') as f:
                stored_categories = json.load(f)
                if isinstance(stored_categories, list):
                    for category in stored_categories:
                        add_category(category)
    except (json.JSONDecodeError, OSError):
        pass

    try:
        if os.path.exists(MONITORING_SERVER_MAPPINGS_PATH):
            with open(MONITORING_SERVER_MAPPINGS_PATH, 'r') as f:
                mappings = json.load(f)
                if isinstance(mappings, dict):
                    for category in mappings.keys():
                        add_category(category)
    except (json.JSONDecodeError, OSError):
        pass

    try:
        if os.path.exists(MONITORING_CONFIG_PATH):
            with open(MONITORING_CONFIG_PATH, 'r') as f:
                config = json.load(f)
                category_settings = config.get('category_settings', {})
                alarm_settings = config.get('alarm_settings', {})

                if isinstance(category_settings, dict):
                    for category in category_settings.keys():
                        add_category(category)

                if isinstance(alarm_settings, dict):
                    for category in alarm_settings.keys():
                        add_category(category)
    except (json.JSONDecodeError, OSError):
        pass

    return categories


def _has_category_access(page: str) -> bool:
    return session.get('role') == 'admin' or bool(
        session.get('permissions', {}).get(f'monitoring_{page}')
    )


def _json_config(path: str) -> dict:
    try:
        with open(path) as f:
            result = json.load(f)
    except (OSError, UnicodeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _category_servers(page: str) -> tuple[str, ...]:
    servers = _json_config(MONITORING_SERVER_MAPPINGS_PATH).get(page)
    if not isinstance(servers, list):
        return ()
    return tuple(dict.fromkeys(name for name in servers if isinstance(name, str) and name))


def _category_options(config: dict, key: str, page: str) -> dict:
    settings = config.get(key)
    category = settings.get(page) if isinstance(settings, dict) else None
    return category if isinstance(category, dict) else {}


def _use_service_plugin(page: str) -> bool:
    config = _json_config(MONITORING_CONFIG_PATH)
    return bool(_category_options(config, 'category_settings', page).get('use_service_plugin'))


def _monitoring_scope(page: str) -> tuple[tuple[str, ...], bool]:
    permissions = session.get('permissions', {})
    containers = _category_servers(page)
    if session.get('role') != 'admin':
        containers = tuple(name for name in containers if permissions.get(f'nagios_{name}'))
    return containers, bool(permissions.get('cr_view_only'))


@monitoring_bp.route('/monitoring/<page>')
def monitoring(page: str) -> str | Response:
    """GET /monitoring/<page> — Monitoring page for a given category."""
    if 'username' not in session:
        return redirect('/')
    if not check_permission('monitoring') or not _has_category_access(page):
        flash('Access denied. You do not have permission to access this page.', 'error')
        return redirect('/dashboard')

    config = _json_config(MONITORING_CONFIG_PATH)
    alarm_settings = _category_options(config, 'alarm_settings', page)
    preferences = {'refresh_interval': config.get('refresh_interval', 30),
                   **{key: alarm_settings.get(key) for key in ('alarm_down', 'alarm_up', 'sound_down', 'sound_up')}}
    for key in ('sound_down', 'sound_up'):
        value = preferences[key]
        preferences[key] = os.path.basename(value) if isinstance(value, str) else None
    return render_template('monitoring.html', username=session['username'], page=page,
                           preferences=preferences, hosts=[], total_down=0,
                           nagios_servers=get_nagios_servers(), monitoring_categories=get_monitoring_categories())


def _fetch_monitoring_hosts(page: str) -> tuple[list[dict], list[str]]:
    category_servers = list(_category_servers(page))
    use_service_plugin = _use_service_plugin(page)
    rows, errors = monitoring_snapshot(category_servers)
    containers_with_down_hosts = list(dict.fromkeys(row['container'] for row in rows))
    stages = {
        (stage['container'], stage['hostname']): stage
        for stage in list_host_stages(containers=containers_with_down_hosts)
    }
    all_hosts: list[dict] = []
    now = datetime.now()

    for row in rows:
        try:
            hostname = row['hostname']
            container_name = row['container']
            status_code = int(row.get('status_code') or 0)
            stage_info = stages.get((container_name, hostname), {})
            last_check_ms = int(row.get('last_check_ms') or 0)
            last_state_ms = int(row.get('last_state_change_ms') or 0)
            last_check = datetime.fromtimestamp(last_check_ms / 1000)
            last_state = datetime.fromtimestamp(last_state_ms / 1000)
            dur = now - last_state
            status_label = 'UNREACHABLE' if status_code == 8 else 'DOWN'
            if use_service_plugin:
                status_info = row.get('service_plugin_output') or row.get('plugin_output') or ''
            else:
                status_info = row.get('plugin_output') or ''
            all_hosts.append({
                'host_name': row.get('name') or hostname,
                'ip_address': row.get('address') or 'N/A',
                'status': status_label,
                'last_check': last_check.strftime('%Y-%m-%d %H:%M:%S'),
                'last_state_change': last_state_ms,
                'duration_str': str(dur).split('.')[0],
                'status_information': status_info,
                'container': container_name,
                'port': row.get('port') or '',
                'stage': stage_info.get('stage', STAGE_NEW),
                'stage_label': STAGE_LABELS.get(
                    stage_info.get('stage', STAGE_NEW), 'New / Unacknowledged'
                ),
                'stage_updated_by': stage_info.get('updated_by', ''),
                'stage_updated_at': stage_info.get('updated_at', ''),
                'stage_note': stage_info.get('note', ''),
            })
        except (ValueError, TypeError, KeyError, OSError):
            logger.warning('Failed to process a snapshot host on container %s', row.get('container'))
            continue

    all_hosts.sort(key=lambda x: x['last_state_change'], reverse=True)

    if session.get('permissions', {}).get('cr_view_only'):
        all_hosts = [h for h in all_hosts if h.get('stage') == STAGE_CS]

    return all_hosts, errors


def _page_arguments():
    values = {key: request.args.get(key, '').strip()
              for key in ('server', 'status', 'stage', 'detail', 'keyword')}
    if (any(len(value) > 256 for value in values.values())
            or values['status'] not in ('', 'DOWN', 'UNREACHABLE')
            or values['stage'] not in ('', *STAGE_LABELS)):
        raise ValueError('Invalid monitoring filter')
    sort = request.args.get('sort', 'last_state_change')
    direction = request.args.get('direction', 'desc')
    if sort not in monitoring_db.SORT_COLUMNS or direction not in ('asc', 'desc'):
        raise ValueError('Invalid monitoring sort')
    return monitoring_db.Filters(**values), sort, direction


def _page_row(row, now):
    stage = row['stage']
    last_state = row['last_state_change_ms'] or 0
    return {
        'hostname': row['hostname'], 'host_name': row['name'], 'container': row['container'],
        'ip_address': row['address'], 'status': 'DOWN' if row['status_code'] == 4 else 'UNREACHABLE',
        'last_check': datetime.fromtimestamp((row['last_check_ms'] or 0) / 1000).strftime('%Y-%m-%d %H:%M:%S'),
        'last_state_change': last_state,
        'duration_str': str(now - datetime.fromtimestamp(last_state / 1000)).split('.')[0],
        'status_information': row['detail'], 'port': row['port'] or '',
        'stage': stage, 'stage_label': STAGE_LABELS.get(stage, STAGE_LABELS[STAGE_NEW]),
        'stage_updated_by': row['stage_updated_by'] or '', 'stage_updated_at': row['stage_updated_at'] or '',
        'stage_note': row['note'],
    }


def _monitoring_page_data(category: str):
    if not _has_category_access(category):
        return jsonify({'error': 'Access denied'}), 403
    try:
        filters, sort, direction = _page_arguments()
        page = int(request.args.get('page', '1'))
        size = int(request.args.get('page_size', monitoring_db.DEFAULT_PAGE_SIZE))
        if not 1 <= page <= 2**31 - 1 or not 1 <= size <= monitoring_db.MAX_PAGE_SIZE:
            raise ValueError('Invalid monitoring page or page size')
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    try:
        containers, cr_only = _monitoring_scope(category)
        rows, result = monitoring_db.read_page(
            containers, cr_only, _use_service_plugin(category), filters, page, size, sort, direction,
        )
        now = datetime.now()
        result['hosts'] = [_page_row(row, now) for row in rows]
        return jsonify(result)
    except Exception:
        logger.exception('Monitoring page data failed for category %s', category)
        return jsonify({'error': 'Failed to load monitoring data', 'incomplete': True}), 503


@monitoring_bp.route('/monitoring/<page>/alarm-state')
def monitoring_alarm_state(page: str):
    if 'username' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if not check_permission('monitoring') or not _has_category_access(page):
        return jsonify({'error': 'Access denied'}), 403
    revision = request.args.get('revision', '')
    try:
        offset = int(request.args.get('offset', '0'))
        if (not 0 <= offset <= 2**31 - 1 or offset % monitoring_db.ALARM_PAGE_SIZE
                or (offset and not revision) or len(revision) > 64):
            raise ValueError
    except ValueError:
        return jsonify({'error': 'Invalid alarm offset or revision'}), 400
    try:
        state = monitoring_db.read_alarms(*_monitoring_scope(page), revision, offset)
    except Exception:
        logger.exception('Monitoring alarm state failed for category %s', page)
        return jsonify({'error': 'Failed to load alarm state'}), 503
    if state is None:
        return jsonify({'error': 'Alarm snapshot changed'}), 409
    return jsonify(state)


@monitoring_bp.route('/monitoring/<page>/data')
def monitoring_data(page: str) -> Response | tuple[Response, int]:
    """GET /monitoring/<page>/data — JSON monitoring data for a category."""
    if 'username' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if not check_permission('monitoring'):
        return jsonify({'error': 'Access denied'}), 403

    if request.args.get('v') == '2':
        return _monitoring_page_data(page)

    try:
        all_hosts, errors = _fetch_monitoring_hosts(page)
        return jsonify({
            'hosts': all_hosts,
            'total_down': len(all_hosts),
            'errors': errors,
            'incomplete': bool(errors),
        })
    except Exception:
        logger.warning('Monitoring data load failed for category %s', page)
        return jsonify({
            'hosts': [],
            'total_down': 0,
            'errors': ['Failed to load monitoring data'],
            'incomplete': True,
        })


@monitoring_bp.route('/monitoring/<page>/export-csv')
def export_monitoring_csv(page: str) -> Response | tuple[Response, int]:
    """GET /monitoring/<page>/export-csv — Download monitoring data as CSV."""
    if 'username' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if not check_permission('monitoring'):
        return jsonify({'error': 'Access denied'}), 403

    if request.args.get('v') == '2':
        if not _has_category_access(page):
            return jsonify({'error': 'Access denied'}), 403
        try:
            filters, sort, direction = _page_arguments()
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        try:
            containers, cr_only = _monitoring_scope(page)
            with monitoring_db.export_rows(
                containers, cr_only, _use_service_plugin(page), filters, sort, direction,
            ) as rows:
                now = datetime.now()
                return _csv_response(page, (_page_row(row, now) for row in rows))
        except Exception:
            logger.exception('Monitoring CSV failed for category %s', page)
            return jsonify({'error': 'Failed to export monitoring data'}), 503

    try:
        hosts, _errors = _fetch_monitoring_hosts(page)
    except Exception:
        return jsonify({'error': 'Failed to fetch monitoring data'}), 500

    # Apply filters from query params (same as frontend)
    server_filter = request.args.get('server', '')
    status_filter = request.args.get('status', '')
    stage_filter = request.args.get('stage', '')
    keyword_filter = request.args.get('keyword', '').lower()

    if server_filter:
        hosts = [h for h in hosts if h.get('container') == server_filter]
    if status_filter:
        hosts = [h for h in hosts if h.get('status') == status_filter]
    if stage_filter:
        hosts = [h for h in hosts if h.get('stage') == stage_filter]
    if keyword_filter:
        hosts = [h for h in hosts if keyword_filter in h.get('host_name', '').lower()
                 or keyword_filter in h.get('status_information', '').lower()
                 or keyword_filter in h.get('ip_address', '').lower()]

    return _csv_response(page, hosts)


def _csv_response(page, hosts):
    output = io.StringIO()
    writer = csv.writer(output)

    # Header
    writer.writerow([
        'Server', 'Host', 'IP Address', 'Status', 'Stage', 'Stage Note',
        'Duration', 'Last Check', 'Detail', 'Updated By', 'Updated At'
    ])

    # Data rows
    for host in hosts:
        writer.writerow([
            host.get('container', ''),
            host.get('host_name', ''),
            host.get('ip_address', ''),
            host.get('status', ''),
            host.get('stage_label', ''),
            host.get('stage_note', ''),
            host.get('duration_str', ''),
            host.get('last_check', ''),
            host.get('status_information', ''),
            host.get('stage_updated_by', ''),
            host.get('stage_updated_at', ''),
        ])

    # Build response with UTF-8 BOM for Excel compatibility
    csv_content = '\ufeff' + output.getvalue()
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'monitoring_{page}_{timestamp}.csv'

    return Response(
        csv_content,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename={filename}'}
    )


def _serialize_comment(row: dict) -> dict:
    stage = row.get('stage') or ''
    return {
        'id': row.get('id'),
        'user': row.get('user') or '',
        'timestamp': row.get('timestamp') or '',
        'stage': stage,
        'stage_label': STAGE_LABELS.get(stage, stage),
        'text': row.get('text') or '',
    }


def _append_stage_comment(
    container: str,
    host_name: str,
    username: str,
    timestamp: str,
    stage: str,
    text: str,
) -> None:
    if not text:
        return
    append_host_comment(
        container,
        host_name,
        username or 'unknown',
        timestamp,
        stage,
        text,
    )


@monitoring_bp.route('/monitoring/stage-info')
def stage_info() -> Response | tuple[Response, int]:
    """GET /monitoring/stage-info — current stage plus comment thread for one host."""
    if 'username' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if not check_permission('monitoring'):
        return jsonify({'error': 'Access denied'}), 403

    host_name = request.args.get('host_name', '').strip()
    container = request.args.get('container', '').strip()
    if not host_name or not container:
        return jsonify({'error': 'Missing required fields'}), 400

    existing = get_host_stage(container, host_name)
    stage = existing.get('stage', STAGE_NEW) if existing else STAGE_NEW
    comments = [_serialize_comment(row) for row in list_host_comments(container, host_name)]
    return jsonify({
        'success': True,
        'stage': stage,
        'stage_label': STAGE_LABELS.get(stage, stage),
        'comments': comments,
    })


@monitoring_bp.route('/monitoring/acknowledge', methods=['POST'])
def acknowledge_host() -> Response:
    """POST /monitoring/acknowledge — Acknowledge a single host problem in Nagios."""
    if 'username' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if not check_permission('monitoring'):
        return jsonify({'error': 'Access denied'}), 403

    host_name = request.form.get('host_name')
    port = request.form.get('port')
    comment = request.form.get('comment', '').strip()

    if not comment:
        flash('Comment is required!', 'error')
        return redirect(request.referrer or '/dashboard')

    try:
        username = session.get('username')
        password = decrypt_session_value(session.get('password'))
        auth_header = f"Basic {base64.b64encode(f'{username}:{password}'.encode()).decode()}"

        cmd_url = f'http://localhost:{port}/nagios/cgi-bin/cmd.cgi'

        # Nagios command untuk acknowledge host problem
        data = {
            'cmd_typ': '33',  # ACKNOWLEDGE_HOST_PROBLEM
            'cmd_mod': '2',
            'host': host_name,
            'com_author': username,
            'com_data': comment,
            'sticky_ack': 'on',
            'send_notification': 'on',
            'btnSubmit': 'Commit'
        }

        response = requests.post(cmd_url, data=data, headers={'Authorization': auth_header}, timeout=5)

        if response.status_code == 200:
            flash(f'Host "{host_name}" acknowledged successfully!', 'success')
        else:
            flash(f'Failed to acknowledge host!', 'error')
    except Exception as e:
        flash(f'Error: {str(e)}', 'error')

    return redirect(request.referrer or '/dashboard')


@monitoring_bp.route('/monitoring/set-stage', methods=['POST'])
def set_stage() -> Response | tuple[Response, int]:
    """Set stage for a host. Only sends Nagios ACK when stage is 'resolved'."""
    if 'username' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if not check_permission('monitoring'):
        return jsonify({'error': 'Access denied'}), 403

    data = request.get_json()
    if not data:
        return jsonify({'error': 'Invalid request'}), 400

    host_name = data.get('host_name', '').strip()
    container = data.get('container', '').strip()
    port = data.get('port', '').strip()
    stage = data.get('stage', '').strip()
    comment = data.get('comment', '').strip()

    if not host_name or not container or not stage:
        return jsonify({'error': 'Missing required fields'}), 400

    if stage not in STAGE_LABELS:
        return jsonify({'error': 'Invalid stage'}), 400

    username = session.get('username')
    now = datetime.now()
    timestamp = now.isoformat()
    existing = get_host_stage(container, host_name)
    old_stage = existing.get('stage', STAGE_NEW) if existing else STAGE_NEW

    if stage == STAGE_RESOLVED:
        # Resolved: ACK to Nagios + remove stage entry
        if not comment:
            return jsonify({'error': 'Comment is required for Resolved stage'}), 400
        try:
            password = decrypt_session_value(session.get('password'))
            auth_header = f"Basic {base64.b64encode(f'{username}:{password}'.encode()).decode()}"
            cmd_url = f'http://localhost:{port}/nagios/cgi-bin/cmd.cgi'
            ack_data = {
                'cmd_typ': '33',  # ACKNOWLEDGE_HOST_PROBLEM
                'cmd_mod': '2',
                'host': host_name,
                'com_author': username,
                'com_data': comment,
                'sticky_ack': 'on',
                'send_notification': 'on',
                'btnSubmit': 'Commit'
            }
            resp = requests.post(cmd_url, data=ack_data, headers={'Authorization': auth_header}, timeout=5)
            if resp.status_code != 200:
                return jsonify({'error': 'Nagios ACK failed'}), 500
        except Exception as e:
            return jsonify({'error': f'Nagios ACK error: {str(e)}'}), 500

        set_host_acknowledged(container, host_name, True)
        _append_stage_comment(container, host_name, username, timestamp, stage, comment)
        delete_host_stage(container, host_name)
        append_stage_history(host_name, container, old_stage, stage, username, comment)
        log_activity('Stage Resolved + ACK', f'Host {host_name} on {container} resolved and acknowledged. Comment: {comment}')
        return jsonify({'success': True, 'action': 'resolved_and_acked'})

    upsert_host_stage(
        container,
        host_name,
        stage,
        updated_at=timestamp,
        updated_by=username,
        note=comment if comment else (existing.get('note', '') if existing else ''),
        host_up_since=existing.get('host_up_since') if existing else None,
    )
    _append_stage_comment(container, host_name, username, timestamp, stage, comment)
    append_stage_history(host_name, container, old_stage, stage, username, comment)
    note_msg = f' Note: {comment}' if comment else ''
    log_activity('Stage Updated', f'Host {host_name} on {container} set to stage "{STAGE_LABELS[stage]}" by {username}.{note_msg}')
    return jsonify({'success': True, 'action': 'stage_updated', 'stage': stage, 'stage_label': STAGE_LABELS[stage]})


@monitoring_bp.route('/monitoring/batch-set-stage', methods=['POST'])
def batch_set_stage() -> Response | tuple[Response, int]:
    """POST /monitoring/batch-set-stage — Set stage for multiple hosts at once."""
    if 'username' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if not check_permission('monitoring'):
        return jsonify({'error': 'Access denied'}), 403

    data = request.get_json()
    if not data:
        return jsonify({'error': 'Invalid request'}), 400

    hosts = data.get('hosts', [])
    stage = data.get('stage', '').strip()
    note = data.get('note', '').strip()

    if not hosts:
        return jsonify({'error': 'No hosts selected'}), 400
    if stage not in STAGE_LABELS:
        return jsonify({'error': 'Invalid stage'}), 400
    if stage == STAGE_RESOLVED and not note:
        return jsonify({'error': 'Note is required for Resolved stage'}), 400

    username = session.get('username')
    now = datetime.now()
    success_count = 0
    fail_count = 0
    history_entries: list[tuple[str, str, str, str, str, str]] = []

    for host in hosts:
        host_name = host.get('name', '').strip()
        container = host.get('container', '').strip()
        port = host.get('port', '').strip()

        if not host_name or not container:
            fail_count += 1
            continue

        existing = get_host_stage(container, host_name)
        old_stage = existing.get('stage', STAGE_NEW) if existing else STAGE_NEW

        if stage == STAGE_RESOLVED:
            try:
                password = decrypt_session_value(session.get('password'))
                auth_header = f"Basic {base64.b64encode(f'{username}:{password}'.encode()).decode()}"
                cmd_url = f'http://localhost:{port}/nagios/cgi-bin/cmd.cgi'
                ack_data = {
                    'cmd_typ': '33',
                    'cmd_mod': '2',
                    'host': host_name,
                    'com_author': username,
                    'com_data': note,
                    'sticky_ack': 'on',
                    'send_notification': 'on',
                    'btnSubmit': 'Commit'
                }
                resp = requests.post(cmd_url, data=ack_data, headers={'Authorization': auth_header}, timeout=5)
                if resp.status_code == 200:
                    set_host_acknowledged(container, host_name, True)
                    _append_stage_comment(container, host_name, username, now.isoformat(), stage, note)
                    delete_host_stage(container, host_name)
                    history_entries.append((host_name, container, old_stage, stage, username, note))
                    success_count += 1
                else:
                    fail_count += 1
            except (requests.RequestException, json.JSONDecodeError):
                fail_count += 1
        else:
            upsert_host_stage(
                container,
                host_name,
                stage,
                updated_at=now.isoformat(),
                updated_by=username,
                note=note if note else (existing.get('note', '') if existing else ''),
                host_up_since=existing.get('host_up_since') if existing else None,
            )
            _append_stage_comment(container, host_name, username, now.isoformat(), stage, note)
            history_entries.append((host_name, container, old_stage, stage, username, note))
            success_count += 1

    # Write history entries after transaction completes
    for entry in history_entries:
        try:
            append_stage_history(*entry)
        except Exception as e:
            print(f'[Batch Stage] Failed to write history for {entry[0]}: {e}')

    log_activity('Batch Stage Updated', f'{success_count} host(s) set to "{STAGE_LABELS[stage]}" by {username}. Note: {note}')

    return jsonify({
        'success': True,
        'success_count': success_count,
        'fail_count': fail_count,
        'stage': stage,
        'stage_label': STAGE_LABELS[stage]
    })
