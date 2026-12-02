from __future__ import annotations

import logging
import os
import stat
from datetime import datetime

from flask import request, session
from ldap3 import ALL, Connection, Server
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars

from services.config import ACTIVITY_LOG_PATH, CONFIG_DIR, LDAP_ADMIN_DN, LDAP_BASE_DN, LDAP_SERVER
from utils.permissions import get_default_permissions, load_user_permissions

logger = logging.getLogger(__name__)

ACTIVITY_LOG_DIR = f'{CONFIG_DIR}/activity_logs'


def read_ldap_admin_password() -> str:
    path = os.environ.get('LDAP_ADMIN_PASSWORD_FILE')
    if not path or not os.path.isabs(path):
        raise RuntimeError('LDAP_ADMIN_PASSWORD_FILE must name an absolute private file')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as source:
            metadata = os.fstat(source.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                    or metadata.st_nlink != 1 or stat.S_IMODE(metadata.st_mode) != 0o600):
                raise ValueError
            content = source.read(1026).removesuffix(b'\n')
            if len(content) > 1024:
                raise ValueError
            value = content.decode('utf-8')
            if len(value) < 16 or not value.strip() or any(
                character in value for character in ('\n', '\r', '\0')
            ):
                raise ValueError
    except (OSError, ValueError):
        raise RuntimeError(
            'LDAP administrator credential file must be owned by the service, mode 0600, '
            'and contain a single nonblank credential of at least 16 characters'
        ) from None
    return value


def get_ldap_admin_connection() -> Connection:
    """Return an authenticated LDAP connection using the provisioned service credential."""
    password = read_ldap_admin_password()
    try:
        server = Server(LDAP_SERVER, get_info=ALL, connect_timeout=5)
        return Connection(server, LDAP_ADMIN_DN, password, auto_bind=True, receive_timeout=5)
    except (LDAPException, OSError, ValueError):
        raise RuntimeError('LDAP administrator bind failed') from None


def check_ldap_server() -> str:
    """Check the operator-provisioned LDAP directory before Dashboard starts serving."""
    try:
        connection = get_ldap_admin_connection()
        connection.unbind()
    except (RuntimeError, LDAPException, OSError):
        raise SystemExit('LDAP startup check failed. Verify provisioning and the administrator bind.') from None
    return 'running'


def setup_ldap_structure() -> bool:
    """Create the base LDAP organizational units and groups."""
    try:
        import time
        time.sleep(2)

        conn = get_ldap_admin_connection()

        try:
            conn.add('ou=users,dc=bnet,dc=id', ['organizationalUnit'])
        except Exception as e:
            logger.warning(f"LDAP OU users creation failed (may already exist): {e}")

        try:
            conn.add('ou=groups,dc=bnet,dc=id', ['organizationalUnit'])
        except Exception as e:
            logger.warning(f"LDAP OU groups creation failed (may already exist): {e}")

        try:
            conn.add('cn=nagiosadmins,ou=groups,dc=bnet,dc=id', ['groupOfNames'], {'member': 'cn=admin,dc=bnet,dc=id'})
        except Exception as e:
            logger.warning(f"LDAP nagiosadmins group creation failed (may already exist): {e}")

        conn.unbind()
        return True
    except Exception:
        logger.error('LDAP directory setup failed')
        return False


def check_admin_user_exists() -> bool:
    """Check whether any user entries exist under the LDAP users OU."""
    try:
        conn = get_ldap_admin_connection()
        conn.search('ou=users,dc=bnet,dc=id', '(objectClass=inetOrgPerson)')
        has_users = len(conn.entries) > 0
        conn.unbind()
        return has_users
    except Exception:
        return False


def log_activity(action: str, details: str = '', username: str | None = None, ip: str | None = None) -> None:
    """Append an entry to the monthly activity log file."""
    try:
        now = datetime.now()
        timestamp = now.strftime('%Y-%m-%d %H:%M:%S')
        if username is None:
            username = session.get('username', 'Unknown')
        if ip is None:
            ip = request.remote_addr
        log_entry = f"{timestamp} - User: {username} - IP: {ip} - Action: {action}"
        if details:
            log_entry += f" - Details: {details}"
        log_entry += '\n'

        # Write to monthly file: activity_logs/activity_log_2026_06.txt
        import os
        os.makedirs(ACTIVITY_LOG_DIR, exist_ok=True)
        monthly_file = f'{ACTIVITY_LOG_DIR}/activity_log_{now.strftime("%Y_%m")}.txt'
        with open(monthly_file, 'a') as f:
            f.write(log_entry)
    except Exception as e:
        print(f"Failed to log activity: {e}")


def read_activity_logs(max_lines: int = 500) -> str:
    """Read activity logs from all monthly files (newest first, up to max_lines).

    Returns concatenated log content from the most recent entries across all months.
    Files are read newest-month-first, and within each file lines are read
    newest-first so the most recent entries always appear.
    """
    import glob as glob_mod

    # Find all monthly log files, sorted newest first
    pattern = f'{ACTIVITY_LOG_DIR}/activity_log_*.txt'
    files = sorted(glob_mod.glob(pattern), reverse=True)

    # Also include legacy single file if it exists
    legacy = ACTIVITY_LOG_PATH
    if os.path.exists(legacy) and legacy not in files:
        files.append(legacy)

    all_lines: list[str] = []
    for filepath in files:
        try:
            with open(filepath, 'r') as f:
                file_lines = f.readlines()[-max_lines:]
                all_lines.extend(reversed(file_lines))
            if len(all_lines) >= max_lines:
                break
        except OSError:
            continue

    return ''.join(all_lines[:max_lines])


def ldap_auth(username: str, password: str) -> dict:
    """Authenticate a user against LDAP and return their role."""
    try:
        server = Server(LDAP_SERVER, get_info=ALL)
        user_dn = f'uid={username},ou=users,{LDAP_BASE_DN}'

        conn = Connection(server, user_dn, password, auto_bind=True)
        conn.unbind()

        user_perms = load_user_permissions(username)

        if not user_perms or user_perms == get_default_permissions():
            admin_conn = get_ldap_admin_connection()
            admin_conn.search('ou=groups,dc=bnet,dc=id', f'(member={escape_filter_chars(user_dn)})', attributes=['cn'])

            role = 'user'
            if admin_conn.entries:
                for entry in admin_conn.entries:
                    group_name = str(entry.cn.value) if hasattr(entry.cn, 'value') else str(entry.cn)
                    if 'nagiosadmins' in group_name.lower():
                        role = 'admin'
                        break
            admin_conn.unbind()
        else:
            is_admin = all([
                user_perms.get('dashboard'),
                user_perms.get('servers'),
                user_perms.get('users'),
                user_perms.get('host_manager'),
                user_perms.get('monitoring_settings'),
                user_perms.get('global_settings'),
                user_perms.get('user_permissions')
            ])
            role = 'admin' if is_admin else 'user'

        return {'authenticated': True, 'role': role}
    except Exception:
        logger.warning('LDAP authentication failed')
        return {'authenticated': False, 'role': None}
