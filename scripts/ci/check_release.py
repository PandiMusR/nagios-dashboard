import json
import os
import subprocess
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from release_tools.phase_s3 import builder, cohorts, publisher
from release_tools.phase_s3.common import ReleaseError, digest
from scripts.rehearse_observability import build_release

APPLICATION_COHORT = cohorts.S5_NAME
PUBLISHER_COHORT = 'observability-publisher-compatibility'
PUBLISHER_PATH = 'usr/local/libexec/nagios-release/release_tools/'
PUBLISHER_MODULES = ('builder.py', 'cohorts.py', 'publisher.py')


def fixture_commit(repo):
    repo.mkdir()
    paths = set(cohorts.S5_BEFORE) | {
        f'release_tools/phase_s3/{name}' for name in PUBLISHER_MODULES
    }
    for name in sorted(paths):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'FIXTURE_PATH = {name!r}\n')
        path.chmod(cohorts.file_mode(name))

    subprocess.run(['git', 'init', '--quiet', '--object-format=sha1', str(repo)], check=True)
    git = ['git', '-C', str(repo)]
    subprocess.run([*git, 'add', '.'], check=True)
    identity = {
        'GIT_AUTHOR_NAME': 'Schema 9 CI Fixture',
        'GIT_AUTHOR_EMAIL': 'ci-fixture@example.invalid',
        'GIT_AUTHOR_DATE': '2000-01-01T00:00:00+00:00',
        'GIT_COMMITTER_NAME': 'Schema 9 CI Fixture',
        'GIT_COMMITTER_EMAIL': 'ci-fixture@example.invalid',
        'GIT_COMMITTER_DATE': '2000-01-01T00:00:00+00:00',
    }
    subprocess.run([*git, '-c', 'core.hooksPath=/dev/null', 'commit', '--quiet',
                    '--no-gpg-sign', '-m', 'Synthetic schema 9 cohort'],
                   check=True, env=os.environ | identity)
    return builder.git(repo, 'rev-parse', 'HEAD').decode().strip()


def check_application(archive, manifest, commit):
    if (manifest['schema'], manifest['commit'], manifest['cohort']) != (1, commit, APPLICATION_COHORT):
        raise ReleaseError('invalid application fixture manifest')

    approval = {name: manifest[name] for name in
                ('commit', 'cohort', 'artifact_sha256', 'artifact_size', 'files')}
    for name, entry in approval['files'].items():
        before = cohorts.S5_BEFORE[name]
        entry['before'] = {'sha256': before[0], 'size': before[1]} if before else None
    approval.update(schema=cohorts.S5_SCHEMA, approval_id='0' * 32, not_before=100, expires_at=200,
                    validation={'containers': ['synthetic-ci'], 'health_timeout': 1,
                                'freshness_timeout': 1})

    with patch.multiple(publisher, S5_COMMIT=commit, S5_ARTIFACT=digest(archive)):
        publisher.approval_document(approval, now=150)
        publisher.artifact_files(archive, approval)

        corrupted = bytes([archive[0] ^ 1]) + archive[1:]
        try:
            publisher.artifact_files(corrupted, approval)
        except ReleaseError as exc:
            if str(exc) != 'artifact integrity mismatch':
                raise
        else:
            raise ReleaseError('publisher accepted a corrupt fixture archive')


def check_publisher(archive, manifest, repo, commit):
    archive_bytes = archive.read_bytes()
    names = [PUBLISHER_PATH + name for name in PUBLISHER_MODULES]
    if manifest != {
        'schema': 1, 'commit': commit, 'cohort': PUBLISHER_COHORT,
        'artifact_sha256': digest(archive_bytes), 'artifact_size': len(archive_bytes),
        'files': manifest['files'],
    } or set(manifest['files']) != set(names):
        raise ReleaseError('invalid publisher fixture manifest')

    with tarfile.open(archive, 'r:') as tar:
        if tar.getnames() != names:
            raise ReleaseError('unexpected publisher archive paths')
        for member, module in zip(tar, PUBLISHER_MODULES, strict=True):
            expected = builder.git(repo, 'show', f'{commit}:release_tools/phase_s3/{module}')
            metadata = {'sha256': digest(expected), 'size': len(expected), 'uid': 0,
                        'gid': 0, 'mode': 0o644}
            if not member.isreg() or (member.size, member.uid, member.gid, member.mode) != (
                len(expected), 0, 0, 0o644
            ):
                raise ReleaseError('unexpected publisher member metadata')
            with tar.extractfile(member) as content:
                if content.read() != expected or manifest['files'][member.name] != metadata:
                    raise ReleaseError('publisher member differs from fixture Git source')


def main():
    with TemporaryDirectory(prefix='nagios-ci-release-') as scratch:
        root = Path(scratch)
        repo = root / 'fixture'
        commit = fixture_commit(repo)
        first, second = root / 'first', root / 'second'
        with patch.object(cohorts, 'S5_COMMIT', commit), patch.object(build_release, 'ROOT', repo):
            for output in (first, second):
                builder.build(repo, commit, output, APPLICATION_COHORT)
                build_release.publisher_archive(commit, output)
        for filename in ('release.tar', 'manifest.json', 'publisher.tar', 'publisher-manifest.json'):
            if (first / filename).read_bytes() != (second / filename).read_bytes():
                raise ReleaseError(f'non-deterministic fixture build output: {filename}')
        check_application((first / 'release.tar').read_bytes(),
                          json.loads((first / 'manifest.json').read_bytes()), commit)
        check_publisher(first / 'publisher.tar',
                        json.loads((first / 'publisher-manifest.json').read_bytes()), repo, commit)
    print('Schema 9 fixture manifests and deterministic archives verified. Corrupted archive rejected.')


if __name__ == '__main__':
    main()
