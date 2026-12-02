import os
from pathlib import Path
import sys
from unittest.mock import patch

from flask import request
from waitress import serve

APP = Path('/svr/dashboard-nagios')
sys.path.insert(0, str(APP))
os.environ['NAGIOS_OBSERVABILITY_DISABLED'] = '1'
from services import ldap_service, scheduler, shared_helpers

shared_helpers.get_nagios_servers = lambda: ['fixture-00']
shared_helpers.get_monitoring_categories = lambda: ['prioritas']
ldap_service.log_activity = lambda *args, **kwargs: None
ldap_service.ldap_auth = lambda *_: {'authenticated': True, 'role': 'admin'}
with (patch.object(ldap_service, 'check_ldap_server', return_value='fixture'),
      patch.object(scheduler, 'start_cr_reset_scheduler'),
      patch('services.encryption.load_or_create_secret_key', return_value='fixture-session-signing')):
    from app import app


@app.before_request
def inject_health_failure():
    marker = Path('/run/rehearsal-fail-health')
    if request.path == '/login' and marker.exists():
        needle = marker.read_text().strip()
        target = APP / 'services/stage_history_report.py'
        if needle and target.is_file() and needle in target.read_text():
            return 'isolated availability failure', 503


serve(app, host='0.0.0.0', port=80, threads=8)
