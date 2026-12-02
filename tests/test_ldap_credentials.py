import contextlib
import hmac
import io
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask, session
from ldap3.core.exceptions import LDAPBindError

from blueprints.auth import auth_bp
from services import encryption, ldap_service


class LdapCredentialTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / 'ldap-admin.password'
        self.value = secrets.token_urlsafe(32)
        self.path.write_text(self.value + '\n')
        self.path.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {'LDAP_ADMIN_PASSWORD_FILE': str(self.path)}))

    def test_missing_file_has_no_legacy_environment_fallback(self):
        self.path.unlink()
        with patch.dict(os.environ, {'LDAP_ADMIN_PASSWORD': self.value}):
            with self.assertRaisesRegex(RuntimeError, 'private|credential file'):
                ldap_service.read_ldap_admin_password()

    def test_missing_path_blocks_startup_before_bind(self):
        os.environ.pop('LDAP_ADMIN_PASSWORD_FILE')
        with patch.object(ldap_service, 'Connection') as bind:
            with self.assertRaisesRegex(SystemExit, 'LDAP startup check failed'):
                ldap_service.check_ldap_server()
            bind.assert_not_called()

    def test_invalid_material_is_rejected_without_echo(self):
        for invalid in ('', 'short-value', self.value + '\nextra', self.value + '\x00'):
            self.path.write_text(invalid)
            with self.assertRaises(RuntimeError) as caught:
                ldap_service.read_ldap_admin_password()
            self.assertNotIn(self.value, str(caught.exception))

    def test_insecure_mode_and_symlink_are_rejected(self):
        self.path.chmod(0o644)
        with self.assertRaises(RuntimeError):
            ldap_service.read_ldap_admin_password()
        self.path.chmod(0o600)
        link = self.directory / 'link'
        link.symlink_to(self.path)
        with patch.dict(os.environ, {'LDAP_ADMIN_PASSWORD_FILE': str(link)}):
            with self.assertRaises(RuntimeError):
                ldap_service.read_ldap_admin_password()

    def test_bind_uses_file_and_startup_only_checks_existing_directory(self):
        with patch.object(ldap_service, 'Server'), patch.object(ldap_service, 'Connection') as bind:
            self.assertEqual(ldap_service.check_ldap_server(), 'running')
            observed = bind.call_args.args[2]
            self.assertTrue(hmac.compare_digest(self.value, observed), 'file credential was not used')
            bind.return_value.unbind.assert_called_once_with()
            bind.return_value.modify.assert_not_called()
            bind.return_value.add.assert_not_called()

    def test_invalid_bind_blocks_startup_without_disclosing_library_error(self):
        output = io.StringIO()
        with patch.object(ldap_service, 'Server'), patch.object(
            ldap_service, 'Connection', side_effect=LDAPBindError(self.value)
        ), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            with self.assertRaisesRegex(SystemExit, 'LDAP startup check failed') as caught:
                ldap_service.check_ldap_server()
        self.assertNotIn(self.value, str(caught.exception))
        self.assertEqual(output.getvalue(), '')

    def test_bootstrap_template_reads_password_file(self):
        template = (Path(__file__).resolve().parents[1] / 'create-nagios/nagios.conf').read_text()
        bindings = [line.strip() for line in template.splitlines()
                    if line.strip().startswith('AuthLDAPBindPassword ')]
        self.assertEqual(len(bindings), 4)
        self.assertTrue(all(line == 'AuthLDAPBindPassword "exec:/bin/cat /opt/nagios/etc/ldap-admin.password"'
                            for line in bindings), 'Apache template contains an unsafe bind directive')
        source = (Path(__file__).resolve().parents[1] / 'services/ldap_service.py').read_text()
        self.assertNotIn('LDAP_ADMIN_PASSWORD=admin', source)
        self.assertNotIn('subprocess', source)
        helper = (Path(__file__).resolve().parents[1] / 'add_ldap_user.py').read_text()
        self.assertNotIn("'admin'", helper)
        self.assertIn('read_ldap_admin_password()', helper)


class SessionFenceTests(unittest.TestCase):
    def test_old_sessions_are_rejected_without_rekeying_encryption(self):
        key = secrets.token_hex(32)
        previous = Flask('previous')
        previous.secret_key = key
        old_cookie = previous.session_interface.get_signing_serializer(previous).dumps(
            {'username': 'fixture', 'role': 'admin'}
        )

        app = Flask('candidate')
        app.secret_key = key
        self.enterContext(patch.object(encryption, '_fernet'))
        encryption.init_encryption(key)
        value = secrets.token_urlsafe(32)
        encrypted = encryption.encrypt_session_value(value)
        app.register_blueprint(auth_bp)
        self.assertTrue(
            hmac.compare_digest(encryption.decrypt_session_value(encrypted), value),
            'persistent encryption compatibility failed',
        )

        @app.get('/session-status')
        def session_status():
            return ('', 204 if session.get('username') else 401)

        client = app.test_client()
        client.set_cookie('session', old_cookie)
        self.assertEqual(client.get('/session-status').status_code, 401)
        fresh = app.session_interface.get_signing_serializer(app).dumps(
            {'username': 'fixture', 'role': 'admin'}
        )
        client.set_cookie('session', fresh)
        self.assertEqual(client.get('/session-status').status_code, 204)
