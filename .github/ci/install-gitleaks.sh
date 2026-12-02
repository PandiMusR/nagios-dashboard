#!/bin/sh
set -eu
destination=$1
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
curl -fsSL --retry 3 --max-time 60 -o "$scratch/gitleaks.tar.gz" \
    https://github.com/gitleaks/gitleaks/releases/download/v8.28.0/gitleaks_8.28.0_linux_x64.tar.gz
printf '%s  %s\n' 'a65b5253807a68ac0cafa4414031fd740aeb55f54fb7e55f386acb52e6a840eb' \
    "$scratch/gitleaks.tar.gz" | sha256sum -c
mkdir -p "$destination"
tar -xzf "$scratch/gitleaks.tar.gz" -C "$destination" gitleaks
