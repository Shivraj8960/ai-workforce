# NEX AI

NEX AI is a self-hosted workspace with AI employees. A customer describes a goal, NEX AI
writes a plan, the customer approves it, and the employees do the work and deliver files.

**Status:** not released and not approved for production. Nothing has been published yet,
not even the release candidate `v1.0.0-rc.1`. Changes since then are in the
[changelog](CHANGELOG.md), and the next release is described in
[draft release notes](docs/releases/v1.0.0-rc.2.md), with everything that is still open.

## What it does

- **Work in steps the customer approves.** Eleven built-in employees research, write, analyse,
  plan, build and review. Results are Markdown, text, PDF, CSV, JSON, HTML, Python, JavaScript
  or ZIP files. Plans can be rearranged by dragging before approval. Work can be paused,
  cancelled and planned again.
- **Uses what it is given.** PDF, Word and text files, a searchable knowledge base, and web
  search if the operator sets it up.
- **Connects business apps.** Gmail, Google Calendar, Sheets, Drive and Docs, GitHub, HubSpot
  and WhatsApp Business. The customer approves the exact content of every change, and can
  approve a repeated plan or a harmless list of computer steps once for later runs.
- **Repeats work** on a schedule or when another system, such as n8n, calls.
- **Works on the customer's computer** through the separate [Local Agent](local_agent/README.md):
  browser, files and, on Linux and Windows, the desktop. It is off until the owner turns it on.
- **Accounts and teams.** Two-step sign-in, data export, account deletion, sharing inside a
  team, emails about finished work, and monthly limits for AI spending.

**What it does not do.** Nobody can pay: online payment is switched off and live payment is not
built. Scanned PDFs cannot be read. The interface is in English only.

**What was never tried.** All tests use simulated AI replies and stand-ins for other services.
Real AI providers, search, connected apps, email services, a public server, a real Windows
computer and a Mac are still to be tried.

## Requirements

- Python 3.13
- SQLite 3.38 or newer, which comes with Python
- Chromium for Playwright: PDF files, browser tests and browser work of the Local Agent
- Node.js 24, only for the frontend tests

## Start it on your own computer

From the repository root, on Linux or macOS:

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements-test.txt
.venv/bin/python -m pip install -r local_agent/requirements.txt
.venv/bin/python -m playwright install chromium
```

Keep the database and the keys outside the repository:

```sh
umask 077
STATE="$HOME/.local/state/nex-ai-dev"
mkdir -p "$STATE"
for name in signing encryption; do
  [ -s "$STATE/$name.key" ] || .venv/bin/python -c \
    'import base64, os; print(base64.b64encode(os.urandom(32)).decode())' > "$STATE/$name.key"
done
export NEX_ENV=development
export NEX_DATABASE_PATH="$STATE/workforce.db"
export NEX_JWT_SECRET="$(cat "$STATE/signing.key")"
export NEX_AI_CREDENTIAL_ENCRYPTION_KEY="$(cat "$STATE/encryption.key")"
export NEX_REQUIRE_EMAIL_VERIFICATION=false   # only on your own computer
```

Employees need an AI model. Use [Ollama](https://ollama.com) on the same computer, where
nothing leaves it, or a provider with a key:

```sh
export NEX_AI_PROVIDER=ollama OLLAMA_MODEL=llama3.2:3b
# or: export NEX_AI_PROVIDER=openai OPENAI_API_KEY=...
```

Start the server in the same terminal:

```sh
cd backend
../.venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Start the dashboard in a second terminal, from the repository root:

```sh
.venv/bin/python -m http.server 8080 --bind 127.0.0.1 --directory frontend
```

Open `http://127.0.0.1:8080` and create an account. The dashboard guides you to the first
finished file. Only this computer can reach these two programs. Never open them to a network.

An existing database is not upgraded when the server starts. Use the
[offline procedure](docs/backend-storage.md#offline-procedure), or a new file for a test.

## Settings

`deploy/nex-ai.env.example` lists the settings for a server, and
[authentication and access control](docs/authentication.md) explains the required ones. Check
them from `backend/`. This never shows a value:

```sh
../.venv/bin/python nex_config.py --check
```

Production needs separate secrets, exact HTTPS addresses, an encryption key, a mail server and
a hosted AI provider, and does not start without them. Keep secrets out of the repository and
out of `frontend/`, which is public.

## Tests

From the repository root:

```sh
(cd backend && ../.venv/bin/python -m pytest -q -rs)
.venv/bin/python -m pytest -q -rs local_agent/tests
.venv/bin/python -m pytest -q -rs deploy/tests
node --test frontend/*.test.mjs
```

Do not run them as root, because Chromium's sandbox refuses that. Two of the deployment tests
need `restic` and the `acl` package. Tests of a real desktop are skipped where there is none.
With `NEX_TEST_ARTIFACT_DIR` set to a private folder, browser tests keep screenshots.

## Put it on a server

Start with the [cloud launch package](docs/cloud-launch-package.md) for a new Ubuntu 24.04
server. It builds one release file from a commit, installs it beside the previous one, and
can switch back. Database upgrades are a separate, offline step. Run one server process only.

## Documentation

| | |
| --- | --- |
| [Authentication and access control](docs/authentication.md) | Accounts, settings, who may call what |
| [Storage and recovery](docs/backend-storage.md) | Database, workflows, AI providers, spending limits, knowledge |
| [Billing and teams](docs/billing.md) | Plans, credits, invitations, sharing |
| [Local Agent](local_agent/README.md) | Setup, permissions, supported systems |
| [Computer use](COMPUTER_USE.md) | Screenshots, browser and desktop control, limits |
| [Deployment](deploy/README.md) | Server templates, log, server errors, connected apps, code runner |
| [Cloud launch package](docs/cloud-launch-package.md) | A new server, step by step |
| [Release packaging](docs/release-packaging.md) | Containers and downloadable files |
| [Dependency audit](docs/dependency-audit.md) | Known security notices |
| [Changelog](CHANGELOG.md) | What changed |

Kept as records of earlier work: [release runbook](docs/release-runbook.md) for the older
installation, [staging of the first candidate](docs/task10-staging.md) and
[payment tests](docs/payment-verification.md).
