# NEX AI Local Agent

The Local Agent is paired to one NEX AI customer account with a one-time code.
Its dedicated device credential is stored in the OS keyring when a supported
keyring is available, otherwise in a private `0600` state file. It never uses a
customer JWT or the NEX service API key.

## Pair and connect

Install the Local Agent dependencies in a virtual environment:

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r local_agent/requirements.txt
```

Create a pairing code in **Devices** in the NEX AI dashboard. On the device,
run:

```sh
python -m local_agent pair --url https://your-nex-ai-host
python -m local_agent run
```

For local development only, a loopback HTTP URL is also accepted. Pairing codes
are one-time and short-lived; enter them only into the Local Agent terminal.
The returned device credential is not printed. The dashboard can revoke the
device at any time.

## Computer actions

The agent connects with its dedicated device bearer credential and the
established `agent_hello` handshake. Execution is disabled by default. To opt in
for a run, use:

```sh
python -m local_agent run --enable-execution
```

The owner must separately grant a device capability, and sensitive actions
require a separate approval. Execution is bounded to allowlisted application
launch, workspace-confined file operations, and an isolated ephemeral
Playwright browser. No shell command action exists. Files are restricted to a
private Local Agent workspace under `~/.local/state/nex-ai-agent/workspaces`,
partitioned by customer and paired device by default; deletes go to recoverable
agent trash and never overwrite existing files. `NEX_AGENT_WORKSPACE`, when
set, is the private base directory for those isolated partitions.

Browser automation requires the Playwright Chromium runtime to be installed.
It does not attach to a personal browser profile. Host allowlists, public-IP
checks, and explicit approvals restrict network actions. CAPTCHA and MFA
challenges are not automated or bypassed.

Linux desktop support uses an already-active X11 display. When the display is
reachable, ImageMagick `import` enables bounded screen capture, `xprop` enables
active-window inspection, and `xdotool` enables approved pointer, keyboard, and
scroll actions. Each feature is reported independently and stays disabled when
its executable or display is unavailable. On a Wayland session with XWayland,
these actions are limited to what the X11 compatibility display can see/control;
native Wayland desktop access and portal-based control are not claimed. Screen
capture requires an explicit device capability grant, and input actions require
separate approval. Keep the Local Agent running only while you intend to permit
owner-approved actions.
