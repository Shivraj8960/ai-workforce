const AUTOMATION_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
let automationsPageController;

function automationTime(seconds) {
    return Number.isSafeInteger(seconds) ? new Date(seconds * 1000).toLocaleString() : "";
}

function automationSchedule(schedule) {
    const at = `at ${schedule.time} (${schedule.timezone})`;
    return {
        hour: `Every hour at minute ${schedule.time.slice(3)}`, day: `Every day ${at}`, weekday: `Monday to Friday ${at}`,
        week: `Every ${AUTOMATION_DAYS[schedule.weekday]} ${at}`,
        month: `On day ${schedule.day} of every month ${at}`,
    }[schedule.every];
}

function renderAutomationRun(run) {
    const state = run.status === "started" ? String(run.workflow_status || "deleted").replaceAll("_", " ") : run.status;
    return `<div class="wf-event"><b>${escapeHtml(automationTime(run.created_at))}</b> · ${escapeHtml(state)}
        ${run.reason ? ` · ${escapeHtml(run.reason)}` : ""}
        ${run.workflow_id ? `<button type="button" class="wf-secondary" data-automation-open="${escapeHtml(run.workflow_id)}">Open workflow</button>` : ""}</div>`;
}

function renderAutomation(item) {
    const id = escapeHtml(item.id);
    return `<article class="wf-task" data-automation="${id}">
        <div class="wf-task-top"><div><h3>${escapeHtml(item.name)}</h3>
            <span class="task-meta">${item.schedule ? escapeHtml(automationSchedule(item.schedule)) : "Started by another system"}
                · ${item.mode === "run" ? "runs without asking, with this plan only" : "asks for approval every time"}</span></div>
            <span class="badge">${item.enabled ? "On" : "Paused"}</span></div>
        <p class="task-meta">${escapeHtml(item.objective)}</p>
        ${item.paused_reason ? `<p class="task-meta"><b>${escapeHtml(item.paused_reason)}</b></p>` : ""}
        ${item.next_at ? `<p class="task-meta">Next run: ${escapeHtml(automationTime(item.next_at))}, your local time.</p>` : ""}
        ${item.url ? `<p class="task-meta">Address: <code>${escapeHtml(item.url)}</code></p>` : ""}
        <details class="connection-tools"><summary>Plan (${item.steps.length} steps, up to ${item.token_budget} tokens for each run)</summary>
            <ol class="task-meta">${item.steps.map(step =>
                `<li>${escapeHtml(step.title)} · ${escapeHtml(step.assigned_to)}</li>`).join("")}</ol></details>
        ${item.runs.length ? `<details class="connection-tools"><summary>Latest runs</summary>${item.runs.map(renderAutomationRun).join("")}</details>` : ""}
        <div class="wf-buttons">
            <button type="button" class="wf-secondary" data-automation-action="run" data-automation-id="${id}">Run now</button>
            <button type="button" class="wf-secondary" data-automation-action="${item.enabled ? "pause" : "resume"}"
                data-automation-id="${id}">${item.enabled ? "Pause" : "Resume"}</button>
            ${item.url ? `<button type="button" class="wf-secondary" data-automation-action="key" data-automation-id="${id}">New key</button>` : ""}
            <button type="button" class="wf-secondary danger" data-automation-action="delete" data-automation-id="${id}"
                data-automation-name="${escapeHtml(item.name)}">Delete</button></div>
    </article>`;
}

