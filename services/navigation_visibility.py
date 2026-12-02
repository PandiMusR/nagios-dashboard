import json
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile

from services.config import CONFIG_DIR


SETTINGS_PATH = Path(CONFIG_DIR) / 'navigation_visibility.json'
MODES = ('both', 'nagios', 'topology')


def configured_servers() -> list[str]:
    output = subprocess.check_output(
        ['docker', 'ps', '-a', '--filter', 'ancestor=nagios-ldap:latest', '--format', '{{.Names}}'],
        text=True, timeout=5,
    )
    return sorted(set(output.split()), key=lambda name: (name.casefold(), name))


def load_visibility() -> dict[str, str]:
    try:
        settings = json.loads(SETTINGS_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(settings, dict):
        return {}
    return {name: mode for name, mode in settings.items() if mode in MODES}


def save_visibility(settings: dict[str, str]) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=SETTINGS_PATH.parent,
                                prefix='.navigation-visibility-', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump({name: mode for name, mode in settings.items() if mode != 'both'},
                      handle, sort_keys=True, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, SETTINGS_PATH)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
