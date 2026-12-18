#!/bin/bash
# Only for a fresh disposable GitHub VM. No public listener or external credentials.
set -euo pipefail
[[ ${RUNNER_ENVIRONMENT:-} == github-hosted && ${GITHUB_ACTIONS:-} == true ]]
for path in /opt/nex-ai /etc/nex-ai /var/lib/nex-ai /var/lib/nex-ai-backups /run/nex-ci; do
    [[ ! -e $path ]]
done
for unit in nex-ai nex-ai-backup nex-ai-healthcheck nex-ai-alert@ci; do
    [[ $(systemctl show --property=LoadState --value "$unit.service") == not-found ]]
done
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

# Exercise the installed units together, including SQLite under ReadOnlyPaths.
sudo useradd --system --user-group --no-create-home --home-dir /nonexistent \
    --shell /usr/sbin/nologin nex-ai
sudo install -d -m 0700 /run/nex-ci
sudo python3 -I -B - <<'PY'
from pathlib import Path
import base64, secrets

settings = {
    "NEX_ENV": "production", "NEX_AI_PROVIDER": "openai",
    "NEX_PUBLIC_ORIGIN": "https://ci.test.invalid", "NEX_CORS_ORIGINS": "https://ci.test.invalid",
    "NEX_TRUSTED_HOSTS": "ci.test.invalid,127.0.0.1",
    "NEX_SMTP_HOST": "smtp.test.invalid", "NEX_SMTP_FROM": "ci@test.invalid",
    "NEX_BILLING_PROVIDER": "disabled", "NEX_BILLING_LIVE_ENABLED": "false",
    "NEX_AI_CREDENTIAL_ENCRYPTION_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
}
for field in ("NEX_JWT_SECRET", "NEX_API_KEY", "NEX_RATE_LIMIT_SECRET", "OPENAI_API_KEY"):
    settings[field] = secrets.token_hex(32)
config = Path("/run/nex-ci/settings")
config.touch(mode=0o600, exist_ok=False)
config.write_text("".join(f"{k}={v}\n" for k, v in settings.items()))
PY
sudo install -d /run/systemd/system/nex-ai.service.d
sudo tee /run/systemd/system/nex-ai.service.d/ci.conf >/dev/null <<'EOF'
[Service]
EnvironmentFile=
EnvironmentFile=/run/nex-ci/settings
IPAddressDeny=any
IPAddressAllow=localhost
EOF
sudo bash "$release/deploy/cloud/prepare.sh" --first-install "$commit"
trap 'sudo systemctl stop nex-ai.service' EXIT
sudo "$root/python3" -I -B "$release/deploy/release.py" activate "$commit" --expect none --systemd
sudo systemctl start nex-ai-healthcheck.service nex-ai-backup.service
sudo journalctl --no-pager -u nex-ai-healthcheck.service -u nex-ai-backup.service
# Exercise dynamic-user credential access with external delivery opted out.
sudo install -d -m 0700 /etc/nex-ai
printf '{"enabled": false}\n' | sudo install -m 0600 /dev/stdin /etc/nex-ai/notify.json
sudo install -D -m 0644 "$release/deploy/cloud/notify.conf" \
    /run/systemd/system/nex-ai-alert@.service.d/notify.conf
sudo systemctl daemon-reload
alert=nex-ai-alert@nex-ai-test.service.service
if ! sudo systemctl start "$alert"; then
    sudo journalctl --no-pager -u "$alert"
    exit 1
fi
echo "Dynamic alert service read the private, disabled test credential"
sudo systemd-run --wait --pipe --collect --uid=nex-ai --unit=nex-offsite \
    --property=LoadCredential=notify.json:/etc/nex-ai/notify.json \
    "$python" -I -B "$release/deploy/operations.py" nex-ai-test.service \
    --config /run/credentials/nex-offsite.service/notify.json
sudo "$root/python3" -I -B deploy/release.py verify "$commit"
