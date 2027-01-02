# NEX AI release runbook

For **versioned Ubuntu cloud releases** use the [cloud launch package](cloud-launch-package.md)
end to end. This legacy procedure describes the pre-existing `/home/shiva`
installation. Do not mix its site, unit or database-path commands with the
`/opt/nex-ai/current` release layout.

## Scope and guardrails

These are prepared operator commands, not approval to run them. No production
credentials or customer database were accessed for this verification. No
provider request, deployment, service reload, restart, or database cutover was
performed. Execute the production sections only after a separate change
approval, verified backup, and rollback rehearsal.

The supported Nginx template requires Nginx 1.25.1 or newer (`http2 on;`).
The systemd template binds one Uvicorn worker to loopback, sets a 64 KiB
WebSocket cap, and allows 35 seconds for a 30-second graceful Uvicorn shutdown.
Application code must already be installed at the paths referenced by the unit.

## Local isolated staging startup

This starts a disposable HTTPS Nginx/Uvicorn stack on dynamically selected
loopback ports, creates only synthetic data and a temporary certificate, runs
the release smoke checks, and shuts down the child processes:

```sh
cd /home/shiva/nex-ai
NEX_RELEASE_ARTIFACT_DIR=/home/shiva/nex-ai-release-artifacts/2026-12-15 \
  /home/shiva/.venvs/nex-ai-release/bin/python \
  backend/verify_release_staging.py
```

The script does not start a long-running shared staging service. For a
separately approved staging host, install a staging-specific service and
secret-manager configuration with a distinct database and state directory;
do not reuse `/etc/nex-ai/nex-ai.env` or `/var/lib/nex-ai/workforce.db`.

## Production preflight

From the deployed backend directory, this validates the systemd environment
without printing its values:

```sh
cd /home/shiva/nex-ai/backend
sudo systemd-run --wait --pipe --collect \
  --unit=nex-ai-preflight \
  --property=User=shiva \
  --property=WorkingDirectory=/home/shiva/nex-ai/backend \
  --property=EnvironmentFile=/etc/nex-ai/nex-ai.env \
  --property=Environment=NEX_DATABASE_PATH=/var/lib/nex-ai/workforce.db \
  /home/shiva/nex-ai/backend/venv/bin/python nex_config.py --check
sudo nginx -t
sudo systemd-analyze verify /etc/systemd/system/nex-ai.service
```

These commands must be run on the intended host after reviewing its installed
paths and certificate. They have not been run against a production host.

## Database backup

Choose a new destination. The helper refuses to overwrite an existing backup
or checksum manifest.

```sh
cd /home/shiva/nex-ai/backend
sudo install -d -o shiva -g shiva -m 0700 /var/lib/nex-ai-backups
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
SNAPSHOT="/var/lib/nex-ai-backups/prechange-${STAMP}.db"
sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python \
  -m database backup /var/lib/nex-ai/workforce.db "$SNAPSHOT"
sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python \
  -m database verify "$SNAPSHOT"
```

Retain the `.sha256` sidecar and an independently protected copy of its digest.
Quiesce writers only through an approved maintenance procedure.

## Schema migration

Migration is offline and out of place. Run this in the same shell as the backup
section so `STAMP` and `SNAPSHOT` still refer to the verified backup. Include
`--devices` and/or `--approvals` if separate legacy stores exist; never omit a
populated side store.

```sh
cd /home/shiva/nex-ai/backend
CANDIDATE="/var/lib/nex-ai/recovery/revision11-${STAMP}.db"
CHECK_SNAPSHOT="/var/lib/nex-ai-backups/candidate-${STAMP}.db"
sudo install -d -o shiva -g shiva -m 0700 /var/lib/nex-ai/recovery
sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python \
  -m database migrate "$SNAPSHOT" "$CANDIDATE" --approve
sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python \
  -m database backup "$CANDIDATE" "$CHECK_SNAPSHOT"
sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python \
  -m database verify "$CHECK_SNAPSHOT"
```

Migration approval is an operator decision; these commands are not a migration
approval. Rehearse rollback and compare synthetic counts before any cutover.

## Production deployment

These commands install the reviewed Nginx and systemd templates and frontend
files. They assume the approved backend release is already materialized at
`/home/shiva/nex-ai/backend`; they do not copy or version backend code.

```sh
cd /home/shiva/nex-ai
sudo install -d -o root -g root -m 0755 /var/www/nex-ai
sudo rsync -a frontend/ /var/www/nex-ai/
sudo install -o root -g root -m 0644 deploy/nginx/nex-ai.conf \
  /etc/nginx/sites-available/nex-ai
sudo ln -sfn /etc/nginx/sites-available/nex-ai \
  /etc/nginx/sites-enabled/nex-ai
sudo install -o root -g root -m 0644 deploy/systemd/nex-ai.service \
  /etc/systemd/system/nex-ai.service
sudo install -o root -g root -m 0644 deploy/systemd/nex-ai-alert@.service \
  /etc/systemd/system/nex-ai-alert@.service
sudo nginx -t
sudo systemd-analyze verify \
  /etc/systemd/system/nex-ai.service \
  /etc/systemd/system/nex-ai-alert@.service
sudo systemctl daemon-reload
sudo systemctl restart nex-ai.service
sudo systemctl reload nginx
```

