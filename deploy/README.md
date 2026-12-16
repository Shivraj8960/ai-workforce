# NEX AI Deployment

## HTTPS edge, frontend, and API proxy

`deploy/nginx/nex-ai.conf` is a same-origin HTTPS template. Before an approved
installation, replace `nex-ai.example.com` consistently with the public host
and provision its certificate at the configured certificate paths. It:

- redirects HTTP to HTTPS and serves the frontend from `/var/www/nex-ai`;
- proxies API requests to loopback Uvicorn on port 8000;
- proxies `/computer/agent/ws` as a WebSocket and disables buffering for the
  authenticated workflow event stream;
- removes browser-supplied `X-API-Key` and `X-Device-Credential` headers and
  overwrites forwarding headers with the Nginx peer address.

The TLS server uses the non-deprecated `http2 on;` directive and therefore
requires Nginx 1.25.1 or newer. Older Nginx releases are not supported by this
template; do not restore the deprecated `listen ... http2` parameter to silence
the version check.

The frontend directory is public static content. Never copy backend files,
environment files, credentials, private keys, or databases into it.

The template is not the installed Nginx configuration. The installed paths are
`/etc/nginx/sites-available/nex-ai` and `/etc/nginx/sites-enabled/nex-ai`.
Installed configuration and service state must be reviewed separately before
any change; this repository does not establish that they match the template.

### Approved installation or update procedure

These commands are operational examples, not authorization to run them. Take
an operator-controlled backup of the installed configuration first. Confirm
the hostname, certificate paths, static root, backend port, and rollback plan.
Do not reload or restart a live service without separate approval.

    sudo install -d -o root -g root -m 0755 /var/www/nex-ai
    sudo rsync -a frontend/ /var/www/nex-ai/
    sudo install -o root -g root -m 0644 deploy/nginx/nex-ai.conf /etc/nginx/sites-available/nex-ai
    sudo ln -sfn /etc/nginx/sites-available/nex-ai /etc/nginx/sites-enabled/nex-ai
    sudo nginx -t
    # Only after explicit approval and successful validation:
    sudo systemctl reload nginx

Review the target directory before copying so unrelated files are preserved.
To roll back, restore the saved
Nginx file and frontend artifact, run `sudo nginx -t`, and reload only after
explicit approval.

The deployment template listens on ports 80 and 443. Do not use the old
plaintext port-8080 check as evidence of HTTPS, API, WebSocket, or SSE readiness.
## Backend service

NEX AI uses systemd to manage the FastAPI backend.

### Service configuration

Tracked service definition:

`deploy/systemd/nex-ai.service`

Installed service definition:

`/etc/systemd/system/nex-ai.service`

The template reads non-secret and secret runtime settings from
`/etc/nex-ai/nex-ai.env`, fixes the database default under
`/var/lib/nex-ai/`, runs as `shiva`, and binds one Uvicorn worker to
`127.0.0.1:8000`. It limits WebSocket messages to 64 KiB, trusts forwarded
headers only from loopback, and gives the backend read-only access to the
checkout plus a private state directory. The environment file must not
override `NEX_DATABASE_PATH` except during an explicitly approved recovery.

### Approved install or update procedure

The following steps require a separately approved maintenance window. Do not
read or print the environment file when validating it; use the configuration
checker, which reports only success or fixed validation errors.

    sudo install -d -o root -g root -m 0750 /etc/nex-ai
    # Populate /etc/nex-ai/nex-ai.env through the approved secret manager.
    # The resulting file must be owned by root:root and mode 0600.
    sudo install -o root -g root -m 0644 deploy/systemd/nex-ai.service /etc/systemd/system/nex-ai.service
    sudo systemctl daemon-reload
    sudo systemd-analyze verify /etc/systemd/system/nex-ai.service
    sudo systemd-run --wait --pipe --collect \
      --property=User=shiva \
      --property=WorkingDirectory=/home/shiva/nex-ai/backend \
      --property=EnvironmentFile=/etc/nex-ai/nex-ai.env \
      --property=Environment=NEX_DATABASE_PATH=/var/lib/nex-ai/workforce.db \
      /home/shiva/nex-ai/backend/venv/bin/python nex_config.py --check

Start only after the environment, isolated database path, and rollback have
been reviewed and approved:

    sudo systemctl enable --now nex-ai.service
    systemctl is-active nex-ai.service
    curl --fail --silent --show-error --max-time 5 http://127.0.0.1:8000/health

For an existing service, do not use `enable --now` as an update command. Install
the reviewed template, validate it, then restart only with explicit approval.
The command above checks loopback liveness only; it does not validate the
public TLS proxy, customer authentication, WebSocket, SSE, or database recovery.

### Isolated local staging

Use a new synthetic database, separate loopback ports, and a temporary TLS
certificate. Keep the live system Nginx and systemd units untouched. The
staging environment must use `NEX_ENV=staging`, an isolated absolute
`NEX_DATABASE_PATH`, synthetic credentials, and
`NEX_BILLING_PROVIDER=disabled`. Do not run provider/SMTP probes unless the
endpoint owner separately approves the outbound connection; the utility
`python verify_integrations.py` requires `--confirm-network` and never sends an
email or payment.

## Database backup and rollback

Run these operations only against a separately approved source. The source,
snapshot, manifest, and destination must be explicit paths; never overwrite a
database. The offline helpers verify SQLite integrity and SHA-256 manifests.

    sudo install -d -o shiva -g shiva -m 0700 /var/lib/nex-ai-backups
    sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python -c \
      'from database.maintenance import backup; backup("/var/lib/nex-ai/workforce.db", "/var/lib/nex-ai-backups/prechange.db")'
    sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python -c \
      'from database.maintenance import verify; verify("/var/lib/nex-ai-backups/prechange.db")'

For a supported historical-schema rollback, create a new file rather than
replacing the source:

    sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python -c \
      'from database.maintenance import rollback; rollback("/var/lib/nex-ai-backups/prechange.db", "/var/lib/nex-ai/recovery/rollback.db")'

For a current-schema restore, use a new recovery destination; restore revokes
sessions and devices and expires pending approvals:

    sudo install -d -o shiva -g shiva -m 0700 /var/lib/nex-ai/recovery
    sudo -u shiva /home/shiva/nex-ai/backend/venv/bin/python -c \
      'from database.maintenance import restore; restore("/var/lib/nex-ai-backups/prechange.db", "/var/lib/nex-ai/recovery/restored.db")'

The commands above are examples, not a production backup or restore approval.
Before an approved cutover, stop writes through an approved service procedure,
verify the source identity and manifest, rehearse on a synthetic copy, and
select the recovered path through a separately reviewed service configuration.
Never restore over the active database.
    sudo systemd-analyze verify /etc/systemd/system/nex-ai.service

### Controlled release operations

Use the command sequence in [the release runbook](../docs/release-runbook.md).
Its startup, deployment, restart, rollback, and database commands are operator
instructions only; they were not run against an installed service or database.
