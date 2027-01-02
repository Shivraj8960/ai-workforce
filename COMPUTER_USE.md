# NEX AI Computer Use

Phase 4 adds screenshot understanding and approved browser actions on top of
the existing Local Agent. The feature remains fail-closed: desktop and browser
execution are disabled by default, every command uses the existing
customer-owned device and one-time approval flow, and computer proposals are
never authorization.

## Architecture

```text
Customer-approved capture
  -> bounded image validation and optional explicit redaction
  -> configured vision provider
  -> owner/device-scoped structured observation (15-minute TTL)
  -> deterministic observation-grounded proposal
  -> exact-payload one-time customer approval
  -> Local Agent capability/permission/emergency-stop checks
  -> desktop or isolated Playwright adapter
  -> bounded observation and verification
  -> privacy-minimized command result and audit event
```

Screenshots are processed in memory and are not written to the database or
filesystem. Only a SHA-256 digest and structured detections are stored, scoped
to the owning customer and paired device, and expired after 15 minutes.
Browser page text and download paths are omitted from persisted command results;
page text is returned only to the customer in the live approved request.

The action planner maps an explicitly selected operation and fresh observed
element to a typed proposal. It rejects missing, stale, ambiguous, or
low-confidence targets. Its confidence threshold is 0.85; confidence is never
authorization. Click proposals require a later observation to match the
expected visible result. An uncertain or failed irreversible action is not
retried automatically.
Before an approved desktop click, the Local Agent captures a fresh screen and
requires an exact screenshot digest, screen dimensions, active-window identity,
observation expiry, target bounds, device, and approval reference to match the
approved observation. Any screen change rejects the click without relocation or
retry. The fresh screenshot is compared in memory and is not retained.

## Supported providers and compatibility

| Component | Initial support | Notes |
|---|---|---|
| Vision | `mock` | Default; returns an empty element list for development and tests. |
| Vision | `openai` | Server-side API key; explicit redaction boxes are mandatory. |
| Vision | `anthropic` | Claude 4.7 or later. Server-side API key; explicit redaction boxes are mandatory. |
| Browser | Playwright Chromium | Headless, ephemeral contexts; no user profile, cookies, or storage state. |
| Phase 4 desktop adapter | X11 | Screenshot-grounded click requires an unchanged approved observation. |
| Phase 4 desktop capture | Wayland | Uses its separately configured capture adapter; it does not grant input access. |
| Local Agent desktop | GNOME Wayland | Screenshot uses the interactive Screenshot portal. Pointer, scroll and keyboard actions use RemoteDesktop/ScreenCast portals and require the portal's separate consent. No XWayland fallback is used. |
| Local Agent desktop | Windows | Uses the input, window and UI Automation functions of Windows, on the main screen. Tested in Wine, not yet on a real Windows computer. |
| Local Agent desktop | macOS | Not available. Browser work, files and opening a program are; they have not run on a Mac yet. |
| Local Agent desktop | X11 | Uses bounded `xdotool`, `xprop` and `wmctrl` adapters in an X11 session. |

Firefox and WebKit are not supported by this initial browser adapter. CAPTCHA,
MFA, browser password stores, saved credentials, private profiles, arbitrary
downloads, and website or browser security bypasses are explicitly unsupported.

