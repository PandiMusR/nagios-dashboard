import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import pwd
import subprocess
import sys

LIBEXEC = Path('/usr/local/libexec/nagios-release')
SBIN = Path('/usr/local/sbin')
CONTROL = Path('/etc/nagios-release')
STATE = Path('/var/lib/nagios-release/state')
SAVED = Path('/var/lib/nagios-release/activation')
INGRESS = Path('/var/lib/nagios-release/ingress')
CRONTAB = Path('/etc/crontabs/root')
CRON = '* * * * * /usr/local/sbin/nagios-release-operator sweep >/dev/null 2>&1\n'
LEGACY = {
    LIBEXEC / 'entry.py': '9652c4d8bec9bd0514710fecffbffffdf16fa633054cc20b7d5c1fa94f4c96b4',
    LIBEXEC / 'guard_entry.py': 'de51567c0014b4e8a32fe281b4036741a52866d051330f230e4be0c4ce45d974',
    LIBEXEC / 'release_tools/entry.py': '9652c4d8bec9bd0514710fecffbffffdf16fa633054cc20b7d5c1fa94f4c96b4',
    LIBEXEC / 'release_tools/guard_entry.py': 'de51567c0014b4e8a32fe281b4036741a52866d051330f230e4be0c4ce45d974',
}
REQUIRED = {
    LIBEXEC / 'release_tools/__init__.py': '002fe42f5c06bc64a02da33db4ebd9bd9e89caa02d1ab595b64fc8a47830fabf',
    LIBEXEC / 'release_tools/cohorts.py': 'aa108c050314326ad21c17321e24daf0d0afb2cdbf80a99598fe938de8559962',
    LIBEXEC / 'release_tools/common.py': 'a14cb6c16775d517e41e1fc070b8261333ebe04ebc478eac61cfe504e639ded7',
    LIBEXEC / 'release_tools/publisher.py': '289f0e48c90db56368fda7f9dee94654c015e9ca5a26c9cbc06f33a932f14860',
    LIBEXEC / 'release_tools/runtime.py': 'da3a7543182fcab288cdb9899b6357a64f48156244d44efeea9e56dc46b0d286',
    LIBEXEC / 'release_tools/builder.py': '3fdf0a3d002e9b37fc4eca343c44c1a4a777db04167c25e6ccc9022814f3597e',
    SBIN / 'nagios-release-approved': 'a4a971197240c6059edd41fccd188d0c9736c5accf541aa2d2394a9846ad169f',
    SBIN / 'nagios-release-startup-guard': '59fa6c1e87de278884bffd0b59517fd7f7ea4b57aaeed2c72362d23b7cbbcc74',
}
SOURCE = Path(__file__).resolve().parent
REPO_SCRIPTS = SOURCE.parents[1] / 'scripts'
NEW = {
    'generic.py': (LIBEXEC / 'release_tools/generic.py', 0o644),
    'bundle.py': (LIBEXEC / 'release_tools/bundle.py', 0o644),
    'operator_tool.py': (LIBEXEC / 'release_tools/operator_tool.py', 0o644),
    'operator_entry.py': (LIBEXEC / 'operator_entry.py', 0o644),
    'nagios-release-operator': (SBIN / 'nagios-release-operator', 0o755),
}
ENTRIES = {
    'entry.py': (LIBEXEC / 'entry.py', LIBEXEC / 'release_tools/entry.py'),
    'guard_entry.py': (LIBEXEC / 'guard_entry.py', LIBEXEC / 'release_tools/guard_entry.py'),
}


def source_file(name):
    if name == 'nagios-release-operator':
        for candidate in (SOURCE / name, REPO_SCRIPTS / name):
            if candidate.exists():
                return candidate
        fail(f'{name} is missing from the activation package')
    path = SOURCE / name
    if not path.exists():
        fail(f'{name} is missing from the activation package')
    return path


def fail(message):
    raise SystemExit(f'activation refused: {message}')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def place(path, data, mode):
    temporary = path.with_name('.activation-' + secrets.token_hex(8))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chown(temporary, 0, 0)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def verify_sources():
    sums_path = SOURCE / 'SHA256SUMS'
    if sums_path.exists():
        sums = {}
        for line in sums_path.read_text().splitlines():
            digest, name = line.split()
            sums[name] = digest
        if set(sums) != set(NEW) | set(ENTRIES):
            fail('package checksum list is incomplete')
        for name, digest in sums.items():
            if sha(source_file(name)) != digest:
                fail(f'{name} does not match the reviewed package checksum')
        return sums
    return {name: sha(source_file(name)) for name in set(NEW) | set(ENTRIES)}


