# NEX AI storage and recovery

The FastAPI application uses `backend/workforce.db` (or `NEX_DATABASE_PATH`).
Use a private local directory on a filesystem supporting SQLite WAL and Linux
file locks. Use one ASGI worker: the device connections, heartbeat timers and
pending command futures belong to that worker. The worker holds an exclusive
advisory lock while running. A second worker must not recover the first one's
tasks. Startup may bootstrap an empty file, never upgrade an existing schema.
Importing `main` does not initialize storage.

The application schema is at revision **4**. Revision 3 adds identity, sessions,
one-time challenges, security events, workspace files, and API usage. Revision
4 adds persistent workforce profiles, task controls and progress, workflow
state projections, inter-agent messages, and provider-call metrics. The
separate device/approval library format remains at revision 2. Older
application databases need the offline procedure below. Previously issued
stateless access tokens cannot be used with the new service. Existing customers
keep their password hashes and sign-in eligibility; their addresses are not
marked verified. The migration stops for review if pre-RBAC records have
non-customer role labels. It never converts those labels into new privileges.

## Offline procedure

Use `python -m database` from `backend/`. All destinations below must be
**new** files in a private directory. No utility replaces a database. The
source, verified backups and previous application version are the rollback set.

1. With separate authorization, quiesce all writers. Inventory the exact
   workforce, device and approval paths. Keep each workspace separate. For
   each source run `python -m database backup SOURCE SNAPSHOT`, then
   `python -m database verify SNAPSHOT`. The SQLite backup API includes
   committed WAL pages. Protect the SHA-256 sidecar with the backup, keep an
   independent trusted copy of the digest, and restrict access like the source.
2. Rehearse `python -m database rollback SNAPSHOT REHEARSAL` for each file.
   Verify the old schema, counts, integrity, authentication and tenant samples
   offline. Rollback reproduces the pre-migration state, including grants:
   use it **only before accepting any new writes**.
3. Only after integrity, rollback rehearsal and explicit migration approval,
   run `python -m database migrate SNAPSHOT CANDIDATE --approve` with
   `--devices DEVICE_SNAPSHOT` and `--approvals APPROVAL_SNAPSHOT` for the
   corresponding legacy stores if present. Never omit a populated side store.
   This builds a separate candidate, verifies relationships and aborts on
   unsupported schemas, unknown owners, invalid dependencies or duplicates.
   Resolve discrepancies offline under a separate data-handling decision;
   never infer ownership. No legacy data is automatically imported at startup.
4. Before cutover, compare counts and exercise JWT login, project isolation,
   dependencies, history, memory, device revocation and single-use approval
   checks on an isolated copy. If validation fails, use the untouched old
   version and source set or the verified rollback files. Selecting a candidate,
   changing service configuration and restarting require separate authorization.
5. For disaster recovery of a current-version database use
   `python -m database restore SNAPSHOT RECOVERED`. This invalidates outstanding
   sessions, refresh grants, reset/verification links, approvals, pairing
   codes and devices because a snapshot can predate their consumption or
   revocation. Re-pair devices and reconcile post-snapshot
   changes (including accounts and externally completed work) before service.
   Never replay external effects automatically. Startup records interrupted
   runs as failed; previously approved runs require a fresh decision.

## API boundaries

See [Authentication and access control](authentication.md) for account
endpoints, session deadlines, browser and SMTP settings, and administrator
provisioning. Production `/` and API documentation require the service key.
Customer routes require an active customer's session-bound bearer JWT. These
include employees, projects, both planners, tasks and decisions, workforce, agent history/memory,
computer actions/audit, pairing-code issuance, device listing and revocation.
The existing `/computer/agent/ws` protocol uses the dedicated device bearer
credential and `agent_hello` (64 KiB limit, 10 s hello, 20/45 s heartbeat).
Use TLS in production. Device tokens and pairing codes are stored as hashes;
command approvals bind owner, category, action and payload fingerprint.

## Workforce providers

Workforce settings are server-side only. Choose an authorized provider with
`NEX_AI_PROVIDER`; optional `NEX_AI_FALLBACKS` is an ordered comma-separated
allowlist (at most three fallback providers). Agent profiles may select only
providers in that authorization list. Fallback stops after partial streamed
output and does not splice responses. `NEX_AI_TIMEOUT` bounds each provider
request, `NEX_AI_STREAM=true` enables streaming, and provider-specific model
overrides use `<PROVIDER>_MODEL`.

| Provider | Credential setting | Default model |
| --- | --- | --- |
| OpenAI | `OPENAI_API_KEY` | `gpt-4o-mini` |
| Anthropic | `ANTHROPIC_API_KEY` | `claude-sonnet-4-6` |
| Gemini | `GEMINI_API_KEY` | `gemini-2.5-flash` |
| Groq | `GROQ_API_KEY` | `llama-3.3-70b-versatile` |
| NVIDIA NIM | `NVIDIA_API_KEY` | `meta/llama-3.3-70b-instruct` |
| OpenRouter | `OPENROUTER_API_KEY` | `openai/gpt-4o-mini` |
| Ollama | None (local loopback only) | `llama3.2:3b` |

Provider credentials belong in the backend's secret manager/environment, never
the browser or SQLite. External provider calls remain disabled unless an
authorized provider and its credential are configured. Ollama is restricted to
the local `127.0.0.1:11434` endpoint.
