# NEX AI storage and recovery

The FastAPI application uses `backend/workforce.db` (or `NEX_DATABASE_PATH`).
Use a private local directory on a filesystem supporting SQLite WAL and Linux
file locks. Use one ASGI worker: the device connections, heartbeat timers and
pending command futures belong to that worker. The worker holds an exclusive
advisory lock while running. A second worker must not recover the first one's
tasks. Startup may bootstrap an empty file, never upgrade an existing schema.
Importing `main` does not initialize storage.

The application schema is at revision **27**. Revision 3 adds identity, sessions,
one-time challenges, security events, workspace files, and API usage. Revision
4 adds persistent workforce profiles, task controls and progress, workforce
state projections, inter-agent messages, and provider-call metrics. Revision 5
adds tenant-owned autonomous plans, a durable workflow queue, approval
digests, execution budgets and reservations, emergency controls, bounded event
history, and QA-tracked deliverables. Revision 6 adds owner-scoped knowledge
bases, explicit workforce and agent permissions, versioned document ingestion,
SQLite FTS indexes, optional embeddings, durable indexing jobs, retained memory,
retrieval audit events and source citations. Revision 7 adds owner-scoped device
capability snapshots, permission grants, connection events, immutable computer
commands and checkpoints, browser session metadata, and durable automation
audit events. Revision 8 adds tenant-scoped model preferences, encrypted
provider credentials, model inventory, circuit breakers, response cache and
evaluation records. Revision 9 adds plans, subscriptions, organization
membership, invoices, refunds, credit journals, usage and notification records.
Revision 10 adds an immutable, digest-only ledger for synthetic Stripe and
Razorpay operation intents; its schema constraints record zero network attempts.
Revision 11 incorporates the Phase 4 agent schema. Revision 12 adds an
owner-scoped append-only provider-operation event ledger with bounded state
transitions, request/idempotency/payload digests, owner-safe foreign keys and a
zero-network-attempt constraint. It stores no credentials or request bodies.

| Revision | Adds |
| --- | --- |
| 13, 15 | HTML deliverables; workspace files up to 10 MiB |
| 14 | The five newer built-in employees |
| 16 | Connected apps and their requests |
| 17 | Automations |
| 18, 19 | Steps on a customer's computer; recordings and approval rules |
| 20 | Account deletion |
| 21 | AI spending and limits |
| 22 | Emails about work |
| 23 | Two-step sign-in |
| 24 | Sharing inside a team |
| 25 | Accepted versions of the terms and privacy policy |
| 26 | Requests for help, and indexes for the operator's numbers |
| 27 | Customers' ratings of finished work |

An approved offline import
accepts a complete unversioned Phase 4 workforce store with migration ledger
1–8. Its ledger and browser sessions become `agent_schema_migrations` and
`agent_browser_sessions`, separate from release automation `browser_sessions`.
Older or unknown layouts fail closed. Restore revokes both device types.
The separate device/approval library format remains at revision 2. Older
application databases need the offline procedure below. Previously issued
stateless access tokens cannot be used with the new service. Existing customers
keep their password hashes and sign-in eligibility; their addresses are not
marked verified. The migration stops for review if pre-RBAC records have
non-customer role labels. It never converts those labels into new privileges.

## Export and deletion of an account

`backend/account_data.py` exports and erases one account. Both work on the list of
owned tables in `schema.py`, so a new table is included from the start. Column names that
end in `hash`, `sha256`, `digest`, `ciphertext`, `key_version`, `fingerprint`, `access_id`
or `lease_token` are never exported: give a new column with a secret such a name, and
see `test_nothing_secret_can_reach_an_export`.

Deletion runs in one transaction. It removes every row of the owner, memberships and
invitations of that person in other teams, and the words in the search indexes. SQLite
overwrites deleted content (`secure_delete`), and the write-ahead log is emptied.
What stays is the accounting: subscriptions, checkouts, invoices, refunds (with the
reason that was typed in), the credit ledger and payment provider events. They point to
an account row that has only its number, and no name, address or password. Revision 20
marks that row (`customers.deleted_at`), refuses any change to it, and ignores rows
that late work tries to add to the account.

