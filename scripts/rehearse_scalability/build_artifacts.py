"""Rebuild the independently reviewable S.3 application and tool artifacts."""
import argparse
import io
import json
from pathlib import Path
import tarfile
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from release_tools.phase_s3 import builder
from release_tools.phase_s3.cohorts import (
    ADAPTIVE_ARTIFACT, ADAPTIVE_COMMIT, ADAPTIVE_NAME, S3_ARTIFACT, S3_BEFORE, S3_COMMIT, S3_NAME,
)
from release_tools.phase_s3.common import canonical, digest, hex_string

TOOLS = {
    'etc/init.d/nagios-poller': ('scripts/rehearse_scalability/nagios-poller-guarded', 0o755),
    **{f'usr/local/libexec/nagios-release/release_tools/{name}.py':
       (f'release_tools/phase_s3/{name}.py', 0o644)
       for name in ('builder', 'cohorts', 'publisher', 'runtime')},
}


def build_tool_archive(publisher_commit, output):
    hex_string(publisher_commit, 40)
    assert builder.git(ROOT, 'rev-parse', '--verify', publisher_commit + '^{commit}').decode().strip() == publisher_commit
    epoch = int(builder.git(ROOT, 'show', '-s', '--format=%ct', publisher_commit))
    manifest = {'schema': 1, 'commit': publisher_commit, 'cohort': 'scalability-publisher-compatibility', 'files': {}}
    with tarfile.open(output / 'publisher.tar', 'w', format=tarfile.USTAR_FORMAT) as tar:
        for name, (source, mode) in sorted(TOOLS.items()):
            content = builder.git(ROOT, 'show', f'{publisher_commit}:{source}')
            info = tarfile.TarInfo(name)
            info.mode, info.mtime, info.size = mode, epoch, len(content)
            tar.addfile(info, io.BytesIO(content))
            manifest['files'][name] = {'sha256': digest(content), 'size': len(content),
                                       'mode': mode, 'uid': 0, 'gid': 0}
    archive = (output / 'publisher.tar').read_bytes()
    manifest.update(artifact_sha256=digest(archive), artifact_size=len(archive))
    (output / 'publisher-manifest.json').write_bytes(canonical(manifest))
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publisher-commit', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    output = args.output.absolute()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    application = builder.build(ROOT, S3_COMMIT, output / 'application-build', S3_NAME)
    assert application['artifact_sha256'] == S3_ARTIFACT
    (output / 'application-build/release.tar').replace(output / 'application.tar')
    application['baseline'] = {'schema': 6, 'cohort': ADAPTIVE_NAME, 'commit': ADAPTIVE_COMMIT,
                               'artifact_sha256': ADAPTIVE_ARTIFACT}
    for name, metadata in application['files'].items():
        prior = S3_BEFORE[name]
        metadata['before'] = {'sha256': prior[0], 'size': prior[1]} if prior else None
    (output / 'application-manifest.json').write_bytes(canonical(application))
    publisher = build_tool_archive(args.publisher_commit, output)
    print(json.dumps({'application': S3_ARTIFACT, 'publisher': publisher['artifact_sha256']}, sort_keys=True))


if __name__ == '__main__':
    main()
