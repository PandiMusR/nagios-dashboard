import argparse
import ast
import io
import os
from pathlib import Path
import subprocess
import tarfile

from .cohorts import HISTORY_NAME, S3_NAME, S5_NAME, build_files, file_mode
from .common import MAX_FILE, ReleaseError, canonical, digest, hex_string


def git(repo, *arguments):
    result = subprocess.run(['/usr/bin/git', '--no-replace-objects', '-C', str(Path(repo).resolve()),
                             *arguments], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'HOME': '/nonexistent',
                                 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
                                 'GIT_NO_REPLACE_OBJECTS': '1'})
    return result.stdout


def build(repo, commit, output, cohort='pr2-runtime'):
    hex_string(commit, 40)
    resolved = git(repo, 'rev-parse', '--verify', commit + '^{commit}').decode().strip()
    if resolved != commit:
        raise ReleaseError('an exact immutable commit is required')
    epoch = int(git(repo, 'show', '-s', '--format=%ct', commit))
    manifest = {'schema': 1, 'commit': commit, 'cohort': cohort, 'files': {}}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w', format=tarfile.USTAR_FORMAT) as archive:
        for name in build_files(cohort, commit):
            tree = git(repo, 'ls-tree', commit, '--', name).decode().strip()
            mode = file_mode(name)
            if tree.split(None, 2)[:2] != [f'100{mode:o}', 'blob']:
                raise ReleaseError('required source is missing or has an unexpected Git mode')
            if int(git(repo, 'cat-file', '-s', commit + ':' + name)) > MAX_FILE:
                raise ReleaseError('source exceeds size limit')
            data = git(repo, 'show', commit + ':' + name)
            if len(data) > MAX_FILE:
                raise ReleaseError('source exceeds size limit')
            if name.endswith('.py'):
                ast.parse(data, filename=name)
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mtime = epoch
            member.mode = mode
            member.uid = member.gid = 0
            archive.addfile(member, io.BytesIO(data))
            manifest['files'][name] = {'sha256': digest(data), 'size': len(data),
                                       'uid': 0, 'gid': 0, 'mode': mode}
    artifact = buffer.getvalue()
    manifest['artifact_sha256'] = digest(artifact)
    manifest['artifact_size'] = len(artifact)
    destination = Path(output)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, data in (('release.tar', artifact), ('manifest.json', canonical(manifest))):
        fd = os.open(destination / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
    return manifest


def main():
    parser = argparse.ArgumentParser(description='Build the five-file PR #2 cohort from Git objects')
    parser.add_argument('--repo', default='.')
    parser.add_argument('--commit', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--cohort', choices=('pr2-runtime', S3_NAME, S5_NAME, HISTORY_NAME), default='pr2-runtime')
    args = parser.parse_args()
    manifest = build(args.repo, args.commit, args.output, args.cohort)
    print(manifest['artifact_sha256'])


if __name__ == '__main__':
    main()
