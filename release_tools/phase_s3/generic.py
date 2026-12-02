import ast
from contextlib import closing
import hashlib
from importlib.metadata import PackageNotFoundError, packages_distributions, version
import io
import os
import posixpath
import re
import secrets
import stat
import subprocess
import sys
import tarfile
import time

from .cohorts import HISTORY_DECODER, HISTORY_SCHEMA
from .common import (
    Layout, ReleaseError, ServiceUncertain, Tree, canonical, check_directory, decode, digest, exact_keys,
    hex_string, integer, parts, verify_absolute_ancestors,
)
from .publisher import PHASES, START_BEFORE, START_TARGET, TERMINAL, Publisher
from .publisher import main as legacy_main
from .runtime import OpenRCServices, controller_ancestor, process_identity


FORMAT = 13
JOURNAL = 2
MANAGED_FILES = ('app.py', 'requirements.txt')
MANAGED_DIRS = ('blueprints', 'services', 'static', 'templates', 'utils')
SKIPPED_DIRS = ('__pycache__',)
CODE_DIRS = ('blueprints', 'services', 'utils')
STATIC_TYPES = ('css', 'gif', 'ico', 'jpeg', 'jpg', 'js', 'json', 'map', 'mp3', 'png', 'svg',
                'ttf', 'txt', 'wav', 'webp', 'woff', 'woff2')
PROTECTED = frozenset({
    'blueprints/intensive.py', 'services/intensive_db.py', 'static/css/intensive.css',
    'static/js/intensive.js', 'templates/intensive.html', 'services/async_proxy.py',
})
MODES = (0o644, 0o755)
MAX_MEMBER = 16 * 1024 * 1024
MAX_ARTIFACT = 64 * 1024 * 1024
MAX_DOCUMENT = 1024 * 1024
MAX_CHANGES = 512
MAX_INVENTORY_FILES = 4096
MAX_INVENTORY_BYTES = 256 * 1024 * 1024
MAX_WINDOW = 12 * 3600
MAX_DEPTH = 8
ENTRY_POINTS = {
    'dashboard': 'app.py',
    'collector': 'services/nagios_poller.py',
    'proxy': 'services/async_proxy.py',
}
MANAGED_SERVICES = ('dashboard', 'collector')
UNITS = {'dashboard': ('dashboard-nagios', 'app.py'),
         'collector': ('nagios-poller', 'services/nagios_poller.py')}
GUARD_HOOK = re.compile(r'start_pre\(\)\s*\{[^}]*/usr/local/sbin/nagios-release-startup-guard')
COMPONENT = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}')
INVENTORY_NAME = re.compile(r'[A-Za-z0-9_@+,=~][A-Za-z0-9_.@+,=~-]{0,127}')
RELEASE_ID = re.compile(r'[a-z0-9][a-z0-9.-]{2,63}')
DISTRIBUTION = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
VERSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9.+!-]{0,31}')
WHEEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,190}\.whl')


