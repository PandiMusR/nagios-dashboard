import argparse
import hashlib
import json
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.ci.check_sources import tracked_files

BASELINE = Path('.github/ci/quality-baseline.json')


def run_report(command):
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(f'{command[0]} exited with status {result.returncode}')
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f'{command[0]} did not produce a JSON report') from exc


def source_finding(tool, path, code, line):
    relative = Path(path).resolve().relative_to(Path.cwd())
    lines = relative.read_text().splitlines()
    context = lines[line - 1].strip() if 0 < line <= len(lines) else ''
    fingerprint = hashlib.sha256(context.encode()).hexdigest()[:24]
    return (tool, relative.as_posix(), code, fingerprint), f'{relative}:{line} {code}'


def scan_sources():
    paths = tracked_files('*.py')
    for item in run_report(['ruff', 'check', '--output-format=json', *paths]):
        yield source_finding('ruff', item['filename'], item['code'], item['location']['row'])

    non_test_paths = [path for path in paths if path.parts[0] != 'tests']
    report = run_report(['bandit', '-q', '-f', 'json', *non_test_paths])
    if report['errors']:
        raise RuntimeError('Bandit reported files it could not scan')
    for item in report['results']:
        yield source_finding('bandit', item['filename'], item['test_id'], item['line_number'])


def audit_dependencies(python):
    with TemporaryDirectory(prefix='nagios-ci-audit-') as directory:
        frozen = Path(directory) / 'installed.txt'
        frozen.write_bytes(subprocess.check_output([python, '-m', 'pip', 'freeze']))
        report = run_report(['pip-audit', '--no-deps', '--disable-pip', '--strict',
                             '--progress-spinner', 'off', '-r', str(frozen), '-f', 'json'])
    for item in report['dependencies']:
        name = item['name']
        if 'skip_reason' in item:
            raise RuntimeError(f'pip-audit skipped {name}')
        for issue in item['vulns']:
            version, advisory = item['version'], issue['id']
            yield ('pip-audit', name, version, advisory), f'{name} {version} {advisory}'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime-python', required=True)
    parser.add_argument('--record', action='store_true')
    args = parser.parse_args()
    findings = list(scan_sources()) + list(audit_dependencies(args.runtime_python))
    counts = Counter(key for key, _ in findings)
    if args.record:
        rows = [json.dumps((*key, count)) for key, count in sorted(counts.items())]
        BASELINE.write_text('[\n  ' + ',\n  '.join(rows) + '\n]\n')
        return 0

    known = {tuple(row[:4]): row[4] for row in json.loads(BASELINE.read_text())}
    new = []
    for key, label in findings:
        if known.get(key, 0):
            known[key] -= 1
        else:
            new.append(f'{key[0]} {label}')
    for tool in ('ruff', 'bandit', 'pip-audit'):
        count = sum(n for key, n in counts.items() if key[0] == tool)
        additions = sum(item.startswith(tool + ' ') for item in new)
        print(f'{tool}: {count} findings, {additions} outside the reviewed baseline')
    for finding in new:
        print(f'New finding: {finding}')
    return bool(new)


if __name__ == '__main__':
    raise SystemExit(main())
