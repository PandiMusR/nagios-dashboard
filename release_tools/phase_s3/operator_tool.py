import argparse
import calendar
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import fcntl
import http.client
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time

from .bundle import wheel_info
from .common import Busy, Layout, ReleaseError, Tree, canonical, decode, digest, exact_keys, hex_string
from .generic import (
    FORMAT, JOURNAL, MAX_ARTIFACT, MAX_DOCUMENT, MAX_WINDOW, ManifestPublisher, ManifestServices,
    approval_document, artifact_members, distribution_modules, inventory_digest, manifest_document,
    normalized, package_digest, release_identity, wheel_map,
)
from .publisher import Publisher
from .runtime import controller_absent, process_identity


SAFE_PHASES = ('COMMITTED', 'ROLLED_BACK', 'ABORTED')
RESERVE = 600
CHAIN = 'NGREL_DASH'
HOLD = {
    4: (f'*filter\n:{CHAIN}4_IN - [0:0]\n:{CHAIN}4_OUT - [0:0]\n'
        f'-A {CHAIN}4_IN -i lo -s 127.0.0.1/32 -d 127.0.0.1/32 -j RETURN\n'
        f'-A {CHAIN}4_IN -p tcp -j REJECT --reject-with tcp-reset\n'
        f'-A {CHAIN}4_OUT -o lo -d 127.0.0.1/32 -m owner --uid-owner 0 -j RETURN\n'
        f'-A {CHAIN}4_OUT -p tcp -j REJECT --reject-with tcp-reset\n'
        f'-I INPUT 1 -p tcp --dport 80 -j {CHAIN}4_IN\n'
        f'-I OUTPUT 1 -p tcp -m addrtype --dst-type LOCAL --dport 80 -j {CHAIN}4_OUT\nCOMMIT\n'),
    6: (f'*filter\n:{CHAIN}6_IN - [0:0]\n:{CHAIN}6_OUT - [0:0]\n'
        f'-A {CHAIN}6_IN -p tcp -j REJECT --reject-with tcp-reset\n'
        f'-A {CHAIN}6_OUT -p tcp -j REJECT --reject-with tcp-reset\n'
        f'-I INPUT 1 -p tcp --dport 80 -j {CHAIN}6_IN\n'
        f'-I OUTPUT 1 -p tcp -m addrtype --dst-type LOCAL --dport 80 -j {CHAIN}6_OUT\nCOMMIT\n'),
}
REMOVE = {
    v: (f'*filter\n-D INPUT -p tcp --dport 80 -j {CHAIN}{v}_IN\n'
        f'-D OUTPUT -p tcp -m addrtype --dst-type LOCAL --dport 80 -j {CHAIN}{v}_OUT\n'
        f'-F {CHAIN}{v}_IN\n-F {CHAIN}{v}_OUT\n-X {CHAIN}{v}_IN\n-X {CHAIN}{v}_OUT\nCOMMIT\n')
    for v in (4, 6)
}
JOBS = {'build.sh', 'full_backup.sh', 'restore.sh', 'deploy_from_dev.sh', 'nagios_sync_apply.py',
        'nagios_sync.py', 'nagios-release-approved'}


class NotSafe(ReleaseError):
    pass


def require(condition, message, kind=ReleaseError):
    if not condition:
        raise kind(message)


@dataclass
class Settings:
    layout: Layout = field(default_factory=Layout.production)
    ingress: Path = Path('/var/lib/nagios-release/ingress')
    config: Path = Path('/etc/nagios-release/operator.json')
    approved: str = '/usr/local/sbin/nagios-release-approved'
    guard: str = '/usr/local/sbin/nagios-release-startup-guard'
    command: str = '/usr/local/sbin/nagios-release-operator'
    python: str = '/usr/bin/python3'
    poll: float = 2.0

    def options(self):
        value = decode(self.config.read_bytes())
        exact_keys(value, {'nodename', 'lan_address', 'probe_user', 'container_image'})
        require(value['nodename'] == os.uname().nodename, 'operator configuration targets another host')
        socket.inet_aton(value['lan_address'])
        pwd.getpwnam(value['probe_user'])
        require(re.fullmatch(r'[a-z0-9][a-z0-9._/-]{0,127}', value['container_image']) is not None,
                'invalid container image name')
        return value