def normalized(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def managed(name):
    names = parts(name)
    if len(names) > MAX_DEPTH or any(COMPONENT.fullmatch(x) is None for x in names):
        return False
    if any(x in SKIPPED_DIRS for x in names):
        return False
    return name in MANAGED_FILES if len(names) == 1 else names[0] in MANAGED_DIRS


def writable(name):
    if not managed(name) or name in PROTECTED:
        return False
    names = name.split('/')
    if len(names) == 1:
        return True
    extension = names[-1].rsplit('.', 1)[-1].lower() if '.' in names[-1] else ''
    if names[0] in CODE_DIRS:
        return extension == 'py'
    if names[0] == 'templates':
        return extension == 'html'
    return extension in STATIC_TYPES


def inventory_digest(files):
    return digest(canonical(files))


def _fingerprint(value, nullable=True):
    if value is None:
        if nullable:
            return None
        raise ReleaseError('missing file fingerprint')
    exact_keys(value, {'sha256', 'size', 'mode', 'uid', 'gid'})
    hex_string(value['sha256'], 64)
    integer(value['size'], 0, MAX_MEMBER)
    if value['mode'] not in MODES or type(value['mode']) is not int:
        raise ReleaseError('unapproved file mode')
    if (value['uid'], value['gid']) != (0, 0) or type(value['uid']) is not int or type(value['gid']) is not int:
        raise ReleaseError('ownership changes are not supported')
    return value


def identity_document(value):
    if not isinstance(value, dict):
        raise ReleaseError('invalid release identity')
    if value.get('kind') == 'legacy':
        exact_keys(value, {'kind', 'schema', 'approval_id', 'artifact_sha256'})
        integer(value['schema'], 1, 12)
        hex_string(value['approval_id'], 32)
        hex_string(value['artifact_sha256'], 64)
    elif value.get('kind') == 'release':
        exact_keys(value, {'kind', 'release_id', 'sequence', 'manifest_sha256'})
        if not isinstance(value['release_id'], str) or RELEASE_ID.fullmatch(value['release_id']) is None:
            raise ReleaseError('invalid release identifier')
        integer(value['sequence'], 1, 2**31)
        hex_string(value['manifest_sha256'], 64)
    else:
        raise ReleaseError('invalid release identity')
    return value


def dependency_list(value):
    if not isinstance(value, list) or len(value) > 32:
        raise ReleaseError('invalid dependency prerequisites')
    seen = set()
    for entry in value:
        exact_keys(entry, {'name', 'version'})
        if (not isinstance(entry['name'], str) or DISTRIBUTION.fullmatch(entry['name']) is None
                or not isinstance(entry['version'], str) or VERSION.fullmatch(entry['version']) is None):
            raise ReleaseError('invalid dependency prerequisite')
        if normalized(entry['name']) in seen:
            raise ReleaseError('duplicate dependency prerequisite')
        seen.add(normalized(entry['name']))
    if value != sorted(value, key=lambda x: normalized(x['name'])):
        raise ReleaseError('dependency prerequisites must be sorted')
    return value


def manifest_document(value):
    exact_keys(value, {'format', 'release_id', 'sequence', 'commit', 'predecessor', 'artifact',
                       'inventory_before', 'inventory_after', 'files', 'added', 'removed',
                       'dependencies', 'services', 'recovery'})
    if value['format'] != FORMAT or type(value['format']) is not int:
        raise ReleaseError('unsupported manifest format')
    if not isinstance(value['release_id'], str) or RELEASE_ID.fullmatch(value['release_id']) is None:
        raise ReleaseError('invalid release identifier')
    integer(value['sequence'], 1, 2**31)
    hex_string(value['commit'], 40)
    predecessor = identity_document(value['predecessor'])
    if predecessor['kind'] == 'release' and value['sequence'] <= predecessor['sequence']:
        raise ReleaseError('release sequence must increase')
    exact_keys(value['artifact'], {'sha256', 'size'})
    hex_string(value['artifact']['sha256'], 64)
    integer(value['artifact']['size'], 1, MAX_ARTIFACT)
    hex_string(value['inventory_before'], 64)
    hex_string(value['inventory_after'], 64)
    files = value['files']
    if not isinstance(files, dict) or not 1 <= len(files) <= MAX_CHANGES:
        raise ReleaseError('invalid release file set')
    for name, entry in files.items():
        if not writable(name):
            raise ReleaseError('path is outside the approved runtime scope')
        exact_keys(entry, {'before', 'after'})
        before, after = _fingerprint(entry['before']), _fingerprint(entry['after'])
        if before is None and after is None or before == after:
            raise ReleaseError('release entry makes no change')
    if value['added'] != sorted(n for n, e in files.items() if e['before'] is None):
        raise ReleaseError('explicit additions do not match the file set')
    if value['removed'] != sorted(n for n, e in files.items() if e['after'] is None):
        raise ReleaseError('explicit removals do not match the file set')
    dependency_list(value['dependencies'])
    services = value['services']
    if (not isinstance(services, list) or not services or services != sorted(set(services))
            or any(x not in MANAGED_SERVICES for x in services)):
        raise ReleaseError('invalid service scope')
    recovery = value['recovery']
    if not isinstance(recovery, dict) or recovery.get('kind') not in ('forward', 'restore'):
        raise ReleaseError('invalid recovery information')
    if recovery['kind'] == 'forward':
        exact_keys(recovery, {'kind'})
    else:
        exact_keys(recovery, {'kind', 'restores', 'inventory_sha256'})
        identity_document(recovery['restores'])
        hex_string(recovery['inventory_sha256'], 64)
        if recovery['inventory_sha256'] != value['inventory_after']:
            raise ReleaseError('restore target does not match the resulting inventory')
    return value


def package_digest(manifest_sha256, artifact_sha256, wheels):
    return digest(canonical({'manifest_sha256': manifest_sha256, 'artifact_sha256': artifact_sha256,
                             'wheels': wheels}))


def wheel_map(value):
    if not isinstance(value, dict) or len(value) > 32:
        raise ReleaseError('invalid wheel set')
    for name, sha256 in value.items():
        if not isinstance(name, str) or WHEEL.fullmatch(name) is None:
            raise ReleaseError('invalid wheel name')
        hex_string(sha256, 64)
    return value


def approval_document(value, now=None):
    exact_keys(value, {'schema', 'approval_id', 'manifest_sha256', 'package_sha256', 'wheels',
                       'not_before', 'expires_at', 'manifest', 'validation'})
    if value['schema'] != FORMAT or type(value['schema']) is not int:
        raise ReleaseError('unsupported approval schema')
    hex_string(value['approval_id'], 32)
    hex_string(value['manifest_sha256'], 64)
    hex_string(value['package_sha256'], 64)
    wheel_map(value['wheels'])
    manifest = manifest_document(value['manifest'])
    if digest(canonical(manifest)) != value['manifest_sha256']:
        raise ReleaseError('approval is not bound to this manifest')
    if package_digest(value['manifest_sha256'], manifest['artifact']['sha256'],
                      value['wheels']) != value['package_sha256']:
        raise ReleaseError('approval is not bound to this release package')
    integer(value['not_before'], 0, 2**53)
    integer(value['expires_at'], value['not_before'] + 1, value['not_before'] + MAX_WINDOW)
    if now is not None and not value['not_before'] <= now < value['expires_at']:
        raise ReleaseError('approval is outside its execution window')
    validation = value['validation']
    exact_keys(validation, {'containers', 'health_timeout', 'freshness_timeout'})
    containers = validation['containers']
    if (not isinstance(containers, list) or not 1 <= len(containers) <= 128
            or any(not isinstance(x, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', x)
                   is None for x in containers) or len(set(containers)) != len(containers)):
        raise ReleaseError('invalid approved container inventory')
    integer(validation['health_timeout'], 1, 30)
    integer(validation['freshness_timeout'], 1, 180)
    return value


def release_identity(approval):
    manifest = approval['manifest']
    return {'kind': 'release', 'release_id': manifest['release_id'],
            'sequence': manifest['sequence'], 'manifest_sha256': approval['manifest_sha256']}


def _read_member(fd, name, owner, group):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    try:
        info = os.fstat(descriptor)
        mode = stat.S_IMODE(info.st_mode)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != owner
                or info.st_gid != group or mode not in MODES or info.st_size > MAX_MEMBER):
            raise ReleaseError('unexpected runtime file metadata')
        if os.listxattr(descriptor):
            raise ReleaseError('extended metadata requires operator review')
        hasher = hashlib.sha256()
        chunks = [] if name.endswith('.py') else None
        size = 0
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_MEMBER:
                raise ReleaseError('runtime file exceeded size limit')
            hasher.update(chunk)
            if chunks is not None:
                chunks.append(chunk)
        after = os.fstat(descriptor)
        if (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) or size != info.st_size:
            raise ReleaseError('runtime file changed during inventory')
        entry = {'sha256': hasher.hexdigest(), 'size': size, 'mode': mode, 'uid': 0, 'gid': 0}
        return entry, (b''.join(chunks) if chunks is not None else None)
    finally:
        os.close(descriptor)


def inventory(tree, owner, group):
    files, sources = {}, {}
    totals = [0]

    def add(name, entry, source):
        if len(files) >= MAX_INVENTORY_FILES:
            raise ReleaseError('runtime inventory exceeds bounded limits')
        totals[0] += entry['size']
        if totals[0] > MAX_INVENTORY_BYTES:
            raise ReleaseError('runtime inventory exceeds bounded limits')
        files[name] = entry
        if source is not None:
            sources[name] = source

    def walk(fd, prefix, depth):
        for leaf in sorted(os.listdir(fd)):
            name = prefix + '/' + leaf
            info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
            if INVENTORY_NAME.fullmatch(leaf) is None:
                raise ReleaseError('unsupported name in runtime inventory')
            if stat.S_ISDIR(info.st_mode):
                if leaf in SKIPPED_DIRS:
                    continue
                if depth >= MAX_DEPTH:
                    raise ReleaseError('unmanaged directory in runtime inventory')
                child = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                try:
                    check_directory(child, owner)
                    walk(child, name, depth + 1)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                add(name, *_read_member(fd, leaf, owner, group))
            else:
                raise ReleaseError('unmanaged file type or name in runtime inventory')

    for name in MANAGED_FILES:
        try:
            add(name, *_read_member(tree.fd, name, owner, group))
        except FileNotFoundError:
            pass
    for top in MANAGED_DIRS:
        try:
            fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=tree.fd)
        except FileNotFoundError:
            continue
        try:
            check_directory(fd, owner)
            walk(fd, top, 1)
        finally:
            os.close(fd)
    return files, sources


