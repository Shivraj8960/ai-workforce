# NEX AI cloud launch package

## Status and assumptions

This is an approval-gated preparation guide, not deployment authorization.
Nothing here provisions cloud resources or changes a live service. No provider,
region, domain, budget owner, or operations contact has been selected, so the
commands below are host-level examples and the cost bands are planning
allowances rather than provider quotes.

Package one reviewed **release commit** and use its full Git ID everywhere below.
Every push runs steps 1 to 3 on a fresh Ubuntu 24.04 machine at GitHub
(`deploy/tests/noble.sh`). The first-boot script, the certificate and the public
switch need a real server and a domain, so they have never run yet.
Use the following sequence on a new host only. Existing installations have
different users and paths; the [legacy runbook](release-runbook.md) is not
an in-place upgrade to this layout.

## Initial topology and sizing

For a first controlled launch, use one Linux VM with Nginx, the static frontend,
and one FastAPI/Uvicorn process. Keep Uvicorn on `127.0.0.1:8000`; use the
existing Nginx TLS template and the local persistent volume for SQLite and
application state. The service template is deliberately limited to one worker:
agent/device WebSocket routing and pending work are process-local, and SQLite
is not a multi-node database. Do not add replicas or a load balancer without a
separate architecture and migration plan.

Starting host allowance:

| Profile | Starting capacity | Planning cost band |
| --- | --- | --- |
| Pilot / low initial traffic | 4 vCPU, 8 GiB RAM, 100 GiB SSD | **$80–$200/month** |
| Larger single-node soak | 8 vCPU, 16 GiB RAM, 200 GiB SSD | **$160–$400/month** |

These deliberately broad bands are not tied to a vendor or region and are not a
quote. They allow for a VM, persistent disk, basic snapshots, and basic
monitoring; they exclude taxes, premium support, significant egress, and all
AI-provider and SMTP usage. Get an exact estimate from the selected provider
before approval. AI usage needs its own provider quota and spend cap.

