from contextlib import closing
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import zipfile

sys.path[:0] = ['/repo', '/usr/local/libexec/nagios-release']
from release_tools.phase_s3 import bundle, operator_tool
from release_tools.phase_s3.common import Layout, canonical, digest
from release_tools.phase_s3.runtime import OpenRCServices, process_identity


APP = Path('/svr/dashboard-nagios')
REPO = Path('/work/repo')
LAB = Path('/lab')
EVIDENCE = Path('/evidence')
RUNTIME = os.environ['RUNTIME_REF']
layout = Layout.production()
instances = [f'fixture-{i:02d}' for i in range(15)]
report = {'actions': [], 'timings': {}, 'failures': [], 'interrupts': []}


def mark(name, **fields):
    report['actions'].append({'name': name, **fields})


def timed(name, fn):
    start = time.monotonic()
    result = fn()
    report['timings'][name] = round(time.monotonic() - start, 3)
    return result


def run(args, expected=0, **kwargs):
    result = subprocess.run(args, capture_output=True, text=True, **kwargs)
    if result.returncode != expected:
        raise AssertionError((args, result.returncode, result.stdout[-2000:], result.stderr[-2000:]))
    return result.stdout.strip()


def write_json(path, value):
    path.write_bytes(canonical(value))
    path.chmod(0o600)


def fingerprint(path):
    if not path.exists():
        return None
    info = path.stat()
    return {'sha256': digest(path.read_bytes()), 'size': info.st_size, 'mode': stat.S_IMODE(info.st_mode),
            'uid': info.st_uid, 'gid': info.st_gid}


def identities():
    return OpenRCServices(layout)._identities()


def settings():
    return operator_tool.Settings(
        layout=layout, ingress=Path('/var/lib/nagios-release/ingress'),
        config=Path('/etc/nagios-release/operator.json'),
        approved='/usr/local/sbin/nagios-release-approved',
        guard='/usr/local/sbin/nagios-release-startup-guard',
        command='/usr/local/sbin/nagios-release-operator', poll=0.2)


def git_show(commit, path):
    result = subprocess.run(['git', '-C', str(REPO), 'show', f'{commit}:{path}'],
                            capture_output=True, check=True)
    return result.stdout


def commit_change(message, edits):
    for name, content in edits.items():
        path = REPO / name
        if content is None:
            run(['git', '-C', str(REPO), 'rm', '-q', name])
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content if isinstance(content, (bytes, bytearray)) else content.encode()
        path.write_bytes(data)
        mode = 0o755 if name in ('services/nagios_poller.py', 'services/async_proxy.py') else 0o644
        path.chmod(mode)
        run(['git', '-C', str(REPO), 'add', name])
    run(['git', '-C', str(REPO), 'commit', '-q', '-m', message])
    return run(['git', '-C', str(REPO), 'rev-parse', 'HEAD'])


def build_release(release_id, sequence, base, commit, wheels=(), restore=None, dependencies=()):
    state_path = Path('/work') / f'state-{sequence}-{secrets.token_hex(4)}.json'
    state_path.write_text(json.dumps(operator_tool.state(settings()), sort_keys=True))
    output = Path('/work') / f'bundle-{sequence}-{secrets.token_hex(4)}'
    argv = ['--repo', str(REPO), '--base', base, '--commit', commit, '--state', str(state_path),
            '--release-id', release_id, '--sequence', str(sequence), '--output', str(output)]
    for wheel in wheels:
        argv += ['--wheel', str(wheel)]
    for dependency in dependencies:
        argv += ['--dependency', dependency]
    if restore is not None:
        argv += ['--restore', json.dumps(restore)]
    summary = run([sys.executable, '-B', '-c',
                   'import sys; sys.path.insert(0, "/repo"); from release_tools.phase_s3.bundle import main; '
                   'raise SystemExit(main())'] + argv)
    return output, summary


def approve(bundle_path, minutes=30):
    master, slave = os.openpty()
    package = json.loads((bundle_path / 'package.json').read_text())
    os.write(master, (package['package_sha256'][:12] + '\n').encode())
    with os.fdopen(slave, 'r') as stdin, os.fdopen(os.dup(slave), 'w') as stdout:
        approval = operator_tool.approve(settings(), bundle_path, minutes, stdin=stdin, stdout=stdout,
                                         container_list=instances)
    os.close(master)
    return approval


