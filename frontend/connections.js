const APP_MODES = [
    ["off", "Off"],
    ["read", "On its own, without asking"],
    ["approve", "Ask me first, every time"],
];
const APP_ACTION_STATES = {
    pending: "Waiting for you", running: "Running", completed: "Done", failed: "Failed",
    unknown: "Outcome unknown", rejected: "Rejected", expired: "Expired",
};
// Sign-ins that this tab began. Answers to any other sign-in are ignored.
const appSignIns = new Set();
let connectionsPageController;
let appSignInChannel;

function appAddress(value) {
    // The server already checks this. A link must still never run anything else than https.
    try {
        const url = new URL(value);
        return url.protocol === "https:" ? url : null;
    } catch { return null; }
}

function appTime(seconds) {
    return Number.isSafeInteger(seconds) ? new Date(seconds * 1000).toLocaleString() : "";
}

function listenForAppSignIns() {
    if (appSignInChannel || typeof BroadcastChannel !== "function") return;
    appSignInChannel = new BroadcastChannel("nex-app-sign-in");
    appSignInChannel.addEventListener("message", async event => {
        const { type, state, code, iss, error } = event.data || {};
        if (type !== "answer" || !appSignIns.has(state) || !customerSession.active()) return;
        appSignIns.delete(state);
        let text;
        if (error || !code) {
            text = "The sign-in was not completed. Nothing was connected.";
        } else {
            try {
                const data = await api("/connections/sign-in", {
                    method: "POST", body: { state, code, iss: iss || null },
                });
                text = data.connection.status === "connected"
                    ? `${data.connection.name} is signed in. Go back to NEX AI and choose what your employees may do.`
                    : `${data.connection.name} asks for another sign-in. Go back to NEX AI and start it again.`;
            } catch (failure) {
                text = failure.message || "The sign-in could not be finished.";
            }
        }
        appSignInChannel.postMessage({ type: "result", state, text });
        document.getElementById("appMessage")?.dispatchEvent(new CustomEvent("app-sign-in", { detail: text }));
    });
}

function renderAppTool(tool) {
    const warning = tool.reads_only ? "The app says this only reads." : "This may change something or send something.";
    return `<div class="connection-tool">
        <div><strong>${escapeHtml(tool.title || tool.name)}</strong>
            <span class="task-meta">${escapeHtml(tool.name)} · ${warning}</span>
            ${tool.description ? `<details><summary>What the app says about it</summary><p class="task-meta">${escapeHtml(tool.description)}</p></details>` : ""}</div>
        <label><span class="sr-only">Permission for ${escapeHtml(tool.name)}</span>
            <select data-app-tool="${escapeHtml(tool.name)}" data-app-digest="${escapeHtml(tool.digest)}"
                data-app-reads="${tool.reads_only ? "yes" : "no"}">
                ${APP_MODES.map(([value, label]) =>
                    `<option value="${value}"${value === tool.mode ? " selected" : ""}>${label}</option>`).join("")}
            </select></label></div>`;
}

function renderAppConnection(item) {
    const connected = item.status === "connected";
    const on = item.tools.filter(tool => tool.mode !== "off").length;
    return `<article class="wf-task" data-app-connection="${escapeHtml(item.id)}">
        <div class="wf-task-top"><div><h3>${escapeHtml(item.name)}</h3>
            <span class="task-meta">${escapeHtml(item.host)} · ${item.auth === "oauth" ? "browser sign-in"
                : item.auth === "token" ? "access token" : "no sign-in"}</span></div>
            <span class="badge">${connected ? "Connected" : "Sign-in needed"}</span></div>
        <p class="task-meta">${connected
            ? on ? `${on} of ${item.tools.length} tools switched on. Name “${escapeHtml(item.name)}” in an objective to use it.`
                : "Nothing is switched on yet, so no employee can use this app."
            : item.auth === "token" ? "The app did not accept the access token. Enter a new one."
                : "Sign in to let your employees use this app."}</p>
        ${item.tools.length ? `<details class="connection-tools"${connected && !on ? " open" : ""}>
            <summary>What employees may do (${item.tools.length} tools)</summary>
            <form data-app-tools="${escapeHtml(item.id)}">${item.tools.map(renderAppTool).join("")}
                <div class="wf-buttons"><button type="submit">Save permissions</button>
                    <button type="button" class="wf-secondary" data-app-suggest>Suggest: reading on its own, everything else asks me</button></div>
            </form></details>` : ""}
        ${item.auth === "token" ? `<form class="model-credential-form" data-app-token="${escapeHtml(item.id)}">
            <label>New access token <input name="token" type="password" minlength="8" maxlength="8000"
                autocomplete="new-password" spellcheck="false" required></label>
            <button type="submit">Replace token</button></form>` : ""}
        <div class="wf-buttons"><button type="button" class="wf-secondary" data-app-refresh="${escapeHtml(item.id)}">${
            connected || item.auth === "token" ? "Check again" : "Sign in"}</button>
            <button type="button" class="wf-secondary danger" data-app-remove="${escapeHtml(item.id)}"
                data-app-name="${escapeHtml(item.name)}">Disconnect</button></div>
    </article>`;
}