Do not use this sequence until the host, certificate, installed configuration,
service account, backend release contents, database candidate, and rollback
have all been separately reviewed and approved. This legacy deployment
sequence is not a code rollback mechanism. `deploy/release.py` implements
the versioned installation and atomic switch for the cloud profile.

## Health verification

```sh
sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python \
  /home/shiva/nex-ai/deploy/healthcheck.py \
  --url http://127.0.0.1:8000/health \
  --database /var/lib/nex-ai/workforce.db --minimum-free-mib 512
curl --fail --silent --show-error --max-time 10 \
  https://nex-ai.example.com/health
curl --fail --silent --show-error --http2 --max-time 10 \
  https://nex-ai.example.com/billing/plans
systemctl is-active nex-ai.service
```

The health endpoint confirms liveness only. Use the approved synthetic staging
smoke to verify authentication, tenant isolation, API proxying, SSE, WebSocket,
limits, and recovery; do not send live payment or model requests as a health
check.

## Install the operational support units

The health and backup helpers operate on the deployed paths only when invoked.
Install the reviewed timers and log rotation policy during an approved
maintenance window; do not activate them before validating ownership,
permissions, free-space thresholds, journal monitoring, and the existing
Nginx log path. The commands below are prepared instructions and have not been
run:

```sh
cd /home/shiva/nex-ai
sudo install -o root -g root -m 0644 deploy/systemd/nex-ai-alert@.service \
  /etc/systemd/system/nex-ai-alert@.service
sudo install -o root -g root -m 0644 deploy/systemd/nex-ai-healthcheck.service \
  /etc/systemd/system/nex-ai-healthcheck.service
sudo install -o root -g root -m 0644 deploy/systemd/nex-ai-healthcheck.timer \
  /etc/systemd/system/nex-ai-healthcheck.timer
sudo install -o root -g root -m 0644 deploy/systemd/nex-ai-backup.service \
  /etc/systemd/system/nex-ai-backup.service
sudo install -o root -g root -m 0644 deploy/systemd/nex-ai-backup.timer \
  /etc/systemd/system/nex-ai-backup.timer
sudo install -o root -g root -m 0644 deploy/logrotate-nex-ai \
  /etc/logrotate.d/nex-ai
sudo systemctl daemon-reload
sudo systemd-analyze verify \
  /etc/systemd/system/nex-ai.service \
  /etc/systemd/system/nex-ai-alert@.service \
  /etc/systemd/system/nex-ai-healthcheck.service \
  /etc/systemd/system/nex-ai-healthcheck.timer \
  /etc/systemd/system/nex-ai-backup.service \
  /etc/systemd/system/nex-ai-backup.timer
sudo logrotate --debug /etc/logrotate.d/nex-ai
sudo systemctl enable --now nex-ai-healthcheck.timer nex-ai-backup.timer
systemctl list-timers nex-ai-healthcheck.timer nex-ai-backup.timer --no-pager
```

The failure unit writes to the system journal but does not itself page an
operator. Configure and test the host's external alert integration separately.
Check the backup timer's first run, snapshot permissions, checksum, SQLite
integrity, and retention plan before treating it as a recovery control.

The systemd service resource limits in the template are initial guardrails, not
capacity sizing. Confirm CPU, memory, file-descriptor, and task ceilings with
representative workflow/browser load before installing them; adjust the
template to approved host capacity rather than copying blindly.

## Emergency recovery and rollback

For a current-schema data recovery, use the exact `SNAPSHOT` from the approved
backup and keep its `STAMP` in the same shell. Stop writes only through an
approved incident procedure, verify the snapshot, and restore to a new path.
Restore invalidates sessions and device grants; never restore over the active
file. Afterwards delete the accounts again that were deleted since the snapshot, see
[backend storage](backend-storage.md#export-and-deletion-of-an-account).

```sh
cd /home/shiva/nex-ai/backend
RECOVERED="/var/lib/nex-ai/recovery/restored-${STAMP}.db"
sudo systemctl stop nex-ai.service
sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python \
  -m database verify "$SNAPSHOT"
sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python \
  -m database restore "$SNAPSHOT" "$RECOVERED"
sudo install -d -o root -g root -m 0755 \
  /etc/systemd/system/nex-ai.service.d
printf '[Service]\nEnvironment=NEX_DATABASE_PATH=%s\n' "$RECOVERED" |
  sudo tee /etc/systemd/system/nex-ai.service.d/recovery.conf >/dev/null
sudo systemd-analyze verify /etc/systemd/system/nex-ai.service
sudo systemctl daemon-reload
sudo systemctl start nex-ai.service
curl --fail --silent --show-error --max-time 10 \
  https://nex-ai.example.com/health
```

For rollback to a historical schema before accepting writes, use
`python -m database rollback VERIFIED_SNAPSHOT NEW_DESTINATION` and restore the
previous compatible application release before switching the service. After
accepting writes, do not roll back to the historical snapshot; use the
current-schema `restore` procedure and reconcile post-snapshot effects.
Emergency code rollback still requires an operator-held prior release artifact:
the current checkout and service template do not define an immutable previous
release location. Remove the recovery drop-in only after the original database
path is explicitly confirmed:

```sh
sudo rm /etc/systemd/system/nex-ai.service.d/recovery.conf
sudo systemctl daemon-reload
```
