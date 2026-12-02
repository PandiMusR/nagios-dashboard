import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask, render_template
from flask_wtf.csrf import CSRFProtect, generate_csrf
from werkzeug.datastructures import MultiDict

with patch.dict(os.environ, {'LDAP_ADMIN_PASSWORD': 'synthetic-tests'}):
    from blueprints import monitoring_settings, nagios_proxy, topology
    from services import navigation_visibility


ROOT = Path(__file__).resolve().parents[1]
LONG_NAME = 'District-Operations-Network-Monitoring-West-Regional-Distribution'


class NavigationVisibilityTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / 'navigation_visibility.json'
        self.monitoring_config = Path(work.name) / 'monitoring_config.json'
        self.monitoring_config.write_text('{"refresh_interval": 35}')
        self.servers = ['Alpha', 'Beta', LONG_NAME]
        self.running = ['Alpha', 'Beta', LONG_NAME]
        self.patch(navigation_visibility, 'SETTINGS_PATH', self.path)
        self.patch(navigation_visibility, 'configured_servers', lambda: self.servers)
        self.patch(monitoring_settings, 'get_nagios_servers', lambda: self.running)
        self.patch(monitoring_settings, 'get_monitoring_categories', lambda: ['ops'])
        self.patch(monitoring_settings, 'MONITORING_SERVER_MAPPINGS_PATH', str(Path(work.name) / 'missing.json'))
        self.patch(monitoring_settings, 'MONITORING_CONFIG_PATH', str(self.monitoring_config))
        self.patch(monitoring_settings, 'log_activity')
        self.patch(topology, 'get_nagios_servers', lambda: self.running)
        self.patch(nagios_proxy, 'get_nagios_servers', lambda: self.running)
        self.patch(nagios_proxy, 'get_monitoring_categories', lambda: ['ops'])
        self.patch(nagios_proxy, 'CONFIG_DIR', work.name)
        self.patch(nagios_proxy, 'decrypt_session_value', lambda _: 'fixture')
        self.patch(nagios_proxy, 'save_encrypted_json')
        self.client = self.make_app().test_client()

    def patch(self, target, name, value=None):
        patcher = patch.object(target, name) if value is None else patch.object(target, name, value)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def make_app(self):
        app = Flask(__name__, template_folder=str(ROOT / 'templates'))
        app.config.update(SECRET_KEY='synthetic-navigation-fixture', TESTING=True)
        CSRFProtect(app)
        app.register_blueprint(monitoring_settings.monitoring_settings_bp)
        app.register_blueprint(nagios_proxy.nagios_proxy_bp)
        app.register_blueprint(topology.topology_bp)
        app.add_url_rule('/host-manager', 'host_manager.host_manager', lambda: '')
        app.add_url_rule('/token', view_func=generate_csrf)

        @app.context_processor
        def sidebar_context():
            return dict(nagios_servers=self.running, monitoring_categories=[])

        @app.get('/dashboard')
        def dashboard():
            return render_template('base.html')

        return app

    def login(self, role='admin', permissions=None):
        with self.client.session_transaction() as session:
            session.update(username='fixture', role=role, permissions=permissions or {})

    def submit(self, choices, *, servers=None, csrf=True, extra=()):
        data = MultiDict([('servers', name) for name in (self.servers if servers is None else servers)])
        for name, modes in choices.items():
            for mode in modes:
                data.add(f'visibility:{name}', mode)
        data.update(MultiDict(extra))
        if csrf:
            data.add('csrf_token', self.client.get('/token').get_data(as_text=True))
        return self.client.post('/monitoring-settings/navigation-visibility', data=data)

    def choices(self):
        return {'Alpha': ['nagios'], 'Beta': ['topology'], LONG_NAME: ['nagios', 'topology']}

    def test_modes_persist_across_app_restart_and_other_settings_are_untouched(self):
        self.login()
        response = self.submit(self.choices())
        self.assertEqual(response.status_code, 302)
        self.assertIn(b'Navigation visibility saved.', self.client.get(response.location).data)
        self.assertEqual(json.loads(self.path.read_text()), {'Alpha': 'nagios', 'Beta': 'topology'})
        self.assertEqual(self.monitoring_config.read_text(), '{"refresh_interval": 35}')

        self.client = self.make_app().test_client()
        self.login()
        sidebar = self.client.get('/dashboard').data
        self.assertIn(b'href="/nagios/Alpha"', sidebar)
        self.assertNotIn(b'href="/topology/Alpha"', sidebar)
        self.assertIn(b'href="/topology/Beta"', sidebar)
        self.assertNotIn(b'href="/nagios/Beta"', sidebar)
        for prefix in ('nagios', 'topology'):
            self.assertIn(f'href="/{prefix}/{LONG_NAME}"'.encode(), sidebar)

    def test_defaults_cover_existing_and_new_servers_and_missing_servers_are_pruned(self):
        self.login()
        data = self.client.get('/dashboard').data
        self.assertIn(b'href="/nagios/Alpha"', data)
        self.assertIn(b'href="/topology/Alpha"', data)
        self.submit(self.choices())
        self.running[:] = ['Beta', LONG_NAME, 'New']
        data = self.client.get('/dashboard').data
        self.assertNotIn(b'href="/nagios/Alpha"', data)
        self.assertIn(b'href="/nagios/New"', data)
        self.assertIn(b'href="/topology/New"', data)

        self.assertIn(b'Show Nagios for Alpha', self.client.get('/monitoring-settings').data)
        self.servers[:] = self.running
        updated = {'Beta': ['topology'], LONG_NAME: ['nagios', 'topology'], 'New': ['nagios', 'topology']}
        self.submit(updated)
        self.assertEqual(navigation_visibility.load_visibility(), {'Beta': 'topology'})

    def test_both_unchecked_invalid_fields_and_stale_inventory_reject_entire_save(self):
        self.login()
        self.submit(self.choices())
        before = self.path.read_bytes()
        for choices, servers, extra, message in (
            (dict(self.choices(), Beta=[]), None, (), b'Select at least one view for Beta'),
            (dict(self.choices(), Beta=['nagios', 'nagios']), None, (), b'Invalid navigation'),
            (dict(self.choices(), Beta=['bad']), None, (), b'Invalid navigation'),
            (self.choices(), ['Alpha', 'Beta', 'Deleted'], (), b'The server list changed'),
            (self.choices(), None, [('visibility:Unknown', 'nagios')], b'The server list changed'),
        ):
            with self.subTest(choices=choices, servers=servers, extra=extra):
                response = self.submit(choices, servers=servers, extra=extra)
                self.assertIn(message, self.client.get(response.location).data)
                self.assertEqual(self.path.read_bytes(), before)

    def test_save_requires_an_admin_and_csrf(self):
        self.assertEqual(self.submit(self.choices()).status_code, 401)
        self.login('user', {'monitoring_settings': True, 'nagios_Alpha': True})
        self.assertNotIn(b'id="navigation-visibility"', self.client.get('/monitoring-settings').data)
        self.assertEqual(self.submit(self.choices()).status_code, 403)
        self.login()
        self.assertEqual(self.submit(self.choices(), csrf=False).status_code, 400)
        self.assertFalse(self.path.exists())

    def test_sidebar_permissions_and_hidden_routes_remain_independent(self):
        self.login()
        self.submit(self.choices())
        self.login('user', {'nagios_Alpha': True})
        sidebar = self.client.get('/dashboard').data
        self.assertIn(b'href="/nagios/Alpha"', sidebar)
        self.assertNotIn(b'href="/topology/Beta"', sidebar)
        self.assertEqual(self.client.get('/topology/Beta').status_code, 403)
        self.assertEqual(self.client.get('/topology/Alpha').status_code, 200)

        self.login('user', {'nagios_Beta': True})
        with patch.object(nagios_proxy.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '127.0.0.1:9001\n')):
            self.assertEqual(self.client.get('/nagios/Beta').status_code, 200)

    def test_active_page_opens_the_group_and_marks_the_destination(self):
        self.login()
        response = self.client.get(f'/topology/{LONG_NAME}')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'class="nagios-directory" open', response.data)
        self.assertIn(f'class="menu-toggle active" title="{LONG_NAME}"'.encode(), response.data)
        self.assertIn(f'href="/topology/{LONG_NAME}" class="active" aria-current="page"'.encode(), response.data)

    def test_storage_and_inventory_failures_are_reported(self):
        self.login()
        with patch.object(navigation_visibility, 'configured_servers', side_effect=subprocess.SubprocessError):
            self.assertIn(b'Could not load the server list.', self.client.get('/monitoring-settings').data)
            self.submit(self.choices())
        self.assertFalse(self.path.exists())
        self.submit(self.choices())
        before = self.path.read_bytes()
        with patch.object(navigation_visibility.os, 'replace', side_effect=OSError):
            response = self.submit({server: ['topology'] for server in self.servers})
        self.assertIn(b'Could not save navigation visibility.', self.client.get(response.location).data)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.glob('.navigation-visibility-*')), [])