def apply_changes(files, manifest):
    result = dict(files)
    for name, entry in manifest['files'].items():
        if result.get(name) != entry['before']:
            raise ReleaseError('runtime file differs from its expected-before fingerprint')
        if entry['after'] is None:
            del result[name]
        else:
            result[name] = entry['after']
    return result


def _local(name, sources):
    base = name.replace('.', '/')
    return [path for path in (base + '.py', base + '/__init__.py') if path in sources]


def _parse(path, source, cache):
    key = (path, digest(source))
    if key not in cache:
        try:
            cache[key] = ast.parse(source, filename=path)
        except (SyntaxError, ValueError) as exc:
            raise ReleaseError('runtime module cannot be analysed') from exc
    return cache[key]


def closure(sources, entry, cache=None):
    cache = {} if cache is None else cache
    seen, external, stack = set(), set(), [entry]
    script_dir = posixpath.dirname(entry).replace('/', '.')
    while stack:
        path = stack.pop()
        if path in seen or path not in sources:
            continue
        seen.add(path)
        tree = _parse(path, sources[path], cache)
        package = posixpath.dirname(path).replace('/', '.')
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base = package.split('.') if package else []
                    base = base[:len(base) - node.level + 1] if node.level > 1 else base
                    module = '.'.join(base + ([node.module] if node.module else []))
                else:
                    module = node.module or ''
                names = [module] + [module + '.' + a.name for a in node.names if a.name != '*']
            elif (isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute))
                  and getattr(node.func, 'id', getattr(node.func, 'attr', '')) in ('import_module', '__import__')):
                raise ReleaseError('dynamic imports prevent dependency mapping')
            else:
                continue
            for name in names:
                pieces = [x for x in name.split('.') if x]
                found = False
                for prefix in ([], [script_dir] if script_dir else None):
                    if prefix is None:
                        continue
                    for index in range(1, len(pieces) + 1):
                        hits = _local('.'.join(prefix + pieces[:index]), sources)
                        if hits:
                            found = True
                            stack.extend(hits)
                if not found and pieces:
                    external.add(pieces[0])
    return seen, external


def distribution_modules(name):
    wanted = normalized(name)
    modules = {module for module, distributions in packages_distributions().items()
               if any(normalized(d) == wanted for d in distributions)}
    if not modules:
        raise ReleaseError('dependency import names cannot be determined')
    return modules