async function renderAutomations() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    automationsPageController?.abort();
    const { signal } = automationsPageController = new AbortController();
    main.innerHTML = `
        <header class="topbar"><div><div class="eyebrow">Repeat</div><h1>Automations</h1>
            <p class="subtitle">Repeat a finished workflow on a schedule, or let another system such as n8n start it.</p></div></header>
        <p class="model-message" id="automationMessage" role="status" aria-live="polite"></p>
        <section class="card" id="automationKey" hidden></section>
        <div id="automationWorkspace" aria-live="polite">Loading automations…</div>`;
    const holder = document.getElementById("automationWorkspace");
    const message = document.getElementById("automationMessage");
    const keyCard = document.getElementById("automationKey");

    const fit = form => {
        const start = form.elements.start.value;
        const shown = { weekday: start === "week", day: start === "month", time: start !== "webhook", timezone: start !== "webhook" };
        for (const [name, on] of Object.entries(shown)) {
            form.elements[name].closest("label").hidden = !on;
            form.elements[name].disabled = !on;
        }
        form.querySelector("[data-automation-hint]").textContent = form.elements.mode.value === "run"
            ? "You approve this exact plan now for every later run, with its budgets. Changes in connected apps still wait for your approval each time."
            : "Each run waits in the approval center until you approve its plan.";
    };

    const load = async () => {
        const [data, list] = await Promise.all([api("/automations", { signal }), api("/workflows", { signal })]);
        if (signal.aborted || !holder.isConnected) return;
        const finished = (list.workflows || []).filter(item => item.status === "completed" && !item.analysis?.automation);
        const wanted = window.nexAutomateWorkflowId;
        delete window.nexAutomateWorkflowId;
        const clock = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
        holder.innerHTML = `
            <section class="card"><div class="card-header"><div><h2>New automation</h2>
                <span class="task-meta">Only a workflow that completed once can be repeated, so you have seen its result.</span></div></div>
                ${finished.length ? `<form id="automationForm" class="model-credential-form">
                    <label>Workflow <select name="workflow_id">${finished.map(item =>
                        `<option value="${escapeHtml(item.id)}"${item.id === wanted ? " selected" : ""}>${escapeHtml(item.objective.slice(0, 120))}</option>`).join("")}</select></label>
                    <label>Name <input name="name" maxlength="100" required autocomplete="off"></label>
                    <label>Start <select name="start"><option value="day">Every day</option><option value="weekday">Monday to Friday</option>
                        <option value="week">Every week</option><option value="month">Every month</option><option value="hour">Every hour</option>
                        <option value="webhook">When another system calls</option></select></label>
                    <label>Day <select name="weekday">${AUTOMATION_DAYS.map((name, index) =>
                        `<option value="${index}">${name}</option>`).join("")}</select></label>
                    <label>Day of the month <input name="day" type="number" min="1" max="31" value="1" required></label>
                    <label>Time <input name="time" type="time" value="08:00" required></label>
                    <label>Time zone <input name="timezone" value="${escapeHtml(clock)}" maxlength="100" required
                        autocomplete="off" spellcheck="false" list="automationZones"></label>
                    <datalist id="automationZones">${(Intl.supportedValuesOf?.("timeZone") || []).map(name =>
                        `<option value="${escapeHtml(name)}"></option>`).join("")}</datalist>
                    <label>Approval <select name="mode"><option value="ask">Ask me before every run</option>
                        <option value="run">Approve this plan for every run</option></select></label>
                    <button type="submit">Create automation</button>
                    <p class="task-meta" data-automation-hint></p></form>`
                    : '<p class="task-meta">No workflow has completed yet. Run one from Workforce first.</p>'}</section>
            <section class="card"><div class="card-header"><div><h2>Your automations</h2></div></div>
                ${(data.automations || []).length ? data.automations.map(renderAutomation).join("")
                    : '<p class="task-meta">Nothing is repeated yet.</p>'}</section>`;
        const form = document.getElementById("automationForm");
        if (form) fit(form);
    };

    const showKey = (key, url) => {
        keyCard.hidden = !key;
        keyCard.innerHTML = key ? `<h2>Copy this key now</h2>
            <p class="task-meta">It is shown only once. Whoever has it can start this automation, and nothing else.</p>
            <p>Address <code data-hook-url>${escapeHtml(url)}</code></p>
            <p>Header <code>X-NEX-Hook-Key</code></p><p>Key <code data-hook-key>${escapeHtml(key)}</code></p>
            <p class="task-meta">In n8n, add an HTTP Request node with the method POST, this address, and a Header Auth credential
                with this header name and key. JSON in the body reaches the employees as an attached file, up to 64 KB.</p>` : "";
    };

    const run = async (control, work) => {
        control.disabled = true;
        message.textContent = "Working…";
        try {
            const text = await work();
            if (signal.aborted) return;
            await load();
            message.textContent = text;
        } catch (error) {
            if (!signal.aborted) message.textContent = error.message || "That did not work.";
        } finally {
            if (control.isConnected) control.disabled = false;
        }
    };

    holder.addEventListener("change", event => {
        if (event.target.form?.id === "automationForm") fit(event.target.form);
    });
    holder.addEventListener("submit", event => {
        event.preventDefault();
        const { elements } = event.target;
        const start = elements.start.value;
        void run(event.target.querySelector("button[type=submit]"), async () => {
            const data = await api("/automations", { method: "POST", body: {
                workflow_id: elements.workflow_id.value, name: elements.name.value.trim(), mode: elements.mode.value,
                ...(start === "webhook" ? {} : { schedule: {
                    every: start, time: elements.time.value.slice(0, 5), timezone: elements.timezone.value.trim(),
                    ...(start === "week" ? { weekday: Number(elements.weekday.value) } : {}),
                    ...(start === "month" ? { day: Number(elements.day.value) } : {}),
                } }),
            } });
            showKey(data.key, data.automation.url);
            return `${data.automation.name} is on.`;
        });
    });
    holder.addEventListener("click", event => {
        const open = event.target.closest("[data-automation-open]");
        const button = event.target.closest("[data-automation-action]");
        if (open) {
            window.nexOpenWorkflowId = open.dataset.automationOpen;
            openNavigation("Workforce");
            return;
        }
        if (!button) return;
        const { automationAction: action, automationId: id, automationName: name } = button.dataset;
        if (action === "delete" && !window.confirm(`Delete ${name}? Its finished workflows stay.`)) return;
        if (action === "key" && !window.confirm("Make a new key? The old one stops working at once.")) return;
        void run(button, async () => {
            const path = `/automations/${encodeURIComponent(id)}`;
            if (action === "delete") {
                await api(path, { method: "DELETE" });
                showKey();
                return "Deleted.";
            }
            const data = await api(`${path}/${action}`, { method: "POST" });
            if (action === "key") showKey(data.key, data.automation.url);
            const latest = data.automation.runs[0];
            return { pause: "Paused.", resume: "Resumed.", key: "The new key is shown above." }[action]
                || (latest?.status === "started"
                    ? latest.workflow_status === "draft" ? "The run waits for your approval." : "The run has started."
                    : latest?.reason || "The run was recorded.");
        });
    });
    try { await load(); } catch (error) {
        if (!signal.aborted) holder.textContent = error.message || "Automations are unavailable.";
    }
}