An account cannot be deleted while other people are in its team, while a payment is
open, or while a plan still renews.

**Backups.** A deleted account is still in backups made before. Set a retention time
for backups that fits your privacy policy. After restoring an older backup, delete the
accounts again that were deleted since: the server log has a line `Account deleted: ID`
for each. Deactivate them as platform administrator, then choose "Delete permanently".
Keep that log at least as long as the backups.

## Offline procedure

Use `python -m database` from `backend/`. All destinations below must be
**new** files in a private directory. No utility replaces a database. The
source, verified backups and previous application version are the rollback set.
Schema revision 27 was rehearsed against temporary synthetic databases only;
no deployed or customer database was opened, backed up, migrated or changed.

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

Do not run this procedure against a live database without a separate
authorization. Revision changes remain offline, out-of-place operations; no
startup code upgrades an existing database.

## API boundaries

See [Authentication and access control](authentication.md) for account
endpoints, session deadlines, browser and SMTP settings, and administrator
provisioning. Production `/` and API documentation require the service key.
Customer routes require an active customer's session-bound bearer JWT. These
include employees, projects, both planners, tasks and decisions, workforce, agent history/memory,
computer actions/audit, pairing-code issuance, device listing and revocation.
Autonomous workflow analysis, plan approval, execution control, event and
deliverable routes also require the customer's bearer session and scope records
by owner. Knowledge-base, document, memory, search, retention, usage and citation
routes likewise require the customer session and owner-scoped records.
The existing `/computer/agent/ws` protocol uses the dedicated device bearer
credential and `agent_hello` (64 KiB limit, 10 s hello, 20/45 s heartbeat).
Use TLS in production. Device tokens and pairing codes are stored as hashes;
command approvals bind owner, category, action and payload fingerprint.

## Autonomous workflows

`POST /workflows/analyze` creates a bounded, editable draft. It does not start
work. Provider-assisted planning is off by default and requires the explicit
server setting `NEX_AI_PLAN_WITH_PROVIDER=true`; model output is schema-checked
and falls back to a conservative rules-based plan. A customer must resolve
clarification requests, review the plan, and approve its exact digest before
`POST /workflows/{id}/start` can enqueue tasks. Typed tools continue to require
their separate task-level approval.

The single-process dispatcher claims ready tasks under SQLite's writer lock,
does provider or tool I/O outside the transaction, and fences result
publication by run ID. The worker resumes eligible interrupted work and marks
exhausted work failed; it never replays a completed external action. Pause,
resume, cancel, account/project emergency stops, deadlines, task/workflow
parallelism, token/output limits, cost reservations, tool-call limits and
bounded retries are enforced server-side. Replanning is limited by the
customer's configured maximum and requires a fresh plan approval.

Agents return each file between `=== FILE: name ===` and `=== END FILE ===`
markers. Only that content is published; the `NEXT AGENT CONTEXT` handoff stays
in the task result for later agents. Supported formats are md, txt, pdf, csv,
json, py, js, html and zip. The server renders PDF from Markdown with sandboxed
Chromium (offline, JavaScript off) and builds ZIP archives from individual
files; models never supply binary data. A file that fails its format check goes
back to its author with the reason, within the same correction limit as a
review. HTML is only ever served as a download and previewed as source text.
A reused file name gets a number, so earlier work is not replaced.

Every workspace starts with eleven employees: Researcher, Analyst, Writer,
Designer, Executor, Reviewer, Developer, QA Engineer, Project Manager, Marketer
and Sales. Specialties are validated by the application; revision 14 leaves only
a format check in SQLite. The Developer and QA Engineer can run code only with the
optional runner described below. Otherwise their instructions forbid claiming that
they did.

### Tools an agent uses by itself