def required_services(changed, before_sources, after_sources, changed_dependencies,
                      modules=distribution_modules):
    dependency_modules = {name: modules(name) for name in changed_dependencies}
    affected, cache = set(), {}
    for service, entry in ENTRY_POINTS.items():
        local, external = set(), set()
        for sources in (before_sources, after_sources):
            found, imported = closure(sources, entry, cache)
            local |= found
            external |= imported
        if set(changed) & local or any(m & external for m in dependency_modules.values()):
            affected.add(service)
    if any(name.startswith(('templates/', 'static/')) for name in changed):
        affected.add('dashboard')
    if 'proxy' in affected:
        raise ReleaseError('release affects the unmanaged proxy service')
    return sorted(affected) or ['dashboard']


def artifact_members(data, manifest):
    if len(data) != manifest['artifact']['size'] or digest(data) != manifest['artifact']['sha256']:
        raise ReleaseError('artifact integrity mismatch')
    expected = {name: entry['after'] for name, entry in manifest['files'].items() if entry['after']}
    files = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:', format=tarfile.USTAR_FORMAT) as archive:
            for member in archive:
                target = expected.get(member.name)
                if (target is None or member.name in files or member.type != tarfile.REGTYPE
                        or member.size != target['size'] or member.pax_headers
                        or (member.uid, member.gid, member.mode) != (0, 0, target['mode'])):
                    raise ReleaseError('invalid archive member')
                handle = archive.extractfile(member)
                if handle is None:
                    raise ReleaseError('unreadable archive member')
                with handle:
                    content = handle.read(MAX_MEMBER + 1)
                if digest(content) != target['sha256'] or len(content) != target['size']:
                    raise ReleaseError('member integrity mismatch')
                if member.name.endswith('.py'):
                    ast.parse(content, filename=member.name)
                files[member.name] = content
    except (tarfile.TarError, SyntaxError, UnicodeError, ValueError) as exc:
        raise ReleaseError('invalid artifact format or Python syntax') from exc
    if set(files) != set(expected):
        raise ReleaseError('incomplete artifact')
    return files


def legacy_dependencies(identity):
    if identity['kind'] == 'legacy' and identity['schema'] == HISTORY_SCHEMA:
        return [{'name': 'orjson', 'version': HISTORY_DECODER}]
    return []


def installed_dependencies(dependencies):
    for entry in dependencies:
        try:
            installed = version(entry['name'])
        except PackageNotFoundError as exc:
            raise ReleaseError('dependency prerequisite is missing') from exc
        if installed != entry['version']:
            raise ReleaseError('dependency prerequisite version differs')


