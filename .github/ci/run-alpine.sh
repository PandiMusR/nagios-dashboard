#!/bin/sh
set -eu
context=$(mktemp -d)
inner=$(mktemp)
trap 'rm -rf "$context"; rm -f "$inner"' EXIT
mkdir -p "$context/.github/ci"
cp requirements.txt "$context/"
cp .github/ci/runtime-constraints.txt "$context/.github/ci/"
docker build --file .github/ci/alpine.Dockerfile --tag nagios-dashboard-ci:alpine "$context"

git_common=$(git rev-parse --git-common-dir)
case "$git_common" in
    /*) ;;
    *) git_common=$(CDPATH= cd -- "$git_common" && pwd) ;;
esac
mounts="--mount type=bind,source=${PWD},target=/source,readonly --mount type=bind,source=${inner},target=/alpine-inner.sh,readonly"
if [ -f .git ]; then
    mounts="$mounts --mount type=bind,source=${git_common},target=/git-common,readonly"
fi
cat > "$inner" << 'EOF'
set -eu
cat /etc/alpine-release
python --version
openrc --version
cd /work
cp -R /source/. .
if [ -f .git ]; then
    rm -f .git
    git init -q
    mkdir -p .git/objects/info
    printf '%s\n' /git-common/objects > .git/objects/info/alternates
    if [ -f /git-common/packed-refs ]; then
        cp /git-common/packed-refs .git/packed-refs
    fi
    if [ -d /git-common/refs ]; then
        cp -a /git-common/refs/. .git/refs/
    fi
fi
if [ -n "${ALPINE_TESTS:-}" ]; then
    python -B -m unittest ${ALPINE_TESTS}
else
    python -B -m unittest discover -s tests -p 'test*.py' -v
fi
EOF
docker run --rm --init --network none --memory 2g --memory-swap 2g --pids-limit 256 \
    $mounts \
    -e ALPINE_TESTS="${*:-}" \
    --tmpfs /work:rw,exec,nosuid,nodev,mode=755 \
    nagios-dashboard-ci:alpine sh /alpine-inner.sh