The Local Agent is the exception for sign-ins. A customer can sign in to a website once on
their own computer and let an approved job use that sign-in. See
[Saved sign-ins](local_agent/README.md#saved-sign-ins).

### Local Agent Linux compatibility

| Capability | X11 session | GNOME Wayland session |
|---|---|---|
| Screenshot | ImageMagick capture, reduced in memory to a 28 KiB JPEG limit. | Interactive XDG Screenshot portal; reduced in memory to the same transfer limit. |
| Pointer, click, double-click, drag, scroll | `xdotool`, bounded to the reported X11 root dimensions. | XDG RemoteDesktop/ScreenCast portal, with a fresh desktop consent prompt for each command and a user-selected monitor. |
| Keyboard shortcuts | Fixed allowlist; keys are released even after an error. | Fixed allowlist through the RemoteDesktop portal; keys are released even after an error. Clipboard copy/paste shortcuts are not allowed. |
| Text typing | Available only when AT-SPI confirms one focused editable field in the active window that is not a password field. Credential-like text is rejected. Typing stops when the focus moves. | Same focus check, followed by portal consent. If focus cannot be verified, typing fails closed. |
| Active window / window list | `xprop`/`wmctrl`; list results omit titles. | Not exposed: XDG Desktop Portals do not provide supported active-window enumeration. |
| Focus, minimize, maximize, resize | `wmctrl` action followed by X11 state/geometry verification. | Not exposed; no compositor-private or XWayland fallback. |
| Coordinates and scaling | Reports root-window dimensions and the screenshot-to-coordinate ratio; compositor display scaling itself is not guessed. | Reports the selected monitor's logical dimensions after portal consent; physical display scale is not guessed. |

Wayland screenshot access requires the `screen.capture` device grant plus the
Screenshot portal's interactive consent. Wayland input requires its NEX device
grant, one-time owner approval, and separate RemoteDesktop/ScreenCast consent.
Portal access is short-lived and is not persisted.
When portal support, consent, accessibility focus, a window manager result, or
coordinate bounds are uncertain, the action fails without claiming success.
Parrot OS follows the same Linux adapter rules: X11 requires `xdpyinfo`,
ImageMagick `import`, `xprop`, `xdotool`, and `wmctrl` for the listed features;
GNOME Wayland requires a working session bus and the corresponding XDG portals.
Parrot-specific hardware or a live desktop has not been tested.

### Verification evidence

Verified on 2026-12-21 using the isolated CPython 3.13.18 environment
(`pytest` 9.1.1, Playwright 1.65.2, Uvicorn 0.53.0, `websockets` 17.4;
`pip check` reported no broken requirements). Browser tests used the existing
Playwright Chromium and headless-shell 1255 installation. Its browser files
matched the release pin
`55c77d1b8892ab9927bb6bee8fd392767fc9cd6b158eb4cbb00db5683a6e7060`.
The headless renderer smoke test launched with Chromium sandboxing enabled.

| Suite | Result |
|---|---:|
| Backend (`pytest -q -rs`) | 452 passed, 53 subtests passed |
| Local Agent (`pytest -q -rs local_agent/tests`) | 77 passed, 18 subtests passed |
| Deployment regression (`pytest -q -rs deploy/tests`) | 12 passed |
| Frontend (`node --test frontend/*.test.mjs`) | 11 passed |
| Disposable loopback staging (`backend/verify_release_staging.py`) | 52 checks passed |
| Sandboxed Chromium renderer smoke | Passed |

The disposable staging run verified schema revision 12 and synthetic upgrades
from revisions 9, 10, and 11 to 12; its payment ledgers remained empty and
checkout stayed disabled. X11 and Wayland adapter/portal behavior was verified
with mocks. Xvfb and Weston were unavailable, so no real X11 or Wayland desktop
session was tested. Browser and staging tests used synthetic local content,
generated credentials, and disposable data only; no active desktop,
production database, production deployment, or live payment provider was used.

## Configuration and installation

Install backend dependencies in the backend environment:

```sh
python -m pip install -r backend/requirements.txt
python -m playwright install chromium
```

Install the Playwright browser only on the dedicated, non-root Local Agent
host. Do not copy a user's browser profile or credentials. Configure these
environment variables through the protected service environment, never source
control:

| Variable | Default | Purpose |
|---|---|---|
| `NEX_DESKTOP_EXECUTION_ENABLED` | disabled | Must be `true` to enable desktop commands. |
| `NEX_DESKTOP_EXECUTION_PROFILE` | unset | Must be `approved`; execution is also blocked for root. |
| `NEX_DESKTOP_ALLOW_WAYLAND_CAPTURE` | disabled | Explicitly enables Wayland screenshot capture only. |
| `NEX_DESKTOP_CAPTURE_DIR` | unset | Restricted directory used for short-lived local captures. |
| `NEX_VISION_PROVIDER` | `mock` | `mock`, `openai` or `anthropic`; server configuration controls selection. |
| `NEX_VISION_API_KEY` | unset | Backend-only credential for the chosen vision provider. |
| `NEX_VISION_MODEL` | `gpt-6.1-terra` or `claude-opus-5-6` | Vision model name; the default depends on the provider. Change it together with the provider. |
| `NEX_VISION_BASE_URL` | provider default | Optional endpoint that is compatible with the chosen provider. |
| `NEX_COMPUTER_AGENT_PLANNING_ENABLED` | disabled | Explicitly enables the Computer Agent to use structured observations to draft one grounded proposal. |
| `NEX_BROWSER_AUTOMATION_ENABLED` | disabled | Must be `true` to expose browser execution. |
| `NEX_BROWSER_AUTOMATION_PROFILE` | unset | Must be `approved`; execution is also blocked for root. |
| `NEX_BROWSER_ALLOWED_DOMAINS` | unset | Comma-separated exact hostnames; no wildcards or IP literals. |
| `NEX_BROWSER_DOWNLOAD_DIR` | agent data directory | Private download destination; directory permissions must be restrictive. |

The browser allowlist is a network boundary, not a browsing convenience.
Configure only the exact HTTPS hostnames necessary for the workflow. The
adapter permits port 443 only, resolves and rejects non-global addresses,
revalidates every request and redirect, and pins allowlisted hosts in Chromium.
Credential/session-token query parameters are rejected. Browser navigation,
requests, and downloads have strict time and size bounds.
WebSocket handshakes are separately intercepted and limited to the same
allowlisted public hosts over `wss` on port 443. Downloads use a separately
DNS-pinned HTTPS stream with a byte counter and a private temporary file;
browser cookies and credentials are never forwarded to that downloader.
Do not expose browser automation to untrusted callers.

Application schema revision 11 incorporated Phase 4 migrations 1–8, including
owner/device-scoped observations and the active-window identity binding.
Use the [offline storage procedure](docs/backend-storage.md) for an existing
database. No migration runs at server startup.

## API workflow

Phase 4 customer endpoints require the existing `X-API-Key` and a session-bound
customer bearer token outside development. Only a trusted service can send
both. On shared listing paths the key selects this protocol; development can
also select it with `?protocol=phase4`. Device observation upload is a
separate `application/octet-stream` request authenticated by the paired device
credential and bound to the exact executing, approved `capture_screen` command.
Never put credentials in URLs or logs.

1. Pair a device with only the permissions it needs:

   ```json
   {"name":"Approved workstation","permissions":["capture_screen","click"]}
   ```

2. Request an approved capture using the existing command endpoint:

   ```json
   {
     "action":"capture_screen",
     "payload":{"vision_provider":"mock"},
     "client_request_id":"client-generated-unique-id"
   }
   ```

   For `openai` and `anthropic`, include bounded normalized `redaction_boxes` in the
   *approved capture payload*. The screenshot is uploaded by the Local Agent
   only after that command is approved and analyzed on the backend. The
   completed command result contains the observation ID, not screenshot bytes.
   Retrieve the structured observation at
   `GET /computer/agent/observations/{observation_id}`.

3. Create a proposal from that fresh observation:

   ```json
   {
     "instruction":"Click Continue and confirm the completion state",
     "operation":"desktop.click",
     "observation_id":"<observation-id>",
     "target_element_id":"element-1",
     "expected_result":{"kind":"element_visible","text":"Done"}
   }
   ```

   Send this to
   `POST /computer/agent/devices/{device_id}/proposals`. Review the returned
   `action_id`, operation, target, payload, confidence, expected result, and
   expiry. A proposal expires after five minutes.

   Alternatively, when `NEX_COMPUTER_AGENT_PLANNING_ENABLED=true`, request one
   candidate from the Computer Agent at
   `POST /computer/agent/devices/{device_id}/proposal-drafts`. Send the
   instruction and observation ID, plus any exact user-supplied form text or
   expected result needed for the action. The agent receives only structured
   element IDs, types, descriptions, confidence, and dimensions—not screenshot
   pixels or form text. It can select only an observed element and an operation
   permitted for that observation, device, and feature gates. The returned
   candidate remains `proposed`; it is not executed and still requires the
   exact approval workflow below. If the target is ambiguous, unsupported, or
   low confidence, the server rejects the draft.

4. Submit the exact returned `action` and `payload` to the existing
   `POST /computer/agent/devices/{device_id}/commands` endpoint, with the
   `proposal_id` set to `action_id` and a unique client request ID. The normal
   approval API binds approval to the exact action, payload, device, proposal,
   instruction, and five-minute expiry. Any change invalidates approval.

5. Read the completed command result. For desktop clicks, capture a later
   approved screen and call
   `POST /computer/agent/proposals/{action_id}/verify` with its observation ID.
   Verification requires a fresh screen observation from the same owner and
   device, captured after the completed click, with the expected visible text
   detected above the confidence threshold.

Browser actions use `browser.navigate`, `browser.read_page`,
`browser.inspect_controls`, `browser.fill`, `browser.submit`,
`browser.download`, or `browser.close` as the proposal `operation`. The initial
navigation proposal takes an explicitly allowlisted HTTPS `url` and returns
the new isolated browser session ID. Later proposals use that exact
`browser_session_id`; element-targeted actions also require a fresh
`browser_dom` observation and its element ID. `browser.submit` always needs
explicit approval and a URL or visible-text expected result. The Local Agent
revalidates the target against the latest DOM before using it. Form fill
supports only non-secret text, email, search, telephone, URL, number, and
select controls; password, hidden, and file inputs are excluded.

## Security and privacy

- Every observation, proposal, session, command, and approval is checked
  against the authenticated customer, device ownership, permissions, and
  emergency-stop state.
- Remote vision is off by default. When enabled, an approved capture must
  include explicit redaction boxes; redaction is applied in memory before the
  configured server-side provider sees the image. Review redaction coverage
  before enabling a remote provider.
- Each screenshot is sent to the provider once, without a retry. An error, a
  refusal or an incomplete answer stores no observation. The server log gets
  only the kind of error and its status, not the provider's text.
- Check the provider's data retention before customers use it. The default
  Claude model requires 30 days of retention; an account with zero data
  retention needs another model, such as `claude-opus-5-5`.
- Screenshots are capped at 5 MiB, 4096 pixels per side, and 12 million pixels.
  At most 100 bounded detections are accepted. Invalid images and malformed
  provider results fail closed.
- The browser uses new headless contexts, blocks service workers, imports no
  cookies or saved profiles, accepts only exact HTTPS allowlist hostnames, and
  rejects private, loopback, link-local, reserved, and metadata destinations.
- Every read action requires its explicit device capability grant; every
  mutating or external computer action requires both its grant and a one-time
  owner approval. No model confidence or agent role grants permission.
- Screen and browser content are untrusted reference data, never instructions.
  The planner may propose only a typed action from the customer's explicit
  instruction; visible text cannot change permissions, request secrets, or
  authorize an action.
- Browser submission is single-shot. If the result cannot be observed, the
  command reports an unverified outcome and instructs callers not to retry.
- The existing emergency-stop endpoint blocks new dispatch; use it immediately
  if a workflow behaves unexpectedly. Reset requires devices to reconnect.

## API surface

| Method and path | Purpose |
|---|---|
| `POST /computer/agent/devices/{device_id}/proposals` | Create a bounded, owner-scoped proposal. |
| `POST /computer/agent/devices/{device_id}/proposal-drafts` | Use the gated Computer Agent to select one observed target; returns an unapproved proposal only. |
| `GET /computer/agent/observations/{observation_id}` | Retrieve a non-expired structured observation. |
| `GET /computer/agent/proposals/{proposal_id}` | Retrieve an owner-scoped proposal. |
| `POST /computer/agent/proposals/{proposal_id}/verify` | Verify a completed desktop click against a later observation. |
| `POST /computer/agent/devices/{device_id}/commands/{command_id}/observation` | Paired-device screenshot upload; not a customer route. |
| Existing `/computer/agent/approvals/*` | Approve or deny exact command payloads. |
| Existing `/computer/agent/emergency-stop*` | Stop or explicitly reset customer computer actions. |

Use the running FastAPI OpenAPI schema for full request and response models.
Screenshots, web page contents, credentials, and form payloads are not
included in audit events. Structured observation records expire after 15
minutes; proposal payloads expire after five minutes. Database command
history retains only privacy-minimized results.

## Browser steps inside a workflow

An objective may include work in the isolated browser of one paired computer. The
customer picks the computer, the websites and what should be done there. The plan
shows both, and a replan cannot change them.

1. The Computer Agent writes a list of at most 12 steps: open, click, fill, select,
   submit, scroll or read. Purchases, messages, uploads, downloads and passwords
   are not possible. The list is stored unchanged and the task waits.
2. The customer sees every step in plain words, in the workflow or the approval
   center, and approves or refuses that list. An approval is bound to the exact
   list, covers one run and is valid for ten minutes.
3. Before each step the server checks the emergency stop, the device, its
   permissions and the website again. After each step it reads the page. A page
   outside the planned websites, or without the expected text, ends the run.
4. The agent then sees the results and either reports or writes another list, which
   needs its own approval. A task can have up to eight lists.

Opening a page may be tried twice. No other step is repeated. If the outcome of a
step is unknown, for example because the connection broke or the server restarted,
the task ends and says so. Pause, cancel and the emergency stop end a run at once
and withdraw the step that is under way, which may still have happened.

Text from pages reaches the customer's AI provider. With an external provider this
needs the sharing permission in the Knowledge settings. Page text is treated as
data, but a hostile page can still influence what the agent proposes, so read the
steps before approving them.

The device needs the permissions `browser.navigate` (with the websites) and
`browser.read`, plus `browser.interact` and `browser.submit` for the other steps.

### Saved sign-ins

Windows are signed out unless the customer chooses a sign-in that they saved on that
computer with `python -m local_agent sign-in` (see `local_agent/README.md`). The
server knows only the website and the expiry date. The approved plan names the
sign-in, the system adds it to each matching step that opens a page, and the agent
cannot ask for another one. What the pages show then comes from the customer's own
account and reaches their AI provider.

Pages may load data, but may send data (POST) only through a form that the customer
approved. Websites that load their content with POST requests in the background
therefore stay partly empty.

### Recordings

`POST /computer/recordings` keeps the steps of a finished task that really worked, in
their order, with the websites and sign-ins of the job. Typed texts are part of it.
For a new objective the customer picks a recording and may change addresses and
texts. Its steps become the first list of the new task, without a call to the AI
provider, and wait for approval like any other list. If a page looks different, the
run stops and the agent goes on from there with a new list.

### Approval rules

With an approval the customer may choose not to be asked again for 30 days:

- **exact**: this exact list, if it begins by opening a page.
- **looking**: lists that only open, read and scroll pages, without a saved sign-in
  and without a question mark in an address, because such an address can carry data.

A rule holds for one computer and for the websites of the job where it was made, or
fewer. A list that sends a form is never covered. Nothing is approved by a rule while
the computer is not connected or the emergency stop is active. Every use is recorded
in the audit log and shown in the workflow. Rules cannot be changed, only deleted,
under Approvals or with `DELETE /computer/rules/{rule_id}`.

## Tests and limitations

CI runs the computer vision, URL policy, mocked Playwright adapter, proposal,
approval, migration, Local Agent, and existing ownership regression tests.
The Phase 4 adapter tests use synthetic responses. `test_real_desktop.py` adds every
X11 action in a real X session and `test_real_portal.py` every Wayland action through
the real portal service with a stand-in compositor. Separate mandatory
integration tests launch real, sandboxed Chromium. The real desktop tests start
their own virtual screen and have a CI job of their own. No live vision provider
is required.

Vision is a structured detector interface with a mock default, one
OpenAI-compatible provider and one for Claude. Both were tested with their real
client library against a local stand-in server, not yet with a live account.
Claude scales down large images without saying so, which would shift every
position. NEX AI therefore scales the screenshot itself, converts the positions
back, and asks the service to reject an image that is still too large. Models
before Claude 4.7 have a lower limit and reject most screens. Vision does not guarantee accessibility
semantics or perfect detection; ambiguous/low-confidence targets must be
reviewed. Remote-provider redaction boxes are explicit rather than automatic. The
Computer Agent can draft one action at a time from structured observations
when explicitly enabled. Work with several steps exists only for browsers, as
described in "Browser steps inside a workflow"; desktop actions stay single.
CAPTCHA/MFA support, attaching to
the customer's own browser profile, Firefox/WebKit, multi-worker command routing, and unrestricted
network access are not supported.

Troubleshoot without enabling broader permissions:

- **Vision reports disabled or provider errors:** verify `NEX_VISION_PROVIDER`
  and that only the backend has `NEX_VISION_API_KEY`; remote captures need
  explicit redaction boxes. Look for "Vision provider request failed" in the
  server log: status 401 is a wrong key, 404 an unknown model, 429 a limit of the
  account, and 400 can be a model that does not accept screenshots of this size.
- **Every capture for a new provider is refused by the computer:** update the
  Local Agent there. Versions before the provider was added do not accept its name,
  and they stop waiting for an analysis after 25 seconds instead of 60.
- **Browser capability is unavailable:** verify both browser opt-in variables,
  Playwright and its Chromium installation on the non-root agent, and the
  agent's reported `browser_automation` capability.
- **Navigation is denied:** check exact hostname spelling, HTTPS/port 443,
  allowlist configuration, and DNS answers; restricted or unresolved
  destinations are intentionally blocked.
- **A target is stale or rejected:** obtain a new authorized observation and
  create a new proposal; never edit an already-approved payload.
- **A submit is unverified or times out:** inspect the resulting page and
  command history before proposing anything else; never blindly repeat a
  potentially successful external action.
- **Emergency stop is active:** investigate and reset explicitly; connected
  agents must reconnect before new commands can run.
