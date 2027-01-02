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
active-window inspection, `xdotool` enables bounded pointer/scroll and allowlisted
shortcut actions, and `wmctrl` enables supported window management. Window
changes are checked against the window manager's reported state or geometry.
A program that takes only certain sizes, such as a terminal, may end up a little
smaller; the result then has the real size and `exact` is false.
Window enumeration omits titles. Text entry is available only when AT-SPI
confirms one focused, editable field in the active window that is not a password
field; credential-like text is rejected, and typing fails closed if focus cannot
be verified. The focus is checked again after every tab and new line and at
least every 20 characters, and typing stops if it moved, so at most 20
characters can reach another field. Afterwards the field is compared with the
typed text and the result says in `text_arrived` whether they match. The content
of the field is not returned. The bindings come with the system (`python3-gi`
and `gir1.2-atspi-2.0` on Debian and Ubuntu), so a virtual environment needs
`--system-site-packages` to use them. Text entry is advertised only when AT-SPI
bindings are available to the Local Agent; each action also verifies the live
focused control. Without the bindings or a safe focus result, keyboard shortcuts
remain available but typing fails closed.

GNOME Wayland does not use its XWayland compatibility display. Screen capture
uses the interactive XDG Screenshot portal. Pointer, scroll, and keyboard input
use short-lived XDG RemoteDesktop/ScreenCast sessions, each with a separate
desktop-consent prompt. Pointer coordinates are bounded to the monitor selected
in that portal prompt. The portal does not expose active-window enumeration or
window management, so those features are reported unavailable on Wayland.

Each feature is reported independently. A portal capability means the supported
portal mechanism and dependencies are present; the user's desktop can still
deny or cancel consent. Screen capture requires an explicit NEX device grant,
and every pointer, keyboard, or window-changing action also waits for the
existing one-time owner approval. The tests run every X11 action in a real X
session with the Openbox window manager and a GTK program, and every Wayland
action through the real `xdg-desktop-portal` service with a stand-in for the
compositor and the consent window. GNOME, KDE, other window managers and a real
consent window were not tried. Keep the Local Agent
running only while you intend to permit owner-approved actions.
