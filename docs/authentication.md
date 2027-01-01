# NEX AI authentication and access control

One customer account owns one workspace. Project, workforce, file and usage
queries take their owner from the authenticated session. Neither a request
field nor an administrator role selects a different workspace. Unknown or
foreign resource IDs return the same not-found response. The platform
directory is explicitly limited to account metadata.

## Configuration

Install `backend/requirements.txt` in the application environment. Use a
separate environment for tests. Use a private local directory for
`NEX_DATABASE_PATH` (directory mode 0700, database mode 0600). Existing
application databases need the [verified offline upgrade](backend-storage.md).

| Setting | Purpose |
| --- | --- |
| `NEX_ENV` | Defaults to `production`. Restrict `development` to local machines. |
| `NEX_JWT_SECRET` | Independent random signing key of at least 32 bytes, stable across restarts. |
| `NEX_RATE_LIMIT_SECRET` | Separate random key of at least 32 bytes for rate-limit pseudonyms. Required in staging/production. |
| `NEX_API_KEY` | Independent server-to-server credential, required in staging/production for `/` and API documentation. |
| `NEX_ALLOW_PUBLIC_REGISTRATION` | Set to `true` to allow production signups. Development permits registration by default. |
| `NEX_REQUIRE_EMAIL_VERIFICATION` | Defaults to `true` for new registrations. Explicit `false` enables immediate sign-in for compatibility. It never grants verified status or admin privileges. |
| `NEX_PUBLIC_ORIGIN` | Exact HTTPS origin serving the dashboard at `/`, without a trailing slash or path. Required in staging/production. |
| `NEX_CORS_ORIGINS` | Comma-separated exact HTTPS origins; required in staging/production, no wildcard or credentialed CORS. |
| `NEX_TRUSTED_HOSTS` | Explicit comma-separated hostnames accepted by the backend; required in staging/production and must include the public-origin host. |
| `NEX_AI_CREDENTIAL_ENCRYPTION_KEY` | Base64-encoded 32-byte key for encrypted customer model credentials. Instead, `NEX_AI_CREDENTIAL_ENCRYPTION_KEYS` takes a JSON object of numbered keys, and `NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION` names the one for new secrets. Required in staging/production. |
| `NEX_SMTP_HOST`, `NEX_SMTP_FROM` | SMTP relay hostname and authorized sender address; required in staging/production. |
| `NEX_SMTP_SECURITY`, `NEX_SMTP_PORT` | `starttls` (default, port 587) or `tls` (implicit TLS, port 465); both verify the server certificate. Plain `local` mode is for an unauthenticated loopback test sink in development only. |
| `NEX_SMTP_USER`, `NEX_SMTP_PASSWORD` | Supply both through the server's secret manager if the relay requires authentication. |
| `NEX_AI_PROVIDER` and its key | A hosted AI provider, required in production. See [workforce providers](backend-storage.md#workforce-providers). |
| `NEX_DATABASE_PATH` | Absolute path to an owner-private SQLite database; staging must use its own isolated file and never a production path. |
| `NEX_WORKFLOW_CONCURRENCY`, `NEX_MAX_CONCURRENT_WORKFLOWS` | Worker limits, bounded at startup. |
| `NEX_MAX_UPLOAD_BYTES` | Request-body cap for file/knowledge uploads, bounded at startup. |
| `NEX_BILLING_PROVIDER`, `NEX_BILLING_LIVE_ENABLED` | Keep billing `disabled` and live billing `false`. `true` is rejected. See [payment safety](billing.md#payment-safety). |

Optional settings: search, spending limit, code runner, connected apps and the address for
alerts are in `deploy/nex-ai.env.example` and [Deployment](../deploy/README.md).

Keep signing, rate-limit, service and SMTP credentials out of frontend files.
Serve `frontend/` over HTTPS and route API requests to the backend on the
same origin. Set the `nex-api-base-url` meta value in `frontend/index.html` to
a path such as `/api` if using a reverse-proxy prefix. Local HTTP development
on `localhost` or `127.0.0.1` ports 8080, 5500 and 5501 uses API port 8000.
Configure the public listener to strip service and device headers from browser
API traffic; keep the device WebSocket on its dedicated path. Only trust proxy
headers from the actual proxy, including the client IP used for throttling.
Send `frame-ancestors 'none'` as a CSP response header on the static dashboard.

## Access contract

| Access | Endpoints |
| --- | --- |
| Public | `GET /health`, CORS preflight, policy-gated `POST /auth/register`, `POST /auth/login`, `POST /auth/forgot-password`, `POST /auth/resend-verification`, `GET /legal`, `GET /billing/plans`, `GET /connections/client.json` (the sign-in identity of this server for connected apps) |
| Own key or signature | `POST /hooks/{automation}` (`X-NEX-Hook-Key`), `POST /billing/webhooks/{provider}` (signed, refused while payments are disabled) |
| Single-use grant | `POST /auth/refresh` (`refresh_token`), `POST /auth/verify-email` (`token`), `POST /auth/reset-password` (`token`, `new_password`), `POST /computer/agent/pair` (pairing code and device details) |
| Customer session | `GET /auth/me`, `GET, PUT /auth/emails`, `GET /auth/two-step`, `POST /auth/two-step/{start,confirm,recovery-codes,disable}`, `GET /auth/sessions`, `DELETE /auth/sessions/{id}`, `POST /auth/logout`, `POST /auth/logout-all`, `POST /auth/change-password`, `POST /auth/deactivate`, `POST /auth/export` (ZIP file, five per hour), `POST /auth/delete` (`current_password`, `email`) |
| Own workspace | `GET, POST /employees`, `GET, POST /projects`, `GET /projects/{id}`, `POST /plan`, `POST /research/report-plan`, `GET, POST /tasks`, `GET /tasks/{id}`, `GET /tasks/{id}/history`, `POST /tasks/{id}/{execute,approve,reject,pause,resume,cancel,assign,rating}`, `GET /tasks/{id}/messages`, `GET, POST /agents`, `POST /agents/{name}/{configure,pause,resume}`, `GET /agents/{name}/{history,memory,activity}`, `GET /workforce`, `GET /workforce/{status,history,memory,plan-options,scores}`, `POST /workforce/run` |
| Own devices and actions | `POST /computer/agent/pairing-codes`, `GET /computer/agent/devices`, `DELETE /computer/agent/devices/{id}`, `POST /computer/actions/request`, `POST /computer/actions/{id}/{approve,deny,execute}`, `GET /computer/audit` |
| Own work | `/workflows` (plans, approvals, events, deliverables), `GET /first-task`, `/automations`, `/connections` (apps and their requests), `GET /workforce/approvals`, `GET /workforce/computers`, `/computer/steps`, `/computer/recordings`, emergency stops under `/workforce` and `/projects` |
| Own acceptance of the terms | `GET, POST /legal/acceptance` |
| Own requests for help | `GET, POST /support/requests`, `POST /support/requests/{id}/messages`, `POST /support/requests/{id}/close` |
| Own settings and knowledge | `/models` (choice, own keys, spending limit), `/knowledge` |
| Own team and billing | `/billing`, `/team`. Changes need the owner or a billing administrator of the team. |
| Own files and usage | `GET, POST /files`, `GET, DELETE /files/{id}`, `GET /usage` |
| Verified workspace or platform administrator | `GET /workspace/audit`, `DELETE /employees/{name}` for unused, non-built-in employees in the caller's workspace |
| Verified platform administrator | `GET /admin/customers?offset=0` (50 per page), `POST /admin/customers/{id}/role` (`customer` or `workspace_admin`), `POST /admin/customers/{id}/status` (`active` boolean), `POST /admin/customers/{id}/two-step/disable`, `POST /admin/customers/{id}/delete` (deactivated accounts only, with the `email` of that account), `POST /admin/customers/{id}/ai-limit`, `GET /admin/customers/{id}`, `POST /admin/customers/search`, `GET /admin/overview`, `GET /admin/support`, `POST /admin/support/{id}/messages`, `POST /admin/support/{id}/close`, `GET /admin/errors`, `POST /admin/errors/{id}/solved`, `/billing/admin` |
| Dedicated device credential | The existing Local Agent uses its device bearer at `/computer/agent/ws`, then sends `agent_hello` with the matching device ID. The dashboard does not open this socket. |

Workforce provider authorization, environment settings, built-in provider
models, and the locally restricted Ollama endpoint are documented in
[backend storage](backend-storage.md#workforce-providers). Workforce endpoints
use the same customer-session authentication and owner scoping; approving a
task does not grant computer/device access.

Register and sign in with JSON `email` and `password`. New passwords must
contain at least 12 characters and fit within bcrypt's 72 UTF-8 bytes. New
hashes use bcrypt cost 12; legacy Argon2 and bcrypt hashes are verified in
place. Registration requiring verification returns `verification_required`
without credentials, including for duplicates. If the operator has set
[terms and a privacy policy](../deploy/README.md#privacy-policy-and-terms), registration also needs
`accepted_version`, the `version` from `GET /legal`. Recovery and resend requests
take only `email` and return the same `202` for unknown or ineligible accounts.
Verification links expire after 24 hours and reset links after 30 minutes.
Only the newest link of each kind is usable. The UI removes the link fragment
from history before the user submits it. SMTP runs after the transaction;
`security_events` records delivery success or failure. After a failure, fix
mail configuration and request a fresh link. Delivery is not a durable queue.

Login and refresh return `access_token`, `refresh_token`, `expires_in` and
`session_expires_at`. Send only the access JWT as `Authorization: Bearer` on
protected requests. HS256 access tokens expire within 30 minutes. Every use
checks the customer, session ID and current access ID. A session expires after
24 hours idle or seven days total. Rotation atomically replaces both tokens;
reusing an old refresh token revokes that session, including its replacement.
Only digests of refresh and email grants are stored. A password change/reset,
role or status change revokes existing sessions and email grants. Deactivation
also revokes devices and pairing codes and invalidates outstanding approvals.
Reactivation requires a new sign-in. Deletion is permanent and frees the email
address; see [backend storage](backend-storage.md#export-and-deletion-of-an-account).

The dashboard keeps tokens in tab memory, coalesces concurrent refreshes,
and locks after 30 minutes without a successful protected request. Reloading
requires sign-in. It omits cookies, rejects redirects and custom headers and
never uses a service credential. HTTP writes from untrusted browser origins
are rejected. Nonempty POST requests require JSON. Body limits are 16 KiB
for identity/admin requests, 15 MiB for `/files`, and 256 KiB otherwise.
Submit `name` and `content_base64` for file uploads (10 MiB decoded, up to
1,000 files and 100 MiB per workspace). Downloads are binary attachments.
Usage counts authenticated requests by UTC day, method and route template,
including failed resource lookups. The API reports the last 30 days.

Five failed password checks per account or 30 login attempts per IP in five
minutes cause temporary throttling. Reauthentication has a separate budget.
Reset and verification mail requests are limited to three per address per
15 minutes. HTTP 429 includes `Retry-After`. The `nex.security` logger
reports denial codes and route templates at INFO. Keep request bodies,
authorization headers and raw query strings out of server and proxy logs.

## Two-step sign-in

Customers turn it on under **Account**, with an authenticator app and ten recovery codes
that work once each. It is optional for every role. Platform administrators should use it.

- With it on, `POST /auth/login` answers a correct password with
  `{"status": "code_required"}` and no credentials. The client repeats the request with
  `code`, from the app or a recovery code. Password resets do not skip this step.
- Codes follow RFC 6238 (six digits, 30 seconds, SHA-1, one step of tolerance). The
  server's clock must be right. A code is accepted once, and never an older one after it.
- Turning it on ends the customer's other sessions. Turning it off, or replacing the
  recovery codes, needs the password and a code.
- A wrong code counts as a failed sign-in. In addition only 20 wrong codes are allowed in
  24 hours for each account and password, and a new password starts a new count.
- The secret is encrypted with the key ring for customer credentials
  (`NEX_AI_CREDENTIAL_ENCRYPTION_KEY` or the versioned keys), so keep old keys in the ring.
  Without its key, app codes are refused with HTTP 503 and only recovery codes work.
  Recovery codes are stored as digests.
- The customer gets an email when it is turned on or off and when a recovery code is used.

A customer who lost the phone and all recovery codes needs the operator: under **Account**,
Account administration, "Turn off two-step sign-in". Make sure that the owner is asking,
for example with a message to the address of the account. For a platform administrator,
stop the server and run `python -m two_step DATABASE ACCOUNT_ID` from `backend/`.

## Administration and tests

After an authorized offline upgrade and backup verification, an operator
with access to the private database can provision the **first** platform
administrator from `backend/` with `python -m bootstrap_admin DATABASE ACCOUNT_ID`.
Confirm the intended ID in the account's profile first. The command requires
an active, email-verified account, the exclusive database lock and no existing
platform administrator. It records the change and ends that account's sessions.
The web API cannot assign the platform role or modify a platform administrator.
Admin status and role changes, password changes and self-deactivation require
`current_password`. Password changes also require `new_password`. Privileged
controls appear under **Account** after a new sign-in.

For local verification install `backend/requirements-test.txt` and
`local_agent/requirements.txt`, then install the isolated Playwright Chromium
runtime. Run `python -m pytest -q -rs` from `backend/` and
`python -m pytest -q -rs local_agent/tests` from the repository root, with
`PLAYWRIGHT_BROWSERS_PATH` set to a private test-only browser directory. The
fixtures use temporary SQLite files, synthetic credentials, loopback SMTP and
a loopback HTTP server. Run `node --test frontend/*.test.mjs` for
client-side credential, navigation and refresh checks. `python nex_config.py
--check` from `backend/` validates runtime configuration without displaying
values.