A plan task may list `allowed_tools`. Approving the plan grants exactly those
tools to that task, and a replan can only remove them. They are read-only:
`web_search` and `open_page` for researchers, developers, marketers and sales,
`calculate` for analysts, executors, developers, project managers, marketers and
sales, and `statistics` for analysts and marketers. Tools with side effects are not available
here; they remain separate typed tasks with exact approval.

The agent asks in plain text (`=== TOOL: name ===`, JSON, `=== END TOOL ===`),
so no provider-specific tool support is needed. Only the model's own reply is
read as a request. Results are returned to it as quoted, untrusted data. One
task run makes at most 8 requests. Each executed call uses one unit of the
workflow's `tool_budget`, and no tools are offered once half of the task's
tokens are spent, so the final answer still fits. Every request, including a
refused one, is recorded as a `tool.called` workflow event.

Web tools run only while external sharing is allowed in the Knowledge settings;
this is checked again before every call. `open_page` fetches only an exact
address that a search returned or the objective contains, through the same
pinned public-address checks as source validation, with a 20 second and 1 MiB
limit. Addresses that were opened are marked accessible in
`source_validation`; the claims on them are never marked verified.

`ask_colleague` runs one model call as another employee of the workspace, inside
the token budget, tool budget and deadline of the task that asked. The colleague
has no tools and cannot delegate further. If its provider is external, external
sharing must be allowed.

With `NEX_CODE_RUNNER=local`, the tests inside a ZIP project run in the isolated
runner described in `deploy/README.md` before the review. Failing tests return to
the author with their output, and a project whose tests still fail is not
delivered. Each ZIP records whether its tests passed, were missing or could not
run, for example because they need a package the sandbox lacks. Analyst, Developer
and QA may also use the `run_code` tool for short scripts.

With `NEX_APP_CONNECTIONS=enabled`, a customer can connect business apps that
offer the Model Context Protocol over https (revision 2026-07-28, or the older
revisions with a handshake). `app_connections` stores the address and every
credential only as ciphertext bound to the customer and the connection, with the
key described under AI credentials; the API never returns them. Requests go to
the checked public address, on port 443, without following redirects.

Each tool starts as `off`. The customer sets it to `read` (runs during a task) or
`approve`. What an app says about its own tools is shown, but never grants
anything, and a tool whose definition changed is switched off again. An employee
reaches an app only if the approved plan grants `app:<name>` to the task. A call
to an `approve` tool is not sent: `app_actions` records the exact request, which
a trigger keeps unchanged. Approving it in the approval center sends that request
once. Requests expire after seven days. If the connection breaks after sending,
the outcome is recorded as unknown and nothing is repeated.

`automations` holds the exact plan, objective and budgets of a workflow that
completed, and starts it on a schedule or when another system calls. A trigger
keeps that content unchanged, and its digest is checked before every run. In mode
`ask` each run waits for approval as a draft. In mode `run` the customer approved
this one plan for every run. Typed tools and app changes that need an exact
approval still wait for one. Schedules follow the customer's time zone. A schedule
skips a run while the previous one is open, or when the service was down for more
than six hours, and three failures in a row pause it. Each run is recorded in
`automation_runs` before its workflow exists, so a restart neither loses nor
repeats it.

`POST /hooks/{automation}` accepts only the header `X-NEX-Hook-Key`, whose hash is
stored. The key opens nothing else, and a customer session is refused there. JSON
up to 64 KB becomes a workspace file that the employees read as untrusted data; it
cannot change the objective or the plan. `Idempotency-Key` makes a repeated
delivery harmless. At most five runs of one address may be unfinished. Event files
of finished runs are deleted after the next twenty.

