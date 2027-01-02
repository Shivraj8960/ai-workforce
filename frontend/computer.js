(() => {
    const capabilities = [
        ["desktop.launch", "Launch allowlisted app"],
        ["screen.capture", "Capture local screen"],
        ["screen.observe", "Inspect active window"],
        ["desktop.pointer", "Mouse and scroll"],
        ["desktop.keyboard", "Keyboard input"],
        ["desktop.window", "Manage supported windows"],
        ["browser.navigate", "Browser navigation"],
        ["browser.read", "Read isolated browser page"],
        ["browser.interact", "Interact with isolated browser"],
        ["browser.submit", "Submit an approved form"],
        ["browser.message", "Compose an approved message"],
        ["browser.purchase", "Purchase action (approval required)"],
        ["file.read", "Read workspace files"],
        ["file.write", "Create workspace files"],
        ["file.modify", "Copy or move workspace files"],
        ["file.delete", "Move files to recoverable trash"],
        ["file.restore", "Restore a trashed workspace file"],
        ["file.upload", "Upload a workspace file"],
        ["file.download", "Save a browser download"],
    ];
    const readOnlyCapabilities = new Set([
        "screen.capture", "screen.observe", "browser.read", "file.read", "emergency.stop",
    ]);

    const commandExamples = {
        browser_open: () => ({
            url: "https://example.com",
            session_id: crypto.randomUUID().replaceAll("-", ""),
        }),
        browser_read: () => ({session_id:"", mode:"text"}),
        browser_screenshot: () => ({session_id:""}),
        browser_click: () => ({session_id:"", selector:"role:button:Continue"}),
        browser_fill: () => ({session_id:"", selector:"label:Search", value:""}),
        browser_select: () => ({session_id:"", selector:"label:Options", value:""}),
        browser_submit: () => ({session_id:"", selector:"role:button:Submit"}),
        browser_send_message: () => ({session_id:"", selector:"label:Message", value:""}),
        browser_purchase: () => ({session_id:"", selector:"role:button:Buy"}),
        browser_scroll: () => ({session_id:"", delta_y:400}),
        browser_new_tab: () => ({
            session_id:"", url:"https://example.com",
        }),
        browser_close_tab: () => ({session_id:"", index:0}),
        browser_upload: () => ({session_id:"", selector:"css:input[type=file]", path:""}),
        browser_download: () => ({
            session_id:"", selector:"role:link:Download", path:"download.bin",
        }),
        open_app: () => ({app:"firefox"}),
        file_list: () => ({path:"."}),
        file_read: () => ({path:""}),
        file_write: () => ({path:"notes.txt", content:""}),
        file_copy: () => ({source:"notes.txt", destination:"notes-copy.txt"}),
        file_move: () => ({source:"notes.txt", destination:"archive/notes.txt"}),
        file_delete: () => ({path:"notes.txt"}),
        file_restore: () => ({recovery_id:"", destination:"notes-restored.txt"}),
        capture_screen: () => ({}),
        get_active_window: () => ({}),
        list_windows: () => ({}),
        mouse_move: () => ({x:100,y:100}),
        mouse_click: () => ({x:100,y:100,button:"left",clicks:1}),
        mouse_drag: () => ({from_x:100,from_y:100,to_x:250,to_y:180,duration_ms:250}),
        keyboard_type: () => ({text:""}),
        keyboard_shortcut: () => ({keys:["CTRL","L"]}),
        scroll: () => ({delta_x:0,delta_y:400}),
        focus_window: () => ({window_id:"0x123456"}),
        minimize_window: () => ({window_id:"0x123456"}),
        maximize_window: () => ({window_id:"0x123456"}),
        resize_window: () => ({window_id:"0x123456",width:1024,height:768}),
        stop: () => ({}),
    };

    function esc(value) {
        return String(value ?? "").replace(/[&<>"']/g, ch => ({
            "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;",
        })[ch]);
    }

    function time(value) {
        if (!value) return "Never";
        const date = new Date(Number(value) * 1000);
        return Number.isNaN(date.valueOf()) ? "Unknown" : date.toLocaleString();
    }

    function deviceActions(device) {
        const features = device.capabilities?.features || {};
        const actions = [];
        if (features.application_launch) actions.push("open_app");
        if (features.screen_capture) actions.push("capture_screen");
        if (features.active_window) actions.push("get_active_window");
        if (features.window_enumeration) actions.push("list_windows");
        if (features.window_management) actions.push(
            "focus_window", "minimize_window", "maximize_window", "resize_window",
        );
        if (features.mouse_control) actions.push("mouse_move", "mouse_click", "mouse_drag");
        if (features.keyboard_control) actions.push("keyboard_shortcut");
        if (features.keyboard_text) actions.push("keyboard_type");
        if (features.scrolling) actions.push("scroll");
        if (features.browser_automation) actions.push(
            "browser_open", "browser_read", "browser_screenshot", "browser_new_tab",
            "browser_click", "browser_fill", "browser_select", "browser_submit",
            "browser_send_message", "browser_purchase", "browser_scroll",
            "browser_close_tab", "browser_upload", "browser_download",
        );
        if (features.file_operations) actions.push(
            "file_list", "file_read", "file_write", "file_copy", "file_move",
            "file_delete", "file_restore",
        );
        return actions;
    }

    function deviceCard(device, browserSession = "") {
        const id = device.device_record_id || device.id;
        const features = device.capabilities?.features || {};
        const featureBadges = Object.entries(features)
            .map(([name, enabled]) => `<span class="computer-badge ${enabled ? "" : "off"}">${esc(name)}: ${enabled ? "available" : "disabled"}</span>`)
            .join("");
        const permissionOptions = capabilities.map(([value, label]) =>
            `<option value="${esc(value)}">${esc(label)}</option>`).join("");
        const actions = deviceActions(device);
        const dimensions = device.capabilities?.desktop_dimensions;
        const displayDetails = dimensions
            ? `${dimensions.width} × ${dimensions.height} ${device.capabilities?.coordinate_space || "display pixels"}`
                + ` · display scale ${device.capabilities?.display_scale ?? "unknown"}`
            : device.capabilities?.portal_consent_required
                ? "Monitor dimensions are disclosed only after portal consent"
                : "Display dimensions unavailable";
        const actionOptions = actions.map(action =>
            `<option value="${esc(action)}">${esc(action)}</option>`).join("");
        const revokeControl = device.status === "active"
            ? `<button class="computer-button danger" data-device-revoke="${esc(id)}">Revoke device</button>`
            : `<span class="computer-badge off">Device ${esc(device.status || "inactive")}</span>`;
        const example = commandExamples[actions[0]] ? commandExamples[actions[0]]() : {};
        if (example.session_id !== undefined && actions[0] !== "browser_open")
            example.session_id = browserSession;

        return `<article class="computer-card" data-computer-device="${esc(id)}">
            <div class="computer-toolbar" style="justify-content:space-between">
                <div><h3>${esc(device.device_name || "Local Agent")}</h3>
                    <div class="computer-meta">${esc(device.capabilities?.os || "Unknown OS")}
                        · ${esc(device.capabilities?.display_server || "unknown display")}
                        · protocol ${esc(device.protocol_version ?? "unknown")}</div></div>
                ${revokeControl}
            </div>
            <div class="computer-meta">Last seen: ${esc(time(device.last_seen))} ·
                Device ID: ${esc(device.device_id)}</div>
            <div class="computer-meta">Coordinates: ${esc(displayDetails)}
                ${device.capabilities?.portal_consent_required
                    ? " · Wayland actions require separate desktop-portal consent"
                    : ""}</div>
            <div class="computer-badges">${featureBadges || '<span class="computer-badge off">No capabilities reported</span>'}</div>
            ${features.browser_sign_ins ? `<details class="computer-meta" data-device-sign-ins><summary>Saved website sign-ins: ${
                (device.capabilities.sign_ins || []).map(item => esc(item.site)).join(", ") || "none"}</summary>
                <p>To let approved jobs work in your own account on a website, sign in yourself on that computer. Run this there
                    and use the browser window that opens:</p>
                <p><code>python -m local_agent sign-in https://example.com</code></p>
                <p>NEX AI never receives your password or the saved sign-in, only the website's name. A job uses it only if you
                    choose it. To delete one: <code>python -m local_agent sign-in --remove example.com</code></p></details>` : ""}
            <div class="computer-meta">Grant only the abilities this device needs. Computer-use permissions can be revoked at any time.</div>
            <form class="computer-form" data-permission-form="${esc(id)}">
                <label>Capability<select name="capability">${permissionOptions}</select></label>
                <label>Website host allowlist (required only for browser navigation)
                    <input name="hosts" placeholder="example.com, docs.example.com" autocomplete="off">
                </label>
                <label class="computer-inline"><input type="checkbox" name="approval_required" checked>
                    Require an additional approval when policy permits
                </label>
                <button class="computer-button" type="submit">Grant capability</button>
            </form>
            <div class="computer-permissions" data-device-permissions="${esc(id)}"></div>
            ${actions.length ? `<form class="computer-form" data-command-form="${esc(id)}" data-browser-session="${esc(browserSession)}">
                <h3>Run one bounded action</h3>
                <label>Action<select name="action">${actionOptions}</select></label>
                <label>Exact parameters (JSON)
                    <textarea name="parameters" spellcheck="false">${esc(JSON.stringify(example, null, 2))}</textarea>
                </label>
                <label>Existing workflow ID (optional)<input name="workflow_id" maxlength="80" autocomplete="off"></label>
                <label>Existing task ID (optional)<input name="task_id" maxlength="69" autocomplete="off"></label>
                <div class="computer-note">Actions run only while the paired agent is enabled. Input and window changes require one-time approval. Wayland input uses the system portal and needs its separate consent; unsupported native-window operations stay disabled. Typing is blocked unless accessibility confirms a non-sensitive editable field. Macs have no desktop control yet. Browser sessions use an isolated temporary profile; CAPTCHA and MFA are never automated. File operations stay within the Local Agent workspace.</div>
                <button class="computer-button" type="submit">Request action</button>
                <div class="computer-error" data-command-error></div>
            </form>` : '<div class="computer-note">This Local Agent has execution disabled or has not reported a supported feature. Presence remains available.</div>'}
        </article>`;
    }

    function commandCard(command) {
        const action = `<strong>${esc(command.action)}</strong>`;
        const image = command.result?.content_type === "image/jpeg"
            && typeof command.result.image_base64 === "string"
            && command.result.image_base64.length <= 40_000
            && /^[A-Za-z0-9+/]+={0,2}$/.test(command.result.image_base64)
            ? `<img class="computer-preview" src="data:image/jpeg;base64,${command.result.image_base64}"
                alt="Approved local screen capture" loading="lazy">` : "";
        const resultSummary = command.result
            ? image
                ? `Screen capture · ${esc(command.result.capture_source || "local display")}`
                : esc(JSON.stringify(command.result, null, 2))
            : "";
        const controls = command.state === "awaiting_approval"
            ? `<button class="computer-button" data-command-approve="${esc(command.id)}">Approve and execute</button>
               <button class="computer-button" data-command-cancel="${esc(command.id)}">Deny / cancel</button>`
            : ["approved", "dispatched"].includes(command.state)
                ? `<button class="computer-button" data-command-dispatch="${esc(command.id)}">Dispatch approved action</button>
                   <button class="computer-button" data-command-cancel="${esc(command.id)}">Cancel</button>`
                : "";
        return `<div class="computer-command">
            <div>${action} · <span class="computer-badge">${esc(command.state)}</span></div>
            <div class="computer-meta">Command ${esc(command.id)} · ${esc(time(command.created_at))} · ${esc(command.progress)}%</div>
            ${command.workflow_id ? `<div class="computer-meta">Workflow ${esc(command.workflow_id)}</div>` : ""}
            ${command.task_id ? `<div class="computer-meta">Task ${esc(command.task_id)}</div>` : ""}
            ${command.last_error ? `<div class="computer-error">${esc(command.last_error)}</div>` : ""}
            ${image}
            ${command.result ? `<pre class="computer-result">${resultSummary}</pre>` : ""}
            <div class="computer-toolbar">${controls}</div>
        </div>`;
    }

    // Share only completion across visits, never the code or the issuing view's response.
    let pairingInFlight = null;
    window.addEventListener("nex-session", event => {
        if (!event.detail?.active) pairingInFlight = null;
    });

    function bindPairing(view, current) {
        const button = view.querySelector("#computer-pair");
        const output = view.querySelector("#computer-pairing");
        let expiryTimer;
        // Don't retain the detached view (including its code) until expiry.
        const observer = new MutationObserver(() => {
            if (view.isConnected) return;
            clearTimeout(expiryTimer);
            observer.disconnect();
        });
        observer.observe(view.parentNode, {childList: true});

        async function createCode() {
            clearTimeout(expiryTimer);
            output.textContent = "";
            try {
                const data = await api("/computer/agent/pairing-codes", {method:"POST", body:{}});
                if (!current()) return;
                const remaining = data.expires_at * 1000 - Date.now();
                const expire = () => {
                    if (current()) output.textContent = "Pairing code expired. Create a new code.";
                };
                if (!Number.isFinite(remaining) || remaining <= 0) return expire();
                output.innerHTML =
                    `<strong>Enter this code only into the Local Agent terminal.</strong>
                    <code class="computer-code">${esc(data.pairing_code)}</code>
                    Expires ${esc(time(data.expires_at))}. This code can be used once.`;
                expiryTimer = setTimeout(expire, remaining);
            } catch (error) {
                if (current()) output.textContent = error.message;
            }
        }

        async function disableUntilDone(request) {
            button.disabled = true;
            try {
                await request;
            } finally {
                if (pairingInFlight === request) pairingInFlight = null;
                if (current()) button.disabled = false;
            }
        }

        if (pairingInFlight) void disableUntilDone(pairingInFlight);
        button.addEventListener("click", () => {
            if (!current() || button.disabled || pairingInFlight) return;
            pairingInFlight = createCode();
            void disableUntilDone(pairingInFlight);
        });
    }

    async function renderComputerDashboard() {
        const main = document.querySelector(".main");
        if (!main || !customerSession.active()) return;
        main.innerHTML = `<header class="topbar"><div><h1>Local Devices</h1>
            <div class="subtitle">Paired devices, explicit capabilities, approvals, and command history.</div></div></header>
            <div class="computer-layout">
                <section class="card">
                    <div class="computer-toolbar"><button class="computer-button" id="computer-pair">Create pairing code</button>
                    <button class="computer-button danger" id="computer-stop">Emergency stop</button>
                    <button class="computer-button" id="computer-resume" hidden>Resume computer use</button></div>
                    <div id="computer-error" class="computer-error" role="alert"></div>
                    <div id="computer-pairing" class="computer-meta" style="margin-top:12px"></div>
                    <div class="computer-note" style="margin-top:12px">Pairing codes are single-use and short-lived. The device credential stays on the Local Agent; it is never sent to this page. Local Agent execution is opt-in and disabled by default.</div>
                </section>
                <section class="card"><h2>Paired devices</h2><div id="computer-devices">Loading devices…</div></section>
                <section class="card"><h2>Recent computer actions</h2><div id="computer-commands">Loading command history…</div></section>
                <section class="card"><h2>Security events</h2><div id="computer-events">Loading events…</div></section>
            </div>`;

        // Navigation replaces main's children, including on a second Devices visit.
        const view = main.querySelector(".computer-layout");
        const current = () => view.isConnected && customerSession.active();
        const errorMessage = view.querySelector("#computer-error");
        bindPairing(view, current);

        let devicesData, commandsData, eventsData, statusData;
        try {
            [devicesData, commandsData, eventsData, statusData] = await Promise.all([
                api("/computer/agent/devices"),
                api("/computer/agent/commands"),
                api("/computer/agent/automation-events"),
                api("/computer/agent/status"),
            ]);
        } catch (error) {
            if (current()) view.replaceWith(error.message);
            return;
        }
        if (!current()) return;
        const deviceList = devicesData.devices || [];
        const commandList = commandsData.commands || [];
        const browserSessions = new Map();
        for (const command of commandList) {
            const sessionId = command.result?.session_id;
            if (command.action === "browser_open" && sessionId
                && !browserSessions.has(command.device_record_id)) {
                browserSessions.set(command.device_record_id, sessionId);
            }
        }
        view.querySelector("#computer-devices").innerHTML = deviceList.length
            ? deviceList.map(device => deviceCard(
                device, browserSessions.get(device.device_record_id || device.id) || "",
            )).join("")
            : '<div class="computer-meta">No paired devices. Create a code and pair the Local Agent from its own terminal.</div>';
        view.querySelector("#computer-commands").innerHTML = commandList.length
            ? commandList.map(commandCard).join("")
            : '<div class="computer-meta">No computer-use commands yet.</div>';
        view.querySelector("#computer-events").innerHTML = (eventsData.events || []).length
            ? eventsData.events.slice(0, 25).map(event =>
                `<div class="computer-command"><span class="computer-badge">${esc(event.event)}</span>
                <div class="computer-meta">${esc(event.detail)} · ${esc(time(event.created_at))}</div></div>`
            ).join("")
            : '<div class="computer-meta">No security events yet.</div>';
        view.querySelector("#computer-stop").hidden = statusData.emergency_stop;
        view.querySelector("#computer-resume").hidden = !statusData.emergency_stop;

        for (const device of deviceList) {
            const id = device.device_record_id || device.id;
            const target = view.querySelector(`[data-device-permissions="${CSS.escape(id)}"]`);
            try {
                const {permissions} = await api(`/computer/agent/devices/${encodeURIComponent(id)}/permissions`);
                if (!current()) return;
                target.innerHTML = permissions.length
                    ? `<h3 style="margin-top:14px">Granted capabilities</h3>` + permissions.map(item =>
                        `<div class="computer-command"><div>${esc(item.capability)}
                            <span class="computer-badge ${item.enabled ? "" : "off"}">${item.enabled ? "enabled" : "revoked"}</span>
                            ${item.approval_required ? '<span class="computer-badge">approval required</span>' : ""}
                            </div><div class="computer-meta">${esc(JSON.stringify(item.scope))}</div>
                            ${item.enabled ? `<button class="computer-button" data-permission-revoke="${esc(id)}" data-capability="${esc(item.capability)}">Revoke</button>` : ""}
                        </div>`).join("")
                    : '<div class="computer-meta">No capabilities granted.</div>';
            } catch (error) {
                if (!current()) return;
                target.textContent = error.message;
            }
        }

        async function update(path, options) {
            if (!current()) return;
            try {
                await api(path, options);
                if (current()) await renderComputerDashboard();
            } catch (error) {
                if (current()) errorMessage.textContent = error.message;
            }
        }

        view.querySelector("#computer-stop").addEventListener("click", async () => {
            if (!confirm("Stop computer actions on all your paired devices?")) return;
            await update("/computer/agent/emergency-stop", {method:"POST", body:{reason:"Owner emergency stop"}});
        });
        view.querySelector("#computer-resume").addEventListener("click", async () => {
            if (!confirm("Clear the emergency stop for your paired devices?")) return;
            await update("/computer/agent/emergency-resume", {method:"POST", body:{}});
        });

        view.querySelectorAll("[data-device-revoke]").forEach(button => {
            button.addEventListener("click", async () => {
                if (!confirm("Revoke this device credential and disconnect it?")) return;
                await update(`/computer/agent/devices/${encodeURIComponent(button.dataset.deviceRevoke)}`, {method:"DELETE"});
            });
        });
        view.querySelectorAll("[data-permission-revoke]").forEach(button => {
            button.addEventListener("click", async () => {
                await update(`/computer/agent/devices/${encodeURIComponent(button.dataset.permissionRevoke)}/permissions/${encodeURIComponent(button.dataset.capability)}`, {method:"DELETE"});
            });
        });
        view.querySelectorAll("[data-permission-form]").forEach(form => {
            const capabilityField = form.elements.capability;
            const approvalField = form.elements.approval_required;
            const updateApprovalControl = () => {
                const readOnly = readOnlyCapabilities.has(capabilityField.value);
                approvalField.disabled = readOnly;
                if (readOnly) approvalField.checked = false;
            };
            capabilityField.addEventListener("change", updateApprovalControl);
            updateApprovalControl();
            form.addEventListener("submit", async event => {
                event.preventDefault();
                if (!current()) return;
                const values = new FormData(form);
                const capability = values.get("capability");
                const hosts = String(values.get("hosts") || "").split(",").map(item => item.trim()).filter(Boolean);
                const scope = capability === "browser.navigate" ? {hosts} : {};
                try {
                    await api(`/computer/agent/devices/${encodeURIComponent(form.dataset.permissionForm)}/permissions`, {
                        method:"POST", body:{
                            capability, scope,
                            approval_required: values.has("approval_required"),
                        },
                    });
                    if (current()) await renderComputerDashboard();
                } catch (error) {
                    if (current()) form.insertAdjacentHTML("beforeend", `<div class="computer-error">${esc(error.message)}</div>`);
                }
            });
        });
        view.querySelectorAll("[data-command-form]").forEach(form => {
            const actionField = form.elements.action;
            const parametersField = form.elements.parameters;
            actionField.addEventListener("change", () => {
                try {
                    const example = commandExamples[actionField.value]();
                    if (example.session_id !== undefined && actionField.value !== "browser_open")
                        example.session_id = form.dataset.browserSession || "";
                    parametersField.value = JSON.stringify(example, null, 2);
                } catch {
                    parametersField.value = "{}";
                }
            });
            form.addEventListener("submit", async event => {
                event.preventDefault();
                if (!current()) return;
                const errorNode = form.querySelector("[data-command-error]");
                try {
                    const parameters = JSON.parse(parametersField.value);
                    if (!parameters || typeof parameters !== "object" || Array.isArray(parameters))
                        throw new Error("Parameters must be a JSON object.");
                    const result = await api(`/computer/agent/devices/${encodeURIComponent(form.dataset.commandForm)}/commands`, {
                        method:"POST", body:{
                            action:actionField.value,
                            parameters,
                            workflow_id:form.elements.workflow_id.value.trim() || null,
                            task_id:form.elements.task_id.value.trim() || null,
                        },
                    });
                    if (!current()) return;
                    if (result.command_id) errorNode.textContent = `Command ${result.command_id}: ${result.status}.`;
                    await renderComputerDashboard();
                } catch (error) {
                    if (current()) errorNode.textContent = error.message;
                }
            });
        });
        view.querySelectorAll("[data-command-approve]").forEach(button => {
            button.addEventListener("click", async () => {
                await update(`/computer/agent/commands/${encodeURIComponent(button.dataset.commandApprove)}/approve`, {method:"POST",body:{}});
            });
        });
        view.querySelectorAll("[data-command-dispatch]").forEach(button => {
            button.addEventListener("click", async () => {
                await update(`/computer/agent/commands/${encodeURIComponent(button.dataset.commandDispatch)}/dispatch`, {method:"POST",body:{}});
            });
        });
        view.querySelectorAll("[data-command-cancel]").forEach(button => {
            button.addEventListener("click", async () => {
                await update(`/computer/agent/commands/${encodeURIComponent(button.dataset.commandCancel)}/cancel`, {method:"POST",body:{}});
            });
        });
    }

    window.renderComputerDashboard = renderComputerDashboard;
})();