class ManifestServices(OpenRCServices):
    def __init__(self, layout):
        super().__init__(layout)
        self.scope = ('dashboard',)

    def _units(self):
        return [UNITS[name][0] for name in MANAGED_SERVICES if name in self.scope]

    def _managed_scripts(self):
        return {UNITS[name][0]: UNITS[name][1] for name in MANAGED_SERVICES if name in self.scope}

    def _command(self, action, spawned=lambda identity: None):
        if action not in ('stop', 'start'):
            raise ReleaseError('unsupported service operation')
        units = self._units()
        steps = units if action == 'stop' else list(reversed(units))
        if len(steps) == 1:
            executable = '/sbin/rc-service'
            arguments = [executable, steps[0], action]
        else:
            executable = '/bin/sh'
            arguments = [executable, '-c',
                         ' && '.join(f'/sbin/rc-service {unit} {action}' for unit in steps) + ' && :']
        launcher = ('import os,sys; fd=int(sys.argv[1]); permit=os.read(fd,1); os.close(fd); '
                    "sys.exit(125) if permit != b'1' else None; "
                    "os.execve(sys.argv[2],sys.argv[3:],"
                    "{'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LC_ALL':'C'})")
        read_gate, write_gate = os.pipe2(os.O_CLOEXEC)
        process = None
        try:
            process = subprocess.Popen(
                ['/usr/bin/python3', '-I', '-B', '-c', launcher, str(read_gate), executable, *arguments],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(read_gate,), start_new_session=True,
                env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'},
            )
            self.controller = process
            spawned(process_identity(process.pid))
            os.write(write_gate, b'1')
            try:
                returncode = process.wait(timeout=30)
            except subprocess.TimeoutExpired as exc:
                raise ServiceUncertain('service control deadline exceeded') from exc
            if returncode:
                raise ServiceUncertain('controller failed; descendants may remain')
        finally:
            os.close(read_gate)
            os.close(write_gate)
            if process is not None and process.poll() is not None:
                process.wait()

    def _settled_stopped(self):
        for _ in range(3):
            time.sleep(1)
            if not self.stopped():
                return False
        return True

    def _reset(self):
        for unit in self._units():
            subprocess.run(['/sbin/rc-service', unit, 'zap'], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True,
                           env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'})

    def perform(self, action, spawned, completed):
        if action == 'start':
            if not self.stopped():
                completed()
                raise ReleaseError('unexpected managed process already running')
            try:
                self._reset()
            except (OSError, subprocess.SubprocessError) as exc:
                completed()
                raise ReleaseError('service state could not be reset') from exc
        try:
            self._command(action, spawned)
        except ServiceUncertain:
            controller = getattr(self, 'controller', None)
            if (action != 'start' or controller is None or controller.poll() is None
                    or not self._settled_stopped()):
                raise
            completed()
            raise ReleaseError('services failed to start')
        if action == 'stop' and not self.stopped():
            raise ServiceUncertain('service state does not match completed controller')
        if action == 'start' and not self.running():
            if self._settled_stopped():
                completed()
                raise ReleaseError('services exited during startup')
            raise ServiceUncertain('service state does not match completed controller')
        completed()

    def preflight(self, approval):
        with closing(Tree('/etc/init.d', self.layout.owner)) as units:
            for unit in self._units():
                content, _ = units.read(unit, limit=16384, private=False)
                if GUARD_HOOK.search(content.decode('utf-8', 'replace')) is None:
                    raise ReleaseError('startup guard hook is missing from a restarted unit')
        identities = self._identities()
        sensitive = self._sensitive_metadata()
        initial = self._snapshot(approval['validation']['containers'])
        current = self._advance(approval, initial)
        if identities != self._identities():
            raise ReleaseError('service identity changed during preflight')
        return {'identities': identities, 'snapshots': current, 'sensitive': sensitive}

    def validate(self, approval, baseline, rollback=False):
        self._availability(approval['validation']['health_timeout'])
        identities = self._identities()
        if identities['proxy'] != baseline['identities']['proxy']:
            raise ReleaseError('proxy identity changed')
        for name in MANAGED_SERVICES:
            restarted = identities[name] != baseline['identities'][name]
            if restarted != (name in self.scope):
                raise ReleaseError('service restart scope was not respected')
        if 'collector' in self.scope or not rollback:
            self._advance(approval, baseline['snapshots'])
        if identities != self._identities():
            raise ReleaseError('service identity changed during validation')
        sensitive = self._sensitive_metadata()
        protected = lambda records: {name: value for name, value in records.items()
                                     if name == 'secret_key' or name.startswith('nagios_creds_')}
        if protected(sensitive) != protected(baseline['sensitive']):
            raise ReleaseError('credential metadata changed during maintenance')


class ManifestPublisher(Publisher):
    def _metadata(self, entry):
        return {'uid': self.layout.owner, 'gid': self.layout.group, 'mode': entry['mode']}

    def _inventory(self):
        return inventory(self.app, self.layout.owner, self.layout.group)

    def _document(self, tree, name):
        return decode(tree.read(name, MAX_DOCUMENT)[0])

    def _raw_journal(self):
        saved = self.state.optional('current.json', limit=MAX_DOCUMENT)
        return None if saved is None else decode(saved[0])

    def _journal(self):
        value = self._raw_journal()
        if value is None or value.get('schema') != JOURNAL:
            return None
        exact_keys(value, {'schema', 'phase', 'approval', 'backups', 'baseline', 'reason', 'scope'})
        if not isinstance(value['phase'], str) or value['phase'] not in PHASES:
            raise ReleaseError('unrecognized journal')
        approval_document(value['approval'])
        manifest = value['approval']['manifest']
        exact_keys(value['backups'], set(manifest['files']))
        if (not isinstance(value['baseline'], dict) or not isinstance(value['reason'], str)
                or value['scope'] != manifest['services']):
            raise ReleaseError('invalid recovery journal')
        for name, metadata in value['backups'].items():
            before = manifest['files'][name]['before']
            if metadata is None:
                if before is not None:
                    raise ReleaseError('missing recovery metadata')
                continue
            exact_keys(metadata, {'uid', 'gid', 'mode', 'atime_ns', 'mtime_ns'})
            if before is None or any(type(x) is not int for x in metadata.values()):
                raise ReleaseError('invalid recovery metadata')
            if (metadata['uid'], metadata['gid'], metadata['mode']) != (
                    self.layout.owner, self.layout.group, before['mode']):
                raise ReleaseError('unapproved recovery metadata')
        return value

    def _save(self, journal, phase, reason=''):
        journal['phase'] = phase
        journal['reason'] = reason
        self.state.write_json('current.json', journal)
        approval = journal['approval']
        event = str(time.time_ns()) + '-' + secrets.token_hex(8) + '.json'
        self.state.write_json('events/' + approval['approval_id'] + '/' + event, {
            'approval_id': approval['approval_id'], 'release_id': approval['manifest']['release_id'],
            'sequence': approval['manifest']['sequence'], 'phase': phase, 'reason': reason,
            'time': int(self.clock()),
        }, exclusive=True)

    def _record_name(self, identity):
        if identity['kind'] == 'legacy':
            return 'releases/legacy-' + identity['approval_id'] + '.json'
        return 'releases/%010d.json' % identity['sequence']

    def _record(self, identity):
        saved = self.state.optional(self._record_name(identity), limit=MAX_DOCUMENT)
        if saved is None:
            return None
        record = decode(saved[0])
        exact_keys(record, {'identity', 'inventory', 'dependencies', 'approval_id', 'committed_at'})
        if record['identity'] != identity:
            raise ReleaseError('release record does not match its identity')
        hex_string(record['inventory'], 64)
        dependency_list(record['dependencies'])
        return record

    def _write_record(self, identity, inventory_sha256, dependencies, approval_id):
        name = self._record_name(identity)
        if self.state.optional(name, limit=MAX_DOCUMENT) is not None:
            return
        self.state.write_json(name, {'identity': identity, 'inventory': inventory_sha256,
                                     'dependencies': dependencies, 'approval_id': approval_id,
                                     'committed_at': int(self.clock())}, exclusive=True)

    def current_release(self):
        raw = self._raw_journal()
        if raw is None:
            raise ReleaseError('schema 13 requires a committed predecessor release')
        if raw.get('schema') == JOURNAL:
            journal = self._journal()
            manifest = journal['approval']['manifest']
            if journal['phase'] == 'COMMITTED':
                identity = release_identity(journal['approval'])
                return identity, manifest['inventory_after'], manifest['dependencies']
            if journal['phase'] in ('ROLLED_BACK', 'ABORTED'):
                record = self._record(manifest['predecessor'])
                dependencies = record['dependencies'] if record else []
                return manifest['predecessor'], manifest['inventory_before'], dependencies
            raise ReleaseError('the current release attempt is not in a reusable terminal state')
        legacy = Publisher._journal(self)
        if legacy['phase'] != 'COMMITTED' or self._pending_operation():
            raise ReleaseError('schema 13 requires a committed legacy predecessor')
        Publisher._matches(self, legacy['approval'], True)
        approval = legacy['approval']
        identity = {'kind': 'legacy', 'schema': approval['schema'],
                    'approval_id': approval['approval_id'], 'artifact_sha256': approval['artifact_sha256']}
        record = self._record(identity)
        return identity, (record['inventory'] if record else None), (
            record['dependencies'] if record else legacy_dependencies(identity))

    def _sources(self, files, sources, staged=None):
        result = {name: data for name, data in sources.items() if name in files}
        for name, data in (staged or {}).items():
            if name.endswith('.py'):
                result[name] = data
        return result

    def plan(self, approval, dependencies_installed=True):
        manifest = approval['manifest']
        predecessor, expected, dependencies = self.current_release()
        if manifest['predecessor'] != predecessor:
            raise ReleaseError('release predecessor does not match the current release')
        state = self.state.optional('sequence.json', limit=1024)
        if state is not None:
            last = decode(state[0])
            exact_keys(last, {'last'})
            if manifest['sequence'] <= last['last']:
                raise ReleaseError('release sequence was already used')
        if manifest['recovery']['kind'] == 'restore':
            record = self._record(manifest['recovery']['restores'])
            if record is None or record['inventory'] != manifest['recovery']['inventory_sha256']:
                raise ReleaseError('restore target is not a recorded approved runtime')
            wanted = {normalized(x['name']): x['version'] for x in manifest['dependencies']}
            if any(wanted.get(normalized(x['name'])) != x['version'] for x in record['dependencies']):
                raise ReleaseError('restore does not carry the dependencies of its target runtime')
        if dependencies_installed:
            installed_dependencies(manifest['dependencies'])
        files, sources = self._inventory()
        current = inventory_digest(files)
        if current != manifest['inventory_before'] or (expected is not None and expected != current):
            raise ReleaseError('runtime inventory drift')
        after = apply_changes(files, manifest)
        if inventory_digest(after) != manifest['inventory_after']:
            raise ReleaseError('expected-after inventory mismatch')
        previous = {normalized(x['name']): x['version'] for x in dependencies}
        changed_dependencies = [x['name'] for x in manifest['dependencies']
                                if previous.get(normalized(x['name'])) != x['version']]
        return {'files': files, 'sources': sources, 'after': after,
                'changed_dependencies': changed_dependencies}

    def scope(self, approval, plan, staged, modules=distribution_modules):
        manifest = approval['manifest']
        before = self._sources(plan['files'], plan['sources'])
        after = {name: data for name, data in before.items() if name in plan['after']}
        after.update({name: data for name, data in staged.items() if name.endswith('.py')})
        scope = required_services(list(manifest['files']), before, after, plan['changed_dependencies'], modules)
        if scope != manifest['services']:
            raise ReleaseError('declared service scope differs from runtime dependencies')
        return scope

    def _verify_inventory(self, expected):
        files, _ = self._inventory()
        if inventory_digest(files) != expected:
            raise ReleaseError('runtime inventory does not match the journal')

    def _backup(self, approval):
        manifest = approval['manifest']
        metadata = {}
        try:
            for name, entry in sorted(manifest['files'].items()):
                if entry['before'] is None:
                    if self.app.optional(name, limit=MAX_MEMBER, private=False) is not None:
                        raise ReleaseError('unexpected file at an added path')
                    metadata[name] = None
                    continue
                data, stored = self.app.read(name, limit=MAX_MEMBER, private=False)
                if {'sha256': digest(data), 'size': len(data)} != {
                        k: entry['before'][k] for k in ('sha256', 'size')}:
                    raise ReleaseError('runtime file differs from its expected-before fingerprint')
                metadata[name] = stored
                backup = 'backups/' + approval['approval_id'] + '/' + name
                existing = self.state.optional(backup, limit=MAX_MEMBER)
                if existing is None:
                    self.state.write(backup, data, exclusive=True)
                elif existing[0] != data:
                    raise ReleaseError('existing backup does not match production')
                readback, info = self.state.read(backup, limit=MAX_MEMBER)
                if (readback != data or info['uid'] != self.layout.owner
                        or info['gid'] != self.layout.group or info['mode'] != 0o600):
                    raise ReleaseError('pre-interruption backup verification failed')
            self._verify_inventory(manifest['inventory_before'])
        except (ReleaseError, OSError):
            event = 'events/' + approval['approval_id'] + '/backup-' + secrets.token_hex(16) + '.json'
            self.state.write_json(event, {'approval_id': approval['approval_id'],
                                         'reason': 'backup_verification_failed'}, exclusive=True)
            raise
        return metadata

    def _target_ok(self, approval):
        installed_dependencies(approval['manifest']['dependencies'])
        self._verify_inventory(approval['manifest']['inventory_after'])

    def _verify_recovery(self, journal):
        approval = journal['approval']
        files = {}
        for name, entry in approval['manifest']['files'].items():
            current = self.app.optional(name, limit=MAX_MEMBER, private=False)
            actual = None if current is None else {'sha256': digest(current[0]), 'size': len(current[0])}
            known = [None if x is None else {'sha256': x['sha256'], 'size': x['size']}
                     for x in (entry['before'], entry['after'])]
            if actual not in known:
                raise ReleaseError('unrecognized production changes prevent recovery')
            if entry['before'] is not None:
                data, _ = self.state.read('backups/' + approval['approval_id'] + '/' + name, limit=MAX_MEMBER)
                if {'sha256': digest(data), 'size': len(data)} != known[0]:
                    raise ReleaseError('recovery backup integrity mismatch')
                files[name] = data
        return files

    def _rollback(self, journal):
        try:
            self._reconcile_operation(journal)
            files = self._verify_recovery(journal)
            self._save(journal, 'ROLLBACK_STOPPING', 'release_failed')
            if not self.services.stopped():
                self._operate(journal, 'stop')
            if not self.services.stopped():
                raise ReleaseError('services did not stop for recovery')
            self._save(journal, 'ROLLING_BACK', 'release_failed')
            for name, entry in sorted(journal['approval']['manifest']['files'].items()):
                self._verify_recovery(journal)
                if name in files:
                    self.app.write(name, files[name], journal['backups'][name])
                elif self.app.optional(name, limit=MAX_MEMBER, private=False) is not None:
                    self.app.remove_verified(name, entry['after']['sha256'], limit=MAX_MEMBER)
            self._verify_inventory(journal['approval']['manifest']['inventory_before'])
            self._save(journal, 'ROLLBACK_READY', 'release_failed')
            self._operate(journal, 'start')
            self.services.validate(journal['approval'], journal['baseline'], rollback=True)
            self._save(journal, 'ROLLED_BACK', 'release_failed')
        except Exception as exc:
            if isinstance(exc, ServiceUncertain) or self._pending_operation():
                self._save(journal, 'MANUAL_INTERVENTION', 'service_operation_unresolved')
                raise ReleaseError('service control uncertain; operator intervention required') from exc
            self._save(journal, 'MANUAL_INTERVENTION', 'recovery_failed')
            raise ReleaseError('automatic recovery failed; operator intervention required') from exc

    def _recover(self, journal):
        self.services.scope = tuple(journal['scope'])
        self._maintenance(journal['approval'])
        self._reconcile_operation(journal)
        if self._operation() is None and journal['phase'] in (
                'STOPPING', 'INSTALLED', 'ROLLBACK_STOPPING', 'ROLLBACK_READY'):
            self._save(journal, 'MANUAL_INTERVENTION', 'controller_untracked')
            raise ServiceUncertain('controller state requires operator intervention')
        if journal['phase'] in ('READY', 'STOPPING') and self.services.running():
            self._verify_inventory(journal['approval']['manifest']['inventory_before'])
            self._save(journal, 'ABORTED', 'interrupted_before_install')
            raise ReleaseError('interrupted attempt consumed; baseline remains installed')
        self._rollback(journal)
        raise ReleaseError('interrupted attempt rolled back; new approval required')

    def publish(self):
        with self.state.lock('publisher.lock'):
            journal = self._journal()
            if journal and (journal['phase'] not in TERMINAL or self._pending_operation()
                            or (journal['phase'] == 'MANUAL_INTERVENTION'
                                and journal['reason'] == 'service_operation_unresolved')):
                return self._recover(journal)
            approval = approval_document(self._document(self.control, 'approval.json'), self.clock())
            used = self.state.optional('used/' + approval['approval_id'] + '.json', limit=1024)
            if used:
                if journal and journal['approval'] == approval and journal['phase'] == 'COMMITTED':
                    self._target_ok(approval)
                    return 'already-current'
                raise ReleaseError('approval consumed; independent reapproval required')
            if journal and journal['phase'] == 'MANUAL_INTERVENTION':
                raise ReleaseError('operator must resolve the prior failed recovery')
            self._maintenance(approval)
            plan = self.plan(approval)
            manifest = approval['manifest']
            artifact, _ = self.inbox.read(approval['approval_id'] + '.tar', MAX_ARTIFACT,
                                          private=True, owner=self.layout.upload_owner)
            staged_files = artifact_members(artifact, manifest)
            scope = self.scope(approval, plan, staged_files)
            self.services.scope = tuple(scope)
            for name, data in staged_files.items():
                staged = 'staged/' + approval['approval_id'] + '/' + name
                existing = self.state.optional(staged, limit=MAX_MEMBER)
                if existing is None:
                    self.state.write(staged, data, exclusive=True)
                elif existing[0] != data:
                    raise ReleaseError('verified staging is inconsistent')
            with self.locks.lock('.publisher-probe.lock'):
                self.services.lock_probe(self.layout.locks / '.publisher-probe.lock')
            baseline = self.services.preflight(approval)
            self._maintenance(approval)
            backups = self._backup(approval)
            if approval_document(self._document(self.control, 'approval.json'), self.clock()) != approval:
                raise ReleaseError('approval changed during preparation')
            self._maintenance(approval)
            journal = {'schema': JOURNAL, 'phase': 'READY', 'approval': approval, 'backups': backups,
                       'baseline': baseline, 'reason': '', 'scope': scope}
            self.state.write_json('used/' + approval['approval_id'] + '.json',
                                  {'release_id': manifest['release_id'], 'sequence': manifest['sequence']},
                                  exclusive=True)
            self.state.write_json('sequence.json', {'last': manifest['sequence']})
            self._save(journal, 'READY')
            try:
                self._save(journal, 'STOPPING')
                self._operate(journal, 'stop')
                if not self.services.stopped():
                    raise ReleaseError('services did not stop')
                self._save(journal, 'STOPPED')
                self._verify_inventory(manifest['inventory_before'])
                self._save(journal, 'INSTALLING')
                for name, entry in sorted(manifest['files'].items()):
                    if entry['after'] is None:
                        self.app.remove_verified(name, entry['before']['sha256'], limit=MAX_MEMBER)
                        continue
                    staged, _ = self.state.read('staged/' + approval['approval_id'] + '/' + name,
                                                limit=MAX_MEMBER)
                    if digest(staged) != entry['after']['sha256']:
                        raise ReleaseError('staged content changed')
                    self.app.write(name, staged, self._metadata(entry['after']))
                self._target_ok(approval)
                self._save(journal, 'INSTALLED')
                self._operate(journal, 'start')
                self._save(journal, 'VERIFYING')
                self.services.validate(approval, baseline)
                predecessor = manifest['predecessor']
                if self._record(predecessor) is None:
                    self._write_record(predecessor, manifest['inventory_before'],
                                       legacy_dependencies(predecessor), approval['approval_id'])
                self._write_record(release_identity(approval), manifest['inventory_after'],
                                   manifest['dependencies'], approval['approval_id'])
                self._save(journal, 'COMMITTED')
                return 'committed'
            except Exception as exc:
                if isinstance(exc, ServiceUncertain) or self._pending_operation():
                    self._save(journal, 'MANUAL_INTERVENTION', 'service_operation_unresolved')
                    raise ReleaseError('service control uncertain; operator review required') from exc
                if journal['phase'] == 'STOPPING' and not self.services.stopped():
                    self._save(journal, 'MANUAL_INTERVENTION', 'stop_failed')
                    raise ReleaseError('stop failed; code unchanged; operator review required') from exc
                self._rollback(journal)
                raise ReleaseError('release failed and was rolled back') from exc

    def startup_allowed(self):
        try:
            journal = self._journal()
            if journal is None:
                return False
            operation = self._operation()
            if operation and operation['status'] in ('intent', 'running'):
                if (operation['action'] != 'start'
                        or operation['approval_id'] != journal['approval']['approval_id']
                        or not controller_ancestor(operation['controller'])):
                    return False
            manifest = journal['approval']['manifest']
            if journal['phase'] in START_TARGET:
                self._target_ok(journal['approval'])
            elif journal['phase'] in START_BEFORE:
                self._verify_inventory(manifest['inventory_before'])
            else:
                return False
            return True
        except (ReleaseError, OSError):
            return False


def _pending(state):
    saved = state.optional('service-operation.json')
    if saved is None:
        return False
    try:
        return decode(saved[0]).get('status') in ('intent', 'running')
    except ReleaseError:
        return True


def generic_selected(layout, guard=False):
    with closing(Tree(layout.state, layout.owner, private=True)) as state:
        saved = state.optional('current.json', limit=MAX_DOCUMENT)
        journal = None if saved is None else decode(saved[0])
        if journal is not None and journal.get('schema') == JOURNAL:
            return True
        if guard:
            return False
        if journal is not None and (journal.get('phase') not in TERMINAL or _pending(state)):
            return False
    with closing(Tree(layout.control, layout.owner, private=True)) as control:
        try:
            approval = decode(control.read('approval.json', MAX_DOCUMENT)[0])
        except (FileNotFoundError, ReleaseError):
            return False
    return isinstance(approval, dict) and approval.get('schema') == FORMAT


def main(argv=None, guard=False):
    arguments = sys.argv[1:] if argv is None else argv
    if arguments:
        print('arguments are not accepted', file=sys.stderr)
        return 64
    if os.geteuid() != 0:
        print('an independently authorized root entry point is required', file=sys.stderr)
        return 77
    publisher = None
    try:
        layout = Layout.production()
        for path in (layout.app, layout.control, layout.state, layout.locks):
            verify_absolute_ancestors(path)
        verify_absolute_ancestors(layout.inbox, upload_leaf=True)
        if not generic_selected(layout, guard):
            return legacy_main(arguments, guard)
        publisher = ManifestPublisher(layout, ManifestServices(layout))
        if guard:
            return 0 if publisher.startup_allowed() else 1
        print(publisher.publish())
        return 0
    except Exception:
        print('release refused or failed; authorized operator must inspect protected state', file=sys.stderr)
        return 1
    finally:
        if publisher:
            publisher.close()
