from __future__ import annotations

from flask import Blueprint, Response, render_template, request, redirect, session, jsonify, flash
import logging
from hmac import digest

from services.config import LDAP_SERVER, LDAP_BASE_DN
from services.encryption import encrypt_session_value
from services.ldap_service import get_ldap_admin_connection, check_admin_user_exists, ldap_auth, log_activity
from services.active_users import active_users
from services.shared_helpers import get_nagios_servers as _get_nagios_servers, get_monitoring_categories as _get_monitoring_categories
from utils.permissions import load_user_permissions

auth_bp = Blueprint('auth', __name__)


@auth_bp.record_once
def set_session_signing_key(state) -> None:
    """Fence pre-remediation sessions while leaving the Fernet key in use."""
    key = state.app.secret_key
    if isinstance(key, str):
        key = key.encode('utf-8')
    state.app.secret_key = digest(key, b'nagios-dashboard/session-signing/v2', 'sha256')


@auth_bp.route('/health')
def health() -> tuple[Response, int]:
    """GET /health — Health check for LDAP, host stages file, and Nagios containers."""
    checks = {}
    all_ok = True

    # 1. LDAP connectivity
    try:
        conn = get_ldap_admin_connection()
        conn.unbind()
        checks['ldap'] = 'ok'
    except Exception as e:
        checks['ldap'] = f'error: {e}'
        all_ok = False

    # 2. Host stages store accessible
    try:
        from services.stage_db import count_stages, integrity_ok
        if not integrity_ok():
            checks['host_stages'] = 'error: sqlite integrity_check failed'
            all_ok = False
        else:
            checks['host_stages'] = f'ok ({count_stages()} rows)'
    except Exception as e:
        checks['host_stages'] = f'error: {e}'
        all_ok = False

    # 3. CGI snapshot store accessible
    try:
        from services.poller_db import count_hosts, integrity_ok as snapshot_ok
        if not snapshot_ok():
            checks['nagios_snapshot'] = 'error: sqlite integrity_check failed'
            all_ok = False
        else:
            checks['nagios_snapshot'] = f'ok ({count_hosts()} hosts)'
    except Exception as e:
        checks['nagios_snapshot'] = f'error: {e}'
        all_ok = False

    # 4. At least one Nagios container running
    try:
        containers = _get_nagios_servers()
        if containers:
            checks['nagios_containers'] = f'ok ({len(containers)} running)'
        else:
            checks['nagios_containers'] = 'warning: no containers running'
    except Exception as e:
        checks['nagios_containers'] = f'error: {e}'
        all_ok = False

    status_code = 200 if all_ok else 503
    return jsonify({'status': 'healthy' if all_ok else 'degraded', 'checks': checks}), status_code


@auth_bp.route('/')
def index() -> str | Response:
    """GET / — Root redirect to dashboard, setup, or login page."""
    if 'username' in session:
        return redirect('/dashboard')
    
    # Check if first time setup needed (no users AND LDAP ready)
    try:
        if not check_admin_user_exists():
            return redirect('/setup')
    except Exception:
        # If LDAP not ready, show login page with error
        return render_template('login.html', error='LDAP server not ready. Please wait...')
    
    return render_template('login.html')


@auth_bp.route('/setup', methods=['GET', 'POST'])
def setup() -> str | Response:
    """GET/POST /setup — First-time admin account creation."""
    # Block setup if already has users
    if check_admin_user_exists():
        flash('Setup already completed. Please login.', 'info')
        return redirect('/')
    
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        cn = request.form.get('cn')
        sn = request.form.get('sn')
        
        try:
            from ldap3 import Server, Connection, ALL, MODIFY_ADD
            import time
            
            # Retry connection
            for attempt in range(5):
                try:
                    conn = get_ldap_admin_connection()
                    break
                except Exception as e:
                    if attempt < 4:
                        time.sleep(2)
                    else:
                        raise Exception(f"Cannot connect to LDAP: {str(e)}")
            
            # Ensure structure exists
            try:
                conn.add('ou=users,dc=bnet,dc=id', ['organizationalUnit'])
            except Exception as e:
                logging.getLogger(__name__).warning(f"LDAP OU users creation skipped: {e}")
            
            try:
                conn.add('ou=groups,dc=bnet,dc=id', ['organizationalUnit'])
            except Exception as e:
                logging.getLogger(__name__).warning(f"LDAP OU groups creation skipped: {e}")
            
            try:
                conn.add('cn=nagiosadmins,ou=groups,dc=bnet,dc=id', ['groupOfNames'], {'member': 'cn=admin,dc=bnet,dc=id'})
            except Exception as e:
                logging.getLogger(__name__).warning(f"LDAP nagiosadmins group creation skipped: {e}")
            
            user_dn = f'uid={username},ou=users,{LDAP_BASE_DN}'
            uid_num = '1000'
            
            # Add user
            result = conn.add(user_dn, ['inetOrgPerson', 'posixAccount'], {
                'cn': cn,
                'sn': sn,
                'uid': username,
                'userPassword': password,
                'uidNumber': uid_num,
                'gidNumber': uid_num,
                'homeDirectory': f'/home/{username}'
            })
            
            if not result:
                raise Exception(f"Failed to add user: {conn.result}")
            
            # Add to nagiosadmins group (first user is always admin)
            group_dn = 'cn=nagiosadmins,ou=groups,dc=bnet,dc=id'
            conn.modify(group_dn, {'member': [(MODIFY_ADD, [user_dn])]})
            
            conn.unbind()
            flash(f'Administrator account "{username}" created successfully! Please login.', 'success')
            return redirect('/')
        except Exception as e:
            return render_template('setup.html', error=f'Failed to create user: {str(e)}')
    
    return render_template('setup.html')


