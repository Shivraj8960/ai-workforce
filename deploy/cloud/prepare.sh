#!/bin/bash
# Run for each installed release. Keep old per-version sandbox profiles for rollback.
set -euo pipefail
umask 022
[[ $EUID == 0 && $# == 2 && $2 =~ ^[a-f0-9]{40}$ ]] || exit 2
[[ $1 == --first-install || $1 == --upgrade ]] || exit 2
base=/opt/nex-ai
release=$base/releases/$2
python=$release/backend/venv/bin/python
tools=$release/deploy/cloud
"$base/python3" -I -B "$(dirname "$0")/../release.py" verify "$2"
PLAYWRIGHT_BROWSERS_PATH=0 "$python" -I -B -m playwright install-deps chromium
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
"$base/python3" -I -B "$tools/render.py" profiles "$release" > "$tmp/profile"
profile=/etc/apparmor.d/nex-ai-$2
apparmor_parser -Q "$tmp/profile"
install -m 0644 "$tmp/profile" "$profile"
apparmor_parser -r "$profile"
runuser -u nex-ai -- env -i PATH=/usr/bin:/bin LANG=C.UTF-8 PLAYWRIGHT_BROWSERS_PATH=0 \
    "$python" -I -B "$tools/renderer.py"
mkdir "$tmp/units" "$tmp/check"
"$base/python3" -I -B "$tools/render.py" units "$tmp/units"
for unit in "$tmp"/units/*; do
    name=$(basename "$unit")
    sed "s|$base/current|$release|g" "$unit" > "$tmp/check/$name"
    if [[ $1 == --first-install ]]; then
        [[ ! -e /etc/systemd/system/$name ]]
    else
        cmp "$unit" "/etc/systemd/system/$name" || {
            echo "Unit drift: review configuration change separately" >&2
            exit 1
        }
    fi
done
systemd-analyze verify --man=no "$tmp"/check/*
if [[ $1 == --first-install ]]; then
    install -m 0644 "$tmp"/units/* /etc/systemd/system/
    systemctl daemon-reload
fi
