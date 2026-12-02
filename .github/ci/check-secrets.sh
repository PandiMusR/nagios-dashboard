#!/bin/sh
set -eu
if [ "$#" -ne 1 ]; then
    printf '%s\n' 'Usage: check-secrets.sh <base-commit>' >&2
    exit 2
fi
base=$(git rev-parse --verify "$1^{commit}")
if ! git merge-base --is-ancestor "$base" HEAD; then
    printf '%s\n' 'The scan base is not an ancestor of the checked-out revision.' >&2
    exit 2
fi
gitleaks git --redact=100 --no-banner --ignore-gitleaks-allow --config=.github/ci/gitleaks.toml \
    --gitleaks-ignore-path=.github/ci/gitleaks.ignore --log-opts="--full-history --diff-merges=first-parent $base..HEAD" .
