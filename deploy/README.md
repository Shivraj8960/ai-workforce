# NEX AI Deployment

For a **new Ubuntu 24.04 amd64 host** use the
[cloud launch package](../docs/cloud-launch-package.md) for sizing, firewall,
SSH, HTTPS, installation, secret handling, monitoring, recovery and approvals.
`deploy/release.py` builds one versioned backend/frontend archive from a Git
commit. The cloud scripts render these templates for `/opt/nex-ai/current`
and the non-login `nex-ai` account. The `/home/shiva` installation examples
below are for the legacy layout. Provider and region selection is still
required for exact pricing and cloud-specific provisioning.

## HTTPS edge, frontend, and API proxy

`deploy/nginx/nex-ai.conf` is a same-origin HTTPS template. Before an approved
installation, replace `nex-ai.example.com` consistently with the public host
and provision its certificate at the configured certificate paths. It:

- redirects HTTP to HTTPS and serves the frontend from `/var/www/nex-ai`;
- proxies API requests to loopback Uvicorn on port 8000;
- applies a shared per-client edge rate limit to account authentication routes;
- writes query-string-free access logs with upstream latency for operations;
- proxies `/computer/agent/ws` and the Phase 4 `/computer/agent/ws/{device_id}`
  as WebSockets and disables buffering for the
  authenticated workflow event stream;
- strips service keys, limits the device header to the non-browser observation
  upload route, and overwrites forwarding headers with the Nginx peer address.

The TLS server uses the non-deprecated `http2 on;` directive and therefore
requires Nginx 1.25.1 or newer. Older Nginx releases are not supported by this
template; do not restore the deprecated `listen ... http2` parameter to silence
the version check.

The frontend directory is public static content. Never copy backend files,
environment files, credentials, private keys, or databases into it.

## Runtime configuration and integrations

`backend/requirements.lock` is the hash-checked, fully pinned runtime
dependency set for CPython 3.13 on x86_64 Linux. Install it with pip's
`--require-hashes` option in a clean virtual environment; regenerate and verify
a separate lock for other targets.

`nex-ai.env.example` is a documentation template, not a deployable environment
file. Fill the production values through the approved secret manager and
install them at `/etc/nex-ai/nex-ai.env` as `root:root` mode `0600`. Production
startup requires an explicit hosted `NEX_AI_PROVIDER` and its API key;
`NEX_AI_FALLBACKS` may name at most three additional hosted providers. The
configuration checker validates presence and format but does not contact the
provider. `python verify_integrations.py --provider openai --confirm-network`
performs a separate, bounded read-only model-list request; SMTP verification
uses `--smtp --confirm-network` and never sends a message. Obtain approval for
the specific outbound probe before running it.

Keep `NEX_BILLING_PROVIDER=disabled` and
`NEX_BILLING_LIVE_ENABLED=false`. The separate
`nex-ai-payment-sandbox.env.example` is only for an isolated staging shell.
The explicit `python payment_sandbox.py ... --confirm-network` utility requires
test-mode credentials, a second sandbox enable flag, and a non-production
environment. It creates a test Checkout Session or Order only; it is not
connected to application billing and never completes a payment. Do not place
the sandbox file in the production service environment.

## Health checks, backup timers, and logs

The read-only `deploy/healthcheck.py` checks the loopback `/health` response,
database application/schema identity, WAL mode, and available disk space. Its
systemd timer runs once per minute. `deploy/backup_database.py` creates a
non-overwriting SQLite online snapshot with a SHA-256 sidecar and integrity
verification; its timer runs daily at 02:15 UTC with up to a 15-minute
randomized delay and keeps the newest 14 daily snapshots (`--keep`). Both service units run as `shiva`; the backup directory is
private under `/var/lib/nex-ai-backups`. Failure units write a critical message
to the system journal; external alert delivery still requires a separately
configured monitoring integration.

`deploy/logrotate-nex-ai` retains 30 daily compressed Nginx log files. Review
the local logrotate user/group and Nginx PID path before installation. These
timers, units, log rotation rules, and Nginx logging are templates only; they
are not installed or enabled on a host by this repository.