def journal_state():
    sys.path.insert(0, str(LIBEXEC))
    from release_tools.common import Tree
    tree = Tree(STATE, 0, private=True)
    raw = tree.optional('current.json', limit=1 << 20)
    operation = tree.optional('service-operation.json')
    journal = None if raw is None else json.loads(raw[0])
    pending = operation is not None and json.loads(operation[0]).get('status') in ('intent', 'running')
    return tree, journal, pending


def guard_passes():
    return subprocess.run([str(SBIN / 'nagios-release-startup-guard')], capture_output=True,
                          timeout=60).returncode == 0


def install(args):
    sums = verify_sources()
    for path, digest in REQUIRED.items():
        if sha(path) != digest:
            fail(f'{path} differs from the reviewed schema 11 publisher')
    socket.inet_aton(args.lan_address)
    pwd.getpwnam(args.probe_user)
    tree, journal, pending = journal_state()
    try:
        with tree.lock('publisher.lock'):
            if journal is None or journal.get('phase') != 'COMMITTED' or pending:
                fail('publisher must be idle at a committed release')
            if not guard_passes():
                fail('startup guard does not pass before activation')
            current = {name: [sha(p) for p in paths] for name, paths in ENTRIES.items()}
            if all(all(d == sums[name] for d in digests) for name, digests in current.items()):
                print('schema 13 already active')
                return 0
            for path, digest in LEGACY.items():
                if sha(path) != digest:
                    fail(f'{path} differs from the reviewed schema 11 entry point')
            SAVED.mkdir(mode=0o700, parents=True, exist_ok=True)
            for path in LEGACY:
                backup = SAVED / path.relative_to('/').as_posix().replace('/', '_')
                if not backup.exists():
                    place(backup, path.read_bytes(), 0o600)
            for name, (target, mode) in NEW.items():
                place(target, source_file(name).read_bytes(), mode)
            options = {'nodename': os.uname().nodename, 'lan_address': args.lan_address,
                       'probe_user': args.probe_user, 'container_image': args.container_image}
            place(CONTROL / 'operator.json', (json.dumps(options, sort_keys=True) + '\n').encode(), 0o600)
            INGRESS.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                for name, paths in ENTRIES.items():
                    for path in paths:
                        place(path, source_file(name).read_bytes(), 0o644)
                if not guard_passes():
                    raise RuntimeError('startup guard refused after activation')
            except BaseException:
                restore_entries()
                fail('entry point replacement failed; schema 11 entry points restored')
    finally:
        tree.close()
    text = CRONTAB.read_text() if CRONTAB.exists() else ''
    if CRON not in text:
        place(CRONTAB, (text + ('' if text.endswith('\n') or not text else '\n') + CRON).encode(), 0o600)
    print('schema 13 active; startup guard passed; no services restarted')
    return 0


def restore_entries():
    for path, digest in LEGACY.items():
        backup = SAVED / path.relative_to('/').as_posix().replace('/', '_')
        data = backup.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            fail(f'saved {path} is corrupt')
        place(path, data, 0o644)


def rollback(args):
    tree, journal, pending = journal_state()
    try:
        with tree.lock('publisher.lock'):
            if journal is not None and journal.get('schema') == 2:
                fail('a schema 13 journal exists; the schema 11 guard cannot read it')
            if pending:
                fail('a service operation is unresolved')
            restore_entries()
            for name, (target, _) in NEW.items():
                if target.exists():
                    target.unlink()
            if not guard_passes():
                fail('startup guard does not pass after rollback; inspect immediately')
    finally:
        tree.close()
    if CRONTAB.exists() and CRON in CRONTAB.read_text():
        place(CRONTAB, CRONTAB.read_text().replace(CRON, '').encode(), 0o600)
    print('schema 11 entry points restored; startup guard passed; no services restarted')
    return 0


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    item = commands.add_parser('install')
    item.add_argument('--lan-address', required=True)
    item.add_argument('--probe-user', default='rif')
    item.add_argument('--container-image', default='nagios-ldap')
    commands.add_parser('rollback')
    args = parser.parse_args()
    if os.geteuid() != 0:
        fail('root is required')
    os.umask(0o077)
    return install(args) if args.command == 'install' else rollback(args)


if __name__ == '__main__':
    raise SystemExit(main())