def run(args, input=None, timeout=15):
    return subprocess.run(args, input=input, capture_output=True, check=True, timeout=timeout,
                          env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'}).stdout


def iptool(version, suffix=''):
    return ('/usr/sbin/iptables' if version == 4 else '/usr/sbin/ip6tables') + suffix


def chains(version):
    marker = f'{CHAIN}{version}_'.encode()
    return [line for line in run([iptool(version), '-S']).splitlines() if marker in line]


def ruleset(version):
    lines = run([iptool(version, '-save')]).splitlines()
    return [re.sub(rb'\[\d+:\d+\]', b'[0:0]', x) for x in lines if x and not x.startswith(b'#')]


def restore(rules, version, test=False):
    run([iptool(version, '-restore'), '--noflush'] + (['--test'] if test else []), input=rules.encode())


def health(host='127.0.0.1', timeout=5):
    for path in ('/login', '/static/css/login.css'):
        conn = http.client.HTTPConnection(host, 80, timeout=timeout)
        try:
            conn.request('GET', path, headers={'Host': host, 'Connection': 'close'})
            response = conn.getresponse()
            require(response.status == 200, f'health check failed at {path}')
            response.read(65536)
        finally:
            conn.close()


def rejected(host, user=None):
    code = ('import socket,sys\ns=socket.socket();s.settimeout(3)\n'
            'try:\n s.connect((sys.argv[1],80));s.sendall(b"GET /login HTTP/1.0\\r\\n\\r\\n")\n'
            ' sys.exit(1 if s.recv(16) else 0)\nexcept OSError:\n sys.exit(0)')
    result = subprocess.run(['/usr/bin/python3', '-I', '-c', code, host], user=user,
                            capture_output=True, timeout=10, env={})
    return result.returncode == 0


def read_json(path):
    return decode(Path(path).read_bytes())


def write_private(path, value, exclusive=False):
    data = canonical(value) if not isinstance(value, bytes) else value
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | (os.O_EXCL if exclusive else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def publisher(settings):
    return ManifestPublisher(settings.layout, ManifestServices(settings.layout))


def journal_status(p):
    raw = p._raw_journal()
    if raw is None:
        return {'schema': None, 'phase': None, 'reason': '', 'release': None, 'pending': p._pending_operation()}
    if raw.get('schema') == JOURNAL:
        journal = p._journal()
        release = release_identity(journal['approval'])
    else:
        journal = Publisher._journal(p)
        release = {'kind': 'legacy', 'schema': journal['approval']['schema'],
                   'approval_id': journal['approval']['approval_id']}
    return {'schema': raw.get('schema'), 'phase': journal['phase'], 'reason': journal['reason'],
            'release': release, 'pending': p._pending_operation()}


def guard_passes(settings):
    return subprocess.run([settings.guard], capture_output=True, timeout=60).returncode == 0


def load_bundle(path):
    root = Path(path)
    package = read_json(root / 'package.json')
    exact_keys(package, {'manifest_sha256', 'artifact_sha256', 'wheels', 'package_sha256'})
    manifest_bytes = (root / 'manifest.json').read_bytes()
    require(len(manifest_bytes) <= MAX_DOCUMENT, 'manifest too large')
    manifest = manifest_document(decode(manifest_bytes))
    require(canonical(manifest) == manifest_bytes, 'manifest is not in canonical form')
    require(digest(manifest_bytes) == package['manifest_sha256'], 'manifest digest mismatch')
    artifact = (root / 'application.tar').read_bytes()
    require(len(artifact) <= MAX_ARTIFACT and digest(artifact) == package['artifact_sha256']
            == manifest['artifact']['sha256'], 'artifact digest mismatch')
    wheels = wheel_map(package['wheels'])
    present = sorted(p.name for p in (root / 'wheels').iterdir()) if (root / 'wheels').is_dir() else []
    require(present == sorted(wheels), 'wheel set differs from the package')
    infos = {}
    for name, sha256 in wheels.items():
        require(digest((root / 'wheels' / name).read_bytes()) == sha256, 'wheel digest mismatch')
        info, modules = wheel_info(root / 'wheels' / name)
        require(info in manifest['dependencies'], 'wheel is not a declared dependency')
        infos[name] = (info, modules)
    require(package_digest(package['manifest_sha256'], package['artifact_sha256'], wheels)
            == package['package_sha256'], 'package digest mismatch')
    staged = artifact_members(artifact, manifest)
    return {'root': root, 'manifest': manifest, 'manifest_sha256': package['manifest_sha256'],
            'package_sha256': package['package_sha256'], 'artifact': artifact, 'wheels': wheels,
            'wheel_infos': infos, 'staged': staged}


def installed_version(name):
    importlib.invalidate_caches()
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def prepare(settings, bundle, dependencies_installed):
    manifest = bundle['manifest']
    modules_by_name = {normalized(i['name']): m for i, m in bundle['wheel_infos'].values()}
    modules = lambda name: modules_by_name.get(normalized(name)) or distribution_modules(name)
    pending = []
    for entry in manifest['dependencies']:
        if installed_version(entry['name']) != entry['version']:
            wheel = [n for n, (i, _) in bundle['wheel_infos'].items() if i == entry]
            require(wheel, f"dependency {entry['name']}=={entry['version']} is missing and not bundled")
            pending.append(wheel[0])
    require(not (dependencies_installed and pending), 'dependency prerequisites are not installed')
    with closing(publisher(settings)) as p:
        status = journal_status(p)
        require(status['phase'] in ('COMMITTED', 'ROLLED_BACK', 'ABORTED') and not status['pending'],
                'publisher is not idle in a reusable terminal state')
        plan = p.plan({'manifest': manifest}, dependencies_installed=not pending)
        scope = p.scope({'manifest': manifest}, plan, bundle['staged'], modules)
    return {'status': status, 'pending_wheels': pending, 'scope': scope}


def review_text(bundle, prepared):
    manifest = bundle['manifest']
    lines = [
        'Schema 13 release authorization package',
        f"  release        {manifest['release_id']} (sequence {manifest['sequence']})",
        f"  commit         {manifest['commit']}",
        f"  predecessor    {json.dumps(manifest['predecessor'], sort_keys=True)} (verified current)",
        f"  inventory      {manifest['inventory_before'][:16]} -> {manifest['inventory_after'][:16]} (live match)",
        f"  restarts       {', '.join(prepared['scope'])} (proxy unaffected; scope recomputed)",
        f"  recovery       {manifest['recovery']['kind']}"
        + (f" of {json.dumps(manifest['recovery']['restores'], sort_keys=True)}"
           if manifest['recovery']['kind'] == 'restore' else ''),
        '  changes',
    ]
    for name, entry in sorted(manifest['files'].items()):
        action = 'add' if entry['before'] is None else 'remove' if entry['after'] is None else 'change'
        lines.append(f'    {action:6} {name}')
    for entry in manifest['dependencies']:
        state = 'install from bundle' if any(
            i == entry for n, (i, _) in bundle['wheel_infos'].items() if n in prepared['pending_wheels']) else 'installed'
        lines.append(f"  dependency     {entry['name']}=={entry['version']} ({state})")
    lines += [
        '  safeguards     ingress hold during restart, automatic pre-commit rollback, startup guard',
        f"  post-commit    restore with a later sequence to {json.dumps(manifest['predecessor'], sort_keys=True)}",
        f"  authorization  {bundle['package_sha256']}",
    ]
    return '\n'.join(lines)


def containers(image):
    output = run(['docker', 'ps', '--format', '{{.Image}} {{.Names}}'], timeout=20).decode()
    names = sorted(name for img, _, name in (x.partition(' ') for x in output.splitlines())
                   if re.search(r'(^|/)' + re.escape(image) + r'([:@]|$)', img))
    require(names, 'no monitored Nagios containers found')
    return names


def approve(settings, bundle_path, minutes, stdin=sys.stdin, stdout=sys.stdout, container_list=None):
    require(os.isatty(stdin.fileno()) and os.isatty(stdout.fileno()),
            'approval requires an interactive operator terminal')
    require(1 <= minutes * 60 <= MAX_WINDOW, 'window exceeds the maximum authorization length')
    options = settings.options()
    bundle = load_bundle(bundle_path)
    prepared = prepare(settings, bundle, dependencies_installed=False)
    names = container_list or containers(options['container_image'])
    now = int(time.time())
    print(review_text(bundle, prepared), file=stdout)
    print(f'  containers     {len(names)}: {" ".join(names)}', file=stdout)
    print(f'  window         {time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))} + {minutes} min',
          file=stdout)
    print('Type the first 12 characters of the authorization digest to approve: ', end='', file=stdout,
          flush=True)
    typed = stdin.readline().strip()
    require(len(typed) == 12 and bundle['package_sha256'].startswith(typed), 'approval not confirmed')
    approval = {
        'schema': FORMAT, 'approval_id': secrets.token_hex(16),
        'manifest_sha256': bundle['manifest_sha256'], 'package_sha256': bundle['package_sha256'],
        'wheels': bundle['wheels'], 'not_before': now, 'expires_at': now + minutes * 60,
        'manifest': bundle['manifest'],
        'validation': {'containers': names, 'health_timeout': 30, 'freshness_timeout': 180},
    }
    approval_document(approval, now)
    with closing(Tree(settings.layout.control, settings.layout.owner, private=True)) as control:
        control.write_json('approval.json', approval)
    print(f"approved {approval['approval_id']} until "
          f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(approval['expires_at']))}", file=stdout)
    return approval


def active_approval(settings, bundle):
    with closing(Tree(settings.layout.control, settings.layout.owner, private=True)) as control:
        approval = approval_document(decode(control.read('approval.json', MAX_DOCUMENT)[0]), int(time.time()))
    require(approval['manifest_sha256'] == bundle['manifest_sha256']
            and approval['package_sha256'] == bundle['package_sha256']
            and approval['wheels'] == bundle['wheels'], 'active approval does not bind this package')
    return approval


def install_wheels(settings, bundle, names):
    if not names:
        return
    with tempfile.TemporaryDirectory(prefix='nagios-release-') as private:
        requirement = Path(private) / 'wheels.requirement'
        requirement.write_text(''.join(
            f"{bundle['root'].resolve() / 'wheels' / n} --hash=sha256:{bundle['wheels'][n]}\n" for n in names))
        run([settings.python, '-I', '-B', '-m', 'pip', '--isolated', 'install', '--no-index', '--no-deps',
             '--only-binary=:all:', '--require-hashes', '--break-system-packages', '-r', str(requirement)],
            timeout=300)
    for name in names:
        info, _ = bundle['wheel_infos'][name]
        require(installed_version(info['name']) == info['version'], 'dependency installation not verified')


def place_upload(settings, approval, artifact):
    layout = settings.layout
    with closing(Tree(layout.inbox, layout.owner, upload=True)) as inbox:
        name = approval['approval_id'] + '.tar'
        existing = inbox.optional(name, limit=MAX_ARTIFACT, private=True, owner=layout.upload_owner)
        if existing is not None:
            require(existing[0] == artifact, 'a different upload already exists for this approval')
            return
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                     dir_fd=inbox.fd)
        try:
            os.fchown(fd, layout.upload_owner, layout.upload_owner)
            view = memoryview(artifact)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(inbox.fd)


