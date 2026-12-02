#!/bin/sh
set -eu
cd "$(dirname "$0")"
python3 -B - <<'PY'
from services.ldap_service import read_ldap_admin_password

try:
    read_ldap_admin_password()
except RuntimeError as error:
    raise SystemExit(str(error)) from None
print('LDAP credential file preflight passed.')
PY
