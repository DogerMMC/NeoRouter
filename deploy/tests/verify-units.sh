#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname -- "${BASH_SOURCE[0]}")/.."
root="$(mktemp -d)"
trap 'rm -rf -- "$root"' EXIT
mkdir -p "$root/etc/systemd/system" "$root/usr/bin" "$root/opt/neorouter/current/.venv/bin" \
  "$root/opt/neorouter/migration/.venv/bin"
install -m 0644 systemd/* "$root/etc/systemd/system/"
# Only validate units; neither install nor start anything on the host. The fixture
# venv and Caddy executables satisfy systemd's static executable-path checks.
for path in usr/bin/bash usr/bin/caddy opt/neorouter/current/.venv/bin/{uvicorn,python} opt/neorouter/migration/.venv/bin/python; do
  printf '#!/bin/sh\nexit 0\n' >"$root/$path"
  chmod 0755 "$root/$path"
done
for target in sysinit basic shutdown network-online multi-user timers; do
  printf '[Unit]\nDescription=%s (verify fixture)\nDefaultDependencies=no\n' "$target" >"$root/etc/systemd/system/$target.target"
done
units=()
for path in systemd/neorouter-*; do units+=("/etc/systemd/system/${path##*/}"); done
systemd-analyze verify --root="$root" --man=no --recursive-errors=yes "${units[@]}"