function renderAppAction(item) {
    return `<div class="wf-event"><b>${escapeHtml(item.app)} · ${escapeHtml(item.tool)}</b> ·
        ${escapeHtml(APP_ACTION_STATES[item.status] || item.status)} · asked by ${escapeHtml(item.agent)}
        · ${escapeHtml(appTime(item.finished_at || item.created_at))}
        ${item.result ? `<details><summary>Answer of the app</summary><pre class="computer-result">${escapeHtml(item.result)}</pre></details>` : ""}</div>`;
}

async function renderConnections() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    connectionsPageController?.abort();
    const { signal } = connectionsPageController = new AbortController();
    listenForAppSignIns();
    main.innerHTML = `
        <header class="topbar"><div><div class="eyebrow">Business apps</div><h1>Connected apps</h1>
            <p class="subtitle">Let employees read from your apps. Anything they want to change or send waits for your approval.</p></div></header>
        <p class="model-message" id="appMessage" role="status" aria-live="polite"></p>
        <div id="appWorkspace" aria-live="polite">Loading connected apps…</div>`;
    const holder = document.getElementById("appWorkspace");
    const message = document.getElementById("appMessage");
    let apps = [];

    const load = async () => {
        const data = await api("/connections", { signal });
        if (signal.aborted || !holder.isConnected) return;
        apps = data.apps || [];
        const connections = data.connections || [];
        holder.innerHTML = `
            ${data.enabled ? `<section class="card"><div class="card-header"><div><h2>Connect an app</h2>
                <span class="task-meta">Addresses, tokens and sign-ins are encrypted and never shown again.</span></div></div>
                <form id="appConnect" class="model-credential-form">
                    <label>App <select name="app"><option value="">Another app</option>${apps.map(app =>
                        `<option value="${escapeHtml(app.name)}">${escapeHtml(app.label)}</option>`).join("")}</select></label>
                    <label>Short name <input name="name" pattern="[a-z0-9][a-z0-9\\-]{1,29}" maxlength="30" required
                        autocomplete="off" title="2 to 30 small letters, digits or hyphens"></label>
                    <label>Address (MCP server) <input name="url" type="url" maxlength="2000" placeholder="https://" required
                        autocomplete="off" spellcheck="false"></label>
                    <span id="appParts" class="connection-parts"></span>
                    <label><span id="appTokenLabel">Access token (optional)</span> <input name="token" type="password" minlength="8"
                        maxlength="8000" autocomplete="new-password" spellcheck="false"></label>
                    <button type="submit">Connect</button>
                </form><p class="task-meta" id="appHint">Leave the token empty to sign in with your browser.</p></section>`
                : '<section class="card"><p class="task-meta">Connected apps are switched off on this server. The operator can switch them on.</p></section>'}
            <section class="card"><div class="card-header"><div><h2>Your apps</h2></div></div>
                ${connections.length ? connections.map(renderAppConnection).join("")
                    : '<p class="task-meta">No app is connected.</p>'}</section>
            <section class="card"><div class="card-header"><div><h2>Requested changes</h2>
                <span class="task-meta">Waiting requests are in the approval center.</span></div></div>
                ${(data.actions || []).length ? data.actions.map(renderAppAction).join("")
                    : '<p class="task-meta">No employee has asked to change anything.</p>'}</section>`;
    };

    const show = (text, signIn) => {
        message.textContent = text;
        const url = signIn ? appAddress(signIn) : null;
        const state = url?.searchParams.get("state");
        if (!state) return;
        appSignIns.add(state);
        const link = document.createElement("a");
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = `Sign in at ${url.hostname}`;
        message.append(" ", link);
    };

    const run = async (control, work) => {
        control.disabled = true;
        message.textContent = "Working…";
        try {
            const [text, signIn] = await work();
            if (signal.aborted) return;
            await load();
            show(text, signIn);
        } catch (error) {
            if (!signal.aborted) message.textContent = error.message || "That did not work.";
        } finally {
            if (control.isConnected) control.disabled = false;
        }
    };
    const outcome = data => data.sign_in
        ? ["Sign in to finish. Keep this tab open, a new one opens.", data.sign_in]
        : [data.connection.tools.length
            ? `${data.connection.name} is connected. Choose what your employees may do.`
            : `${data.connection.name} is connected, but it offers no tools that can be used.`];

    message.addEventListener("app-sign-in", async event => {
        try { await load(); } catch { /* The message below matters more. */ }
        message.textContent = event.detail;
    });
    holder.addEventListener("change", event => {
        if (event.target.name !== "app") return;
        const form = event.target.form;
        const app = apps.find(item => item.name === event.target.value);
        form.elements.name.value = app?.name || "";
        // Some apps have no address to type, but numbers that complete it.
        const parts = app?.parts || [];
        form.elements.url.value = app?.url || "";
        form.elements.url.disabled = parts.length > 0;
        form.elements.url.closest("label").hidden = parts.length > 0;
        form.elements.token.required = parts.length > 0;
        document.getElementById("appTokenLabel").textContent = parts.length ? "Access token" : "Access token (optional)";
        document.getElementById("appParts").innerHTML = parts.map(label => `<label>${escapeHtml(label)}
            <input name="part" inputmode="numeric" pattern="[0-9]{5,30}" maxlength="30" required
                autocomplete="off" title="Digits only"></label>`).join("");
        document.getElementById("appHint").textContent = app?.name === "whatsapp"
            ? "Both numbers are on the API setup page of your Meta app. Use the token of a system user with the permissions whatsapp_business_messaging and whatsapp_business_management."
            : !app || app.sign_in
            ? "Leave the token empty to sign in with your browser."
            : app.name === "github"
                ? "Use a fine-grained access token from GitHub that covers only the repositories you want to share."
                : `The operator of this server must register with ${app.label} before the browser sign-in works.`;
    });
    holder.addEventListener("submit", event => {
        event.preventDefault();
        const form = event.target;
        const button = form.querySelector("button[type=submit]");
        if (form.id === "appConnect") {
            const token = form.elements.token.value.trim();
            const parts = [...form.querySelectorAll("[name=part]")].map(item => item.value.trim());
            void run(button, async () => outcome(await api("/connections", {
                method: "POST",
                body: {
                    name: form.elements.name.value.trim(), url: form.elements.url.value.trim() + parts.join("/"),
                    ...(token ? { token } : {}),
                },
            })));
        } else if (form.dataset.appToken) {
            void run(button, async () => outcome(await api(`/connections/${encodeURIComponent(form.dataset.appToken)}/token`, {
                method: "PUT", body: { token: form.elements.token.value.trim() },
            })));
        } else if (form.dataset.appTools) {
            const choices = [...form.querySelectorAll("[data-app-tool]")];
            const risky = choices.filter(item => item.value === "read" && item.dataset.appReads !== "yes")
                .map(item => item.dataset.appTool);
            if (risky.length && !window.confirm(
                `These tools may change or send something, and would run without asking you:\n\n${risky.join("\n")}\n\nAllow that?`)) return;
            void run(button, async () => {
                await api(`/connections/${encodeURIComponent(form.dataset.appTools)}/tools`, {
                    method: "PUT",
                    body: { tools: choices.map(item => ({
                        name: item.dataset.appTool, digest: item.dataset.appDigest, mode: item.value,
                    })) },
                });
                return ["Permissions saved."];
            });
        }
    });
    holder.addEventListener("click", event => {
        const suggest = event.target.closest("[data-app-suggest]");
        const refresh = event.target.closest("[data-app-refresh]");
        const remove = event.target.closest("[data-app-remove]");
        if (suggest) {
            suggest.closest("form").querySelectorAll("[data-app-tool]").forEach(item => {
                item.value = item.dataset.appReads === "yes" ? "read" : "approve";
            });
            message.textContent = "Look through the suggestion, then save it.";
        } else if (refresh) {
            void run(refresh, async () => outcome(await api(
                `/connections/${encodeURIComponent(refresh.dataset.appRefresh)}/refresh`, { method: "POST" })));
        } else if (remove) {
            if (!window.confirm(`Disconnect ${remove.dataset.appName}? Waiting requests for it are rejected.`)) return;
            void run(remove, async () => {
                await api(`/connections/${encodeURIComponent(remove.dataset.appRemove)}`, { method: "DELETE" });
                return ["The app is disconnected. Its stored sign-in is deleted here. You can also end the access in the app itself."];
            });
        }
    });
    try { await load(); } catch (error) {
        if (!signal.aborted) holder.textContent = error.message || "Connected apps are unavailable.";
    }
}
