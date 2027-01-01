// Help: customers write to the operator, and read the answers here.
const SUPPORT_STATUS = { waiting: "Waits for an answer", answered: "Answered", closed: "Closed" };
let helpPageController;

function renderSupportRequest(request, operator = false) {
    const when = seconds => escapeHtml(new Date(seconds * 1000).toLocaleString());
    const names = operator ? { customer: "Customer", operator: "You" } : { customer: "You", operator: "NEX AI team" };
    const waiting = request.status === (operator ? "waiting" : "answered");
    return `<details class="support-request" data-request="${escapeHtml(request.id)}"${waiting ? " open" : ""}>
        <summary><strong>${escapeHtml(request.subject)}</strong>
            <span class="task-meta">${operator ? `${escapeHtml(request.email)} · ` : ""}${SUPPORT_STATUS[request.status]}
                · ${when(request.updated_at)}</span></summary>
        ${request.messages.map(message => `<div class="support-message ${message.author === "operator" ? "from-operator" : ""}">
            <span class="task-meta">${names[message.author]} · ${when(message.created_at)}</span>
            <p>${escapeHtml(message.body)}</p></div>`).join("")}
        <form class="account-form"><label>${operator ? "Your answer" : request.status === "closed" ? "Write again to reopen it" : "Write back"}
            <textarea name="message" maxlength="4000" rows="3" required></textarea></label>
            <div class="wf-buttons"><button type="submit">Send</button>
                ${request.status === "closed" ? "" : '<button type="button" class="wf-secondary" data-close>Close this request</button>'}
                ${operator ? `<button type="button" class="wf-secondary" data-look="${escapeHtml(request.customer_id)}">Look at the account</button>` : ""}</div></form>
    </details>`;
}

// Sending and closing work the same way for both sides, on different addresses.
function bindSupportRequests(holder, path, message, reload) {
    const act = async (button, work, done) => {
        button.disabled = true;
        try {
            await work();
            await reload();
            message.textContent = done;
        } catch (error) {
            message.textContent = error.message;
        } finally {
            if (button.isConnected) button.disabled = false;
        }
    };
    const address = element => `${path}/${encodeURIComponent(element.closest("[data-request]").dataset.request)}`;
    holder.addEventListener("submit", event => {
        event.preventDefault();
        const form = event.target;
        void act(form.querySelector("[type=submit]"), () => api(address(form) + "/messages", {
            method: "POST", body: { message: form.elements.message.value } }), "Sent.");
    });
    holder.addEventListener("click", event => {
        const button = event.target.closest("[data-close]");
        if (button) void act(button, () => api(address(button) + "/close", { method: "POST" }), "The request is closed.");
    });
}

async function renderHelp() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    helpPageController?.abort();
    const { signal } = helpPageController = new AbortController();
    main.innerHTML = `
        <header class="topbar"><div><div class="eyebrow">Workspace</div><h1>Help</h1>
            <p class="subtitle">Ask the team that runs this NEX AI. You find the answer here.</p></div></header>
        <p class="model-message" id="helpMessage" role="status" aria-live="polite"></p>
        <section class="card"><h2>Ask a question</h2>
            <form id="helpForm" class="account-form">
                <label>What is it about?<input name="subject" maxlength="150" required></label>
                <label>Your message<textarea name="message" maxlength="4000" rows="5" required></textarea></label>
                <small>The team does not see your work. Describe what you did and what happened, and leave out passwords and keys.</small>
                <button type="submit">Send</button></form></section>
        <section class="card wf-gap"><h2>Your requests</h2><div id="helpRequests">Loading…</div></section>`;
    const message = document.getElementById("helpMessage"), holder = document.getElementById("helpRequests");
    const load = async () => {
        const { requests } = await api("/support/requests", { signal });
        if (signal.aborted) return;
        holder.innerHTML = requests.map(request => renderSupportRequest(request)).join("")
            || '<p class="task-meta">You have not asked anything yet.</p>';
    };
    bindSupportRequests(holder, "/support/requests", message, load);
    const form = document.getElementById("helpForm");
    form.onsubmit = async event => {
        event.preventDefault();
        const button = form.querySelector("button");
        button.disabled = true;
        try {
            await api("/support/requests", { method: "POST", body: Object.fromEntries(new FormData(form)) });
            form.reset();
            message.textContent = "Sent. The answer will appear here.";
            await load();
        } catch (error) {
            message.textContent = error.message;
        } finally {
            button.disabled = false;
        }
    };
    load().catch(error => { if (!signal.aborted) holder.textContent = error.message; });
}
