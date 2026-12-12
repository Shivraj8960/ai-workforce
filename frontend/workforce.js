/* Workforce UI uses only tenant-session routes and server-returned state. */
function renderWorkforce(agentOnly = false) {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    main.innerHTML = `
        <header class="topbar"><div><h1>${agentOnly ? "AI Agents" : "AI Workforce"}</h1>
            <div class="subtitle">Persistent six-agent orchestration · live workspace state</div></div>
            <div class="status"><span class="dot online"></span><span id="wfConnection">Loading…</span></div>
        </header>
        <section class="stats wf-stats">
            <div class="card"><div class="stat-label">Agents available</div><div class="stat-value" id="wfAvailable">—</div></div>
            <div class="card"><div class="stat-label">Workflow tasks</div><div class="stat-value" id="wfTotal">—</div></div>
            <div class="card"><div class="stat-label">Completed</div><div class="stat-value" id="wfCompleted">—</div></div>
            <div class="card"><div class="stat-label">Workflow progress</div><div class="stat-value" id="wfProgress">—</div></div>
        </section>
        <section class="card" id="wfAgentsPanel">
            <div class="card-header"><h2>Agent profiles</h2>
                <button type="button" id="wfCreateAgentToggle" class="wf-secondary">Add specialist</button></div>
            <div id="wfCreateAgent"></div><div class="wf-agent-grid" id="wfAgents"></div>
        </section>
        ${agentOnly ? "" : `
        <section class="card wf-gap">
            <div class="card-header"><h2>Delegate a task</h2><span class="view">Dependencies and project context are shared automatically</span></div>
            <form class="wf-form" id="wfTaskForm">
                <label>Title<input name="title" maxlength="200" required placeholder="Describe the deliverable"></label>
                <label>Instructions<textarea name="description" maxlength="16000" rows="3"></textarea></label>
                <div class="wf-form-grid">
                    <label>Agent<select name="assigned_to" id="wfAssignee"></select></label>
                    <label>Project<select name="project_id" id="wfProject"><option value="">No project</option></select></label>
                    <label>Depends on<select name="dependencies" id="wfDependencies" multiple size="3"></select></label>
                    <label>Tool<select name="tool" id="wfTool"><option value="">Model deliverable</option></select></label>
                </div>
                <label id="wfArgumentsLabel" hidden>Typed tool arguments (JSON object)
                    <textarea name="arguments" id="wfArguments" maxlength="4000" rows="3">{}</textarea></label>
                <label class="wf-check"><input type="checkbox" name="review"> Ask the Reviewer to check and, if needed, revise the draft (maximum two revisions)</label>
                <button id="wfCreateTask">Delegate task</button>
                <span class="wf-message" id="wfMessage" role="status" aria-live="polite"></span>
            </form>
        </section>`}
        <section class="card wf-gap">
            <div class="card-header"><div><h2>${agentOnly ? "Assigned work" : "Workflow and task control"}</h2>
                <span class="task-meta">Run ready tasks in parallel. Dependencies and approvals are enforced by the server.</span></div>
                ${agentOnly ? "" : '<button id="wfRun" type="button">Run ready workflow</button>'}</div>
            <p class="wf-message" id="wfRunMessage" role="status" aria-live="polite"></p>
            <div id="wfTasks" class="wf-task-list"><div class="task-meta">Loading…</div></div>
        </section>
        <section class="card wf-gap" id="wfActivityPanel"><div class="card-header"><h2>Agent activity and execution history</h2>
            <select id="wfActivityAgent" aria-label="Choose agent activity"></select></div><div id="wfActivity" class="wf-activity"></div></section>`;

    const stop = new AbortController();
    let timer;
    let authorizedProviders = [];
    let refreshing = false;
    const current = () => main.querySelector("#wfAgents")?.isConnected && customerSession.active();
    const say = (element, text) => { if (element?.isConnected) element.textContent = text; };
    const fail = error => { if (error.status === 401) return; return error.message || "Request failed."; };
    const display = async () => {
        if (refreshing) return;
        refreshing = true;
        try {
            const data = await api("/workforce/status", { background: true });
            if (!current() || !data) return;
            const { agents, tasks, statistics, tools: toolCatalog } = data;
            authorizedProviders = data.providers || [];
            document.getElementById("wfConnection").textContent = "Session connected · refreshed live";
            for (const [id, value] of Object.entries({
                wfAvailable: statistics.available, wfTotal: statistics.total,
                wfCompleted: statistics.completed, wfProgress: `${statistics.progress}%`
            })) document.getElementById(id).textContent = value;
            const agentSelect = document.getElementById("wfAssignee");
            const activitySelect = document.getElementById("wfActivityAgent");
            const oldAgent = agentSelect?.value;
            const oldActivity = activitySelect?.value;
            if (agentSelect) agentSelect.innerHTML =
                '<option value="">Choose best available</option>' + agents.map(agent =>
                    `<option value="${escapeHtml(agent.name)}">${escapeHtml(agent.name)} · ${escapeHtml(agent.state)}</option>`
                ).join("");
            if (activitySelect) activitySelect.innerHTML = agents.map(agent =>
                `<option value="${escapeHtml(agent.name)}">${escapeHtml(agent.name)}</option>`).join("");
            if (oldAgent && [...agentSelect.options].some(o => o.value === oldAgent)) agentSelect.value = oldAgent;
            if (oldActivity && [...activitySelect.options].some(o => o.value === oldActivity)) activitySelect.value = oldActivity;
            const projectSelect = document.getElementById("wfProject");
            const depSelect = document.getElementById("wfDependencies");
            const projects = projectSelect ? await api("/projects") : null;
            if (!current()) return;
            if (projectSelect && projects) {
                const selected = projectSelect.value;
                projectSelect.innerHTML = '<option value="">No project</option>' + projects.projects.map(p =>
                    `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join("");
                projectSelect.value = selected;
            }
            const oldDeps = new Set([...(depSelect?.selectedOptions || [])].map(o => o.value));
            if (depSelect) {
                const allowedDependencies = tasks.filter(task =>
                    task.project_id === (projectSelect?.value || null));
                depSelect.innerHTML = allowedDependencies.map(task =>
                    `<option value="${escapeHtml(task.id)}">${escapeHtml(task.title)} · ${escapeHtml(task.state)}</option>`
                ).join("");
                for (const option of depSelect.options) option.selected = oldDeps.has(option.value);
            }
            const chosen = agents.find(a => a.name === agentSelect?.value);
            const toolSelect = document.getElementById("wfTool");
            if (toolSelect) {
                const oldTool = toolSelect.value;
                const permitted = new Set(chosen?.permissions || Object.values(agents).flatMap(a => a.permissions));
                toolSelect.innerHTML = '<option value="">Model deliverable</option>' + Object.entries(toolCatalog)
                    .filter(([name]) => permitted.has(name))
                    .map(([name, item]) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}${item.approval ? " · human approval" : ""}</option>`)
                    .join("");
                if ([...toolSelect.options].some(o => o.value === oldTool)) toolSelect.value = oldTool;
                const label = document.getElementById("wfArgumentsLabel");
                if (label) label.hidden = !toolSelect.value;
            }
            const cards = document.getElementById("wfAgents");
            cards.innerHTML = agents.map(agent => `
                <article class="wf-agent" data-wf-agent="${escapeHtml(agent.name)}">
                    <div class="wf-agent-head"><span class="wf-avatar">${escapeHtml(agent.name.slice(0, 1))}</span>
                        <div><h3>${escapeHtml(agent.name)}</h3><div class="task-meta">${escapeHtml(agent.specialty)} · ${escapeHtml(agent.state)}</div></div>
                        <span class="badge">${agent.available ? "Available" : `${agent.workload} queued`}</span></div>
                    <p>${escapeHtml(agent.goal)}</p>
                    <div class="task-meta">${escapeHtml(agent.capabilities.join(" · "))}</div>
                    <div class="wf-metrics"><span>${agent.metrics.calls} calls</span><span>${agent.metrics.successful} completed</span>
                    <span>${agent.metrics.input_tokens + agent.metrics.output_tokens} tokens${agent.metrics.estimated_calls ? " · some estimated" : ""}</span>
                    <span>${agent.metrics.avg_ms} ms avg.</span></div>
                    ${agent.running_task ? `<div class="wf-current">Working on ${escapeHtml(agent.running_task)}</div>` : ""}
                    <div class="wf-buttons"><button class="wf-secondary" data-wf-agent-action="${agent.paused ? "resume" : "pause"}">${agent.paused ? "Resume agent" : "Pause agent"}</button>
                    <button class="wf-secondary" data-wf-configure="${escapeHtml(agent.name)}">Configure</button></div>
                </article>`).join("");
            const list = document.getElementById("wfTasks");
            list.innerHTML = tasks.length ? tasks.map(task => `
                <article class="wf-task" data-wf-task="${escapeHtml(task.id)}">
                    <div class="wf-task-top"><div><h3>${escapeHtml(task.title)}</h3>
                        <span class="task-meta">${escapeHtml(task.id)} · ${escapeHtml(task.assigned_to || "Unassigned")}
                        ${task.tool ? ` · ${escapeHtml(task.tool)}` : ""} ${task.review ? " · Reviewer enabled" : ""}</span></div>
                        <span class="badge wf-state-${escapeHtml(task.state)}">${escapeHtml(task.state)}</span></div>
                    <div class="wf-progress"><span style="width:${task.progress}%"></span></div>
                    <div class="task-meta">${escapeHtml(task.phase || "Ready")} · ${task.progress}% · ${escapeHtml(task.effective_approval || task.approval_status)}
                        ${task.dependencies.length ? ` · depends on ${task.dependencies.map(escapeHtml).join(", ")}` : ""}</div>
                    ${task.tool && task.approval_status === "awaiting_approval" ? `<div class="wf-buttons">
                        <button data-wf-task-action="approve">Approve this exact tool request</button>
                        <button class="wf-secondary" data-wf-task-action="reject">Reject</button></div>` : ""}
                    <div class="wf-buttons">
                        ${task.state === "paused" ? '<button data-wf-task-action="resume">Resume</button>' :
                            ["assigned", "waiting", "running"].includes(task.state) ? '<button class="wf-secondary" data-wf-task-action="pause">Pause</button>' : ""}
                        ${["assigned", "waiting", "running", "paused"].includes(task.state) ? '<button class="wf-secondary" data-wf-task-action="cancel">Cancel</button>' : ""}
                        ${task.state === "assigned" && task.approval_status !== "awaiting_approval" ?
                            '<button class="wf-secondary" data-wf-task-action="execute">Run this task</button>' : ""}
                        <button class="wf-secondary" data-wf-messages>View handoffs and history</button>
                    </div></article>`).join("") : '<div class="task-meta">No tasks yet. Delegate a task above.</div>';
            const select = document.getElementById("wfActivityAgent");
            if (select && !display.activityBound) {
                display.activityBound = true;
                select.addEventListener("change", () => loadActivity(select.value));
            }
            if (select && (!display.activityLoaded || !display.lastActivity || display.lastActivity !== select.value)) {
                display.lastActivity = select.value;
                display.activityLoaded = true;
                await loadActivity(select.value);
            }
        } catch (error) {
            say(document.getElementById("wfConnection"), fail(error) || "Session ended");
        } finally {
            refreshing = false;
        }
    };
    const loadActivity = async name => {
        if (!name) return;
        try {
            const [activity, history] = await Promise.all([
                api(`/agents/${encodeURIComponent(name)}/activity`),
                api("/workforce/history")
            ]);
            if (!current()) return;
            const rows = activity.calls || [];
            const recent = history.history.filter(item => item.agent === name).slice(0, 10);
            document.getElementById("wfActivity").innerHTML = `
                <div><h3>Provider activity</h3>${rows.length ? rows.slice(0, 8).map(item => `
                    <div class="wf-event"><b>${escapeHtml(item.outcome)}</b> · ${escapeHtml(item.provider || "—")}
                    ${escapeHtml(item.model || "")} · ${item.duration_ms} ms
                    · ${item.input_tokens}+${item.output_tokens} tokens</div>`).join("") : '<p class="task-meta">No provider calls recorded.</p>'}</div>
                <div><h3>Recent executions</h3>${recent.length ? recent.map(item => `
                    <div class="wf-event"><b>${escapeHtml(item.status)}</b> · ${escapeHtml(item.title)}
                    · ${escapeHtml(item.created_at)}<div>${formatExecutionResult(item.result)}</div></div>`).join("") :
                    '<p class="task-meta">No execution history recorded.</p>'}</div>`;
        } catch (error) {
            say(document.getElementById("wfActivity"), fail(error));
        }
    };
    document.getElementById("wfCreateAgentToggle").onclick = () => {
        const holder = document.getElementById("wfCreateAgent");
        holder.innerHTML = `<form class="wf-form wf-form-grid" id="wfAgentForm">
            <label>Name<input name="name" maxlength="100" required></label>
            <label>Specialty<select name="specialty">${["researcher","analyst","writer","designer","executor","reviewer"]
                .map(s => `<option>${s}</option>`).join("")}</select></label>
            <label>Role<input name="role" maxlength="200" required></label>
            <label>Goal<input name="goal" maxlength="8000" required></label>
            <button>Create agent</button><span class="wf-message" role="status"></span></form>`;
        document.getElementById("wfAgentForm").onsubmit = async event => {
            event.preventDefault();
            const form = event.currentTarget, body = Object.fromEntries(new FormData(form));
            const message = form.querySelector(".wf-message");
            try { await api("/agents", { method: "POST", body }); message.textContent = "Agent created."; form.reset(); await display(); }
            catch (error) { message.textContent = fail(error); }
        };
    };
    document.getElementById("wfTaskForm")?.addEventListener("submit", async event => {
        event.preventDefault();
        const form = event.currentTarget, body = Object.fromEntries(new FormData(form));
        body.dependencies = [...form.elements.dependencies.selectedOptions].map(option => option.value);
        body.project_id ||= null;
        body.assigned_to ||= null;
        body.tool ||= null;
        body.review = form.elements.review.checked;
        if (body.tool) {
            try { body.arguments = JSON.parse(body.arguments); }
            catch { say(document.getElementById("wfMessage"), "Tool arguments must be a JSON object."); return; }
            if (!body.arguments || Array.isArray(body.arguments) || typeof body.arguments !== "object") {
                say(document.getElementById("wfMessage"), "Tool arguments must be a JSON object."); return;
            }
        } else delete body.arguments;
        const button = document.getElementById("wfCreateTask");
        button.disabled = true;
        try {
            await api("/tasks", { method: "POST", body });
            say(document.getElementById("wfMessage"), "Task delegated to the workspace.");
            form.reset(); await display();
        } catch (error) { say(document.getElementById("wfMessage"), fail(error)); }
        finally { if (button.isConnected) button.disabled = false; }
    });
    document.getElementById("wfAssignee")?.addEventListener("change", () => display());
    document.getElementById("wfProject")?.addEventListener("change", () => display());
    document.getElementById("wfTool")?.addEventListener("change", event =>
        document.getElementById("wfArgumentsLabel").hidden = !event.target.value);
    document.getElementById("wfRun")?.addEventListener("click", async event => {
        const button = event.currentTarget, label = document.getElementById("wfRunMessage");
        button.disabled = true; say(label, "Scheduling dependency-ready tasks…");
        try {
            const result = await api("/workforce/run", { method: "POST", body: { parallelism: 3 } });
            say(label, `${result.executed.length} completed · ${result.failed.length} failed · ${result.blocked.length} blocked · ${result.cancelled.length} cancelled.`);
            await display();
        } catch (error) { say(label, fail(error)); }
        finally { if (button.isConnected) button.disabled = false; }
    });
    document.getElementById("wfAgents").addEventListener("click", async event => {
        const card = event.target.closest("[data-wf-agent]");
        if (!card) return;
        const name = card.dataset.wfAgent;
        const action = event.target.closest("[data-wf-agent-action]")?.dataset.wfAgentAction;
        if (action) {
            try { await api(`/agents/${encodeURIComponent(name)}/${action}`, { method: "POST" }); await display(); }
            catch (error) { say(document.getElementById("wfConnection"), fail(error)); }
        }
        if (event.target.closest("[data-wf-configure]")) {
            try {
                const agent = (await api("/agents")).agents.find(a => a.name === name);
                const panel = document.getElementById("wfCreateAgent");
                panel.innerHTML = `<form class="wf-form" id="wfSettings"><h3>Configure ${escapeHtml(name)}</h3>
                    <label>Role<input name="role" value="${escapeHtml(agent.role)}" maxlength="200"></label>
                    <label>Goal<input name="goal" value="${escapeHtml(agent.goal)}" maxlength="8000"></label>
                    <label>Instructions<textarea name="instructions" maxlength="4000">${escapeHtml(agent.instructions)}</textarea></label>
                    <label>Provider<select name="provider"><option value="">Automatic</option>${authorizedProviders
                        .map(provider => `<option value="${escapeHtml(provider)}" ${agent.provider === provider ? "selected" : ""}>${escapeHtml(provider)}</option>`)
                        .join("")}</select></label>
                    <div class="wf-form-grid"><label>Timeout (seconds)<input name="timeout_seconds" type="number" min="1" max="300" value="${agent.timeout_seconds}"></label>
                    <label>Retries<input name="retries" type="number" min="0" max="2" value="${agent.retries}"></label></div>
                    <button>Save settings</button><span class="wf-message" role="status"></span></form>`;
                document.getElementById("wfSettings").onsubmit = async ev => {
                    ev.preventDefault(); const form = ev.currentTarget, data = Object.fromEntries(new FormData(form));
                    data.timeout_seconds = Number(data.timeout_seconds); data.retries = Number(data.retries); data.provider ||= null;
                    try { await api(`/agents/${encodeURIComponent(name)}/configure`, { method: "POST", body: data });
                        say(form.querySelector(".wf-message"), "Settings saved."); await display(); }
                    catch (error) { say(form.querySelector(".wf-message"), fail(error)); }
                };
            } catch (error) { say(document.getElementById("wfConnection"), fail(error)); }
        }
    });
    document.getElementById("wfTasks").addEventListener("click", async event => {
        const card = event.target.closest("[data-wf-task]");
        if (!card) return;
        const id = card.dataset.wfTask;
        const action = event.target.closest("[data-wf-task-action]")?.dataset.wfTaskAction;
        try {
            if (action === "execute") await api(`/tasks/${encodeURIComponent(id)}/execute`, { method: "POST" });
            else if (action) await api(`/tasks/${encodeURIComponent(id)}/${action}`, { method: "POST" });
            else if (event.target.closest("[data-wf-messages]")) {
                const data = await api(`/tasks/${encodeURIComponent(id)}/messages`);
                const holder = document.getElementById("wfActivity");
                holder.innerHTML = `<h3>${escapeHtml(data.task.title)} · messages</h3>` + data.messages.map(item =>
                    `<div class="wf-event"><b>${escapeHtml(item.sender)} → ${escapeHtml(item.recipient)}</b>
                    · ${escapeHtml(item.kind)} · ${escapeHtml(item.created_at)}<div>${formatExecutionResult(item.body)}</div></div>`
                ).join("");
                holder.scrollIntoView({ behavior: "smooth", block: "center" });
                return;
            }
            await display();
        } catch (error) { say(document.getElementById("wfRunMessage"), fail(error)); }
    });
    display();
    timer = setInterval(() => { if (!current()) { clearInterval(timer); stop.abort(); return; } display(); }, 3000);
}