A replan keeps completed tasks. A failed task that was too large for one attempt
(time, output or tool limit, or repeated corrections) gets a preparatory task,
and its own estimate is divided between both. The failure reason is added to the
retried task. Customers may edit the replan and add tasks without typed tools or
files, using only tools the plan already grants; existing tasks cannot be
removed. Approval shares the remaining token and cost budget between unfinished
tasks. With `NEX_AI_PLAN_WITH_PROVIDER=true`, the planner model may propose one
to three steps, which pass the same checks or are ignored.

Files attached to a request may be UTF-8 text, PDF or Word (`.docx`), up to
10 MiB each. Every task of that workflow may use `read_attachment`, which reads
a file in parts or lists the places of given words. It reaches only the attached
files. An external AI provider receives their text only while external sharing
is allowed. PDF and Word files are read by `workforce/document_reader.py` in a
separate process without environment variables, limited to 1 GiB of memory,
20 CPU seconds, 30 seconds in total and two documents at a time. The first 500
pages or 400,000 characters are read. Scanned documents need text recognition,
which is not included, and are refused with that reason.

Search needs `NEX_SEARCH_PROVIDER` (`tavily` or `brave`) and
`NEX_SEARCH_API_KEY`. Startup refuses a half-set pair. Without them, plans do
not offer search and agents are told that they cannot search.

Each task's token limit is its share of the approved workflow budget. File
output is also capped by the model's configured `max_output_tokens` (4,096 when
unknown, 16,384 for models that think). Set it in `NEX_AI_MODEL_METADATA` for models that should write longer
files.

Reviews use JSON mode when a model has passed the structured-output evaluation,
and plain text otherwise. Both are parsed with the same strict verdict check.

Workflow events are available as authenticated reads and a resumable
`text/event-stream`. Reviewed artifacts are stored in the customer's file
space, limited to 1 MiB each, checked against their declared format and
reviewer acceptance, and served through an owner-scoped authenticated download
route with SHA-256 verification. Provider pricing is only budgeted when the
server has configured finite, non-negative
`NEX_AI_INPUT_COST_PER_1K_USD` and `NEX_AI_OUTPUT_COST_PER_1K_USD` rates; no
pricing is inferred from browser input.

## Workforce providers

Workforce settings are server-side only. Choose an authorized provider with
`NEX_AI_PROVIDER`; optional `NEX_AI_FALLBACKS` is an ordered comma-separated
allowlist (at most three fallback providers). Agent profiles may select only
providers in that authorization list. Fallback stops after partial streamed
output and does not splice responses. `NEX_AI_TIMEOUT` bounds each provider
request (90 seconds by default, 120 at most), `NEX_AI_STREAM=true` enables streaming, and provider-specific model
overrides use `<PROVIDER>_MODEL`.

| Provider | Credential setting | Default model |
| --- | --- | --- |
| OpenAI | `OPENAI_API_KEY` | `gpt-6-luna` |
| Anthropic | `ANTHROPIC_API_KEY` | `claude-sonnet-5-6` |
| Gemini | `GEMINI_API_KEY` | `gemini-3.8-flash` |
| Groq | `GROQ_API_KEY` | `openai/gpt-oss-120b` |
| NVIDIA NIM | `NVIDIA_API_KEY` | none, set `NIM_MODEL` (its catalog changes often) |
| OpenRouter | `OPENROUTER_API_KEY` | `openai/gpt-6-luna` |
| Mercury | `INCEPTION_API_KEY` | `mercury-2` |
| DeepSeek | `DEEPSEEK_API_KEY` | none, set `DEEPSEEK_MODEL` |
| Mistral | `MISTRAL_API_KEY` | none, set `MISTRAL_MODEL` |
| `compatible`, any service with OpenAI's interface | `NEX_AI_OPENAI_COMPAT_API_KEY` | none, set `NEX_AI_OPENAI_COMPAT_MODEL` and `NEX_AI_OPENAI_COMPAT_BASE_URL` |
| Ollama | None (local loopback only) | `llama3.2:3b` |

Providers retire models. When one is gone, tasks say so, and the next configured
fallback is used. Set `<PROVIDER>_MODEL` to change a model without an update.

