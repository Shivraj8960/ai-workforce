# Task 10: isolated staging and release evidence

## Scope and safety boundary

Task 10 hardens startup configuration, dependency constraints, worker/upload
limits, CI coverage, migration verification, and local browser/provider tests.
Schema revision 10 adds a digest-only ledger for synthetic payment intents.
Payments remain disabled in the application. Stripe and Razorpay test-mode
transports are not wired to billing routes; tests use mocked responses and
synthetic test credentials only. No external model, email, or payment provider
was contacted for this work.

No production `.env`, credentials, customer database, or customer records were
read. The existing `backend/workforce.db` and `backend/nex_ai.db` were not
opened, backed up, migrated, or modified. No deployment, service restart,
commit, or push was performed.

## Final verification performed

The tests ran in the persistent isolated Python 3.13 environment at
`/home/shiva/.venvs/nex-ai-release`, constrained by the repository's backend
and Local Agent pins. Playwright Chromium is isolated under
`/home/shiva/.cache/ms-playwright-nex-ai-release`.

| Suite/check | Final result |
| --- | --- |
| Complete, unfiltered backend pytest, including Chromium browser tests and mocked Stripe/Razorpay transports | 314 passed; 4 subtests passed; 0 skipped; 70.92 s |
| Complete Local Agent pytest suite, including Chromium browser tests | 46 passed; 7 subtests passed; 0 skipped; 1.47 s |
| Frontend Node tests | 8 passed; 0 skipped; 97.02 ms |
| Disposable loopback HTTPS Nginx/Uvicorn stack | 30 checks passed, including all 27 prior synthetic checks plus HTTP/2 negotiation, rendered SSE bounds, and graceful Uvicorn SIGTERM shutdown |
| Integration-probe and deployment-template unittest suite | 9 passed; provider and SMTP sockets mocked; no external probe |
| Stripe/Razorpay transport + synthetic protocol focused tests | 16 passed; mocked responses only |
| Python dependency consistency (`pip check`) | passed |
| Nginx rendered temporary configuration on Nginx 1.26.3 | passed; HTTP/2 negotiation passed; no deprecation warning |
| systemd template verification | passed |
| GitHub Actions workflow (`actionlint` 1.7.12) | passed with no diagnostics |
| Python compilation, frontend JavaScript syntax, `git diff --check` | passed |

The persistent reports and screenshots are in
`/home/shiva/nex-ai-release-artifacts/2026-12-15/`. JUnit reports are
`backend-results.xml` and `local-agent-results.xml`; logs are
`backend-pytest.log`, `local-agent-pytest.log`, `frontend-node-tests.log`, and
`payment-transport-tests.log`.
The eight browser captures are in `screenshots/`: `command-center-dark.png`,
`command-center-light.png`, `command-center-mobile.png`, `agent-workspace.png`,
`approval-center.png`, `notifications.png`, `deliverables.png`, and
`projects-kanban.png`. The isolated staging run has a timestamped directory
containing its check list, temporary Nginx config-test output, synthetic
database, certificate, and process logs.

The GitHub Actions workflow now installs pinned test dependencies, installs
isolated Chromium, runs backend/Local Agent/frontend checks, and invokes
`pip-audit`, then uploads JUnit and browser artifacts. Runner-specific database,
browser, and screenshot paths are initialized by a step using `RUNNER_TEMP` and
`GITHUB_ENV`; actionlint found no context or YAML errors. CI was not triggered
remotely in this task; no CI run is claimed.

## Deployment-template review

The tracked templates now provide HTTPS termination, same-origin API proxying,
an exact Local Agent WebSocket location, unbuffered workflow SSE, stripping of
browser `X-API-Key` and `X-Device-Credential` headers, loopback-only forwarded
IP handling, a Uvicorn 64 KiB WebSocket frame cap, one worker, and a private
`/var/lib/nex-ai` state directory. Uvicorn uses the `websockets-sansio`
implementation and a 30-second graceful-shutdown budget under a 35-second
systemd stop timeout. The TLS listener uses `http2 on;`, requiring Nginx 1.25.1
or newer. The integration stack exercised a temporary rendered config using
dynamically selected loopback ports and a generated one-day test certificate.
Nginx 1.26.3 accepted it without the former HTTP/2 deprecation warning, and the
HTTP/2 client negotiated and fetched the health route. `systemd-analyze verify`
was run only against the tracked unit.