@auth_bp.route('/login', methods=['GET', 'POST'])
def login() -> str | Response:
    """GET/POST /login — Authenticate user via LDAP and start session."""
    if request.method == 'GET':
        if 'username' in session:
            return redirect('/dashboard')
        return render_template('login.html')
    
    # POST method
    username = request.form.get('username')
    password = request.form.get('password')
    
    auth_result = ldap_auth(username, password)
    if auth_result['authenticated']:
        session['username'] = username
        session['password'] = encrypt_session_value(password)
        session['role'] = auth_result['role']
        
        # Load user permissions
        user_perms = load_user_permissions(username)
        session['permissions'] = user_perms
        
        log_activity('Login', f'User {username} logged in successfully as {auth_result["role"]}')
        return redirect('/dashboard')
    log_activity('Login Failed', f'Failed login attempt for user {username}')
    return render_template('login.html', error='Invalid credentials')


@auth_bp.route('/logout')
def logout() -> Response:
    """GET /logout — Log out current user and clear session."""
    username = session.get('username')
    if username:
        active_users.remove(username)
    log_activity('Logout', f'User {username} logged out')
    session.pop('username', None)
    session.pop('password', None)
    return redirect('/')


@auth_bp.route('/api/change-password', methods=['POST'])
def change_password() -> Response | tuple[Response, int]:
    """POST /api/change-password — Change the current user's LDAP password."""
    if 'username' not in session:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    
    try:
        data = request.get_json()
        old_password = data.get('old_password')
        new_password = data.get('new_password')
        username = session.get('username')
        
        # Validate old password first
        auth_result = ldap_auth(username, old_password)
        if not auth_result['authenticated']:
            return jsonify({'success': False, 'message': 'Password lama tidak sesuai'}), 400
        
        # Change password in LDAP via admin connection
        try:
            user_dn = f'uid={username},ou=users,{LDAP_BASE_DN}'
            from ldap3 import MODIFY_REPLACE

            admin_conn = get_ldap_admin_connection()
            admin_conn.modify(user_dn, {'userPassword': [(MODIFY_REPLACE, [new_password])]})

            if admin_conn.result['result'] == 0:
                admin_conn.unbind()
                session['password'] = encrypt_session_value(new_password)
                log_activity('Change Password', f'User {username} changed their password successfully')
                return jsonify({'success': True, 'message': 'Password berhasil diubah'})
            else:
                error_msg = admin_conn.result.get('description', 'Gagal mengubah password')
                admin_conn.unbind()
                return jsonify({'success': False, 'message': error_msg}), 400

        except Exception as e:
            print(f"Password Change Error: {e}")
            return jsonify({'success': False, 'message': 'Terjadi kesalahan pada server'}), 500
    
    except Exception as e:
        print(f"Change Password API Error: {e}")
        return jsonify({'success': False, 'message': 'Terjadi kesalahan pada server'}), 500


@auth_bp.route('/active-users')
def active_users_page() -> str | Response:
    """GET /active-users — Show currently active users (admin only, hidden page)."""
    if 'username' not in session:
        return redirect('/')
    if session.get('role') != 'admin':
        return jsonify({'error': 'Admin only'}), 403

    users = active_users.get_active_users()
    return render_template('active_users.html', users=users, total=len(users),
                         nagios_servers=_get_nagios_servers(), monitoring_categories=_get_monitoring_categories())


@auth_bp.route('/stage-history')
def stage_history_page() -> str | Response:
    """GET /stage-history — View stage change history."""
    if 'username' not in session:
        return redirect('/')

    from services.config import STAGE_LABELS
    from services.stage_history_report import (
        EVENT_SOURCES, REPORT_SLOTS, HistoryReportBusy, normalize_limit, read_stage_history_report,
    )

    filters = {
        field: request.args.get(field, '').strip() or None
        for field in ('host', 'container', 'start_date', 'end_date')
    }
    filters['limit'] = normalize_limit(request.args.get('limit'))
    event_source = request.args.get('event_source', 'all')
    if event_source not in EVENT_SOURCES:
        event_source = 'all'

    context = {
        'filters': filters,
        'event_source': event_source,
        'event_sources': EVENT_SOURCES,
        'stage_labels': STAGE_LABELS,
        'nagios_servers': _get_nagios_servers(),
        'monitoring_categories': _get_monitoring_categories(),
    }
    if REPORT_SLOTS.acquire(blocking=False):
        try:
            scope = session['username'], session.get('role')
            entries, counts = read_stage_history_report(event_source=event_source, scope=scope, **filters)
            return render_template('stage_history.html', entries=entries, counts=counts, **context)
        except HistoryReportBusy:
            pass
        finally:
            REPORT_SLOTS.release()
    return Response(render_template('stage_history.html', busy=True, **context), status=503,
                    headers={'Cache-Control': 'no-store'})


@auth_bp.route('/activity-logs')
def activity_logs_page() -> str | Response:
    """GET /activity-logs — View user activity logs."""
    if 'username' not in session:
        return redirect('/')

    from services.ldap_service import read_activity_logs

    limit = request.args.get('limit', '500').strip()
    try:
        limit = int(limit)
    except ValueError:
        limit = 500

    logs = read_activity_logs(limit)
    return render_template('activity_logs.html', logs=logs, limit=limit,
                         nagios_servers=_get_nagios_servers(), monitoring_categories=_get_monitoring_categories())
