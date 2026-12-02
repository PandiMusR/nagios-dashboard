#!/bin/sh
set -eu
REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
ARTIFACTS="${ARTIFACTS:-/root/apps/nagiosDashboard-release-artifacts/phase-stage-history-recovery}"
EVIDENCE="${1:-$(mktemp -d /tmp/rehearse-manifest.XXXXXX)}"
LEGACY_REF="${LEGACY_REF:-14d79d44}"
RUNTIME_REF="${RUNTIME_REF:-7d05e0f5ccb17ea5c77a6d2a60ffb1428c950a60}"
LAB="$(mktemp -d)"
trap 'rm -rf "$LAB"' EXIT
git -C "$REPO" archive --format=tar "$RUNTIME_REF" > "$LAB/app.tar"
git -C "$REPO" archive --format=tar "$LEGACY_REF" release_tools/phase_s3 scripts/nagios-release-approved \
    scripts/nagios-release-startup-guard > "$LAB/legacy.tar"
git -C "$REPO" bundle create "$LAB/repo.bundle" HEAD
cp "$ARTIFACTS/application-manifest.json" "$ARTIFACTS"/orjson-3.13.0-*.whl "$LAB/"
mkdir -p "$EVIDENCE"
chmod 755 "$REPO/scripts/rehearse_manifest/run.sh" "$REPO/scripts/nagios-release-operator"
docker build -q -t nagios-release-rehearsal "$REPO/scripts/rehearse_manifest" >/dev/null
docker run --rm --privileged -e RUNTIME_REF="$RUNTIME_REF" \
    -v "$REPO:/repo:ro" -v "$LAB:/lab:ro" -v "$EVIDENCE:/evidence" \
    nagios-release-rehearsal sh /repo/scripts/rehearse_manifest/inside.sh
echo "evidence: $EVIDENCE"
