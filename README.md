# NEX AI

**Release candidate:** `v1.0.0-rc.1`

NEX AI is a self-hosted AI workforce workspace with customer-scoped projects,
reviewable workflows, a separately paired Local Agent, model/provider controls,
knowledge tools, and organization/billing administration.

This is a release candidate, not a production approval. Live payments are
unavailable. External email and model integrations require separate operator
configuration and authorization.

## Requirements

- Python 3.13 (the release test environment)
- Node.js with the built-in `node:test` runner for frontend tests
- SQLite from Python's standard library
- Playwright Chromium for browser tests and Local Agent browser automation

## Local development

From the repository root:

```sh
python3.13 -m venv .venv
(
  cd backend
  ../.venv/bin/python -m pip install -r requirements-test.txt
)
(
  cd local_agent
  ../.venv/bin/python -m pip install -r requirements.txt
)
export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright-nex-ai"
.venv/bin/python -m playwright install chromium
```

Use a private, disposable database and an ephemeral development signing key.
This example writes state outside the checkout:

```sh
umask 077
mkdir -p "$HOME/.local/state/nex-ai-dev"
chmod 700 "$HOME/.local/state/nex-ai-dev"
export NEX_ENV=development
export NEX_DATABASE_PATH="$HOME/.local/state/nex-ai-dev/workforce.db"
export NEX_JWT_SECRET="$("$PWD/.venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(48))')"
export NEX_REQUIRE_EMAIL_VERIFICATION=false # local development only; no SMTP required
export NEX_BILLING_PROVIDER=disabled
export NEX_BILLING_LIVE_ENABLED=false
```

Start the API in one terminal:

```sh
cd backend
../.venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Serve the static dashboard in a second terminal from the repository root:

```sh
.venv/bin/python -m http.server 8080 --bind 127.0.0.1 --directory frontend
```

Open `http://127.0.0.1:8080`. These development commands are loopback-only;
they do not configure TLS or make the service suitable for exposure to a
network.

## Configuration and integrations

Review [authentication and configuration](docs/authentication.md) before
changing runtime settings. For a local check, set the development variables
above and run this from `backend/`:

```sh
../.venv/bin/python nex_config.py --check
```

The checker validates settings without displaying their values. Keep secrets
in the process environment or an approved secret manager, not in frontend files
or a committed environment file. Production and staging require independent
service, JWT, and rate-limit secrets; exact HTTPS origin and host allowlists;
an encryption key for customer model credentials; and verified SMTP/TLS
configuration.

Payments default to disabled. Stripe/Razorpay test-mode transport classes are
not connected to billing routes; their tests use mocked responses. Live billing
is not implemented. Model provider calls are not automatic on startup; they
require an authorized configured provider. Provider discovery and model
evaluations are explicit actions, and evaluations warn that provider charges or
rate limits may apply. Email delivery requires separately configured SMTP.

## Tests

The Python requirements are pinned through the adjacent `constraints.txt`
files. Install both dependency sets above, then run:

```sh
(cd backend && ../.venv/bin/python -m pytest -q -rs)
.venv/bin/python -m pytest -q -rs local_agent/tests
node --test frontend/test_app_api.test.mjs
```

Set `NEX_TEST_ARTIFACT_DIR` to a private directory outside the repository if
you want the Chromium tests to retain screenshots. Release staging, dependency
audit, and test evidence are described in
[the v1.0.0-rc.1 release notes](docs/releases/v1.0.0-rc.1.md).

## Deployment, storage, and rollback

Do not deploy directly from a developer checkout. Review
[`deploy/README.md`](deploy/README.md), then follow
[`docs/cloud-launch-package.md`](docs/cloud-launch-package.md) and
[`docs/release-runbook.md`](docs/release-runbook.md) only after explicit
operational approval. The cloud launch package documents immutable
backend/frontend archives, hash-locked installation, atomic code switching and
rollback, backups, preflight, TLS/Nginx and systemd setup. Existing database
schema revisions still require an approved offline migration; application
startup does not upgrade an existing database automatically.

The service uses one Uvicorn worker and deployment requires Nginx 1.25.1 or
newer. Packaging and rollback tooling do not constitute production approval;
provider, region, secrets, DNS, public exposure, and operational recovery remain
separate launch decisions.

## Project documentation

- [Authentication and runtime settings](docs/authentication.md)
- [Storage, database migration, and recovery](docs/backend-storage.md)
- [Billing and payment limitations](docs/billing.md)
- [Deployment templates](deploy/README.md)
- [Release runbook](docs/release-runbook.md)
- [Local Agent setup and permissions](local_agent/README.md)
- [Changelog](CHANGELOG.md)