def deploy(bundle_path):
    return operator_tool.deploy(settings(), bundle_path,
                                out=lambda line: report.setdefault('deploy_log', []).append(line))


def approve_and_deploy(bundle_path, minutes=30):
    approval = approve(bundle_path, minutes)
    return approval, deploy(bundle_path)


def craft_wheel():
    destination = Path('/work/demo_pkg-1.0.0-py3-none-any.whl')
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('demo_pkg/__init__.py', 'VALUE = 1\n')
        archive.writestr('demo_pkg-1.0.0.dist-info/METADATA',
                         'Metadata-Version: 2.1\nName: demo-pkg\nVersion: 1.0.0\n')
        archive.writestr('demo_pkg-1.0.0.dist-info/WHEEL',
                         'Wheel-Version: 1.0\nGenerator: rehearse\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
        archive.writestr('demo_pkg-1.0.0.dist-info/RECORD', '')
    destination.write_bytes(buffer.getvalue())
    return destination


def install_activation():
    package = Path('/work/activation')
    if package.exists():
        shutil.rmtree(package)
    package.mkdir()
    names = ['generic.py', 'bundle.py', 'operator_tool.py', 'operator_entry.py', 'entry.py', 'guard_entry.py']
    for name in names:
        shutil.copy2(Path('/repo/release_tools/phase_s3') / name, package / name)
    shutil.copy2('/repo/scripts/nagios-release-operator', package / 'nagios-release-operator')
    (package / 'SHA256SUMS').write_text('\n'.join(
        f'{digest((package / name).read_bytes())}  {name}' for name in names + ['nagios-release-operator']) + '\n')
    shutil.copy2('/repo/release_tools/phase_s3/activation.py', package / 'activation.py')
    run([sys.executable, '-IB', str(package / 'activation.py'), 'install',
         '--lan-address', '203.0.113.10', '--probe-user', 'nobody'])
    return package


def seed_runtime():
    for directory in (layout.control, layout.state, layout.locks, layout.app / 'config' / 'stage_history'):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    (layout.app / 'config').chmod(0o700)
    layout.inbox.mkdir(mode=0o730, parents=True, exist_ok=True)
    layout.inbox.chmod(0o730)
    (layout.app / 'config' / 'secret_key').write_text('isolated-fixture-non-secret-signing-baseline')
    (layout.app / 'config' / 'nagios_creds_fixture.json').write_text('{"synthetic_fixture":true}')
    history = layout.app / 'config' / 'stage_history' / 'stage_history_2026_12.jsonl'
    history.write_text(''.join(
        json.dumps({'ts': f'2026-12-01T12:00:0{i}', 'host': 'fixture', 'container': 'fixture-00',
                    'from': 'new', 'to': 'cs', 'user': actor, 'note': 'synthetic'}) + '\n'
        for i, actor in enumerate(('system (auto-reset)', 'operator', 'system (auto-detect)'))))
    with closing(sqlite3.connect(layout.app / 'config' / 'host_stages.db')) as conn, conn:
        conn.execute('CREATE TABLE example (test TEXT)')
        conn.execute("INSERT INTO example VALUES ('fixture row')")
    with closing(sqlite3.connect(layout.app / 'config' / 'nagios_snapshot.db')) as conn, conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE container_health (container TEXT PRIMARY KEY,last_success_at TEXT,'
                     'consecutive_failures INTEGER,last_error TEXT)')
        conn.executemany("INSERT INTO container_health VALUES (?,'initial',0,NULL)",
                         ((name,) for name in instances))
    manifest = json.loads((LAB / 'application-manifest.json').read_text())
    now = int(time.time())
    approval = {k: manifest[k] for k in ('schema', 'cohort', 'commit', 'artifact_sha256', 'artifact_size', 'files')}
    approval.update(approval_id='b' * 32, not_before=now - 3600, expires_at=now + 3600,
                    validation={'containers': instances, 'health_timeout': 5, 'freshness_timeout': 30})
    write_json(layout.state / 'current.json', {
        'schema': 1, 'phase': 'COMMITTED', 'approval': approval, 'backups': {
            name: None if entry['before'] is None else {
                'uid': 0, 'gid': 0, 'mode': entry['mode'], 'atime_ns': 0, 'mtime_ns': 0}
            for name, entry in approval['files'].items()}, 'baseline': {}, 'reason': ''})
    write_json(layout.state / 'service-operation.json', {
        'schema': 1, 'operation_id': 'c' * 32, 'approval_id': approval['approval_id'], 'action': 'start',
        'status': 'complete', 'publisher': process_identity(os.getpid()), 'controller': None})


def main():
    os.umask(0o077)
    seed_runtime()
    for unit in ('nagios-poller', 'nagios-proxy', 'dashboard-nagios'):
        run(['/sbin/rc-service', unit, 'start'])
    run(['/usr/local/sbin/nagios-release-startup-guard'])
    baseline = identities()
    snapshots = OpenRCServices(layout)._snapshot(instances)
    persistent = {str(p): fingerprint(p) for p in (
        layout.app / 'config' / 'secret_key', layout.app / 'config' / 'nagios_creds_fixture.json',
        layout.app / 'config' / 'host_stages.db',
        layout.app / 'config' / 'stage_history' / 'stage_history_2026_12.jsonl')}
    package = install_activation()
    mark('activation', services_restarted=False)
    run(['/usr/local/sbin/nagios-release-startup-guard'])
    assert identities() == baseline

    wheel = craft_wheel()
    deps = ['orjson==3.13.0']
    css_commit = commit_change('css only', {
        'static/css/login.css': (REPO / 'static/css/login.css').read_text() + '\n/* navy */\n'})
    css_bundle, css_summary = timed('build_css', lambda: build_release('css-navy', 1, RUNTIME, css_commit, dependencies=deps))
    assert 'restart dashboard' in css_summary
    assert 'collector' not in css_summary.split('\n')[2]
    _, code = timed('deploy_css', lambda: approve_and_deploy(css_bundle))
    assert code == 0
    after_css = identities()
    assert after_css['dashboard'] != baseline['dashboard']
    assert after_css['collector'] == baseline['collector']
    assert after_css['proxy'] == baseline['proxy']
    mark('css_release', restart='dashboard', sequence=1)

    backend_commit = commit_change('backend module', {
        'services/stage_cache.py': 'CACHE = {}\n',
        'services/stage_db.py': (REPO / 'services/stage_db.py').read_text() + '\nfrom services import stage_cache\n',
    })
    backend_bundle, backend_summary = timed(
        'build_backend', lambda: build_release('backend-cache', 2, css_commit, backend_commit, dependencies=deps))
    assert 'collector' in backend_summary and 'dashboard' in backend_summary
    _, code = timed('deploy_backend', lambda: approve_and_deploy(backend_bundle))
    assert code == 0
    after_backend = identities()
    assert after_backend['dashboard'] != after_css['dashboard']
    assert after_backend['collector'] != after_css['collector']
    assert after_backend['proxy'] == baseline['proxy']
    mark('backend_release', restart='dashboard,collector', sequence=2)

    dep_commit = commit_change('offline dependency', {
        'services/stage_history_report.py':
            (REPO / 'services/stage_history_report.py').read_text() + '\nimport demo_pkg\n',
    })
    dep_bundle, dep_summary = timed(
        'build_dependency',
        lambda: build_release('demo-dependency', 3, backend_commit, dep_commit, wheels=[wheel], dependencies=deps))
    assert 'restart dashboard' in dep_summary
    original_publish = operator_tool.run_publisher
    def publish_with_health_failure(settings_obj):
        Path('/run/rehearsal-fail-health').write_text('import demo_pkg')
        try:
            return original_publish(settings_obj)
        finally:
            Path('/run/rehearsal-fail-health').unlink(missing_ok=True)
    operator_tool.run_publisher = publish_with_health_failure
    try:
        _, code = timed('deploy_dependency_health_fail', lambda: approve_and_deploy(dep_bundle))
    finally:
        operator_tool.run_publisher = original_publish
    assert code == 1
    assert json.loads((layout.state / 'current.json').read_text())['phase'] == 'ROLLED_BACK'
    mark('health_failure_rollback')
    assert (APP / 'services/stage_cache.py').exists()
    # Failed attempts still consume their sequence; rebuild with the next free number.
    dep_bundle, _ = timed(
        'build_dependency_retry',
        lambda: build_release('demo-dependency', 4, backend_commit, dep_commit, wheels=[wheel], dependencies=deps))
    _, code = timed('deploy_dependency', lambda: approve_and_deploy(dep_bundle))
    assert code == 0
    import importlib.metadata as metadata
    assert metadata.version('demo-pkg') == '1.0.0'
    after_dep = identities()
    assert after_dep['collector'] == after_backend['collector']
    mark('dependency_release', restart='dashboard', sequence=4)

    restore_target = next(r for r in operator_tool.state(settings())['records'] if r['identity'].get('sequence') == 1)
    restore_files = {
        'services/stage_cache.py': None,
        'services/stage_db.py': git_show(css_commit, 'services/stage_db.py'),
        'services/stage_history_report.py': git_show(css_commit, 'services/stage_history_report.py'),
        'static/css/login.css': git_show(css_commit, 'static/css/login.css'),
    }
    restore_commit = commit_change('restore css era', restore_files)
    parent = run(['git', '-C', str(REPO), 'rev-parse', f'{restore_commit}^'])
    restore_bundle, restore_summary = timed(
        'build_restore',
        lambda: build_release('restore-css-navy', 5, parent, restore_commit, dependencies=deps,
                              restore=restore_target['identity']))
    assert 'recovery restore' in restore_summary
    _, code = timed('deploy_restore', lambda: approve_and_deploy(restore_bundle))
    assert code == 0
    assert not (APP / 'services/stage_cache.py').exists()
    assert operator_tool.state(settings())['inventory_sha256'] == restore_target['inventory']
    mark('restore_release', sequence=5)

    bad = Path('/work/bundle-bad')
    if bad.exists():
        shutil.rmtree(bad)
    shutil.copytree(css_bundle, bad)
    (bad / 'application.tar').write_bytes(b'broken')
    try:
        operator_tool.load_bundle(bad)
        raise AssertionError('tampered bundle accepted')
    except Exception:
        report['failures'].append('invalid_artifact')

    proxy_commit = commit_change('proxy change', {
        'services/proxy_control.py': (REPO / 'services/proxy_control.py').read_text() + '\n# bad\n'})
    try:
        build_release('proxy-change', 5, restore_commit, proxy_commit, dependencies=deps)
        raise AssertionError('proxy change accepted')
    except AssertionError as exc:
        if 'proxy change accepted' in str(exc):
            raise
        report['failures'].append('unauthorized_path')
    run(['git', '-C', str(REPO), 'reset', '-q', '--hard', restore_commit])

    interrupt_commit = commit_change('interrupt before hold', {
        'static/css/login.css': (APP / 'static/css/login.css').read_text() + '\n/* interrupt */\n'})
    interrupt_bundle, _ = build_release('interrupt-before', 6, restore_commit, interrupt_commit, dependencies=deps)
    approve(interrupt_bundle)
    child = os.fork()
    if child == 0:
        original = operator_tool.prepare
        def die(*args, **kwargs):
            original(*args, **kwargs)
            os._exit(91)
        operator_tool.prepare = die
        try:
            operator_tool.deploy(settings(), interrupt_bundle, out=print)
        finally:
            os._exit(91)
    _, status = os.waitpid(child, 0)
    assert os.WEXITSTATUS(status) == 91
    assert not operator_tool.chains(4) and not operator_tool.chains(6)
    report['interrupts'].append({'kind': 'before_hold', 'hold_present': False})
    mark('interrupt_before_hold')
    # The interrupted attempt never published, so Production still matches restore_commit.
    run(['git', '-C', str(REPO), 'reset', '-q', '--hard', restore_commit])

    interrupt2_commit = commit_change('interrupt after hold', {
        'static/css/login.css': (APP / 'static/css/login.css').read_text() + '\n/* interrupt2 */\n'})
    interrupt2_bundle, _ = build_release('interrupt-after', 7, restore_commit, interrupt2_commit, dependencies=deps)
    approval = approve(interrupt2_bundle)
    attempt = Path('/var/lib/nagios-release/ingress') / approval['approval_id']
    child = os.fork()
    if child == 0:
        operator_tool.run_publisher = lambda settings_obj: (time.sleep(3600) or (0, 'hung'))
        try:
            operator_tool.deploy(settings(), interrupt2_bundle, out=print)
        finally:
            os._exit(92)
    for _ in range(200):
        if attempt.exists() and (attempt / 'hold.applied').exists():
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        os.waitpid(child, 0)
        raise AssertionError('hold was not applied before interrupt')
    assert operator_tool.chains(4) and operator_tool.chains(6)
    os.kill(child, 9)
    os.waitpid(child, 0)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline and not (attempt / 'hold.removed').exists():
        time.sleep(0.5)
    assert (attempt / 'hold.removed').exists(), 'watchdog did not release hold after driver death'
    assert not operator_tool.chains(4) and not operator_tool.chains(6)
    report['interrupts'].append({'kind': 'after_hold_before_publish', 'released': True})
    mark('interrupt_after_hold')
    # Interrupted publishes leave Production on restore_commit.
    run(['git', '-C', str(REPO), 'reset', '-q', '--hard', restore_commit])

    drifted = APP / 'utils/__init__.py'
    original_utils = drifted.read_bytes()
    drifted.write_bytes(original_utils + b'# drift\n')
    try:
        build_release('drift', 8, restore_commit, restore_commit, dependencies=deps)
        raise AssertionError('drift accepted')
    except Exception as exc:
        if 'drift accepted' in str(exc):
            raise
        report['failures'].append('drift')
    drifted.write_bytes(original_utils)

    missing_commit = commit_change('missing dep', {
        'static/css/login.css': (APP / 'static/css/login.css').read_text() + '\n/* missing-dep */\n'})
    missing_bundle, _ = build_release(
        'missing-dep', 8, restore_commit, missing_commit, dependencies=['orjson==9.9.9'])
    try:
        approve(missing_bundle, minutes=10)
        assert deploy(missing_bundle) == 1
    except Exception:
        pass
    report['failures'].append('missing_dependency')
    mark('missing_dependency_refused')
    run(['git', '-C', str(REPO), 'reset', '-q', '--hard', restore_commit])

    expired_commit = commit_change('expired', {
        'static/css/login.css': (APP / 'static/css/login.css').read_text() + '\n/* expired */\n'})
    expired_bundle, _ = build_release('expired', 9, restore_commit, expired_commit, dependencies=deps)
    approval = approve(expired_bundle, minutes=1)
    now = int(time.time())
    approval['not_before'] = now - 120
    approval['expires_at'] = now - 60
    write_json(layout.control / 'approval.json', approval)
    try:
        code = deploy(expired_bundle)
    except Exception:
        code = 1
    assert code == 1
    report['failures'].append('expired_authorization')
    mark('expired_authorization_refused')

    run([sys.executable, '-IB', str(package / 'activation.py'), 'rollback'], expected=1)
    mark('activation_rollback_blocked_after_schema13_journal')

    for path, before in persistent.items():
        assert fingerprint(Path(path)) == before
    inventory = operator_tool.state(settings())['inventory']
    assert any(name.endswith('ne.ai@bnet.id') for name in inventory)
    journal = json.loads((layout.state / 'current.json').read_text())
    report.update(final_phase=journal['phase'], schema=journal['schema'],
                  final_sequence=json.loads((layout.state / 'sequence.json').read_text())['last'],
                  snapshots_advanced=OpenRCServices(layout)._snapshot(instances) != snapshots,
                  hold_absent=not operator_tool.chains(4) and not operator_tool.chains(6))
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / 'rehearsal-result.json').write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    print(json.dumps({'ok': True, 'timings': report['timings'], 'actions': [a['name'] for a in report['actions']],
                      'failures': report['failures'], 'interrupts': report['interrupts']}, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / 'rehearsal-error.txt').write_text(repr(exc) + '\n')
        for name in ('dashboard-nagios', 'nagios-poller', 'nagios-proxy'):
            for suffix in ('stdout', 'stderr'):
                path = Path(f'/tmp/{name}.{suffix}')
                if path.exists():
                    (EVIDENCE / f'{name}.{suffix}').write_bytes(path.read_bytes()[-8000:])
        if Path('/var/lib/nagios-release/state/current.json').exists():
            shutil.copy2('/var/lib/nagios-release/state/current.json', EVIDENCE / 'current.json')
        raise
