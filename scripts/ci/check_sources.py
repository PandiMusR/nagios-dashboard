import importlib
import os
import subprocess
from pathlib import Path


def tracked_files(pattern):
    result = subprocess.check_output(['git', 'ls-files', '-z', '--', pattern])
    return [Path(os.fsdecode(name)) for name in result.split(b'\0') if name]


def main():
    python_files = tracked_files('*.py')
    for path in python_files:
        try:
            compile(path.read_bytes(), str(path), 'exec')
        except SyntaxError as exc:
            raise SystemExit(f'{path}:{exc.lineno}: Python syntax error') from None

    javascript_files = tracked_files('*.js')
    for path in javascript_files:
        result = subprocess.run(['node', '--check', str(path)], capture_output=True, check=False)
        if result.returncode:
            raise SystemExit(f'{path}: JavaScript syntax check failed')

    modules = (
        'blueprints.dashboard',
        'blueprints.monitoring',
        'blueprints.topology',
        'release_tools.phase_s3.publisher',
        'services.async_proxy',
        'services.host_config',
        'services.nagios_poller',
        'services.navigation_visibility',
        'services.operational_health',
    )
    for name in modules:
        importlib.import_module(name)
    print(f'Checked {len(python_files)} Python files, {len(javascript_files)} JS files, '
          f'and {len(modules)} import entry points.')


if __name__ == '__main__':
    main()