def job_sample(settings):
    services = ManifestServices(settings.layout)
    dashboard = Path('/proc') / str(services._identities()['dashboard'][0])
    for thread in (dashboard / 'task').iterdir():
        try:
            require(not (thread / 'children').read_text().strip(), 'Dashboard has a running child process')
        except FileNotFoundError:
            continue
    for proc in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            argv = proc.read_bytes().split(b'\0')
        except OSError:
            continue
        if proc.parent.name == str(os.getpid()):
            continue
        names = {Path(os.fsdecode(part)).name for part in argv}
        require(not (names & JOBS), 'an administrative job is running')
        require(not (Path(os.fsdecode(argv[0])).name in ('docker', 'docker-buildx')
                     and any(arg in (b'build', b'buildx', b'buildkit') for arg in argv[1:])),
                'a Docker build is running')
    env = (dashboard / 'environ').read_bytes().split(b'\0')
    require(not any(part.partition(b'=')[0] == b'NAGIOS_TOPOLOGY_WRITABLE_SERVERS'
                    and part.partition(b'=')[2].strip(b', \t\r\n') for part in env),
            'Topology editing allowlist is active')


def attempt_dir(settings, approval_id):
    hex_string(approval_id, 32)
    return settings.ingress / approval_id


def ensure_private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(path)
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
            'ingress state directory must be private to root')


