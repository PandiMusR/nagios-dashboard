import argparse
import ast
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import zipfile

from .builder import git
from .common import ReleaseError, canonical, decode, digest, hex_string
from .generic import (
    FORMAT, MAX_MEMBER, apply_changes, dependency_list, distribution_modules, identity_document,
    inventory_digest, managed, manifest_document, normalized, package_digest, required_services,
    writable,
)


def fingerprint(data, mode):
    return {'sha256': digest(data), 'size': len(data), 'mode': mode, 'uid': 0, 'gid': 0}


def wheel_info(path):
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        metadata = [n for n in names if n.count('/') == 1 and n.endswith('.dist-info/METADATA')]
        if len(metadata) != 1:
            raise ReleaseError('wheel metadata is ambiguous')
        fields = {}
        for line in archive.read(metadata[0]).decode('utf-8').splitlines():
            if not line.strip():
                break
            key, _, value = line.partition(':')
            fields.setdefault(key.strip(), value.strip())
        modules = set()
        for name in names:
            top = name.split('/', 1)[0]
            if top.endswith(('.dist-info', '.data')):
                continue
            modules.add(top[:-3] if top.endswith('.py') else top)
    if not fields.get('Name') or not fields.get('Version'):
        raise ReleaseError('wheel metadata lacks name or version')
    return {'name': fields['Name'], 'version': fields['Version']}, modules


def deterministic_tar(files, epoch):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w', format=tarfile.USTAR_FORMAT) as archive:
        for name in sorted(files):
            data, mode = files[name]
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mtime = epoch
            member.mode = mode
            member.uid = member.gid = 0
            member.uname = member.gname = ''
            archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


def state_document(value):
    for key in ('current', 'inventory', 'dependencies', 'records', 'last_sequence'):
        if key not in value:
            raise ReleaseError('incomplete Production state snapshot')
    identity_document(value['current'])
    dependency_list(value['dependencies'])
    return value


def assemble(state, changes, *, release_id, sequence, commit, epoch, before_sources, after_sources,
             dependencies=(), wheel_modules=None, restore=None):
    state = state_document(state)
    inventory = state['inventory']
    files, contents = {}, {}
    for name, change in sorted(changes.items()):
        if not writable(name):
            raise ReleaseError(f'{name}: path is outside the approved runtime scope')
        before = inventory.get(name)
        after = None if change is None else fingerprint(*change)
        if before == after:
            continue
        if after is not None and after['size'] > MAX_MEMBER:
            raise ReleaseError(f'{name}: file exceeds size limit')
        if name.endswith('.py') and change is not None:
            ast.parse(change[0], filename=name)
        files[name] = {'before': before, 'after': after}
        if change is not None:
            contents[name] = change
    if not files:
        raise ReleaseError('release contains no runtime change')
    dependencies = sorted(dependencies, key=lambda x: normalized(x['name']))
    previous = {normalized(x['name']): x['version'] for x in state['dependencies']}
    changed_dependencies = [x['name'] for x in dependencies if previous.get(normalized(x['name'])) != x['version']]
    wheel_modules = wheel_modules or {}
    modules = lambda name: wheel_modules.get(normalized(name)) or distribution_modules(name)
    services = required_services(sorted(files), before_sources, after_sources, changed_dependencies, modules)
    artifact = deterministic_tar(contents, epoch)
    manifest = {
        'format': FORMAT, 'release_id': release_id, 'sequence': sequence, 'commit': commit,
        'predecessor': state['current'], 'artifact': {'sha256': digest(artifact), 'size': len(artifact)},
        'inventory_before': inventory_digest(inventory), 'inventory_after': '',
        'files': files, 'added': sorted(n for n, e in files.items() if e['before'] is None),
        'removed': sorted(n for n, e in files.items() if e['after'] is None),
        'dependencies': dependencies, 'services': services, 'recovery': {'kind': 'forward'},
    }
    manifest['inventory_after'] = inventory_digest(apply_changes(inventory, manifest))
    if restore is not None:
        record = next((r for r in state['records'] if r['identity'] == restore), None)
        if record is None:
            raise ReleaseError('restore target is not a recorded release')
        if record['inventory'] != manifest['inventory_after']:
            raise ReleaseError('restored content does not reproduce the recorded runtime inventory')
        wanted = {normalized(x['name']): x['version'] for x in dependencies}
        if any(wanted.get(normalized(x['name'])) != x['version'] for x in record['dependencies']):
            raise ReleaseError('restore must carry the dependencies of its target runtime')
        manifest['recovery'] = {'kind': 'restore', 'restores': restore,
                                'inventory_sha256': record['inventory']}
    manifest_document(manifest)
    return manifest, artifact


def git_tree(repo, commit):
    listing = git(repo, 'ls-tree', '-r', '-z', '--full-tree', commit).split(b'\0')
    entries, ignored = {}, []
    for line in filter(None, listing):
        meta, _, path = line.partition(b'\t')
        mode, kind, obj = meta.decode().split()
        name = path.decode()
        if not managed(name):
            ignored.append(name)
            continue
        if kind != 'blob' or mode not in ('100644', '100755'):
            raise ReleaseError(f'{name}: unsupported Git object type or mode')
        entries[name] = (obj, int(mode[-3:], 8))
    if not entries:
        return {}, ignored
    batch = ''.join(obj + '\n' for obj, _ in entries.values()).encode()
    output = subprocess.run(['/usr/bin/git', '--no-replace-objects', '-C', str(Path(repo).resolve()), 'cat-file',
                             '--batch'], input=batch, capture_output=True, check=True,
                            env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'HOME': '/nonexistent',
                                 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
                                 'GIT_NO_REPLACE_OBJECTS': '1'}).stdout
    tree, offset = {}, 0
    for name, (obj, mode) in entries.items():
        header_end = output.index(b'\n', offset)
        header = output[offset:header_end].split()
        if header[0].decode() != obj or header[1] != b'blob':
            raise ReleaseError('unexpected Git object stream')
        size = int(header[2])
        tree[name] = (output[header_end + 1:header_end + 1 + size], mode)
        offset = header_end + 2 + size
    return tree, ignored