Install only after a reviewed backup, host-specific path check, systemd/Nginx
validation, and explicit operations approval:

```sh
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
```

Timer activation is a production change and must be separately approved. Check
the first backup artifact and its checksum, and wire journal failures to the
organization's monitored alerting system before relying on this as an
operational control.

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
    sudo install -o root -g root -m 0644 deploy/systemd/nex-ai-alert@.service /etc/systemd/system/nex-ai-alert@.service
    sudo systemctl daemon-reload
    sudo systemd-analyze verify /etc/systemd/system/nex-ai.service /etc/systemd/system/nex-ai-alert@.service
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

### Privacy policy and terms

`deploy/legal` has drafts of both. They describe what this version of NEX AI stores and sends, but
they are not legal advice. Copy them to a folder that the service can read, for example
`/etc/nex-ai-legal` (directories `0755`, files `0644`; `/etc/nex-ai` is closed to the service).
Everything in `[[double brackets]]` is open: your company, providers, countries and periods. Have a
lawyer check the result, then set `NEX_LEGAL_DIR` to that folder and restart.

The server refuses to start while a double bracket is left, so a draft cannot go live by accident.
The texts appear at `/privacy.html` and `/terms.html`. New customers must accept them, and the
version and time are stored in `legal_acceptances`. After a change and a restart, every customer sees
a notice until they accept the new version. Work goes on meanwhile. Keep a copy of each version that
you published: the database has only its number, which `GET /legal` shows as `version`.

Google asks for the address of the privacy policy before it approves an app that reads Gmail or
Drive. Keep the section about Google in it.

### Optional code runner

The Developer employee can have the tests of its projects run before delivery,
and analysts can run short scripts. This is off by default
(`NEX_CODE_RUNNER=disabled`). Generated code never runs in the backend: a
separate service starts one throwaway container for each job, without network,
host files, capabilities or extra packages, as an unprivileged user on a
read-only file system, limited to 512 MiB, one CPU, 128 processes and 60 seconds.

Access to Docker equals root on the host. Only `nex-ai-runner` gets it. Never add
the backend user to the `docker` group. It needs a server with Docker, which
shared web hosting does not offer. After approval, as an operator:

    sudo docker build -t nex-code-sandbox:1 /opt/nex-ai/current/deploy/code_runner
    sudo useradd --system --no-create-home --shell /usr/sbin/nologin nex-ai-runner
    sudo usermod -aG nex-ai-runner nex-ai
    sudo cp /opt/nex-ai/current/deploy/code_runner/nex-ai-code-runner.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now nex-ai-code-runner.service

Then set `NEX_CODE_RUNNER=local` in `/etc/nex-ai/nex-ai.env` and restart
`nex-ai.service`. Containers share the host's kernel. Where untrusted customers
use the platform, install gVisor and add `--runtime runsc` to `ExecStart`, and
rebuild the image regularly for security updates. If the runner is down, files
are still delivered, marked as not tested. A hosted sandbox can replace it by
adding one function to `backend/workforce/code_runner.py`.

### Optional connected apps

Customers can connect business apps, so employees read from them and prepare
changes that the customer approves one by one. This is off by default
(`NEX_APP_CONNECTIONS=disabled`). It needs `NEX_AI_CREDENTIAL_ENCRYPTION_KEY` and
an https `NEX_PUBLIC_ORIGIN`. Many apps accept NEX AI without preparation or work
with an access token. Google, GitHub and HubSpot need one client registered by the operator:

1. Google: in the Google Cloud console, enable the Workspace APIs and their MCP
   services as described in
   <https://developers.google.com/workspace/guides/configure-mcp-servers>, add the
   scopes listed in `backend/workforce/known_apps.py`, and create an OAuth client of
   the type "Web application". Some of these servers are a developer preview, and
   Google reviews apps that ask for Gmail or Drive access before the public may use
   them. Until then, add your testers by name.
2. Use `https://YOUR-DOMAIN/connected.html` as the authorized redirect URI.
3. Put the client into `NEX_APP_OAUTH_CLIENTS` in `/etc/nex-ai/nex-ai.env`, with
   `https://accounts.google.com` as its key, and restart `nex-ai.service`.