Many models think before they answer, and thinking is charged as output. NEX AI asks
for little of it (`NEX_AI_THINKING_EFFORT`: `low`, `medium` or `high`) and allows up to
4,096 output tokens more for these models, so that thinking does not cut answers short.
OpenAI offers tools for its newest models only on another interface, so their
tool-calling evaluation under AI Models can fail. Work of employees does not need it.

When a provider asks to slow down or answers with an error of its own, a task waits up to
155 seconds for each call (20, 45 and 90). That time does not count against the task, and the
refused requests do not count against its token budget. After three failures in a row a
provider gets no requests for 30 seconds; tasks wait for that too. Rate limits of free plans can still be too small
for several tasks at once.

Provider credentials belong in the backend's secret manager/environment, never
the browser or SQLite. External provider calls remain disabled unless an
authorized provider and its credential are configured. Ollama is restricted to
the local `127.0.0.1:11434` endpoint.

Startup rejects unsafe staging/production configuration before opening storage
or starting workers. Use an absolute, isolated `NEX_DATABASE_PATH`, explicit
HTTPS `NEX_PUBLIC_ORIGIN` and `NEX_CORS_ORIGINS`, matching
`NEX_TRUSTED_HOSTS`, separate random `NEX_JWT_SECRET`, `NEX_API_KEY` and
`NEX_RATE_LIMIT_SECRET`, a 32-byte base64 AI credential-encryption key, and
verified SMTP/TLS settings. `NEX_WORKFLOW_CONCURRENCY`,
`NEX_MAX_CONCURRENT_WORKFLOWS`, and `NEX_MAX_UPLOAD_BYTES` are bounded and
validated at startup. Run `python nex_config.py --check` from `backend/` with
the intended environment; it reports no secret values.

`backend/verify_integrations.py` provides an operator-invoked provider model
discovery or SMTP greeting/TLS/authentication probe. It makes no request unless
`--confirm-network` is passed. Provider probing uses the configured provider
endpoint and reports only a count; SMTP probing never sends a message. Review
and separately authorize the target before using either probe. These checks do
not activate billing or verify a real payment processor.

Payment processing remains disabled in the application. Stripe and Razorpay
test-mode transport classes implement checkout/order, refund, and cancellation
requests. Billing routes use them only in development with mock payments, through a
stand-in that opens no connection. They accept only
test-key prefixes; tests supply mocked HTTP responses, and no provider was
contacted. Directly invoking a transport with its default HTTPS transport can
contact the corresponding provider test API, so that requires separate
authorization. The separate schema-10 intent ledger remains synthetic,
digest-only, and structurally constrained to `not_submitted` with zero network
attempts. `NEX_BILLING_LIVE_ENABLED=true` and
`NEX_BILLING_PROVIDER=stripe|razorpay` are rejected at startup.

### The first task

`GET /first-task` feeds the guide on the dashboard. It stores nothing and changes nothing: each
step is read from the customer's own workflows. The guide is shown until the customer has
finished a first workflow, and for seven days after that. Hiding it is remembered in the browser.
It checks the model of the Writer with the same routing as real work, without calling a provider.
New customers on a server whose models all run at an outside provider must first allow that under
Knowledge, Retention & privacy. The guide leads there, and the customer decides.

### Emails about work

With a mail server configured, customers get an email when a workflow is finished or has
failed, when a plan of an automation, steps for their computer or a request to a connected
app wait for their approval, and when NEX AI pauses an automation. A single task outside a
workflow is reported only when it ran for two minutes or longer. Computer steps and app
requests get two minutes to be decided in the app first.

Only confirmed addresses of active accounts get these emails. Customers turn them off under
Account. An email names the work and links to the app. It never contains results, files or
the content of a request.

The note is stored in `email_updates` together with the change of the work, and the text is
written when it is sent, so news that is out of date is dropped. One customer gets at most
one email in five minutes and 20 in 24 hours; further news share the next email. A failed
delivery is repeated five times over about ten hours and then recorded as
`work_update.delivery_failed`. If the server stops while it sends, the email may arrive
twice.