The systemd template currently sets `CPUQuota=200%`, `MemoryHigh=2G`,
`MemoryMax=3G`, `TasksMax=256`, and `LimitNOFILE=8192`. Keep at least 8 GiB
initially so the OS, Nginx, SQLite, backups, and monitoring have headroom. The
two-browser staging smoke and the [API benchmark](#isolated-checks) exercise
different workloads. The [load test](#load-test) shows what one server carries.

## Network and firewall

Apply inbound rules in both the cloud network security group and the host
firewall. Enforce outbound restrictions at the cloud firewall or with a
host-firewall product that can express the required DNS/FQDN destinations; the
UFW example below is only an inbound baseline. The cloud firewall is the outer
boundary.

| Direction | Allow | Notes |
| --- | --- | --- |
| Inbound | TCP 443 from intended users | Public HTTPS application |
| Inbound | TCP 80 from intended users | HTTP-01 certificate issue/renewal and HTTPS redirect |
| Inbound | TCP 22 only from a named admin VPN/bastion CIDR | Prefer provider console/managed access; never `0.0.0.0/0` |
| Inbound | Everything else denied | In particular, never expose 8000, 11434, 19071, 19080, or 19443 |
| Outbound | DNS, NTP, OS/security updates, certificate renewal | Restrict to approved resolvers/services where supported |
| Outbound | TCP 443 to the selected AI API and approved package/artifact endpoints | Prefer provider FQDN egress controls; avoid broad wildcard rules |
| Outbound | TCP 587 with STARTTLS (or explicitly approved TCP 465) to the selected SMTP relay | No plaintext SMTP or arbitrary relay |
| Outbound | TCP 443 to the dedicated object store and alert receiver | Only when configured |

The application backend must remain loopback-only. Ports `19071`, `19080`,
`19443`, and `11434` belong only to the local staging harness and must not be
copied into a cloud firewall rule. Start with **only** SSH from the admin
network in the cloud firewall. Confirm console recovery and a working non-root
sudo login by public key before provisioning. This profile uses an IPv4 A
record. Do not publish an AAAA record for this IPv4-only Nginx listener.

## 1. Release builder (no deployment)

Use Bash in a reviewed checkout, CPython 3.13 on Linux x86_64. Build from the
approved full Git ID (never the working directory). `VERSION`, sorted paths,
fixed metadata, `SHA256SUMS`, and a detached archive digest identify one
backend/frontend pair. Existing version files cannot be overwritten. Keep the
archive and digest in versioned, write-protected storage; authenticate the
digest independently via the release approval record. A checksum from the same
upload alone cannot authenticate a build.

```bash
set -euo pipefail
REV=$(git rev-parse --verify HEAD)
OUT=$(mktemp -d)
python3.13 -I -B deploy/release.py build --ref "$REV" --output "$OUT"
(cd "$OUT" && sha256sum -c "nex-ai-$REV.tar.gz.sha256")
printf 'Release %s, output %s\n' "$REV" "$OUT"
```

The Ubuntu CI job also publishes `nex-ai-release-<sha>`. Use the artifact
from the intended push; a pull-request build can have a synthetic merge ID.
For an offline Python install, use the exact lock from that release and
`python3.13 -m pip download --only-binary=:all: --require-hashes -r backend/requirements.lock -d "$OUT/wheels"`
on a matching host. Supply `--wheels /srv/incoming/wheels` to `install`.
Playwright downloads Chromium separately; permit its CDN and redirect
destinations during provisioning. The installer checks the unpacked browser,
headless shell and FFmpeg files against `BROWSER_SHA256` before sealing the
release. When upgrading Playwright, independently verify the new binaries and
review the tree hash change alongside the lock. `browser_digest()` excludes
only the path-dependent `.links` registration from the portable hash; the
local installation inventory also covers that registration.

## 2. Approved clean Ubuntu 24.04 LTS amd64 host

Set `REV` and `SHA256` from the approval record, `ADMIN_USER` to the tested
key-based login and `ADMIN_CIDR` to its actual source network. Transfer the
archive through the approved artifact channel into a root-controlled
`/srv/incoming`. Run in one Bash shell. Use the same **verification and
extraction** block for each subsequent version.

```bash
set -euo pipefail
[[ $REV =~ ^[a-f0-9]{40}$ && $SHA256 =~ ^[a-f0-9]{64}$ ]]
A="/srv/incoming/nex-ai-$REV.tar.gz"
printf '%s  %s\n' "$SHA256" "$A" | sudo sha256sum -c -
TOOLS="/srv/nex-tools-$REV"
sudo mkdir -m 0755 "$TOOLS"
sudo tar -xzf "$A" -C "$TOOLS" --no-same-owner --wildcards 'deploy/cloud/*' deploy/release.py
cd "$TOOLS"
```

**First boot only.** The script enables UFW with SSH limited to that CIDR,
disables root/password SSH, validates and reloads SSH, installs signed
nginx.org stable packages (stock Noble Nginx 1.24 is too old), restic,
Certbot, a non-login `nex-ai` account, and a hash-pinned uv tool with managed
CPython 3.13.18. It checks the actual interpreter for SQLite ≥3.38,
`unixepoch()` and JSON support. Use a fresh VM with no pre-existing services
or data. Keep the original SSH session open and confirm a second login.

```bash
sudo bash deploy/cloud/provision.sh --confirm-fresh-host "$ADMIN_USER" "$ADMIN_CIDR"
sudo ufw status verbose
```

**Per release.** For an upgrade set `MODE=--upgrade` instead. Installation
never changes `current`. The private per-release venv is populated from
hash-checked wheels only and `pip check` must succeed. The AppArmor profiles
grant user namespace creation only to the two exact root-installed Chromium
paths. No global user namespace switch or sandbox bypass is required. Profile
loading, non-root rendering, unit validation and the renderer in the real
service sandbox must succeed. An upgrade stops on unit drift; review any
Nginx, systemd, dependency or host policy changes separately.

```bash
MODE=--first-install
PY=/opt/nex-ai/python3
R="/opt/nex-ai/releases/$REV"
sudo "$PY" -I -B deploy/release.py install "$A" --sha256 "$SHA256" --chromium
sudo bash deploy/cloud/prepare.sh "$MODE" "$REV"
sudo "$PY" -I -B deploy/release.py verify "$REV"
```

`backend/requirements.lock` pins the whole runtime closure and wheel
hashes for this target. It was installed in a fresh Python 3.13 environment
with `--require-hashes`; `pip check` reported no broken requirements. For a
different Python version, OS, or architecture, regenerate and verify a
separate lock instead of bypassing hash checking. To refresh this lock, review
the direct requirements and constraints, update deliberately, and rerun the
full regression suite **after** generating it from `backend/` with uv 0.13.17:

```sh
uv pip compile requirements.txt \
  --python-version 3.13 \
  --python-platform x86_64-unknown-linux-gnu \
  --generate-hashes --only-binary :all: \
  --no-header --no-annotate --output-file requirements.lock
```

## 3. Preflight and private activation

Use `deploy/nex-ai.env.example` from the source repository as a field list.
Set `NEX_ENV=production`, set `NEX_TRUSTED_HOSTS` to the public FQDN **and
127.0.0.1** for the health checker, and use only the public HTTPS origin for
CORS and public links. Generate independent JWT, service, rate-limit and
credential-encryption keys. Keep `NEX_DATABASE_PATH` out of the file; the app,
checker and backup job must all use `/var/lib/nex-ai/workforce.db`. Set
`NEX_LEGAL_DIR`, `NEX_ALERT_EMAIL` and a monthly AI spending limit before customers
can register. Do not
override Python, Playwright or systemd settings. Keep desktop execution off.
Do not install the placeholder environment examples. Populate
`/etc/nex-ai/nex-ai.env` only through the approved secret manager, owned by
`root:root` with mode `0600`; do not put secrets in shell history, deployment
arguments, source control, or logs. Validate it without printing values:

```bash
sudo test "$(sudo stat -c '%U:%G:%a' /etc/nex-ai/nex-ai.env)" = root:root:600
sudo systemd-run --wait --pipe --collect --uid=nex-ai \
  --property="WorkingDirectory=$R/backend" \
  --property=EnvironmentFile=/etc/nex-ai/nex-ai.env \
  --property=Environment=NEX_DATABASE_PATH=/var/lib/nex-ai/workforce.db \
  "$R/backend/venv/bin/python" -I -B "$R/deploy/cloud/preflight.py"
```

**First activation only** with approval for an empty database. Never point
this procedure at an existing data store. If a service fails on first start,
the switch removes `current` and leaves the application stopped.

```bash
sudo test ! -e /var/lib/nex-ai/workforce.db
sudo "$PY" -I -B deploy/release.py activate "$REV" --expect none --systemd
sudo systemctl enable nex-ai.service
sudo systemctl start nex-ai-healthcheck.service
curl -qfsS --noproxy '*' http://127.0.0.1:8000/health
```

## AI, SMTP, and billing controls

- Create a dedicated, least-privilege AI project/key with an explicit model,
  usage quota, spend alert, and rotation owner. Set the selected hosted
  provider explicitly; keep customer-supplied providers and provider-backed
  planning disabled unless separately reviewed.
- Use a dedicated SMTP identity and approved relay. Require STARTTLS with
  certificate validation on port 587 (or explicitly approve SMTPS on 465);
  keep credentials in the secret manager. Restrict egress to the selected
  relay where the network platform supports it.
- Staging must use different synthetic credentials and its own database. Never
  copy a production AI key, SMTP password, or environment file into staging.
- Keep `NEX_BILLING_PROVIDER=disabled`,
  `NEX_BILLING_LIVE_ENABLED=false`, and
  `NEX_BILLING_ALLOW_MOCK=false`. No payment collection, customer-data import,
  or payment-provider activation is part of this launch package.
- The documented `verify_integrations.py` probes are opt-in network actions.
  Obtain approval for the exact endpoint and time window first. The AI probe is
  a bounded read-only model-list request; the SMTP probe performs a TLS/auth
  check and does not send a message. Neither probe is a health check.

## 4. Monitoring, backups, and recovery

Before admitting users, connect service and host alerts to a monitored
on-call destination and test delivery. At minimum alert on:

- external HTTPS health failures and sustained 5xx/high response latency;
- service restarts, memory pressure, CPU saturation, disk/inode pressure, and
  free space approaching the healthcheck's 512 MiB minimum;
- TLS certificate expiry and failed renewal;
- a missed daily backup, failed checksum/integrity validation, or backup older
  than the agreed recovery-point objective;
- AI quota/spend thresholds and SMTP relay/authentication failures.

Avoid logging authorization headers, cookies, tokens, prompts, message bodies,
or query strings. The Nginx access template omits query strings; review error
logs and any external log forwarding for sensitive data and apply the approved
retention policy.

Health runs once a minute, backups daily at 02:15 UTC plus up to 15 minutes.
The running app keeps a query-only SQLite connection open without a read
transaction. This keeps the WAL and shared-memory files available to the
read-only health and backup services between requests. Take the online
backup **before** stopping the app; do not relax filesystem permissions or
use `immutable=1` on a live database.
Defaults are a critical journal entry and local snapshots. External delivery
requires separate root-owned `0600` JSON files in `/etc/nex-ai` from the
secret manager and the matching drop-ins. Keep them out of the app environment.
systemd may expose its runtime copy as `0440` with an ACL granting read access
only to the service UID and root. Ordinary group-readable files are rejected;
do not change the permissions of the source files to match the runtime copy.

| File | Required fields |
| --- | --- |
| `notify.json` | `enabled` boolean true, `url` HTTPS endpoint without userinfo/query, `token` dedicated bearer token (24+ characters). Receiver accepts JSON `event` and `unit` and must return 2xx within five seconds. |
| `offsite.json` | `enabled` boolean true, `repository` such as `s3:https://s3.region.example.net/private-bucket/nex-prod`, `password` independent random restic password (≥32 characters), `access_key`, `secret_key`, integer `keep_last` (2–3650 snapshots; 0/default disables pruning). |

Use an existing, dedicated S3-compatible prefix, private TLS, minimum
repository permissions, and independent escrow of the restic password and
application encryption keys. Keep an independent immutable copy if the writer
can prune. Only the verified SQLite snapshot and checksum enter restic.
Each publish downloads its exact snapshot, checks the source digest, schema,
integrity and foreign keys and exercises `restore` before tagged retention.
The newest 14 daily snapshots stay on the server (`--keep 14` in the backup unit and
`offsite.conf`); files with another name, such as a snapshot taken before a change, are
never deleted. Allow space for 16 copies of the database on encrypted storage, and name
both retention times in the privacy policy: deleted accounts stay in backups that long.
The following requires
approved network access, repository initialization **only once**, and approval
for actual backup and test alert delivery. Check receipt at the receiver.

```bash
CUR=/opt/nex-ai/current
offsite() {
  sudo systemd-run --wait --pipe --collect --uid=nex-ai --unit=nex-offsite \
    --property=LoadCredential=offsite.json:/etc/nex-ai/offsite.json \
    "$CUR/backend/venv/bin/python" -I -B "$CUR/deploy/offsite.py" \
    --config /run/credentials/nex-offsite.service/offsite.json "$@"
}
offsite init
sudo install -D -m 0644 "$CUR/deploy/cloud/offsite.conf" /etc/systemd/system/nex-ai-backup.service.d/offsite.conf
sudo install -D -m 0644 "$CUR/deploy/cloud/notify.conf" /etc/systemd/system/nex-ai-alert@.service.d/notify.conf
sudo systemctl daemon-reload
sudo systemd-analyze verify /etc/systemd/system/nex-ai*.service /etc/systemd/system/nex-ai*.timer
sudo systemctl start nex-ai-alert@nex-ai-test.service.service
sudo systemctl start nex-ai-backup.service
sudo systemctl enable --now nex-ai-healthcheck.timer nex-ai-backup.timer
systemctl list-timers nex-ai-healthcheck.timer nex-ai-backup.timer
```

Verify the ID from the successful backup journal against an independently
recorded snapshot. On a separately approved recovery host with compatible
code and credentials, use the same `offsite` function and a **new** destination:

```bash
sudo install -d -o nex-ai -g nex-ai -m 0700 /var/lib/nex-ai/recovery
offsite recover "$SNAPSHOT_ID" "/var/lib/nex-ai/recovery/verified-$SNAPSHOT_ID.db"
```

This revokes historical sessions and devices. It never redirects the running
application. A data cutover requires its own maintenance plan for all three
database consumers, write reconciliation, verified recovery time and approval.

## 5. Separately approved public HTTPS cutover

Only after successful private checks, external monitoring, backup rehearsal,
DNS A record, approved ACME terms and maintenance window: allow TCP 80 at
the cloud edge for HTTP-01. Set `DOMAIN` and `ACME_EMAIL`. The bootstrap site
serves only ACME. The script tests TLS locally before allowing 443 in UFW.
On partial failure keep cloud 443 closed and review the installed site.

```bash
sudo bash deploy/cloud/https.sh --confirm-public-https "$DOMAIN" "$ACME_EMAIL"
sudo certbot renew --dry-run
```

After separate cloud 443 approval, check from outside the VM:

```bash
curl -qfsS --http2 --max-time 10 "https://$DOMAIN/health"
curl -qfsS --http2 --max-time 10 "https://$DOMAIN/billing/plans"
```

## Upgrades and code rollback

Prepare the next artifact using steps 1–3 (`--upgrade`, skip first boot and
first activation). Record the full installed `OLD` ID, keep both release
directories, matching browser policies and prior checksums. Drain public
traffic, quiesce workflows, check for running backup jobs, obtain a verified
prechange snapshot and confirm schema/config compatibility before switching.
One locked `rename` swaps the `current` link shared by Nginx and Uvicorn.
There is a stop/start interval; this is not a zero-downtime deployment.
The old version is reselected and restarted if new service readiness fails.
Check both the actual link and service status after any error or interruption.

```bash
OLD=$(cat /opt/nex-ai/current/VERSION)
sudo "$PY" -I -B deploy/release.py verify "$OLD"
sudo systemctl start nex-ai-backup.service
sudo "$PY" -I -B deploy/release.py activate "$REV" --expect "$OLD" --systemd
sudo systemctl is-active nex-ai
curl -qfsS --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/health"
```

If edge checks or customer workflows regress, keep traffic drained. After
authorization to roll back **code only**, use the recorded IDs, not a fresh
lookup of `OLD`. Repeat private and HTTPS checks before reopening traffic.

```bash
sudo "$PY" -I -B deploy/release.py rollback "$OLD" --expect "$REV" --systemd
sudo systemctl start nex-ai-healthcheck.service
curl -qfsS --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/health"
```

If no compatible prior release exists or recovery fails, keep the site closed.
Never restore a historical snapshot over live writes. No switch runs migration,
restores data or changes payments.

## Isolated checks

On a disposable Linux builder with Nginx ≥1.25.1, OpenSSL, Node 24, `acl` and
restic, run from the reviewed source checkout. Install into a new root without
`--systemd`. Set `A`, `REV`, `SHA256` to the
candidate archive, ID and independently recorded digest. For a two-version
rehearsal install the prior archive there too and run `activate` and `rollback`
as above using `--root "$LAB/host"` before the subcommand and omitting `--systemd`.

```bash
LAB=$(mktemp -d)
python3.13 -I -B deploy/release.py --root "$LAB/host" install "$A" --sha256 "$SHA256"
python3.13 -I -B deploy/release.py --root "$LAB/host" activate "$REV" --expect none
C="$LAB/host/current"
"$C/backend/venv/bin/python" -B -m unittest discover -s deploy/tests -v
NEX_RELEASE_ARTIFACT_DIR="$LAB" "$C/backend/venv/bin/python" -B "$C/backend/verify_release_staging.py"
"$C/backend/venv/bin/python" -I -B "$C/deploy/benchmark.py" --rounds 40
```

The benchmark targets only its own loopback subprocess. It uses eight synthetic
accounts and a mixed five-route request cycle at 1, 4 and 8 clients. The worker
uses at most two CPUs via Linux affinity, an approximation of the service quota.
CPU is worker user+system time as a percentage of one core. RSS is sampled
every 10 ms during the measured requests. The measurements exclude registration,
the load generator's resource usage, Nginx, TLS and external providers.

### Measured reference

On 2027-01-02, an isolated installed release (CPython 3.13, two logical CPUs)
completed 40 rounds per client across
`/auth/me`, `/agents`, `/files`, `/billing/plans` and `/health`:

| Clients | Requests | Requests/s | p50 / p95 / p99 (ms) | CPU | Peak sampled RSS | Errors |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 200 | 421.52 | 2.16 / 3.93 / 4.83 | 90.63% | 105.88 MiB | 0 |
| 4 | 800 | 421.41 | 9.31 / 18.75 / 23.11 | 116.41% | 111.55 MiB | 0 |
| 8 | 1,600 | 414.98 | 23.73 / 36.63 / 42.43 | 118.53% | 119.53 MiB | 0 |

One worker process answers about 420 requests a second; more clients only wait
longer. These short synthetic measurements do not establish a customer capacity target.

### Load test

`deploy/load_test.py` lets many customers work at the same time. Each has the Workforce
page open, all start a job at the same moment, and a backup is taken and restored in
between. The AI model is a stand-in that answers after a fixed time.

```bash
"$C/backend/venv/bin/python" -I -B "$C/deploy/load_test.py" --customers 100 --set NEX_WORKFLOW_CONCURRENCY=12
"$C/backend/venv/bin/python" -I -B "$C/deploy/load_test.py" --customers 10 --jobs 40 --model-seconds 0 --set NEX_WORKFLOW_CONCURRENCY=12
```

On 2027-01-02, with two CPU cores, without Nginx and with 12 tasks at a time:

| Run | Jobs done | Time | Status page p50 / p95 / max (ms) | CPU | Memory |
| --- | ---: | ---: | ---: | ---: | ---: |
| 100 customers start together, model answers in 2 s | 100 of 100 | 82 s | 50 / 901 / 1,268 | 92% | 249 MiB |
| 10 customers, 40 jobs each, model answers at once | 400 of 400 | 121 s | 51 / 81 / 196 | 121% | 202 MiB |

With a real provider, jobs mostly wait for the provider and for a free place among the
`NEX_WORKFLOW_CONCURRENCY` tasks, not for the server.

A database of 2.4 GB (500 customers, 40,000 tasks, 10,000 files) took 19 s to back up
while another program kept writing (the longest single write took 0.4 s), and 13 s to
restore.

## Approval gates and unresolved decisions

Do not proceed to a public launch until all applicable items are explicitly
approved and recorded:

1. Select provider, region, OS image, DNS/domain, admin access path, budget
   owner, and on-call/incident owner. Confirm data residency and retention.
2. Approve the host size, egress policy, firewall rules, AI provider/model and
   spend cap, SMTP relay, certificate renewal method, and monitoring destination.
3. Produce an immutable application release and prior-release rollback artifact;
   verify dependency lock, configuration, host paths, and template versions.
4. Complete representative load/soak testing and the staging smoke on the exact
   release. Staging is not evidence of public DNS, cloud firewall, provider
   capacity, or production recovery.
5. Create and verify an encrypted off-host backup, rehearse restoration to a
   new path, and approve the recovery point and recovery time objectives.
6. Approve a separate production change window. Review installed Nginx/systemd
   configuration, run preflight checks, and obtain a distinct authorization
   before any service enable/restart/reload, database cutover, payment
   activation, or customer-data migration.

Provider-specific provisioning and exact prices remain blocked on the provider
and region selection. Public deployment, production credentials, customer data,
and payment activation remain out of scope until separately authorized.