def tree_changes(base_tree, commit_tree, inventory):
    drift = sorted(name for name in set(base_tree) & set(inventory)
                   if fingerprint(*base_tree[name]) != inventory[name])
    if drift:
        raise ReleaseError('Production differs from the base commit: ' + ', '.join(drift[:10]))
    changes = {}
    for name in sorted(set(base_tree) | set(commit_tree)):
        old, new = base_tree.get(name), commit_tree.get(name)
        if old == new:
            continue
        if not writable(name):
            raise ReleaseError(f'{name}: protected runtime path changed; use the Level 3 publisher path')
        if old is not None and name not in inventory:
            raise ReleaseError(f'{name}: base commit file is absent from Production; reconcile first')
        if new is None and name not in inventory:
            continue
        changes[name] = new
    return changes


def production_sources(tree, inventory):
    return {name: data for name, (data, _) in tree.items() if name in inventory and name.endswith('.py')}


def resolve(repo, ref):
    value = git(repo, 'rev-parse', '--verify', ref + '^{commit}').decode().strip()
    return hex_string(value, 40)


def write_bundle(output, manifest, artifact, wheels, summary):
    destination = Path(output)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    (destination / 'wheels').mkdir(mode=0o700)
    wheel_digests = {}
    for path in wheels:
        data = Path(path).read_bytes()
        wheel_digests[Path(path).name] = digest(data)
        target = destination / 'wheels' / Path(path).name
        target.write_bytes(data)
        target.chmod(0o600)
    manifest_bytes = canonical(manifest)
    package = {'manifest_sha256': digest(manifest_bytes), 'artifact_sha256': manifest['artifact']['sha256'],
               'wheels': wheel_digests}
    package['package_sha256'] = package_digest(package['manifest_sha256'], package['artifact_sha256'],
                                               wheel_digests)
    for name, data in (('manifest.json', manifest_bytes), ('application.tar', artifact),
                       ('package.json', canonical(package)), ('summary.txt', summary.encode())):
        fd = os.open(destination / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
    return package


def describe(manifest, ignored=()):
    lines = [f"release {manifest['release_id']} sequence {manifest['sequence']} commit {manifest['commit']}",
             f"predecessor {json.dumps(manifest['predecessor'], sort_keys=True)}",
             f"restart {', '.join(manifest['services'])}",
             f"recovery {manifest['recovery']['kind']}"]
    for name, entry in sorted(manifest['files'].items()):
        action = 'add' if entry['before'] is None else 'remove' if entry['after'] is None else 'change'
        lines.append(f'  {action:6} {name}')
    for entry in manifest['dependencies']:
        lines.append(f"  requires {entry['name']}=={entry['version']}")
    if ignored:
        lines.append(f'  not deployed (outside runtime): {len(ignored)} paths')
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description='Build a schema 13 release package from Git objects')
    parser.add_argument('--repo', default='.')
    parser.add_argument('--base', required=True, help='commit currently installed on Production')
    parser.add_argument('--commit', required=True, help='commit to install')
    parser.add_argument('--state', required=True, help='output of nagios-release-operator state')
    parser.add_argument('--release-id', required=True)
    parser.add_argument('--sequence', type=int)
    parser.add_argument('--wheel', action='append', default=[])
    parser.add_argument('--dependency', action='append', default=[], help='name==version already installed')
    parser.add_argument('--restore', help='JSON identity of the recorded release this package restores')
    parser.add_argument('--output', required=True)
    args = parser.parse_args(argv)
    state = state_document(decode(Path(args.state).read_bytes()))
    base, commit = resolve(args.repo, args.base), resolve(args.repo, args.commit)
    base_tree, _ = git_tree(args.repo, base)
    commit_tree, ignored = git_tree(args.repo, commit)
    changes = tree_changes(base_tree, commit_tree, state['inventory'])
    before_sources = production_sources(base_tree, state['inventory'])
    after_sources = {name: data for name, data in before_sources.items() if name not in changes}
    after_sources.update({name: change[0] for name, change in changes.items()
                          if change is not None and name.endswith('.py')})
    dependencies, wheel_modules = [], {}
    for path in args.wheel:
        info, modules = wheel_info(path)
        dependencies.append(info)
        wheel_modules[normalized(info['name'])] = modules
    for item in args.dependency:
        name, _, value = item.partition('==')
        dependencies.append({'name': name, 'version': value})
    restore = identity_document(json.loads(args.restore)) if args.restore else None
    epoch = int(git(args.repo, 'show', '-s', '--format=%ct', commit))
    manifest, artifact = assemble(
        state, changes, release_id=args.release_id,
        sequence=args.sequence or state['last_sequence'] + 1, commit=commit, epoch=epoch,
        before_sources=before_sources, after_sources=after_sources, dependencies=dependencies,
        wheel_modules=wheel_modules, restore=restore)
    summary = describe(manifest, ignored)
    package = write_bundle(args.output, manifest, artifact, args.wheel, summary)
    print(summary + f"package {package['package_sha256']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