### Monthly spending limit

Every call to an AI service is written to `ai_spending`: tasks and reviews, the
planner, model evaluations, screen analysis of the Computer Agent, and embeddings.
Before the call its highest expected cost is held in the same transaction that
checks the limits. Afterwards the real cost replaces it. If the server stops in the
middle, or a service breaks off without reporting usage, the held cost stays.
Refused calls, and calls that never left the server, count as zero.

There are two limits for each account, per calendar month in UTC. The lower one that
applies stops the work:

- The customer's own limit, set under AI Models. It covers all calls.
- The operator's limit. It covers only calls with the operator's keys.
  `NEX_AI_MONTHLY_LIMIT_USD` is the standard for every customer, and a platform
  administrator can set another one for a customer under Account.

A team shares the limits of its owner. Its billing administrators can change the
customer's limit; other members see only their own spending. The people who manage
billing get one notice at 80 percent and one when work is stopped.

Costs are estimates from configured prices. While a limit applies, a model without a
price is refused, except a model on this server. Set a standard limit only together with
prices in `NEX_AI_MODEL_METADATA`, in millionths of a dollar for a million tokens. A
price of $2.50 is 2500000. The list also takes the models in `NEX_VISION_MODEL`
and `NEX_EMBEDDING_MODEL`; an embedding model needs only the input price:

```
NEX_AI_MODEL_METADATA=[{"provider":"openai","model":"MODEL","input_price_micros_per_million":2500000,"output_price_micros_per_million":10000000}]
```

The AI Models page lists what has no price. Long inputs in some languages have more
tokens than the estimate before the call, and a broken-off call may be repeated once, so
the last call of a month can pass a limit slightly. Web searches, connected apps and
fees of a provider outside its token prices are not counted. Also set a budget at each AI
provider itself.

## Knowledge, memory and embeddings

Customer knowledge routes use the customer bearer session and scope every
record to its owner. Knowledge bases may be private, project-scoped or explicitly
shared with the workforce; agent restrictions and per-base read/external-provider
permissions are enforced during retrieval. Knowledge uploads are limited to 1 MiB,
extracted to bounded plain text, credential-like strings are redacted, and source
material is treated as untrusted reference data. Public website ingestion pins
and revalidates public addresses across redirects. Indexing uses the existing
durable worker, with leases, bounded retries and restart recovery.

Embeddings are optional. With no `NEX_EMBEDDING_PROVIDER`, SQLite FTS5 remains
available and no embedding service is contacted. Supported settings are
`NEX_EMBEDDING_PROVIDER` (`ollama`, `openai` or `compatible`),
`NEX_EMBEDDING_MODEL`, and bounded `NEX_EMBEDDING_TIMEOUT` /
`NEX_EMBEDDING_RETRIES`. `NEX_EMBEDDING_BASE_URL` selects the server-side
endpoint; `OPENAI_API_KEY` or `NEX_EMBEDDING_API_KEY` supplies the applicable
credential. Ollama embedding endpoints are restricted to loopback. External
embedding requests require explicit account consent or explicit base/memory
permission. Enabling external access for a base, memory, or principal requires
the customer API's `confirm_external_sharing` flag; the dashboard also presents
a confirmation prompt. Account-wide external-context consent is separately
confirmed in privacy settings. Query vectors are computed outside SQLite transactions; retrieval
and its audit record are published under an owner-scoped transaction.

Memory records have owner, project, agent, visibility, provenance and retention
scope. Customer-created memory can be edited or deleted; execution experience
is stored privately or within its project and is not sent to external providers
by default. Deleting a document or memory cascades to its chunks, embeddings,
index jobs and citations. Expiration is applied by the existing worker. The
authenticated dashboard provides knowledge-base/document management, search,
memory controls, citation lookup, usage, retention and external-sharing consent.