Registered clients are used only for the apps listed in the connect form. Other
addresses at the same sign-in server need an access token.

GitHub works without a registered client if the customer enters a fine-grained
access token that is limited to the repositories they want to share.

HubSpot: create an MCP connector in your HubSpot account under Development, MCP
Connectors, as described in
<https://developers.hubspot.com/docs/apps/developer-platform/build-apps/create-a-custom-mcp-connector>,
with the redirect URL above. Put its client ID and secret into
`NEX_APP_OAUTH_CLIENTS` with `https://mcp.hubspot.com` as the key. Each customer
chooses the access when signing in.

WhatsApp Business needs no registration by the operator. The customer enters the
messaging account ID, the phone number ID and a system user token of their own Meta
app (<https://developers.facebook.com/documentation/business-messaging/whatsapp/get-started>).
NEX AI sends approved text templates, and free text within 24 hours after a person
wrote. Meta bills the customer for messages. Templates with pictures, sign-in codes
or changing links cannot be sent from here. NEX AI does not receive WhatsApp
messages or delivery reports itself; n8n can pass incoming messages on, see below.

### Automations and n8n

Customers repeat a completed workflow under Automations. Schedules need no setup.
An automation that another system starts shows an address and a key once. The address
is built from `NEX_PUBLIC_ORIGIN`. In n8n:

1. Add an HTTP Request node with the method POST and the address from NEX AI.
2. Under Authentication choose Generic Credential Type, then Header Auth. Enter
   `X-NEX-Hook-Key` as the name and the key as the value.
3. Send a JSON body of at most 64 KB. Employees read it as data, never as orders.
4. Optional: send a header `Idempotency-Key` with the ID of the event, such as the
   WhatsApp message ID, so that a repeated delivery starts only one run.

The answer 202 means that the run was recorded. Each run waits for approval unless
the customer chose otherwise for this automation.

### View Logs

Show recent backend logs:

    sudo journalctl -u nex-ai.service -n 50 --no-pager

Follow logs live:

    sudo journalctl -u nex-ai.service -f

Every line is one JSON object, so a log service can read it without a special setup. To
send the logs to one, let its collector read the journal unit and the Nginx files. Nothing
is sent anywhere by default.

- Each request has a line with method, route template, status and time. Real paths, query
  strings and customers are never in it.
- Each answer carries its reference in `X-Request-ID`. Customers see the reference when
  something fails on the server, and the Nginx log ends with it. Find everything about it:

      sudo journalctl -u nex-ai.service -o cat | grep REFERENCE

- An error has its type and the places in the code, but never its own text, because that
  can quote a customer or a provider. Only `NEX_ENV=development` shows full texts.

### Server errors

Platform administrators see what failed inside the server under **Account, Server errors**:
each different error once, with a count and the last reference. Marking one as solved hides
nothing: it comes back if it happens again. With `NEX_ALERT_EMAIL` and a mail server the
operator gets an email about new errors, at most one in 15 minutes, and a reminder after a
day if an error goes on.

The list is in `errors.db` beside the database. It is not part of backups, can be deleted at
any time, keeps 30 days and at most 500 errors. Without signing in, as the service user:

    cd backend && venv/bin/python -m observability /var/lib/nex-ai/workforce.db

It cannot report a server that is down. An outside check of `/health` is still needed for that.

### Platform: numbers, unusual use, and help

Platform administrators see under **Platform** how many accounts are active, how much work finished
or failed, what AI calls with your keys cost, and which AI providers fail. **Look at an account**
shows its state, limits, failures and security events. Nothing there shows what customers wrote or
stored, except what they write to you under **Help**.

The server checks every hour, for the last 24 hours:

| Sign | From |
|---|---|
| Wrong passwords at the sign-in of one account | 20 |
| A right password with a wrong second step | 5 |
| Wrong passwords or codes inside a signed-in account | 10 |
| Old sign-in tokens used again | 5 |
| Team invitations from one account | 20 |
| AI calls of one account, if over ten times its usual number | 200 |
| New accounts, if over five times the usual number | 30 |
| Attempts blocked by a rate limit, for each kind | 100 |

A sign also appears once a day among the server errors, and so in the email to `NEX_ALERT_EMAIL`,
without naming the account. The server blocks nobody because of a sign. Look at the account first,
then limit or deactivate it under **Account, Account administration** if that is needed.

`NEX_ALERT_EMAIL` also gets an email when a customer asks for help and no other request waits.
Customers get an email when you answer. Neither repeats a message. Without a mail server, customers
see the answer in their notifications, and you have to look under **Platform** yourself.

### Troubleshooting

If the service fails to start:

    sudo systemctl status nex-ai.service --no-pager
    sudo journalctl -u nex-ai.service -n 50 --no-pager

Check the service configuration and executable paths before restarting. Do not expose secrets from the environment file in logs or support requests.

## Local Agent protocols

The release client in `local_agent/` exchanges a single-use pairing code at
`/computer/agent/pair`, then authenticates `/computer/agent/ws` with the
device bearer token. Its customer routes use a session JWT. The other client,
`backend/local_agent_client.py`, uses the Phase 4 workflow below. Credentials,
devices, command formats and approvals are specific to their protocol.

Phase 4 computer-vision and browser setup, API examples, configuration, and
security limits are documented in [`COMPUTER_USE.md`](../COMPUTER_USE.md).

Phase 4 customer calls require a session JWT and, outside development, the
service key. Send these calls from a trusted backend; the public listener
strips `X-API-Key`. Never distribute it to browsers or agents. On shared GET
paths, the service key selects Phase 4 (or use `?protocol=phase4` in development).
The two command request schemas reject mixed fields. The backend checks
customer ownership for each device, approval, command and history lookup.

### Pairing, requests, and decisions

Pair a device with `POST /computer/agent/devices`:

```json
{"name":"Office computer","permissions":["open_app","capture_screen"]}
```

The response contains a random `device_credential` shown once. Store it as a secret; only its hash is persisted. `GET /computer/agent/devices` lists the current customer's devices. `POST /computer/agent/devices/{device_id}/revoke` revokes the owned device, closes its WebSocket, and cancels pending work.

Request an allowlisted action with `POST /computer/agent/devices/{device_id}/commands`:

```json
{"action":"open_app","payload":{"app_id":"calculator"},"client_request_id":"client-generated-unique-id"}
```

`open_app` accepts only `calculator`, `browser`, or `text_editor`; `capture_screen` accepts `{}`. Both require explicit customer approval. A successful request returns `202`, a `command_id`, `status: "pending_approval"`, and an approval token returned only once. The token must be stored by the client until the decision; the server persists only its hash. `GET /computer/agent/approvals` lists the authenticated customer's pending requests. Approve or deny with `POST /computer/agent/approvals/{request_id}/approve` or `/deny` and body `{"approval_token":"<one-time-token>"}`. Approval is bound to the exact device, action, and payload, expires after five minutes, and is consumed atomically once. An approval does not override device permissions, device connection state, or emergency stop.

Retrieve status and result from `GET /computer/agent/commands/{command_id}`; `GET /computer/agent/commands` returns the latest 100 commands. Responses are scoped to the current customer. The command states are `pending_approval → approved → queued → executing → completed|failed`; rejection moves to `denied`, and expiry, revocation, stop, or safe cancellation moves to `expired` or `cancelled`. On restart, commands previously queued or executing are failed closed, never redispatched. In this validation-only release, every accepted Local Agent response is persisted as `failed` because desktop execution is disabled.

`POST /computer/agent/emergency-stop` stops both protocols for this owner,
cancels pending work and disconnects Phase 4 devices. Release-only resume
does not clear Phase 4's independent stop. The service-authenticated
`POST /computer/agent/emergency-stop/reset` resumes both; Phase 4 devices must
reconnect. A stop cannot guarantee interruption of an in-flight OS action.

### Local Agent WebSocket protocol

The Local Agent connects to `/computer/agent/ws/{device_id}` using its paired credential in an `authenticate` JSON message, then exchanges bounded JSON command/result messages and heartbeats. Production requires `wss`; `ws` is accepted only when `NEX_ENV=development`. The validation-only client can be run with `python local_agent_client.py` after setting `NEX_AGENT_BACKEND_URL`, `NEX_AGENT_DEVICE_ID`, and `NEX_AGENT_CREDENTIAL` in a protected environment file. Do not put credentials in command-line arguments, URLs, source control, or logs. It reconnects with bounded exponential backoff, authenticates on each connection, independently validates the allowlist, and suppresses duplicate command IDs for the lifetime of the client process.

By default, the Local Agent and backend do not execute desktop actions. The protocol rejects unknown actions and malformed payloads, and returns a structured unsuccessful result without using OS APIs. Desktop adapters remain fail closed until opt-in environment gates, capability reporting, authorization, approval, dispatch, validation, cancellation, and security tests are enabled and reviewed end-to-end.

### Controlled desktop execution

Desktop execution is disabled unless all of the following are configured:

```env
NEX_DESKTOP_EXECUTION_ENABLED=true
NEX_DESKTOP_EXECUTION_PROFILE=approved
```

The Local Agent must also report the capability through the authenticated WebSocket and must not run as root. Wayland input and active-window automation are intentionally not implemented as bypasses: X11 requires `xdotool`, while Wayland screen capture requires `grim` and an explicit `NEX_DESKTOP_ALLOW_WAYLAND_CAPTURE=true` setting.

| Action | Payload | Runtime condition | Privacy/bounds |
|---|---|---|---|
| `open_app` | `{"app_id":"calculator|browser|text_editor"}` | Opt-in enabled; allowlisted executable found | Fixed executable names; no shell or arbitrary paths |
| `capture_screen` | `{}` | X11 or explicitly enabled Wayland capture | Writes only to configured capture directory, removes the file after hashing, max 20 MiB |
| `get_active_window` | `{}` | X11 with `xdotool` | Returns title only, bounded to 200 characters |
| `input_text` | `{"text":"..."}` | X11 with `xdotool` | 1-500 characters; no keylogging or clipboard collection |
| `read_file` | `{"path":"relative/path"}` | Explicit filesystem roots | 64 KiB text limit; symlinks and credential/profile paths denied |
| `write_file` | `{"path":"relative/path","content":"..."}` | Explicit filesystem roots | 64 KiB UTF-8 limit; symlinks and credential/profile paths denied |

Configure restricted filesystem roots as a platform path-list, for example:

```env
NEX_DESKTOP_FS_ROOTS=/srv/nex-ai-workspace:/home/nex-agent/shared
NEX_DESKTOP_CAPTURE_DIR=/home/nex-agent/captures
```

Restrict the capture directory and filesystem roots to dedicated non-privileged directories. `.ssh`, profile/config directories, keyrings, `.env`, `.netrc`, credentials, secrets, and password files are denied. The runtime does not accept executable paths, shell commands, shell redirection, environment-variable expansion, credential paths, or root execution.

### Persistence, limits, and scaling

SQLite migrations are versioned and transactional. Back up `workforce.db` before deploying; migrations preserve valid data and abort rather than silently dropping orphaned records. Foreign keys are enabled on backend connections. Device credentials and approval tokens are hashed; audit rows record lifecycle, rejection, revocation, rate-limit, and emergency-stop events without recording credentials. Current per-customer limits are five pairings/hour, twenty command requests/minute, ten approval attempts/minute, ten WebSocket authentication attempts/minute, and 120 WebSocket messages/minute.

The authenticated WebSocket registry and pending-command futures are process-local. Run exactly one backend worker/replica for this feature; multiple workers cannot safely route a command to a device connected to another worker. A future multi-worker deployment should use Redis (or equivalent) for expiring device connection leases/heartbeats, per-device command streams, result routing, and atomic dispatch/cancellation claims, while keeping SQL as the durable source of truth for ownership, permissions, approvals, command state, and audit history. Redis must not become an authorization source, and commands must not be replayed automatically after a worker restart.

The two WebSocket endpoints share the 64 KiB transport ceiling. The Phase 4
parser independently enforces its original 8 KiB limit before decoding JSON.