@contextmanager
def hold_lock(settings):
    ensure_private(settings.ingress)
    fd = os.open(settings.ingress / 'hold.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def remove_chains():
    for version in (4, 6):
        if chains(version):
            restore(REMOVE[version], version, True)
    for version in (4, 6):
        if chains(version):
            restore(REMOVE[version], version)
    require(not chains(4) and not chains(6), 'maintenance chains remain')


def remove_when_safe(settings, attempt=None, log=print):
    with closing(publisher(settings)) as p:
        try:
            lock = p.state.lock('publisher.lock')
            lock.__enter__()
        except Busy as exc:
            raise NotSafe('publisher is running') from exc
        try:
            status = journal_status(p)
            require(status['phase'] in SAFE_PHASES and not status['pending'],
                    f"publisher is not in a safe terminal state ({status['phase']})", NotSafe)
            require(guard_passes(settings), 'startup guard refuses the installed runtime', NotSafe)
            try:
                health()
            except (OSError, http.client.HTTPException, ReleaseError) as exc:
                raise NotSafe('loopback health check failed') from exc
            with hold_lock(settings):
                remove_chains()
                if attempt is not None and not (attempt / 'hold.removed').exists():
                    changed = [v for v in (4, 6) if (attempt / f'before-v{v}.rules').exists()
                               and ruleset(v) != (attempt / f'before-v{v}.rules').read_bytes().splitlines()]
                    write_private(attempt / 'hold.removed', {'time': time.time(), 'phase': status['phase'],
                                                             'unrelated_rule_changes': changed})
        finally:
            lock.__exit__(None, None, None)
    log(f"ingress hold removed; publisher {status['phase']}")
    return status


def evaluate(settings, attempt, log=print):
    if (attempt / 'hold.removed').exists():
        return 'removed'
    meta = read_json(attempt / 'meta.json')
    requested = (attempt / 'cleanup.request').exists()
    driver_gone = controller_absent(meta['driver'])
    expired = time.time() >= meta['deadline']
    if not (requested or driver_gone or expired):
        return 'held'
    remove_when_safe(settings, attempt, log)
    return 'removed'


def watchdog(settings, approval_id):
    attempt = attempt_dir(settings, approval_id)
    write_private(attempt / 'watchdog.ready', process_identity(os.getpid()), exclusive=True)
    while True:
        try:
            if evaluate(settings, attempt) == 'removed':
                return 0
        except Exception as exc:
            print(f'{int(time.time())} waiting for safe cleanup: {exc}', flush=True)
        time.sleep(settings.poll)


def watchdog_alive(attempt):
    try:
        identity = read_json(attempt / 'watchdog.ready')
    except (OSError, ReleaseError):
        return False
    return not controller_absent(identity)


def sweep(settings, log=print):
    if not settings.ingress.exists():
        return 0
    open_attempts = []
    for attempt in sorted(settings.ingress.iterdir()):
        if not attempt.is_dir() or (attempt / 'hold.removed').exists():
            continue
        open_attempts.append(attempt)
        if watchdog_alive(attempt):
            continue
        try:
            evaluate(settings, attempt, log)
        except Exception as exc:
            log(f'{attempt.name}: hold retained: {exc}')
    if not open_attempts and (chains(4) or chains(6)):
        try:
            remove_when_safe(settings, None, log)
        except Exception as exc:
            log(f'orphan hold retained: {exc}')
    return 0


def arm_watchdog(settings, attempt, approval_id):
    log = os.open(attempt / 'watchdog.log', os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        child = subprocess.Popen([settings.command, 'watchdog', approval_id], stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, close_fds=True, start_new_session=True)
    finally:
        os.close(log)
    for _ in range(100):
        require(child.poll() is None, 'watchdog failed before arming')
        if (attempt / 'watchdog.ready').exists():
            identity = read_json(attempt / 'watchdog.ready')
            require(identity['pid'] == child.pid and os.getsid(child.pid) == child.pid,
                    'watchdog is not independent of this session')
            return identity
        time.sleep(0.1)
    raise ReleaseError('watchdog did not report readiness')


def apply_hold(settings, attempt, options):
    with hold_lock(settings):
        require(not chains(4) and not chains(6), 'an ingress hold is already present')
        for version in (4, 6):
            write_private(attempt / f'before-v{version}.rules', b'\n'.join(ruleset(version)) + b'\n')
        write_private(attempt / 'hold.intent', {'time': time.time()}, exclusive=True)
        installed = []
        try:
            for version in (6, 4):
                restore(HOLD[version], version)
                installed.append(version)
                restore(REMOVE[version], version, True)
            health()
            require(rejected('127.0.0.1', options['probe_user']), 'non-root loopback was not held')
            require(rejected(options['lan_address']), 'direct Dashboard ingress was not held')
        except BaseException:
            for version in reversed(installed):
                restore(REMOVE[version], version)
            raise
        write_private(attempt / 'hold.applied', {'time': time.time()}, exclusive=True)


def hold_active(attempt):
    return ((attempt / 'hold.applied').exists() and not (attempt / 'hold.removed').exists()
            and bool(chains(4)) and bool(chains(6)))


def write_lease(settings, approval_id, expires_at):
    with closing(Tree(settings.layout.control, settings.layout.owner, private=True)) as control:
        control.write_json('maintenance.json', {'approval_id': approval_id, 'expires_at': expires_at,
                                                'drained': True, 'startup_guard_installed': True})


def run_publisher(settings):
    result = subprocess.run([settings.approved], capture_output=True, start_new_session=True)
    return result.returncode, (result.stdout + result.stderr).decode('utf-8', 'replace').strip()


def finish(settings, attempt, approval_id, timings, out):
    with closing(publisher(settings)) as p:
        status = journal_status(p)
    if status['phase'] not in SAFE_PHASES or status['pending']:
        out(f"publisher {status['phase']} ({status['reason']}): ingress hold retained for operator review")
        out(f'  inspect: {settings.command} status')
        return 2
    if status['phase'] == 'COMMITTED':
        require(guard_passes(settings), 'startup guard refuses the committed runtime')
        health()
    write_private(attempt / 'cleanup.request', {'time': time.time()})
    deadline = time.monotonic() + 120
    while not (attempt / 'hold.removed').exists():
        require(time.monotonic() < deadline, 'watchdog did not remove the hold; it will retry in background')
        time.sleep(0.5)
    timings['hold_removed'] = time.time()
    try:
        health(settings.options()['lan_address'])
        lan = 'LAN health passed'
    except (OSError, http.client.HTTPException, ReleaseError):
        lan = 'LAN health FAILED'
    with closing(Tree(settings.layout.inbox, settings.layout.owner, upload=True)) as inbox:
        try:
            os.unlink(approval_id + '.tar', dir_fd=inbox.fd)
        except FileNotFoundError:
            pass
    start = timings['started']
    out(f"publisher {status['phase']}; ingress reopened; {lan}")
    out('timings (s): ' + ', '.join(f'{k}={v - start:.1f}' for k, v in timings.items() if k != 'started'))
    if 'hold_applied' in timings:
        out(f"ingress held {timings['hold_removed'] - timings['hold_applied']:.1f}s")
    return 0 if status['phase'] == 'COMMITTED' else 1


def deploy(settings, bundle_path, out=print):
    timings = {'started': time.time()}
    options = settings.options()
    bundle = load_bundle(bundle_path)
    approval = active_approval(settings, bundle)
    approval_id = approval['approval_id']
    require(approval['expires_at'] - time.time() >= RESERVE,
            'less than 10 minutes remain in the authorized window; request a new approval')
    ensure_private(settings.ingress)
    attempt = attempt_dir(settings, approval_id)
    if attempt.exists():
        require((attempt / 'hold.removed').exists()
                and not (settings.layout.state / 'used' / f'{approval_id}.json').exists(),
                'this approval already has an active or consumed deployment attempt')
        attempt.rename(attempt.with_name(f'{approval_id}.{time.time_ns()}'))
    prepared = prepare(settings, bundle, dependencies_installed=False)
    require(guard_passes(settings), 'startup guard refuses the current runtime')
    install_wheels(settings, bundle, prepared['pending_wheels'])
    prepare(settings, bundle, dependencies_installed=True)
    place_upload(settings, approval, bundle['artifact'])
    health()
    require(not chains(4) and not chains(6), 'an ingress hold is already present')
    for version in (4, 6):
        restore(HOLD[version], version, True)
    job_sample(settings)
    timings['prepared'] = time.time()
    out(f"prepared {bundle['manifest']['release_id']}: restarts {', '.join(prepared['scope'])}")
    attempt.mkdir(mode=0o700)
    write_private(attempt / 'meta.json', {'approval_id': approval_id, 'deadline': approval['expires_at'],
                                          'driver': process_identity(os.getpid())}, exclusive=True)
    arm_watchdog(settings, attempt, approval_id)
    apply_hold(settings, attempt, options)
    timings['hold_applied'] = time.time()
    for index in range(3):
        job_sample(settings)
        if index < 2:
            time.sleep(3)
    require(hold_active(attempt) and time.time() < approval['expires_at'] - 60,
            'hold or window lost before publication')
    write_lease(settings, approval_id, approval['expires_at'])
    timings['drained'] = time.time()
    code, message = run_publisher(settings)
    timings['published'] = time.time()
    out(f'publisher exit {code}: {message}')
    return finish(settings, attempt, approval_id, timings, out)


def resume(settings, until, stdin=sys.stdin, stdout=sys.stdout):
    require(os.isatty(stdin.fileno()), 'resuming requires an interactive operator terminal')
    with closing(publisher(settings)) as p:
        status = journal_status(p)
        journal = p._journal() if status['schema'] == JOURNAL else None
    require(journal is not None and (status['phase'] not in SAFE_PHASES or status['pending']),
            'no interrupted schema 13 attempt to resume')
    expires_at = calendar.timegm(time.strptime(until, '%Y-%m-%dT%H:%M:%SZ'))
    require(time.time() + 60 < expires_at <= time.time() + MAX_WINDOW, 'invalid owner-authorized expiry')
    approval_id = journal['approval']['approval_id']
    attempt = attempt_dir(settings, approval_id)
    require(hold_active(attempt), 'resume requires the retained ingress hold')
    print(f"resume {journal['approval']['manifest']['release_id']} attempt {approval_id} "
          f"({status['phase']}) until {until}; type RESUME to confirm: ", end='', file=stdout, flush=True)
    require(stdin.readline().strip() == 'RESUME', 'resume not confirmed')
    meta = read_json(attempt / 'meta.json')
    meta.update(deadline=expires_at, driver=process_identity(os.getpid()))
    write_private(attempt / 'meta.json', meta)
    if not watchdog_alive(attempt):
        (attempt / 'watchdog.ready').unlink(missing_ok=True)
        arm_watchdog(settings, attempt, approval_id)
    write_lease(settings, approval_id, expires_at)
    timings = {'started': time.time()}
    code, message = run_publisher(settings)
    print(f'publisher exit {code}: {message}', file=stdout)
    return finish(settings, attempt, approval_id, timings, lambda x: print(x, file=stdout))


def state(settings):
    with closing(publisher(settings)) as p:
        identity, expected, dependencies = p.current_release()
        files, _ = p._inventory()
        require(expected is None or expected == inventory_digest(files), 'runtime inventory drift')
        records = []
        for saved in sorted((settings.layout.state / 'releases').glob('*.json')) if (
                settings.layout.state / 'releases').exists() else []:
            records.append(decode(saved.read_bytes()))
        last = p.state.optional('sequence.json', limit=1024)
        status = journal_status(p)
    if not any(r['identity'] == identity for r in records):
        records.append({'identity': identity, 'inventory': inventory_digest(files),
                        'dependencies': dependencies, 'approval_id': None, 'committed_at': None})
    return {'current': identity, 'inventory': files, 'inventory_sha256': inventory_digest(files),
            'dependencies': dependencies, 'records': records,
            'last_sequence': decode(last[0])['last'] if last else 0, 'journal': status}


def status_report(settings):
    with closing(publisher(settings)) as p:
        status = journal_status(p)
    attempts = []
    if settings.ingress.exists():
        for attempt in sorted(settings.ingress.iterdir()):
            if attempt.is_dir():
                attempts.append({'approval_id': attempt.name,
                                 'applied': (attempt / 'hold.applied').exists(),
                                 'removed': (attempt / 'hold.removed').exists(),
                                 'watchdog_alive': watchdog_alive(attempt)})
    return {'journal': status, 'hold_present': {'ipv4': bool(chains(4)), 'ipv6': bool(chains(6))},
            'attempts': attempts}


def main(argv=None, settings=None):
    parser = argparse.ArgumentParser(prog='nagios-release-operator')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('state')
    commands.add_parser('status')
    commands.add_parser('sweep')
    for name in ('review', 'deploy'):
        commands.add_parser(name).add_argument('bundle')
    item = commands.add_parser('approve')
    item.add_argument('bundle')
    item.add_argument('--minutes', type=int, default=60)
    commands.add_parser('watchdog').add_argument('approval_id')
    commands.add_parser('resume').add_argument('--until', required=True)
    commands.add_parser('release-hold')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        print('root is required', file=sys.stderr)
        return 77
    settings = settings or Settings()
    os.umask(0o077)
    try:
        if args.command == 'state':
            sys.stdout.write(json.dumps(state(settings), sort_keys=True, indent=1) + '\n')
            return 0
        if args.command == 'status':
            sys.stdout.write(json.dumps(status_report(settings), sort_keys=True, indent=1) + '\n')
            return 0
        if args.command == 'review':
            bundle = load_bundle(args.bundle)
            print(review_text(bundle, prepare(settings, bundle, dependencies_installed=False)))
            return 0
        if args.command == 'approve':
            approve(settings, args.bundle, args.minutes)
            return 0
        if args.command == 'deploy':
            return deploy(settings, args.bundle)
        if args.command == 'watchdog':
            return watchdog(settings, args.approval_id)
        if args.command == 'sweep':
            return sweep(settings)
        if args.command == 'resume':
            return resume(settings, args.until)
        if args.command == 'release-hold':
            open_attempts = [a for a in sorted(settings.ingress.iterdir()) if a.is_dir()
                             and not (a / 'hold.removed').exists()] if settings.ingress.exists() else []
            for attempt in open_attempts or [None]:
                remove_when_safe(settings, attempt)
            return 0
    except (ReleaseError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f'refused: {exc}', file=sys.stderr)
        return 1
    return 64


if __name__ == '__main__':
    raise SystemExit(main())
