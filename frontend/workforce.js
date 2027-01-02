/* Workforce UI uses only tenant-session routes and server-returned state. */
// What the sandbox said about the tests inside a project archive.
function testLabel(file) {
    const run = (file.qa || []).find(item => item.check === "automated_tests");
    if (!run) return "";
    return run.status === "passed" ? " automated tests passed ·"
        : run.status === "not_included" ? " no automated tests ·" : " tests not run ·";
}

function taskPhase(task) {
    const ended = { completed: "Finished", failed: "Stopped", cancelled: "Cancelled", paused: "Paused" };
    return escapeHtml(ended[task.state] || task.phase || (task.state === "waiting" ? "Waiting" : "Ready"));
}

// A failed task says why, where the customer sees it first.
function taskProblem(task) {
    return task.state === "failed" && task.problem
        ? `<p class="wf-problem"><b>Why it failed:</b> ${escapeHtml(task.problem)}</p>` : "";
}

function renderWorkforce(agentOnly = false) {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    let requestedWorkflow = window.nexOpenWorkflowId || null;
    delete window.nexOpenWorkflowId;
    main.innerHTML = `
        <header class="topbar"><div><h1>${agentOnly ? "AI Agents" : "AI Workforce"}</h1>
            <div class="subtitle">Persistent multi-agent orchestration · live workspace state</div></div>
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
            <div class="card-header"><div><h2>Autonomous objective</h2>
                <span class="task-meta">Review and approve the generated plan before execution begins.</span></div></div>
            <form class="wf-form" id="wfObjectiveForm">
                <label>Objective<input name="objective" maxlength="8000" required
                    placeholder="Research, analyze, and prepare a reviewed market report"></label>
                <div>
                    <label>Specialists <span class="task-meta">(optional — default is the full team)</span></label>
                    <div id="wfObjectiveAgents" class="command-team"><small>Loading your team…</small></div>
                </div>
                <div class="wf-form-grid">
                    <label>Token budget<input name="token_budget" type="number" min="1" max="1000000" value="50000"></label>
                    <label>Parallel tasks<input name="parallelism" type="number" min="1" max="6" value="2"></label>
                    <label>Maximum replans<input name="max_replans" type="number" min="0" max="5" value="2"></label>
                    <label>Deadline (seconds)<input name="deadline_seconds" type="number" min="60" max="604800" value="86400"></label>
                    <label>Planning provider<select name="planner_provider" id="wfPlannerProvider"><option value="">Bounded default</option></select>
                        <span class="task-meta" id="wfPlannerPolicy">Provider-assisted planning follows workspace policy.</span></label>
                    <label>Project<select name="project_id" id="wfObjectiveProject"><option value="">No project</option></select></label>
                </div>
                <div id="wfComputer"></div>
                <button id="wfAnalyzeObjective">Analyze and create plan</button>
                <span class="wf-message" id="wfObjectiveMessage" role="status" aria-live="polite"></span>
            </form>
            <div class="wf-buttons" id="wfEmergencyControls">
                <button type="button" class="wf-secondary" data-wf-emergency="account-stop">Emergency stop all</button>
                <button type="button" class="wf-secondary" data-wf-emergency="project-stop">Stop selected workflow project</button>
                <button type="button" class="wf-secondary" data-wf-emergency="project-release">Release selected project stop (admin)</button>
                <button type="button" class="wf-secondary" data-wf-emergency="account-release">Release account stop (admin)</button>
                <span class="wf-message" id="wfEmergencyMessage" role="status" aria-live="polite"></span>
            </div>
            <div class="wf-agent-grid" id="wfAutonomousList"></div>
            <div id="wfAutonomousDetail"></div>
        </section>`}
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
    let streamController = null;
    let streamWorkflow = null;
    let authorizedProviders = [];
    let refreshing = false;
    let selectedWorkflow = requestedWorkflow;
    let workflowCursor = 0;
    // The newest events of the workflow on screen. The live stream moves workflowCursor on its own.
    let shown = { id: null, cursor: 0, events: [] };
    // Only this page. After leaving and coming back, a newer page has its own timer and choice.
    const ownAgents = main.querySelector("#wfAgents");
    const current = () => ownAgents.isConnected && customerSession.active();
    const say = (element, text) => { if (element?.isConnected) element.textContent = text; };
    const fail = error => { if (error.status === 401) return; return error.message || "Request failed."; };
    stop.signal.addEventListener("abort", () => streamController?.abort(), { once: true });
    const followWorkflow = id => {
        if (!id || streamWorkflow === id || !customerSession.active()) return;
        streamController?.abort();
        streamWorkflow = id;
        streamController = new AbortController();
        customerSession.stream(
            `/workflows/${encodeURIComponent(id)}/events/stream`,
            {
                after: workflowCursor,
                signal: streamController.signal,
                onEvent: event => {
                    if (selectedWorkflow !== id || !current()) return;
                    const cursor = Number(event.id);
                    if (Number.isSafeInteger(cursor) && cursor > workflowCursor) workflowCursor = cursor;
                    void loadAutonomous(true);
                },
            },
        ).catch(error => {
            if (!streamController?.signal.aborted && current()) {
                say(document.getElementById("wfConnection"), fail(error) || "Live updates disconnected");
            }
        }).finally(() => {
            if (streamWorkflow === id) streamWorkflow = null;
        });
    };
    const loadAutonomous = async (background = false) => {
        if (agentOnly || !current()) return;
        try {
            const options = background ? { background: true } : {};
            const data = await api("/workflows", options);
            if (!data) return;
            if (!current()) return;
            const list = document.getElementById("wfAutonomousList");
            const workflows = data.workflows || [];
            if (!selectedWorkflow || !workflows.some(item => item.id === selectedWorkflow)) {
                selectedWorkflow = workflows[0]?.id || null;
                workflowCursor = 0;
            }
            list.innerHTML = workflows.length ? workflows.map(item => `
                <article class="wf-task">
                    <div class="wf-task-top"><div><h3>${escapeHtml(item.objective)}</h3>
                        <span class="task-meta">${escapeHtml(item.id)} · ${item.task_counts.total} tasks · ${item.progress}%</span></div>
                        <span class="badge wf-state-${escapeHtml(item.status)}">${escapeHtml(item.status)}</span></div>
                    <div class="wf-progress"><span style="width:${item.progress}%"></span></div>
                    <button class="wf-secondary" data-wf-select="${escapeHtml(item.id)}">Review workflow</button>
                </article>`).join("") : '<div class="task-meta">No autonomous plans yet.</div>';
            const projectSelect = document.getElementById("wfObjectiveProject");
            const existingProjects = await api("/projects", options);
            if (!existingProjects) return;
            if (!current()) return;
            const projectId = projectSelect.value;
            projectSelect.innerHTML = '<option value="">No project</option>' + existingProjects.projects.map(project =>
                `<option value="${escapeHtml(project.id)}">${escapeHtml(project.name)}</option>`).join("");
            if (projectId && [...projectSelect.options].some(option => option.value === projectId)) {
                projectSelect.value = projectId;
            }
            if (!selectedWorkflow) {
                document.getElementById("wfAutonomousDetail").innerHTML = "";
                return;
            }
            const id = selectedWorkflow;
            if (shown.id !== id) shown = { id, cursor: 0, events: [] };
            const [detail, eventData, artifacts] = await Promise.all([
                api(`/workflows/${encodeURIComponent(id)}`, options),
                api(`/workflows/${encodeURIComponent(id)}/events/after/${shown.cursor}`, options),
                api(`/workflows/${encodeURIComponent(id)}/deliverables`, options)
            ]);
            if (!detail || !eventData || !artifacts || !current() || selectedWorkflow !== id) return;
            const item = detail.workflow;
            const stepData = (item.plan.tasks || []).some(task => task.computer)
                ? await api(`/workflows/${encodeURIComponent(id)}/computer`, options) : { proposals: [] };
            if (!stepData || !current() || selectedWorkflow !== id) return;
            const computerSteps = stepData.proposals || [];
            const fresh = (eventData.events || []).filter(event => event.id > shown.cursor);
            if (fresh.length) shown = { id, cursor: fresh.at(-1).id, events: [...shown.events, ...fresh].slice(-12) };
            workflowCursor = Math.max(workflowCursor, shown.cursor);
            const events = shown.events;
            const status = item.status;
            const draft = status === "draft" || status === "needs_clarification";
            if (["approved", "queued", "running", "paused"].includes(status)) followWorkflow(id);
            else if (streamWorkflow === id) {
                streamController?.abort();
                streamController = null;
                streamWorkflow = null;
            }
            const controls = [];
            if (status === "draft") controls.push('<button data-wf-workflow-action="approve">Approve this exact plan</button>');
            if (status === "approved" && item.approval_expired)
                controls.push('<button data-wf-workflow-action="approve">Renew plan approval</button>');
            if (status === "approved" && !item.approval_expired)
                controls.push('<button data-wf-workflow-action="start">Start approved workflow</button>');
            if (status === "queued" || status === "running") controls.push('<button class="wf-secondary" data-wf-workflow-action="pause">Pause</button>');
            if (status === "paused") controls.push('<button data-wf-workflow-action="resume">Resume</button>');
            if (["draft", "needs_clarification", "approved", "queued", "running", "paused"].includes(status))
                controls.push('<button class="wf-secondary" data-wf-workflow-action="cancel">Cancel</button>');
            if (["failed", "paused"].includes(status) && item.replans < item.max_replans)
                controls.push('<button class="wf-secondary" data-wf-workflow-action="replan">Prepare bounded replan</button>');
            if (status === "completed" && !item.analysis.automation)
                controls.push('<button class="wf-secondary" data-wf-automate>Repeat this workflow</button>');
            const planText = escapeHtml(JSON.stringify(item.plan, null, 2));
            const missing = (item.analysis.missing_information || []).map(text => `<li>${escapeHtml(text)}</li>`).join("");
            const attachmentRows = (item.analysis.attachments || []).map(file => `
                <div class="wf-event"><b>${escapeHtml(file.name)}</b> · file read task ·
                    workspace file ${escapeHtml(file.id)}</div>`).join("");
            const planSteps = (item.plan.tasks || []).map((task, index) => `
                <div class="workflow-step"><span class="workflow-step-marker">${index + 1}</span>
                    <div class="workflow-step-body"><strong>${escapeHtml(task.title)}</strong>
                        <p>${escapeHtml(task.assigned_to)} · ${escapeHtml(task.key)} · ${task.estimated_tokens} estimated tokens</p>
                        <p>${task.dependencies?.length ? `Depends on ${task.dependencies.map(escapeHtml).join(", ")}` : "Ready to begin"}
                            ${task.tool ? ` · authorized tool: ${escapeHtml(task.tool)}` : ""}</p>
                        ${task.description?.includes("\n\nThe previous attempt failed: ") ? `<p>Previous attempt: ${
                            escapeHtml(task.description.split("\n\nThe previous attempt failed: ").pop())}</p>` : ""}
                        ${task.allowed_tools?.some(name => !name.startsWith("app:")) ? `<p>May use on its own, read only: ${
                            task.allowed_tools.filter(name => !name.startsWith("app:"))
                                .map(name => escapeHtml(name.replaceAll("_", " "))).join(", ")}</p>` : ""}
                        ${task.allowed_tools?.some(name => name.startsWith("app:")) ? `<p>May use your connected apps, with the permissions you set: ${
                            task.allowed_tools.filter(name => name.startsWith("app:"))
                                .map(name => escapeHtml(name.slice(4))).join(", ")}. Changes you marked “Ask me first” wait for your approval.</p>` : ""}
                        ${task.computer ? `<p>Works in a browser on your computer, only on: ${task.computer.hosts.map(escapeHtml).join(", ")}.
                            ${task.computer.sign_ins ? `It uses your saved sign-in for ${task.computer.sign_ins.map(escapeHtml).join(", ")}.` : ""}
                            ${task.computer.steps ? `It begins with ${task.computer.steps.length} recorded steps.` : ""}
                            It asks you before every list of steps, unless you made a rule for it.</p>` : ""}</div></div>`).join("");
            const files = (artifacts.deliverables || []).map(file => `
                <div class="wf-event"><b>${escapeHtml(file.name || file.format)}</b> · ${file.size} bytes ·
                    ${file.accepted ? "QA accepted" : "pending review"} ·${testLabel(file)} SHA-256 ${escapeHtml(file.sha256)}
                    <a href="#" data-wf-download="${escapeHtml(file.download)}"
                       data-wf-name="${escapeHtml(file.name || "deliverable")}">Download</a>
                    ${file.accepted ? employeeScores.buttons(file.task_id, file.good) : ""}</div>`).join("");
            const html = `
                <article class="wf-task" data-wf-workflow="${escapeHtml(id)}">
                    <div class="wf-task-top"><div><h3>Plan review · ${escapeHtml(status)}</h3>
                        <span class="task-meta">${item.task_counts.completed} completed · ${item.task_counts.failed} failed ·
                            ${item.task_counts.running} running · ${item.task_counts.pending} pending ·
                            ${item.tokens_used}/${item.token_budget} tokens</span></div>
                        <span class="badge wf-state-${escapeHtml(status)}">${item.progress}%</span></div>
                    <div class="wf-progress"><span style="width:${item.progress}%"></span></div>
                    ${missing ? `<p class="task-meta">Clarification needed:</p><ul>${missing}</ul>
                        <form class="wf-form" id="wfClarifyForm"><label>Clarify the objective
                            <textarea name="objective" maxlength="8000" required>${escapeHtml(item.objective)}</textarea></label>
                            <button>Update analysis and plan</button></form>` : ""}
                    ${attachmentRows ? `<h3>Attached workspace files</h3>${attachmentRows}
                        <p class="task-meta">File contents are shared with local models, or with external providers only when workspace privacy settings explicitly allow it.</p>` : ""}
                    <h3>Workflow plan</h3><div class="workflow-timeline">${planSteps}</div>
                    ${draft ? '<button class="wf-secondary wf-build" data-wf-build>Open the plan builder</button>' : ""}
                    <details class="wf-plan-advanced"><summary>Inspect or edit the exact plan JSON</summary>
                        <label class="wf-form">Reviewable plan JSON<textarea id="wfPlanJson" rows="14">${planText}</textarea></label>
                    </details>
                    ${draft ? '<button class="wf-secondary" data-wf-save-plan>Save plan edits</button>' : ""}
                    <div class="wf-buttons">${controls.join("")}</div>
                    ${computerSteps.length ? `<h3>Steps on your computer</h3>${computerSteps.map(steps => renderComputerSteps(steps, {
                        stop: ["queued", "running"].includes(status) })).join("")}${
                        ["completed", "failed", "cancelled", "stopped"].includes(status) ? renderRecordingForms(computerSteps) : ""}` : ""}
                    <h3>Deliverables</h3>${files || '<p class="task-meta">No artifacts published yet.</p>'}
                    <h3>Recent execution events</h3>
                    ${[...events].reverse().map(event => `<div class="wf-event"><b>${escapeHtml(event.kind)}</b>
                        · ${escapeHtml(event.created_at)}<div>${escapeHtml(JSON.stringify(event.payload))}</div></div>`).join("") ||
                        '<p class="task-meta">No events yet.</p>'}
                </article>`;
            const holder = document.getElementById("wfAutonomousDetail");
            // This runs every few seconds. Without a change, what the person is typing or choosing stays.
            if (holder.shownHtml === html && holder.childElementCount) return;
            const choices = [...holder.querySelectorAll("[data-steps-remember]")].map(item => [item.dataset.stepsRemember, item.value]);
            holder.innerHTML = holder.shownHtml = html;
            for (const [id, value] of choices) {
                const select = holder.querySelector(`[data-steps-remember="${CSS.escape(id)}"]`);
                if (select) select.value = value;
            }
        } catch (error) {
            say(document.getElementById("wfObjectiveMessage"), fail(error));
        }
    };
    const display = async () => {
        if (refreshing) return;
        refreshing = true;
        try {
            const data = await api("/workforce/status", { background: true });
            if (!current() || !data) return;
            const { agents, tasks, statistics, tools: toolCatalog } = data;
            const emergencyMessage = document.getElementById("wfEmergencyMessage");
            if (emergencyMessage && data.controls) {
                const stoppedProjects = data.controls.stopped_projects || [];
                emergencyMessage.textContent = data.controls.emergency_stop
                    ? "Account-wide emergency stop is ACTIVE."
                    : stoppedProjects.length
                        ? `Project emergency stop active: ${stoppedProjects.map(item => item.name).join(", ")}.`
                        : "Execution controls are clear.";
                const accountStop = document.querySelector('[data-wf-emergency="account-stop"]');
                const accountRelease = document.querySelector('[data-wf-emergency="account-release"]');
                if (accountStop) accountStop.disabled = data.controls.emergency_stop;
                if (accountRelease) accountRelease.disabled = !data.controls.emergency_stop;
            }
            authorizedProviders = data.providers || [];
            const plannerSelect = document.getElementById("wfPlannerProvider");
            if (plannerSelect) {
                const previousProvider = plannerSelect.value;
                plannerSelect.innerHTML = `<option value="">Bounded default</option>${data.planning_provider_enabled
                    ? authorizedProviders.map(provider =>
                        `<option value="${escapeHtml(provider)}">${escapeHtml(provider)}</option>`).join("")
                    : ""}`;
                plannerSelect.disabled = !data.planning_provider_enabled || authorizedProviders.length === 0;
                plannerSelect.value = authorizedProviders.includes(previousProvider) && data.planning_provider_enabled
                    ? previousProvider : "";
                const policy = document.getElementById("wfPlannerPolicy");
                if (policy) policy.textContent = data.planning_provider_enabled
                    ? "Optional provider-assisted planning is enabled by workspace policy."
                    : "Provider-assisted planning is disabled by workspace policy.";
            }
            const plannerAgents = document.getElementById("wfObjectiveAgents");
            if (plannerAgents) {
                const selectedNames = new Set([...plannerAgents.querySelectorAll("input:checked")].map(input => input.value));
                plannerAgents.innerHTML = agents.map(agent => `<label title="${escapeHtml(agent.specialty)}">
                    <input type="checkbox" name="wf_agent_names" value="${escapeHtml(agent.name)}"
                        ${selectedNames.has(agent.name) ? "checked" : ""}>
                    <span>${escapeHtml(agent.name)}</span></label>`).join("");
            }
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
            const projects = projectSelect ? await api("/projects", { background: true }) : null;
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
                        <div><h3>${escapeHtml(agent.name)}</h3><div class="task-meta">${escapeHtml(agent.specialty.replaceAll("_", " "))} · ${escapeHtml(agent.state)}</div></div>
                        <span class="badge">${agent.available ? "Available" : `${agent.workload} queued`}</span></div>
                    ${employeeScores.line(agent.name)}
                    <p>${escapeHtml(agent.goal)}</p>
                    <div class="task-meta">${escapeHtml(agent.capabilities.join(" · "))}</div>
                    <div class="wf-metrics"><span>${agent.metrics.calls} calls</span><span>${agent.metrics.successful} completed</span>
                    <span>${agent.metrics.input_tokens + agent.metrics.output_tokens} tokens${agent.metrics.estimated_calls ? " · some estimated" : ""}</span>
                    <span>${agent.metrics.avg_ms} ms avg.</span></div>
                    ${agent.running_task ? `<div class="wf-current">Working on ${escapeHtml(agent.running_task)}</div>` : ""}
                    <div class="wf-buttons"><button class="wf-secondary" data-wf-open-agent>Open agent workspace</button>
                    <button class="wf-secondary" data-wf-agent-action="${agent.paused ? "resume" : "pause"}">${agent.paused ? "Resume agent" : "Pause agent"}</button>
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
                    ${taskProblem(task)}
                    <div class="task-meta">${taskPhase(task)} · ${task.progress}% · ${escapeHtml(task.effective_approval || task.approval_status)}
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
                        ${task.state === "completed" ? employeeScores.buttons(task.id, task.good) : ""}
                </div></article>`).join("") : '<div class="task-meta">No tasks yet. Delegate a task above.</div>';
            await loadAutonomous(true);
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
            <label>Specialty<select name="specialty">${["researcher","analyst","writer","designer","developer","qa",
                "project_manager","marketer","sales","executor","reviewer"]
                .map(s => `<option value="${s}">${s === "qa" ? "QA" : s.replaceAll("_", " ")}</option>`).join("")}</select></label>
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
    document.getElementById("wfObjectiveForm")?.addEventListener("submit", async event => {
        event.preventDefault();
        const form = event.currentTarget;
        const body = Object.fromEntries(new FormData(form));
        for (const key of ["token_budget", "parallelism", "max_replans", "deadline_seconds"])
            body[key] = Number(body[key]);
        body.project_id ||= null;
        body.planner_provider ||= null;
        const selectedNames = [...form.querySelectorAll('input[name="wf_agent_names"]:checked')]
            .map(input => input.value);
        if (selectedNames.length) body.agent_names = selectedNames;
        try {
            const computer = readComputerOption(document.getElementById("wfComputer"));
            if (computer) body.computer = computer;
        } catch (error) { say(document.getElementById("wfObjectiveMessage"), error.message); return; }
        const button = document.getElementById("wfAnalyzeObjective");
        button.disabled = true;
        try {
            const result = await api("/workflows/analyze", { method: "POST", body });
            selectedWorkflow = result.workflow.id;
            workflowCursor = 0;
            say(document.getElementById("wfObjectiveMessage"),
                result.workflow.status === "needs_clarification"
                    ? "Plan created; clarify the missing objective before approval."
                    : "Review the plan, edit if needed, and explicitly approve it.");
            await loadAutonomous();
        } catch (error) { say(document.getElementById("wfObjectiveMessage"), fail(error)); }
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
        if (event.target.closest("[data-wf-open-agent]")) {
            await renderAgentInterface(name);
            return;
        }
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
    document.getElementById("wfAutonomousList")?.addEventListener("click", async event => {
        const button = event.target.closest("[data-wf-select]");
        if (!button) return;
        selectedWorkflow = button.dataset.wfSelect;
        workflowCursor = 0;
        await loadAutonomous();
    });
    document.getElementById("wfAutonomousDetail")?.addEventListener("submit", async event => {
        if (event.target.matches("[data-record-task]")) {
            event.preventDefault();
            try { say(document.getElementById("wfObjectiveMessage"), await saveRecording(event.target)); }
            catch (error) { say(document.getElementById("wfObjectiveMessage"), fail(error)); }
            return;
        }
        if (event.target.id !== "wfClarifyForm") return;
        event.preventDefault();
        const id = selectedWorkflow;
        try {
            await api(`/workflows/${encodeURIComponent(id)}/objective`, {
                method: "PUT", body: { objective: new FormData(event.target).get("objective") }
            });
            workflowCursor = 0;
            await loadAutonomous();
        } catch (error) { say(document.getElementById("wfObjectiveMessage"), fail(error)); }
    });
    document.getElementById("wfAutonomousDetail")?.addEventListener("click", async event => {
        const detail = document.getElementById("wfAutonomousDetail");
        const link = event.target.closest("[data-wf-download]");
        const action = event.target.closest("[data-wf-workflow-action]")?.dataset.wfWorkflowAction;
        try {
            const decided = event.target.closest("[data-steps-decision]") && await decideComputerSteps(event);
            if (decided) {
                await loadAutonomous();
                say(document.getElementById("wfObjectiveMessage"), decided);
                return;
            }
            if (event.target.closest("[data-steps-stop]")) {
                await api(`/workflows/${encodeURIComponent(selectedWorkflow)}/pause`, { method: "POST" });
                await loadAutonomous();
                say(document.getElementById("wfObjectiveMessage"),
                    "Stopped. The step that was under way may have happened. Resume to let the agent look again, or cancel.");
                return;
            }
            const build = event.target.closest("[data-wf-build]");
            if (build) {
                build.disabled = true;
                try {
                    await openPlanBuilder(selectedWorkflow, { signal: stop.signal, onSaved: async () => {
                        await loadAutonomous();
                        say(document.getElementById("wfObjectiveMessage"), "Plan saved. Approval is still required.");
                    } });
                } finally { build.disabled = false; }
                return;
            }
            if (event.target.closest("[data-wf-automate]")) {
                window.nexAutomateWorkflowId = selectedWorkflow;
                openNavigation("Automations");
                return;
            }
            if (link) {
                event.preventDefault();
                const blob = await customerSession.download(link.dataset.wfDownload);
                const url = URL.createObjectURL(blob);
                const anchor = document.createElement("a");
                anchor.href = url;
                anchor.download = link.dataset.wfName || "deliverable";
                anchor.click();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
                return;
            } else if (event.target.closest("[data-wf-save-plan]")) {
                let plan;
                try { plan = JSON.parse(detail.querySelector("#wfPlanJson").value); }
                catch { say(document.getElementById("wfObjectiveMessage"), "Plan must be valid JSON."); return; }
                await api(`/workflows/${encodeURIComponent(selectedWorkflow)}/plan`, { method: "PUT", body: plan });
                say(document.getElementById("wfObjectiveMessage"), "Plan edits saved. Approval is still required.");
            } else if (action) {
                await api(`/workflows/${encodeURIComponent(selectedWorkflow)}/${action}`, { method: "POST" });
                say(document.getElementById("wfObjectiveMessage"),
                    action === "start" ? "Workflow queued for bounded execution." : `Workflow ${action} request accepted.`);
            } else if (event.target.closest("[data-wf-emergency]")) {
                const kind = event.target.closest("[data-wf-emergency]").dataset.wfEmergency;
                if (kind === "account-stop") {
                    await api("/workforce/emergency-stop", { method: "POST", body: { active: true } });
                } else if (kind === "account-release") {
                    await api("/workforce/emergency-stop", { method: "POST", body: { active: false } });
                } else {
                    const currentWorkflow = selectedWorkflow
                        ? (await api(`/workflows/${encodeURIComponent(selectedWorkflow)}`)).workflow : null;
                    if (!currentWorkflow?.project_id) throw new Error("Select a workflow associated with a project.");
                    await api(`/projects/${encodeURIComponent(currentWorkflow.project_id)}/emergency-stop`,
                        { method: "POST", body: { active: kind === "project-stop" } });
                }
                say(document.getElementById("wfEmergencyMessage"), "Emergency control updated.");
            } else {
                return;
            }
            await loadAutonomous();
        } catch (error) { say(document.getElementById("wfObjectiveMessage"), fail(error)); }
    });
    void setUpComputerOption(document.getElementById("wfComputer"), stop.signal);
    void employeeScores.load();
    display();
    timer = setInterval(() => { if (!current()) { clearInterval(timer); stop.abort(); return; } display(); }, 3000);
}

async function renderAgentInterface(name) {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    main.innerHTML = `
        <header class="topbar">
            <div><div class="eyebrow">Specialist workspace</div><h1>${escapeHtml(name)}</h1>
                <p class="subtitle">Agent profile, assigned work, and recent activity.</p></div>
            <button class="wf-secondary" type="button" data-agent-back>Back to agents</button>
        </header>
        <section class="wf-agent-interface"><article class="card" id="agentIdentity"><div class="task-meta">Loading agent identity…</div></article>
            <article class="card"><h2>Assign this specialist work</h2>
                <form class="wf-form" id="agentAssignForm">
                    <label>Task title<input name="title" maxlength="200" required placeholder="Describe the outcome"></label>
                    <label>Instructions<textarea name="description" maxlength="16000" rows="4" required></textarea></label>
                    <label>Project<select name="project_id"><option value="">No project</option></select></label>
                    <label class="wf-check"><input type="checkbox" name="review"> Request a Reviewer check</label>
                    <button type="submit">Assign work</button><span class="wf-message" role="status"></span>
                </form>
            </article>
        </section>
        <section class="content-grid wf-gap">
            <article class="card"><div class="card-header"><div><h2>Assigned work</h2><span class="task-meta">Tasks currently routed to this specialist</span></div>
                <span class="view" id="agentTaskCount">Loading…</span></div><div id="agentTasks"></div></article>
            <article class="card"><div class="card-header"><div><h2>Recent activity</h2><span class="task-meta">Provider calls and execution history</span></div></div>
                <div id="agentActivity" class="wf-activity"></div></article>
        </section>`;

    const identity = document.getElementById("agentIdentity");
    const taskHolder = document.getElementById("agentTasks");
    const activityHolder = document.getElementById("agentActivity");
    try {
        const encodedName = encodeURIComponent(name);
        const [snapshot, activity, history, projects, memoryData] = await Promise.all([
            api("/workforce/status"),
            api(`/agents/${encodedName}/activity`),
            api("/workforce/history"),
            api("/projects"),
            api(`/knowledge/agents/${encodedName}/memories`),
            employeeScores.load(),
        ]);
        if (!identity.isConnected) return;
        const profile = snapshot.agents.find(agent => agent.name.toLocaleLowerCase() === name.toLocaleLowerCase());
        if (!profile) throw new Error("Agent profile is unavailable in this workspace.");
        const tasks = snapshot.tasks.filter(task =>
            String(task.assigned_to || "").toLocaleLowerCase() === profile.name.toLocaleLowerCase());
        identity.innerHTML = `
            <div class="wf-agent-identity"><span class="wf-avatar">${escapeHtml(profile.name.slice(0, 1))}</span>
                <div><h2>${escapeHtml(profile.name)}</h2><p>${escapeHtml(profile.specialty.replaceAll("_", " "))}</p></div>
                <span class="badge">${profile.paused ? "Paused" : profile.available ? "Available" : "Working"}</span></div>
            <div class="wf-metrics">
                <span>${profile.metrics.calls} provider calls</span><span>${profile.metrics.successful} completed</span>
                <span>${profile.metrics.input_tokens + profile.metrics.output_tokens} tokens</span>
                <span>${profile.metrics.avg_ms} ms avg.</span></div>
            ${employeeScores.line(profile.name, true)}
            <div class="wf-agent-info wf-gap">
                <div><h3>Specialization</h3><p>${escapeHtml(profile.specialty.replaceAll("_", " "))}</p></div>
                <div><h3>Role</h3><p>${escapeHtml(profile.role)}</p></div>
                <div><h3>Goal</h3><p>${escapeHtml(profile.goal)}</p></div>
                <div><h3>Capabilities</h3><p>${escapeHtml(profile.capabilities.join(" · "))}</p></div>
                <div><h3>Current assignment</h3><p>${escapeHtml(profile.running_task || "No task is running")}</p></div>
                <div><h3>Model routing</h3><p>${escapeHtml(profile.provider || "Workspace automatic routing")} ·
                    ${profile.timeout_seconds}s timeout · ${profile.retries} retries</p></div>
            </div>
            <div class="wf-buttons">
                <button type="button" class="wf-secondary" data-agent-toggle="${profile.paused ? "resume" : "pause"}">
                    ${profile.paused ? "Resume specialist" : "Pause specialist"}
                </button>
                <button type="button" class="wf-secondary" data-agent-configure>Configure profile</button>
                <button type="button" class="wf-secondary" data-agent-memory>Memory settings</button>
            </div>
            <div id="agentConfiguration"></div>`;
        document.getElementById("agentTaskCount").textContent = `${tasks.length} task${tasks.length === 1 ? "" : "s"}`;
        taskHolder.innerHTML = tasks.length ? tasks.slice().reverse().map(task => `
            <div class="task" data-agent-task="${escapeHtml(task.id)}">
                <div class="task-top"><span class="task-name">${escapeHtml(task.title)}</span>
                    <span class="badge wf-state-${escapeHtml(task.state)}">${escapeHtml(task.state)}</span></div>
                <div class="task-meta">${escapeHtml(task.id)} · ${taskPhase(task)} · ${task.progress}%</div>${taskProblem(task)}
                <div class="wf-buttons">
                    ${task.state === "assigned" && task.approval_status !== "awaiting_approval"
                        ? '<button class="wf-secondary" data-agent-task-action="execute">Run task</button>' : ""}
                    ${task.state === "paused" ? '<button class="wf-secondary" data-agent-task-action="resume">Resume</button>' :
                        ["assigned", "waiting", "running"].includes(task.state)
                            ? '<button class="wf-secondary" data-agent-task-action="pause">Pause</button>' : ""}
                    ${["assigned", "waiting", "running", "paused"].includes(task.state)
                        ? '<button class="wf-secondary danger" data-agent-task-action="cancel">Cancel</button>' : ""}
                    ${task.approval_status === "awaiting_approval"
                        ? '<span class="task-meta">Waiting for approval</span>' : ""}
                    ${task.state === "completed" ? employeeScores.buttons(task.id, task.good) : ""}
                </div>
            </div>`).join("") : '<div class="task-meta">No work is currently assigned to this specialist.</div>';
        const calls = (activity.calls || []).slice(0, 6).map(item => `
            <div class="wf-event"><b>${escapeHtml(item.outcome)}</b> · ${escapeHtml(item.provider || "—")}
                ${escapeHtml(item.model || "")} · ${escapeHtml(item.duration_ms)} ms
                <div>${escapeHtml(item.created_at)}</div></div>`).join("");
        const executions = (history.history || []).filter(item => item.agent === profile.name).slice(0, 5).map(item => `
            <div class="wf-event"><b>${escapeHtml(item.status)}</b> · ${escapeHtml(item.title)}
                · ${escapeHtml(item.created_at)}<div>${formatExecutionResult(item.result)}</div></div>`).join("");
        activityHolder.innerHTML = `<div><h3>Provider activity</h3>${calls || '<p class="task-meta">No provider activity recorded.</p>'}</div>
            <div><h3>Recent executions</h3>${executions || '<p class="task-meta">No execution history recorded.</p>'}</div>`;
        const memories = memoryData.memories || [];
        activityHolder.insertAdjacentHTML("afterend", `
            <section class="card wf-gap" id="agentMemorySettings">
                <div class="card-header"><div><h2>Agent memory</h2>
                    <span class="task-meta">${memories.length} active memory records · retention follows workspace privacy settings</span></div>
                    <button type="button" class="wf-secondary" data-agent-memory>Manage memory</button></div>
                ${memories.length ? memories.slice(0, 5).map(memory => `
                    <div class="wf-event"><b>${escapeHtml(memory.memory_type)}</b> · ${escapeHtml(memory.visibility)} ·
                        ${escapeHtml(memory.provenance)} · ${escapeHtml(memory.expires_at || "No expiry")}
                        <p>${escapeHtml(memory.content)}</p></div>`).join("")
                    : '<p class="task-meta">No active memory records are saved for this agent.</p>'}
            </section>`);
        const projectSelect = document.querySelector("#agentAssignForm select[name=project_id]");
        projectSelect.innerHTML = '<option value="">No project</option>' + (projects.projects || []).map(project =>
            `<option value="${escapeHtml(project.id)}">${escapeHtml(project.name)}</option>`).join("");

        main.querySelector("[data-agent-back]").addEventListener("click", () => renderWorkforce(true));
        main.querySelector("[data-agent-toggle]").addEventListener("click", async event => {
            event.currentTarget.disabled = true;
            try {
                await api(`/agents/${encodedName}/${event.currentTarget.dataset.agentToggle}`, { method: "POST" });
                await renderAgentInterface(profile.name);
            } catch (error) {
                event.currentTarget.disabled = false;
                identity.querySelector(".wf-message")?.replaceChildren(document.createTextNode(error.message));
            }
        });
        main.querySelector("[data-agent-configure]").addEventListener("click", () => {
            const panel = document.getElementById("agentConfiguration");
            panel.innerHTML = `<form class="wf-form" id="agentConfigureForm">
                <h3>Configure ${escapeHtml(profile.name)}</h3>
                <label>Role<input name="role" maxlength="200" value="${escapeHtml(profile.role)}" required></label>
                <label>Goal<input name="goal" maxlength="8000" value="${escapeHtml(profile.goal)}" required></label>
                <label>Additional instructions<textarea name="instructions" maxlength="4000" rows="4">${escapeHtml(profile.instructions || "")}</textarea></label>
                <label>Provider<select name="provider"><option value="">Automatic</option>${(snapshot.providers || []).map(provider =>
                    `<option value="${escapeHtml(provider)}" ${profile.provider === provider ? "selected" : ""}>${escapeHtml(provider)}</option>`).join("")}</select></label>
                <div class="wf-form-grid"><label>Timeout (seconds)<input name="timeout_seconds" type="number" min="1" max="300" value="${profile.timeout_seconds}"></label>
                    <label>Retries<input name="retries" type="number" min="0" max="2" value="${profile.retries}"></label></div>
                <button type="submit">Save profile</button><span class="wf-message" role="status"></span></form>`;
            panel.querySelector("form").addEventListener("submit", async event => {
                event.preventDefault();
                const form = event.currentTarget;
                const body = Object.fromEntries(new FormData(form));
                body.timeout_seconds = Number(body.timeout_seconds);
                body.retries = Number(body.retries);
                body.provider ||= null;
                try {
                    await api(`/agents/${encodedName}/configure`, { method: "POST", body });
                    await renderAgentInterface(profile.name);
                } catch (error) {
                    form.querySelector(".wf-message").textContent = error.message;
                }
            });
        });
        main.querySelectorAll("[data-agent-memory]").forEach(button => button.addEventListener("click", () => {
            window.nexMemoryAgentFilter = profile.name;
            if (typeof openNavigation === "function") openNavigation("Memory");
            else renderKnowledgeDashboard("memories");
        }));
        taskHolder.addEventListener("click", async event => {
            const button = event.target.closest("[data-agent-task-action]");
            if (!button) return;
            const taskId = button.closest("[data-agent-task]")?.dataset.agentTask;
            if (!taskId) return;
            button.disabled = true;
            try {
                if (button.dataset.agentTaskAction === "execute") {
                    await api(`/tasks/${encodeURIComponent(taskId)}/execute`, { method: "POST" });
                } else {
                    await api(`/tasks/${encodeURIComponent(taskId)}/${button.dataset.agentTaskAction}`, {
                        method: "POST",
                    });
                }
                await renderAgentInterface(profile.name);
            } catch (error) {
                button.disabled = false;
                button.insertAdjacentText("afterend", ` ${error.message || "Task control failed."}`);
            }
        });
        document.getElementById("agentAssignForm").addEventListener("submit", async event => {
            event.preventDefault();
            const form = event.currentTarget;
            const body = Object.fromEntries(new FormData(form));
            body.assigned_to = profile.name;
            body.project_id ||= null;
            body.review = form.elements.review.checked;
            const button = form.querySelector("button");
            button.disabled = true;
            try {
                await api("/tasks", { method: "POST", body });
                form.reset();
                await renderAgentInterface(profile.name);
            } catch (error) {
                form.querySelector(".wf-message").textContent = error.message;
                button.disabled = false;
            }
        });
    } catch (error) {
        identity.textContent = error.message || "Unable to load this agent workspace.";
        taskHolder.textContent = "Assigned work is unavailable.";
        activityHolder.textContent = "Activity is unavailable.";
    }
}
