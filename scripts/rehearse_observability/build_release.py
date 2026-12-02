"""Build the independent schema 9 application and publisher compatibility archives."""
import argparse
import io
from pathlib import Path
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from release_tools.phase_s3 import builder
from release_tools.phase_s3.cohorts import (
    S3_ARTIFACT, S3_COMMIT, S3_NAME, S3_SCHEMA, S5_ARTIFACT, S5_BEFORE, S5_COMMIT, S5_NAME,
)
from release_tools.phase_s3.common import canonical, digest, hex_string

MODULES = ('builder.py', 'cohorts.py', 'publisher.py')


def publisher_archive(commit, output):
    hex_string(commit, 40)
    if builder.git(ROOT, 'rev-parse', '--verify', commit + '^{commit}').decode().strip() != commit:
        raise ValueError('an exact immutable commit is required')
    epoch = int(builder.git(ROOT, 'show', '-s', '--format=%ct', commit))
    manifest = {'schema': 1, 'commit': commit, 'cohort': 'observability-publisher-compatibility', 'files': {}}
    with tarfile.open(output / 'publisher.tar', 'w', format=tarfile.USTAR_FORMAT) as tar:
        for filename in MODULES:
            target = 'usr/local/libexec/nagios-release/release_tools/' + filename
            data = builder.git(ROOT, 'show', f'{commit}:release_tools/phase_s3/{filename}')
            member = tarfile.TarInfo(target)
            member.mode, member.mtime, member.size = 0o644, epoch, len(data)
            tar.addfile(member, io.BytesIO(data))
            manifest['files'][target] = {'sha256': digest(data), 'size': len(data), 'uid': 0,
                                        'gid': 0, 'mode': member.mode}
    archive = (output / 'publisher.tar').read_bytes()
    manifest.update(artifact_sha256=digest(archive), artifact_size=len(archive))
    (output / 'publisher-manifest.json').write_bytes(canonical(manifest))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publisher-commit', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    output = args.output.absolute()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    application = builder.build(ROOT, S5_COMMIT, output / 'application-build', S5_NAME)
    if application['artifact_sha256'] != S5_ARTIFACT:
        raise ValueError('application archive differs from the pinned hash')
    build = output / 'application-build'
    (build / 'release.tar').replace(output / 'application.tar')
    (build / 'manifest.json').unlink()
    build.rmdir()
    application['baseline'] = {'schema': S3_SCHEMA, 'cohort': S3_NAME, 'commit': S3_COMMIT,
                               'artifact_sha256': S3_ARTIFACT}
    for name, metadata in application['files'].items():
        prior = S5_BEFORE[name]
        metadata['before'] = {'sha256': prior[0], 'size': prior[1]} if prior else None
    (output / 'application-manifest.json').write_bytes(canonical(application))
    publisher_archive(args.publisher_commit, output)


if __name__ == '__main__':
    main()
