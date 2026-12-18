#!/bin/bash
# Only for a fresh disposable GitHub VM. No host provisioning or application service.
set -euo pipefail
[[ ${RUNNER_ENVIRONMENT:-} == github-hosted && ${GITHUB_ACTIONS:-} == true ]]
[[ ! -e /opt/nex-ai && ! -e /etc/nex-ai && ! -e /var/lib/nex-ai ]]
root=/opt/nex-ai
out=$RUNNER_TEMP/package
commit=$(git rev-parse HEAD)
archive=$out/nex-ai-$commit.tar.gz
python3 -I -B deploy/release.py build --output "$out"
python3 -I -B deploy/release.py build --output "$RUNNER_TEMP/rebuild"
cmp "$archive" "$RUNNER_TEMP/rebuild/$(basename "$archive")"
sudo install -d "$root"
sudo bash deploy/cloud/python.sh
sudo "$root/python3" -I -B deploy/release.py install "$archive" \
    --sha256 "$(cut -d' ' -f1 "$archive.sha256")" --chromium
release=$root/releases/$commit
python=$release/backend/venv/bin/python
"$python" -B -m unittest discover -s deploy/tests -v
sudo env PLAYWRIGHT_BROWSERS_PATH=0 "$python" -I -B -m playwright install-deps chromium
python3 -I -B deploy/cloud/render.py profiles "$release" > "$RUNNER_TEMP/profile"
sudo apparmor_parser -Q "$RUNNER_TEMP/profile"
if sudo aa-enabled; then
    sudo apparmor_parser -r "$RUNNER_TEMP/profile"
fi
mkdir "$RUNNER_TEMP/units"
python3 -I -B deploy/cloud/render.py units "$RUNNER_TEMP/units"
sed -i "s|/opt/nex-ai/current|$release|g" "$RUNNER_TEMP"/units/*
systemd-analyze verify --man=no "$RUNNER_TEMP"/units/*
# Exercise the same sandbox and resource settings in a transient renderer only.
properties=()
while IFS= read -r setting; do
    case "$setting" in
        Protect*|Restrict*|Private*|ProcSubset=*|NoNewPrivileges=*|CapabilityBoundingSet=*|\
        Memory*=*|CPUQuota=*|TasksMax=*|LimitNOFILE=*|SystemCallArchitectures=*|LockPersonality=*)
            properties+=("--property=$setting") ;;
    esac
done < "$RUNNER_TEMP/units/nex-ai.service"
sudo systemd-run --wait --collect --pipe --uid=nobody "${properties[@]}" \
    /usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 PLAYWRIGHT_BROWSERS_PATH=0 \
    "$python" -I -B "$release/deploy/cloud/renderer.py"
sudo "$root/python3" -I -B deploy/release.py verify "$commit"