No installed `/etc` configuration, production `.env`, service state, or live
database was inspected. No live Nginx/systemd operation, reload, restart, or
deployment was performed. Installed files may differ from these templates;
the hostname, certificate paths, `/etc/nex-ai/nex-ai.env`, and service account
still need a separately authorized operational review. The local Nginx 1.26
check passed against the temporary isolated config; no installed configuration
or service was inspected.

## Isolated staging procedure

The final 30-check Nginx/Uvicorn stack ran only on loopback ports, with a
temporary TLS certificate, temporary static root, synthetic credentials, and a
fresh temporary database. It verified static frontend delivery, service-key
stripping, synthetic account creation and JWT authentication, agent listing and
cross-tenant workflow isolation, billing onboarding and paid-checkout rejection,
local workflow planning, authenticated SSE, a synthetic integrity-checked
deliverable, device pairing and WSS heartbeat, transport rejection of frames
above 64 KiB, and synthetic revision-9→10 migration, backup, and restore.
It also verified negotiated HTTP/2 and graceful Uvicorn shutdown. No live model
provider, SMTP server, or payment provider was contacted.

The WSS exercise authenticated and heartbeated a synthetic device; it did not
dispatch a computer command. The workflow smoke created an unapproved draft
and seeded a synthetic deliverable; it did not invoke an external model. The
prior browser regression exercised mocked workflow execution and deliverable
UI. No staging service was deployed outside the temporary local processes.
When a real staging deployment is separately authorized:

1. Provision a disposable staging host/database path. Do not point staging at
   either existing local database or any production copy. For schema rehearsal,
   use a synthetic revision-9 fixture and a new destination only.
2. Install `backend/requirements.txt`, the Local Agent dependencies only on
   test clients, and validate without printing settings:
   `python nex_config.py --check` from `backend/`.
3. Supply secrets through the staging secret manager, not a tracked file.
   Configure `NEX_ENV=staging`, a unique absolute `NEX_DATABASE_PATH`, explicit
   HTTPS origin/CORS/trusted-host allowlists, distinct random service/JWT/rate
   keys, a 32-byte base64 model-credential encryption key, and TLS SMTP.
   Leave `NEX_BILLING_PROVIDER=disabled`,
   `NEX_BILLING_LIVE_ENABLED=false`, provider credentials unset, and model
   provider credentials unset for the synthetic soak.
4. Run the full regression suites against staging-owned synthetic data only.
   Verify health, auth, tenant isolation, workflow pause/cancel/recovery,
   Local Agent pairing/revocation, uploads, backup integrity and restore
   behavior. Do not send real email or provider requests.
5. Collect CI/JUnit output, browser screenshots, configuration-check output,
   backup checksum verification, and test duration/host-resource measurements.
   These should contain no secrets or customer content. A staging launch,
   service restart, real email delivery, model call, payment, or database
   cutover needs separate approval.

## Backup and rollback

For an authorized schema rehearsal or later staging migration, use the offline,
out-of-place procedure in [backend storage](backend-storage.md#offline-procedure):
make a verified SQLite backup, rehearse rollback, migrate only into a new
candidate, check integrity/foreign keys and synthetic record counts, and retain
the untouched source plus checksum. Never overwrite an existing database.
Before accepting writes, rollback means selecting the untouched previous
version/source. After writes, restore only to a new file and account for
revoked sessions/devices and post-snapshot effects. No live migration or
cutover was performed here.

## Readiness verdicts

- **Local development:** ready for synthetic-only work when the documented
  dependencies and isolated test environment are installed. Backend, Local
  Agent, frontend, Chromium, and targeted security/template tests passed with no
  skips in the recorded final run.
- **Isolated staging:** 30-check local synthetic stack passed; no remote
  staging deployment or operational verification was performed.
- **Payments:** disabled in the app; test-mode transports have mocked-response
  regression coverage but are not wired into billing routes.
- **Production:** not assessed or approved. External credentials, deployment,
  live database migration, provider operations, operational monitoring,
  immutable application release/rollback artifacts, and rollback rehearsal
  remain outstanding and require separate authorization.
