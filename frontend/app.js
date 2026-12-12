function setText(id, value) {
    const element = document.getElementById(id);
    if (element) {
        element.textContent = value;
    }
}

async function loadDashboard() {
    const people = document.getElementById("dashboardAgents");
    if (!people) return;
    try {
        const health = await api("/health");

        setText(
            "backendStatus",
            health.status === "healthy"
                ? "Nex AI Online"
                : "Backend Offline"
        );

        const dot = document.getElementById("statusDot");

        if (dot) {
            if (health.status === "healthy") {
                dot.classList.add("online");
            } else {
                dot.classList.remove("online");
            }
        }

        if (customerSession.active()) {
            const workforce = await api("/workforce/status");
            if (!people.isConnected) return;
            setText("employeeCount", workforce.agents.length);
            setText("taskCount", workforce.statistics.total);
            people.innerHTML = workforce.agents.map(agent => `
                <div class="agent">
                    <div class="agent-icon">${escapeHtml(agent.name.charAt(0))}</div>
                    <div><div class="agent-name">${escapeHtml(agent.name)}</div>
                    <div class="agent-status">${escapeHtml(agent.state)} · ${agent.workload} active</div></div>
                </div>`).join("");
            loadTasks(workforce.tasks);
        }
    } catch (error) {
        setText("backendStatus", "Backend Offline");

        const dot = document.getElementById("statusDot");
        if (dot) {
            dot.classList.remove("online");
        }
    }
}

function loadTasks(tasks) {
    try {
        const completed = tasks.filter(
            task => task.state === "completed"
        ).length;

        const failed = tasks.filter(
            task => task.state === "failed"
        ).length;

        setText("completedCount", completed);
        setText("failedCount", failed);

        const container = document.getElementById("taskList");

        if (!container) {
            console.warn("taskList element not found");
            return;
        }

        container.innerHTML = "";

        tasks.slice(-5).reverse().forEach(task => {
            const item = document.createElement("div");
            item.className = "task";

            item.innerHTML = `
                <div class="task-top">
                    <span class="task-name">${escapeHtml(task.title)}</span>
                    <span class="badge">${escapeHtml(task.state)}</span>
                </div>
                <div class="task-meta">
                    ${escapeHtml(task.id)} ·
                    ${escapeHtml(task.assigned_to || "Unassigned")}
                </div>
            `;

            container.appendChild(item);
        });

        if (tasks.length === 0) {
            container.innerHTML =
                '<div class="task-meta">No tasks yet.</div>';
        }
    } catch (error) {
        setText("taskList", "Unable to load recent tasks.");
    }
}

function escapeHtml(value) {
    return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
}

function formatExecutionResult(value) {
    const text = String(value || "");

    if (!text.trim()) {
        return '<div class="task-meta">No execution result recorded.</div>';
    }

    return text
        .split("\n")
        .map(line => {
            const escaped = escapeHtml(line.trim());

            if (!escaped) {
                return '<div style="height:8px;"></div>';
            }

            if (/^\*\*.+\*\*$/.test(escaped)) {
                return `<h3 style="margin:14px 0 8px;">${escaped.replace(/\*\*/g, "")}</h3>`;
            }

            if (/^[-*]\s+/.test(escaped)) {
                const content = escaped.replace(/^[-*]\s+/, "");
                return `<div style="margin:5px 0 5px 16px;">• ${content.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")}</div>`;
            }

            if (/^\d+\.\s+/.test(escaped)) {
                const content = escaped.replace(/^\d+\.\s+/, "");
                return `<div style="margin:5px 0 5px 16px;">${escaped.match(/^\d+/)[0]}. ${content.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")}</div>`;
            }

            if (escaped.includes("|") && escaped.split("|").length >= 3) {
                const cells = escaped.split("|").slice(1, -1).map(cell => cell.trim());

                if (cells.length && cells.every(cell => /^[-:]+$/.test(cell))) {
                    return "";
                }

                const formattedCells = cells
                    .map(cell => cell.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>"))
                    .map(cell => `<div style="flex:1;padding:7px 10px;border-bottom:1px solid rgba(255,255,255,0.08);">${cell}</div>`)
                    .join("");

                return `<div style="display:flex;gap:0;margin:2px 0;">${formattedCells}</div>`;
            }

            const formatted = escaped.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
            return `<div style="margin:6px 0;white-space:pre-wrap;">${formatted}</div>`;
        })
        .join("");
}

async function createWorkforceGoal() {
    const goal = prompt("Enter your workforce goal:");

    if (!goal || !goal.trim()) {
        return;
    }

    const button = document.getElementById("createGoalBtn");

    try {
        if (button) {
            button.disabled = true;
            button.textContent = "Creating...";
        }

        const data = await api("/plan", {
            method: "POST",
            body: {
                goal: goal.trim()
            }
        });

        if (data.status !== "plan_created" || !data.plan?.tasks) {
            throw new Error(data.error || "Planning failed");
        }

        setText(
            "backendStatus",
            `Workforce created — ${data.plan.tasks.length} tasks`
        );

        await loadDashboard();

    } catch (error) {
        setText(
            "backendStatus",
            `Planning failed: ${error.message}`
        );

    } finally {
        if (button) {
            button.disabled = false;
            button.textContent = "Create Workforce Goal";
        }
    }
}

/* Nex AI Workforce Control */
(function setupWorkforceNavigation() {
    let dashboardHTML = "";

    async function renderAllTasks() {
        const main = document.querySelector(".main");
        if (!main) return;

        main.innerHTML = `
            <header class="topbar">
                <div>
                    <h1>Tasks</h1>
                    <div class="subtitle">View tasks available in your customer workspace.</div>
                </div>
                <div class="status">
                    <span class="dot online"></span>
                    Nex AI Online
                </div>
            </header>
            <section class="card">
                <div class="card-header">
                    <h2>All Tasks</h2>
                    <span id="allTaskCount" class="view">Loading...</span>
                </div>
                <div id="allTasksList" style="margin-top:14px;">
                    <div class="task-meta">Loading tasks...</div>
                </div>
            </section>
        `;

        const container = document.getElementById("allTasksList");
        const count = document.getElementById("allTaskCount");

        try {
            const data = await api("/tasks");
            const tasks = Array.isArray(data.tasks) ? data.tasks : [];

            count.textContent = `${tasks.length} tasks`;

            if (tasks.length === 0) {
                container.innerHTML = '<div class="task-meta">No tasks found.</div>';
                return;
            }

            container.innerHTML = tasks.slice().reverse().map(task => `
                <div class="task" style="padding:14px 0;border-bottom:1px solid #202938;">
                    <div class="task-top">
                        <span class="task-name">${escapeHtml(task.title || "Untitled task")}</span>
                        <span class="badge">${escapeHtml(task.state)}</span>
                    </div>
                    <div class="task-meta">
                        ${escapeHtml(task.id ?? "")} ·
                        ${escapeHtml(task.assigned_to || "Unassigned")} ·
                        Priority: ${escapeHtml(task.priority)}
                    </div>
                    ${task.description ? `<p class="task-meta" style="margin-top:8px;">${escapeHtml(task.description)}</p>` : ""}
                </div>
            `).join("");
        } catch (error) {
            container.innerHTML = `
                <div class="task-meta">
                    Unable to load tasks: ${escapeHtml(error.message)}
                </div>
            `;
            count.textContent = "Load failed";
        }
    }

    function setupNavigation() {
        const main = document.querySelector(".main");
        if (!main) return;

        dashboardHTML = main.innerHTML;

        document.querySelectorAll(".nav-item").forEach(item => {
            item.addEventListener("click", () => {
                if (!customerSession.active()) return;
                document.querySelectorAll(".nav-item")
                    .forEach(nav => nav.classList.remove("active"));

                item.classList.add("active");

                if (item.textContent.trim() === "Workforce") {
                    renderWorkforce();
                } else if (item.textContent.trim() === "Tasks") {
                    renderAllTasks();
                } else if (item.textContent.trim() === "Agents") {
                    renderAgents();
                } else if (item.textContent.trim() === "Memory") {
                    renderKnowledgeDashboard("memories");
                } else if (item.textContent.trim() === "Knowledge") {
                    renderKnowledgeDashboard("documents");
                } else if (item.textContent.trim() === "Execution") {
                    renderExecution();
                } else if (item.textContent.trim() === "Customer Workspace") {
                  renderCustomerWorkspace();
                } else if (item.textContent.trim() === "Account") {
                    renderAccount();
                } else if (item.textContent.trim() === "Dashboard") {
                    main.innerHTML = dashboardHTML;
                    document.getElementById("createGoalBtn").addEventListener("click", createWorkforceGoal);
                    document.getElementById("openWorkforce").onclick = () =>
                        document.querySelectorAll(".nav-item")[1].click();
                    loadDashboard();
                } else {
                    main.innerHTML = `
                        <header class="topbar">
                            <div>
                                <h1>${escapeHtml(item.textContent.trim())}</h1>
                                <div class="subtitle">
                                    Nex AI ${escapeHtml(item.textContent.trim())} workspace.
                                </div>
                            </div>
                            <div class="status">
                                <span class="dot online"></span>
                                Nex AI Online
                            </div>
                        </header>

                        <section class="card">
                            <h2>${escapeHtml(item.textContent.trim())}</h2>
                            <p style="color:#7d8899;margin-top:10px;">
                                This Nex AI module is ready for integration.
                            </p>
                        </section>
                    `;
                }
            });
        });
    }

    document.addEventListener("DOMContentLoaded", () => {
        setupNavigation();
        document.getElementById("logoutButton").addEventListener("click", () => customerSession.logout());
        startAccountFlow();
        window.addEventListener("hashchange", startAccountFlow);
        window.addEventListener("pagehide", () => {
            // A back-forward cached document must not restore a signed-in UI.
            customerSession.clear();
            showLoginScreen();
        });
    });
})();


async function renderCustomerWorkspace() {
    const main = document.querySelector(".main");
    if (!main) return;

    main.innerHTML = `
        <header class="topbar">
            <div>
                <h1>Customer Workspace</h1>
                <div class="subtitle">Turn your goals into AI-powered workflows.</div>
            </div>
            <div class="status">
                <span class="dot online"></span>
                Nex AI Online
            </div>
        </header>

        <section class="card" style="margin-bottom:24px;">
            <div class="card-header">
                <h2>Start a New Project</h2>
            </div>
            <p style="color:#8d98aa;line-height:1.6;margin:12px 0 18px;">
                Create a project and let the AI workforce turn your goal into an actionable plan.
            </p>
            <form id="customerGoalForm">
                <label for="customerProjectName" style="display:block;margin-bottom:8px;font-weight:600;">
                    Project name
                </label>
                <input
                    id="customerProjectName"
                    name="projectName"
                    required
                    minlength="2"
                    maxlength="120"
                    placeholder="Example: Business Launch"
                    style="width:100%;box-sizing:border-box;padding:14px;border:1px solid #293447;border-radius:10px;background:#0b111a;color:#e5eaf2;font:inherit;margin-bottom:16px;"
                >
                <label for="customerGoal" style="display:block;margin-bottom:8px;font-weight:600;">
                    What would you like Nex AI to do?
                </label>
                <textarea
                    id="customerGoal"
                    name="goal"
                    required
                    minlength="5"
                    rows="5"
                    placeholder="Example: Research the market and create a launch plan for my new business."
                    style="width:100%;box-sizing:border-box;padding:14px;border:1px solid #293447;border-radius:10px;background:#0b111a;color:#e5eaf2;resize:vertical;font:inherit;"
                ></textarea>
                <div style="display:flex;align-items:center;gap:12px;margin-top:14px;flex-wrap:wrap;">
                    <button type="submit" id="generateCustomerPlan" class="btn">
                        Create Project & Generate Plan
                    </button>
                    <span id="customerPlanMessage" class="task-meta" role="status" aria-live="polite"></span>
                </div>
            </form>
        </section>

        <section class="card" style="margin-bottom:24px;">
            <div class="card-header">
                <h2>My Projects</h2>
                <span class="view" id="customerProjectCount">Loading...</span>
            </div>
            <div id="customerProjectList" style="margin-top:14px;">
                <div class="task-meta">Loading saved projects...</div>
            </div>
        </section>

        <section class="card">
            <div class="card-header">
                <h2 id="customerPlanHeading">Project Plan</h2>
                <span class="view" id="customerPlanCount">No plan selected</span>
            </div>
            <div id="customerPlanTasks" style="margin-top:14px;">
                <div class="task-meta">Create a project or open a saved project to view its tasks.</div>
            </div>
        </section>
    `;

    const form = document.getElementById("customerGoalForm");
    const button = document.getElementById("generateCustomerPlan");
    const message = document.getElementById("customerPlanMessage");
    const taskContainer = document.getElementById("customerPlanTasks");
    const count = document.getElementById("customerPlanCount");
    const projectList = document.getElementById("customerProjectList");
    const projectCount = document.getElementById("customerProjectCount");
    const planHeading = document.getElementById("customerPlanHeading");

    function renderTasks(tasks) {
        if (!tasks.length) {
            taskContainer.innerHTML =
                '<div class="task-meta">No tasks have been created for this project yet.</div>';
            return;
        }

        taskContainer.innerHTML = tasks.map(task => `
            <div class="task" style="margin-bottom:10px;">
                <div class="task-top">
                    <span class="task-name">${escapeHtml(task.title || task.id || "Untitled task")}</span>
                    <span class="badge">${escapeHtml(task.state || task.status)}</span>
                </div>
                <div class="task-meta" style="margin-top:8px;">
                    ${escapeHtml(task.id || "No task ID")}
                    · ${escapeHtml(task.assigned_to || "Unassigned")}
                    <p style="color:#8d98aa;line-height:1.5;margin:10px 0 0;">
                        ${escapeHtml(task.description || "No description provided.")}
                    </p>
                    <button
                        type="button"
                        class="btn customer-execute-task"
                        ${["completed", "running", "paused", "waiting", "cancelled"].includes(task.state)
                            || ["rejected", "awaiting_approval"].includes(task.approval_status) ? "disabled" : ""}
                        data-task-id="${escapeHtml(task.id || "")}"
                        style="margin-top:12px;"
                    >
                        Execute Task
                    </button>
                </div>
            </div>
        `).join("");
    }

    async function loadProjects() {
        projectList.innerHTML = '<div class="task-meta">Loading saved projects...</div>';

        try {
            const data = await api("/projects");
            const projects = data.projects || [];
            projectCount.textContent = `${data.total_projects || 0} projects`;

            if (!projects.length) {
                projectList.innerHTML =
                    '<div class="task-meta">No saved projects yet. Create your first project above.</div>';
                return;
            }

            projectList.innerHTML = projects.map(project => {
                const total = Number(project.total_tasks || 0);
                const completed = Number(project.completed_tasks || 0);
                const progress = total ? Math.round(completed / total * 100) : 0;

                return `
                    <div class="task" style="margin-bottom:12px;">
                        <div class="task-top">
                            <span class="task-name">${escapeHtml(project.name)}</span>
                            <span class="badge">${escapeHtml(project.status || "active")}</span>
                        </div>
                        <p style="color:#8d98aa;line-height:1.5;margin:8px 0;">
                            ${escapeHtml(project.goal)}
                        </p>
                        <div class="task-meta">
                            ${total} tasks · ${completed} completed · ${progress}% progress
                        </div>
                        <div style="height:6px;background:#293447;border-radius:6px;margin:10px 0;overflow:hidden;">
                            <div style="height:100%;width:${progress}%;background:#22c55e;border-radius:6px;"></div>
                        </div>
                        <button type="button" class="btn customer-open-project"
                            data-project-id="${escapeHtml(project.id)}"
                            style="margin-top:4px;">
                            View Project
                        </button>
                    </div>
                `;
            }).join("");
        } catch (error) {
            projectCount.textContent = "Unavailable";
            projectList.innerHTML =
                `<div class="task-meta">${escapeHtml(error.message)}. Please refresh the workspace.</div>`;
        }
    }

    projectList.addEventListener("click", async event => {
        const projectButton = event.target.closest(".customer-open-project");
        if (!projectButton) return;

        const projectId = projectButton.dataset.projectId;
        projectButton.disabled = true;
        projectButton.textContent = "Loading...";

        try {
            const data = await api(`/projects/${encodeURIComponent(projectId)}`);

            if (!data.project) {
                throw new Error(data.error || "Project details are unavailable.");
            }

            planHeading.textContent = data.project.name;
            count.textContent = `${data.total_tasks} tasks · ${data.progress_percent}% complete`;
            renderTasks(data.tasks || []);
            document.getElementById("customerPlanTasks").scrollIntoView({
                behavior: "smooth",
                block: "start"
            });
            message.textContent = `Opened ${data.project.name}.`;
        } catch (error) {
            message.textContent = error.message;
        } finally {
            projectButton.disabled = false;
            projectButton.textContent = "View Project";
        }
    });

    taskContainer.addEventListener("click", async event => {
        const executeButton = event.target.closest(".customer-execute-task");
        if (!executeButton) return;

        const taskId = executeButton.dataset.taskId;
        if (!taskId) return;

        executeButton.disabled = true;
        executeButton.textContent = "Executing...";
        message.textContent = `Executing ${taskId}...`;

        try {
            const data = await api(
                `/tasks/${encodeURIComponent(taskId)}/execute`,
                { method: "POST" }
            );

            const status = data.task?.status || "unknown";

           if (data.blocked_by) {
               message.textContent =
                   `Task ${taskId} is waiting for dependency ${data.blocked_by}.`;
               executeButton.disabled = false;
               executeButton.textContent = "Try Again";
           } else if (status === "completed") {
               message.textContent =
                   `Task ${taskId} completed successfully.`;
               executeButton.textContent = "Executed";
           } else {
               message.textContent =
                   `Task ${taskId} finished with status: ${status}.`;
               executeButton.disabled = false;
               executeButton.textContent = "Try Again";
           }

            if (data.task) {
                const projectId = data.task.project_id;
                if (projectId) {
                    const projectData = await api(
                        `/projects/${encodeURIComponent(projectId)}`
                    );

                    if (projectData.project) {
                        planHeading.textContent = projectData.project.name;
                        count.textContent =
                            `${projectData.total_tasks} tasks · ${projectData.progress_percent}% complete`;
                        renderTasks(projectData.tasks || []);
                    }
                }
            }
        } catch (error) {
            message.textContent = error.message;
            executeButton.disabled = false;
            executeButton.textContent = "Try Again";
        }
    });
    form.addEventListener("submit", async event => {
        event.preventDefault();

        const name = document.getElementById("customerProjectName").value.trim();
        const goal = document.getElementById("customerGoal").value.trim();

        if (name.length < 2 || !goal) {
            message.textContent = "Enter a project name and goal.";
            return;
        }

        button.disabled = true;
        button.textContent = "Creating...";
        message.textContent = "Saving your project...";
        taskContainer.innerHTML = '<div class="task-meta">Creating your project...</div>';
        count.textContent = "In progress";

        let project = null;

        try {
            const created = await api("/projects", {
                method: "POST",
                body: { name, goal }
            });

            if (created.status !== "project_created" || !created.project?.id) {
                throw new Error(created.error || "Project creation failed.");
            }

            project = created.project;
            planHeading.textContent = project.name;
            message.textContent = "Project saved. Generating the AI plan...";
            taskContainer.innerHTML = '<div class="task-meta">AI planning in progress...</div>';

            const data = await api("/plan", {
                method: "POST",
                body: { goal, project_id: project.id }
            });

            if (data.status !== "plan_created" || !data.plan?.tasks) {
                throw new Error(data.error || "Project saved, but AI planning failed. You can retry later.");
            }

            const tasks = data.plan.tasks;
            count.textContent = `${tasks.length} tasks · 0% complete`;
            renderTasks(tasks);
            message.textContent = "Project and AI plan created successfully.";
            form.reset();
        } catch (error) {
            count.textContent = "Plan unavailable";
            message.textContent = error.message;
            if (project) {
                taskContainer.innerHTML =
                    '<div class="task-meta">Your project has been saved. You can open it from My Projects and retry planning later.</div>';
            } else {
                taskContainer.innerHTML =
                    '<div class="task-meta">Project creation failed. Please try again.</div>';
            }
        } finally {
            button.disabled = false;
            button.textContent = "Create Project & Generate Plan";
            await loadProjects();
        }
    });

    await loadProjects();
}

async function renderExecution() {
    const main = document.querySelector(".main");
    if (!main) return;

    main.innerHTML = `
        <header class="topbar">
            <div>
                <h1>Execution Workspace</h1>
                <div class="subtitle">Live execution history across the Nex AI workforce.</div>
            </div>
            <div class="status">
                <span class="dot online"></span>
                Nex AI Online
            </div>
        </header>

        <section class="stats">
            <div class="card">
                <div class="stat-label">Total Executions</div>
                <div class="stat-value" id="executionTotalCount">—</div>
            </div>
            <div class="card">
                <div class="stat-label">Completed</div>
                <div class="stat-value" id="executionCompletedCount">—</div>
            </div>
            <div class="card">
                <div class="stat-label">Failed</div>
                <div class="stat-value" id="executionFailedCount">—</div>
            </div>
            <div class="card">
                <div class="stat-label">Running</div>
                <div class="stat-value" id="executionRunningCount">—</div>
            </div>
        </section>

        <section class="card" style="margin-top:18px;">
            <div class="card-header">
                <h2>Recent Executions</h2>
                <span class="view" id="executionWorkspaceStatus">Loading...</span>
            </div>

            <div id="executionWorkspaceList" style="margin-top:14px;">
                Loading executions...
            </div>
        </section>
    `;

    try {
        const { history: executions, total, completed, failed, running } = await api("/workforce/history");
        if (!document.getElementById("executionTotalCount")) return;
        document.getElementById("executionTotalCount").textContent = total;
        document.getElementById("executionCompletedCount").textContent = completed;
        document.getElementById("executionFailedCount").textContent = failed;
        document.getElementById("executionRunningCount").textContent = running;
        document.getElementById("executionWorkspaceStatus").textContent =
            `${executions.length} execution${executions.length === 1 ? "" : "s"}`;

        const container = document.getElementById("executionWorkspaceList");

        if (!executions.length) {
            container.innerHTML =
                '<div class="task-meta">No executions recorded yet.</div>';
            return;
        }

        container.innerHTML = executions.slice(0, 20).map(execution => {
            return `
                <div class="task" data-workspace-execution-id="${escapeHtml(String(execution.id ?? ""))}" style="margin-bottom:10px;cursor:pointer;">
                    <div class="task-top">
                        <span class="task-name">
                            Execution #${escapeHtml(String(execution.id ?? "—"))}
                        </span>
                        <span class="badge">
                            ${escapeHtml(execution.status || "unknown")}
                        </span>
                    </div>

                    <div style="font-weight:600;margin-top:8px;">
                        ${escapeHtml(execution.title || execution.task_id || "Unknown task")}
                    </div>

                    <div class="task-meta" style="margin-top:6px;">
                        Task: ${escapeHtml(execution.task_id || "—")}
                        · Agent: ${escapeHtml(execution.agent || "—")}
                        · Provider: ${escapeHtml(execution.provider || "—")}
                    </div>

                    <div class="task-meta" style="margin-top:5px;">
                        Attempt: ${escapeHtml(String(execution.attempt ?? "—"))}
                        · ${escapeHtml(execution.created_at || "—")}
                    </div>
                </div>
            `;
        }).join("");

        container.querySelectorAll("[data-workspace-execution-id]").forEach(row => {
            row.addEventListener("click", () => {
                const execution = executions.find(
                    item => String(item.id) === row.dataset.workspaceExecutionId
                );
                if (execution) {
                    showExecutionDetails(execution, () => renderExecution());
                }
            });
        });
    } catch (error) {
        if (!document.getElementById("executionWorkspaceList")) return;
        document.getElementById("executionWorkspaceList").innerHTML =
            `<div class="task-meta">Unable to load executions: ${escapeHtml(error.message)}</div>`;

        document.getElementById("executionWorkspaceStatus").textContent = "Error";
    }
}

async function renderMemory() {
    const main = document.querySelector(".main");
    if (!main) return;

    let agents = [];

    main.innerHTML = `
        <header class="topbar">
            <div>
                <h1>Agent Memory</h1>
                <div class="subtitle">Persistent knowledge created by the Nex AI workforce.</div>
            </div>
            <div class="status">
                <span class="dot online"></span>
                Nex AI Online
            </div>
        </header>

        <section class="card">
            <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:18px;">
                <select id="memoryAgentFilter"
                        style="padding:12px;border-radius:8px;border:1px solid #263044;background:#111722;color:#fff;">
                    <option value="all">All Agents</option>
                </select>
            </div>

            <div id="memoryStats" style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:18px;"></div>
            <div id="memoryWorkspace">Loading agent memory...</div>
        </section>
    `;

    let allMemory = [];

    async function loadMemory() {
        const workspace = document.getElementById("memoryWorkspace");

        try {
            const data = await api("/workforce/memory");
            if (!workspace.isConnected) return;
            agents = data.agents;
            const filter = document.getElementById("memoryAgentFilter");
            for (const agent of agents) filter.add(new Option(agent, agent));
            allMemory = data.memories;
            renderMemoryList();
        } catch (error) {
            workspace.innerHTML =
                `<div class="task-meta">Unable to load memory: ${escapeHtml(error.message)}</div>`;
        }
    }

    function renderMemoryList() {
        const workspace = document.getElementById("memoryWorkspace");
        const filter = document.getElementById("memoryAgentFilter").value;

        const filtered = filter === "all"
            ? allMemory
            : allMemory.filter(memory => memory.agent === filter);

        document.getElementById("memoryStats").innerHTML = `
            <div class="badge">Total Memories: ${allMemory.length}</div>
            <div class="badge">Agents: ${agents.length}</div>
            <div class="badge">Showing: ${filtered.length}</div>
        `;

        if (!filtered.length) {
            workspace.innerHTML =
                `<div class="task-meta">No memory recorded for this selection yet.</div>`;
            return;
        }

        workspace.innerHTML = filtered.map(memory => `
            <div class="task" style="margin-bottom:12px;">
                <div class="task-top">
                    <span class="task-name">
                        ${escapeHtml(
                            (memory.agent || "agent").charAt(0).toUpperCase() +
                            (memory.agent || "agent").slice(1)
                        )}
                    </span>

                    <span class="badge">
                        ${escapeHtml(memory.task_id || "No task")}
                    </span>
                </div>

                <div class="task-meta" style="margin-top:10px;white-space:pre-wrap;line-height:1.5;">
                    ${escapeHtml(memory.memory || memory.content || String(memory))}
                </div>

                ${memory.created_at ? `
                    <div class="task-meta" style="margin-top:10px;">
                        Created: ${escapeHtml(memory.created_at)}
                    </div>
                ` : ""}
            </div>
        `).join("");
    }

    document
        .getElementById("memoryAgentFilter")
        .addEventListener("change", renderMemoryList);

    await loadMemory();
}


function renderAgents() {
    renderWorkforce(true);
}

async function showAgentMemory(agentKey, agents) {
    const main = document.querySelector(".main");
    const agent = agents.find(item => item.key === agentKey);

    main.innerHTML = `
        <header class="topbar">
            <div>
                <h1>${escapeHtml(agent?.name || agentKey)}</h1>
                <div class="subtitle">${escapeHtml(agent?.description || "Nex AI agent dashboard")}</div>
            </div>
            <div class="status">
                <span class="dot online"></span>
                Nex AI Online
            </div>
        </header>

        <section class="card">
            <button id="backToAgents"
                    style="padding:9px 14px;border:0;border-radius:7px;background:#1b2535;color:#fff;cursor:pointer;margin-bottom:18px;">
                ← Back to Agents
            </button>

            <div style="display:flex;align-items:center;gap:14px;margin-bottom:20px;">
                <div style="width:52px;height:52px;border-radius:12px;background:#18233a;display:flex;align-items:center;justify-content:center;color:#8da2ff;font-weight:700;font-size:22px;">
                    ${escapeHtml((agent?.name || agentKey).charAt(0))}
                </div>
                <div>
                    <div style="font-size:22px;font-weight:700;">${escapeHtml(agent?.name || agentKey)}</div>
                    <div class="task-meta">
    ${escapeHtml(agentKey)} · <span id="agentStatus">Checking...</span>
</div>
                </div>
            </div>

            <div id="agentDashboardStats"
                 style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:22px;">
                <div class="card"><div class="stat-label">Assigned Tasks</div><div class="stat-value">—</div></div>
                <div class="card"><div class="stat-label">Completed</div><div class="stat-value">—</div></div>
                <div class="card"><div class="stat-label">Failed</div><div class="stat-value">—</div></div>
                <div class="card"><div class="stat-label">Success Rate</div><div class="stat-value">—</div></div>
            </div>

            <section style="margin-bottom:24px;">
                <div class="card-header">
                    <h2>Current Tasks</h2>
                    <span class="view" id="currentTaskCount">Loading...</span>
                </div>
                <div id="agentCurrentTasks" style="margin-top:14px;">
                    Loading tasks...
                </div>
            </section>

            <section style="margin-bottom:24px;">
                <div class="card-header">
                    <h2>Recent Executions</h2>
                    <span class="view" id="executionCount">Loading...</span>
                </div>
                <div id="agentExecutions" style="margin-top:14px;">
                    Loading executions...
                </div>
            </section>

            <section>
                <div class="card-header">
                    <h2>Agent Memory</h2>
                    <span class="view" id="memoryCount">Loading...</span>
                </div>
                <div id="agentMemory" style="margin-top:14px;">
                    Loading memory...
                </div>
            </section>
        </section>
    `;

    document.getElementById("backToAgents").addEventListener("click", () => {
        renderAgents();
    });

    try {
        const [tasksData, historyData, memoryData] = await Promise.all([
            api("/workforce/status"),
            api(`/agents/${encodeURIComponent(agentKey)}/history`),
            api(`/agents/${encodeURIComponent(agentKey)}/memory`)
        ]);

        const tasks = tasksData.tasks || [];
        const history = historyData.history || [];
        const memories = memoryData.memory || memoryData.memories || [];

        const assignedTasks = tasks.filter(
            task => String(task.assigned_to || "").toLowerCase() === agentKey.toLowerCase()
        );

        const statusElement = document.getElementById("agentStatus");
        if (statusElement) {
            statusElement.textContent = tasksData.agents.find(a => a.name === agentKey)?.state || "Unknown";
        }

        const completed = assignedTasks.filter(
            task => task.state === "completed"
        ).length;

        const failed = assignedTasks.filter(
            task => task.state === "failed"
        ).length;

        const successRate = completed + failed
            ? Math.round((completed / (completed + failed)) * 100)
            : 0;

        const stats = document.querySelectorAll("#agentDashboardStats .stat-value");

        if (stats.length >= 4) {
            stats[0].textContent = assignedTasks.length;
            stats[1].textContent = completed;
            stats[2].textContent = failed;
            stats[3].textContent = `${successRate}%`;
        }

        const currentTaskCount = document.getElementById("currentTaskCount");
        const currentTaskContainer = document.getElementById("agentCurrentTasks");

        if (currentTaskCount) {
            currentTaskCount.textContent =
                `${assignedTasks.length} task${assignedTasks.length === 1 ? "" : "s"}`;
        }

        if (currentTaskContainer) {
            if (!assignedTasks.length) {
                currentTaskContainer.innerHTML =
                    '<div class="task-meta">No tasks assigned to this agent.</div>';
            } else {
                currentTaskContainer.innerHTML = assignedTasks.map(task => `
                    <div class="task" data-current-task="${escapeHtml(task.id || "")}" style="margin-bottom:10px;cursor:pointer;">
                        <div class="task-top">
                            <span class="task-name">
                                ${escapeHtml(task.id || "Unknown task")}
                            </span>
                            <span class="badge">
                                ${escapeHtml(task.state)}
                            </span>
                        </div>

                        <div class="task-meta" style="margin-top:8px;">
                            ${escapeHtml(task.title || task.description || "No task description")}
                        </div>

                        <div class="task-meta" style="margin-top:6px;">
                            ${escapeHtml(task.phase || task.tool || "Model task")}
                        </div>
                    </div>
                `).join("");
            }
        }

        document.querySelectorAll("[data-current-task]").forEach(element => {
            element.addEventListener("click", async () => {
                const taskId = element.dataset.currentTask;
                if (!taskId) return;

                try {
                    const task = await api(`/tasks/${encodeURIComponent(taskId)}`);

                    main.innerHTML = `
                        <header class="topbar">
                            <div>
                                <h1>Task Details</h1>
                                <div class="subtitle">Nex AI task information</div>
                            </div>
                            <div class="status">
                                <span class="dot online"></span>
                                Nex AI Online
                            </div>
                        </header>

                        <section class="card">
                            <button id="backToAgentDashboard"
                                style="padding:9px 14px;border:0;border-radius:7px;background:#1b2535;color:#fff;cursor:pointer;margin-bottom:18px;">
                                ← Back to ${escapeHtml(agent?.name || agentKey)}
                            </button>

                            <div style="display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:20px;">
                                <div>
                                    <div style="font-size:24px;font-weight:700;">
                                        ${escapeHtml(task.id || "Unknown task")}
                                    </div>
                                    <div class="task-meta" style="margin-top:5px;">
                                        ${escapeHtml(task.title || "Untitled task")}
                                    </div>
                                </div>
                                <span class="badge">
                                    ${escapeHtml(task.state || task.status)}
                                </span>
                            </div>

                            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:22px;">
                                <div class="card">
                                    <div class="stat-label">Assigned To</div>
                                    <div style="font-weight:600;margin-top:6px;">
                                        ${escapeHtml(task.assigned_to || "Unassigned")}
                                    </div>
                                </div>

                                <div class="card">
                                    <div class="stat-label">Priority</div>
                                    <div style="font-weight:600;margin-top:6px;">
                                        ${escapeHtml(task.priority || "—")}
                                    </div>
                                </div>

                                <div class="card">
                                    <div class="stat-label">Approval</div>
                                    <div style="font-weight:600;margin-top:6px;">
                                        ${escapeHtml(task.approval_status || "—")}
                                    </div>
                                </div>

                                <div class="card">
                                    <div class="stat-label">Provider</div>
                                    <div style="font-weight:600;margin-top:6px;">
                                        ${escapeHtml(task.provider || "—")}
                                    </div>
                                </div>
                            </div>

                            <div style="margin-bottom:22px;">
                                <h2>Description</h2>
                                <div class="task-meta" style="white-space:pre-wrap;margin-top:10px;">
                                    ${escapeHtml(task.description || "No description available.")}
                                </div>
                            </div>

                            <section style="margin-top:24px;">
                                <div class="card-header">
                                    <h2>Execution History</h2>
                                    <span class="view" id="taskExecutionCount">Loading...</span>
                                </div>
                                <div id="taskExecutionHistory" style="margin-top:14px;">
                                    Loading execution history...
                                </div>
                            </section>

                            <div>
                                <h2>Dependencies</h2>
                                <div class="task-meta" style="margin-top:10px;">
                                    ${task.dependencies?.length
                                        ? task.dependencies.map(dep => escapeHtml(dep)).join(", ")
                                        : "No dependencies"}
                                </div>
                            </div>
                        </section>
                    `;

                    const taskHistory = await api(
                        `/tasks/${encodeURIComponent(taskId)}/history`
                    );

                    const taskHistoryItems = taskHistory.history || [];
                    const taskExecutionCount = document.getElementById("taskExecutionCount");
                    const taskExecutionHistory = document.getElementById("taskExecutionHistory");

                    if (taskExecutionCount) {
                        taskExecutionCount.textContent =
                            `${taskHistoryItems.length} execution${taskHistoryItems.length === 1 ? "" : "s"}`;
                    }

                    if (taskExecutionHistory) {
                        if (!taskHistoryItems.length) {
                            taskExecutionHistory.innerHTML =
                                '<div class="task-meta">No execution history recorded.</div>';
                        } else {
                            taskExecutionHistory.innerHTML = taskHistoryItems.map(execution => `
                                <div class="task" style="margin-bottom:10px;">
                                    <div class="task-top">
                                        <span class="task-name">
                                            Attempt ${escapeHtml(String(execution.attempt ?? "—"))}
                                        </span>
                                        <span class="badge">
                                            ${escapeHtml(execution.status || "unknown")}
                                        </span>
                                    </div>

                                    <div class="task-meta" style="margin-top:8px;">
                                        Agent: ${escapeHtml(execution.agent || "—")}
                                        · Provider: ${escapeHtml(execution.provider || "—")}
                                    </div>

                                    <div class="task-meta" style="margin-top:6px;">
                                        ${escapeHtml(execution.created_at || "—")}
                                    </div>

                                    ${
                                        execution.recovery
                                            ? `<div class="task-meta" style="margin-top:6px;">
                                                Recovery: ${escapeHtml(execution.recovery)}
                                              </div>`
                                            : ""
                                    }
                                </div>
                            `).join("");
                        }
                    }

                    document.getElementById("backToAgentDashboard").addEventListener("click", () => {
        showAgentMemory(agentKey, agents);
    });

        } catch (error) {
            alert(`Unable to load task: ${error.message}`);
        }
    });
});

        document.getElementById("executionCount").textContent =
            `${history.length} execution${history.length === 1 ? "" : "s"}`;

        const executionContainer = document.getElementById("agentExecutions");

        if (!history.length) {
            executionContainer.innerHTML =
                '<div class="task-meta">No executions recorded for this agent yet.</div>';
        } else {
            executionContainer.innerHTML = history.slice(0, 10).map(execution => `
                <div class="task" data-execution-task="${escapeHtml(execution.task_id || "")}" data-execution-id="${escapeHtml(String(execution.id ?? ""))}" style="margin-bottom:10px;cursor:pointer;">
                    <div class="task-top">
                        <span class="task-name">
                            ${escapeHtml(execution.task_id || "Unknown task")}
                        </span>
                        <span class="badge">
                            ${escapeHtml(execution.status || "unknown")}
                        </span>
                    </div>

                    <div class="task-meta" style="margin-top:8px;">
                        Attempt: ${escapeHtml(String(execution.attempt ?? "—"))}
                        · Provider: ${escapeHtml(execution.provider || "—")}
                        · ${escapeHtml(execution.created_at || "—")}
                    </div>

                    ${
                        execution.recovery
                            ? `<div class="task-meta" style="margin-top:6px;">
                                Recovery: ${escapeHtml(execution.recovery)}
                               </div>`
                            : ""
                    }
                </div>
            `).join("");
        }

        document.querySelectorAll("[data-execution-task]").forEach(element => {
            element.addEventListener("click", async () => {
                const taskId = element.dataset.executionTask;
                if (!taskId) return;
                try {
                    const historyData = await api(
                    `/tasks/${encodeURIComponent(taskId)}/history`
                );
                const executionId = element.dataset.executionId;
                const execution = (historyData.history || []).find(
                    item => String(item.id) === String(executionId)
                );
                if (!execution) {
                    throw new Error("Execution record not found");
                }

                main.innerHTML = `
                    <header class="topbar">
                        <div>
                            <h1>Execution Details</h1>
                            <div class="subtitle">Nex AI execution record</div>
                        </div>
                        <div class="status">
                            <span class="dot online"></span>
                            Nex AI Online
                        </div>
                    </header>

                    <section class="card">
                        <button id="backToAgentDashboard"
                            style="padding:9px 14px;border:0;border-radius:7px;background:#1b2535;color:#fff;cursor:pointer;margin-bottom:18px;">
                            ← Back to ${escapeHtml(agent?.name || agentKey)}
                        </button>

                        <div style="display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:20px;">
                            <div>
                                <div style="font-size:24px;font-weight:700;">
                                    Execution #${escapeHtml(String(execution.id ?? "—"))}
                                </div>
                                <div class="task-meta" style="margin-top:5px;">
                                    Task ${escapeHtml(execution.task_id || "Unknown task")}
                                </div>
                            </div>
                            <span class="badge">
                                ${escapeHtml(execution.status || "unknown")}
                            </span>
                        </div>

                        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:22px;">
                            <div class="card">
                                <div class="stat-label">Agent</div>
                                <div style="font-weight:600;margin-top:6px;">
                                    ${escapeHtml(execution.agent || "—")}
                                </div>
                            </div>

                            <div class="card">
                                <div class="stat-label">Attempt</div>
                                <div style="font-weight:600;margin-top:6px;">
                                    ${escapeHtml(String(execution.attempt ?? "—"))}
                                </div>
                            </div>

                            <div class="card">
                                <div class="stat-label">Provider</div>
                                <div style="font-weight:600;margin-top:6px;">
                                    ${escapeHtml(execution.provider || "—")}
                                </div>
                            </div>

                            <div class="card">
                                <div class="stat-label">Created</div>
                                <div style="font-weight:600;margin-top:6px;">
                                    ${escapeHtml(execution.created_at || "—")}
                                </div>
                            </div>
                        </div>

                        <div style="margin-bottom:22px;">
                            <h2>Recovery</h2>
                            <div class="task-meta" style="white-space:pre-wrap;margin-top:10px;">
                                ${escapeHtml(execution.recovery || "No recovery action recorded.")}
                            </div>
                        </div>

                        <div style="margin-bottom:22px;">
                            <h2>Failure Analysis</h2>
                            <div class="task-meta" style="white-space:pre-wrap;margin-top:10px;">
                                ${escapeHtml(execution.failure_analysis || "No failure analysis recorded.")}
                            </div>
                        </div>

                        <div>
                            <h2>Execution Result</h2>
                            <div class="task-meta" style="white-space:pre-wrap;margin-top:10px;">
                                ${formatExecutionResult(execution.result)}
                            </div>
                        </div>
                    </section>
                `;

                document.getElementById("backToAgentDashboard").addEventListener("click", () => {
                    showAgentMemory(agentKey, agents);
                });

            } catch (error) {
                    alert(`Unable to load execution task: ${error.message}`);
                }
            });
        });

        document.getElementById("memoryCount").textContent =
            `${memories.length} memor${memories.length === 1 ? "y" : "ies"}`;

        const memoryContainer = document.getElementById("agentMemory");

        if (!memories.length) {
            memoryContainer.innerHTML =
                '<div class="task-meta">No memory recorded for this agent yet.</div>';
        } else {
            memoryContainer.innerHTML = memories.slice(0, 10).map(memory => `
                <div class="task" style="margin-bottom:10px;">
                    <div class="task-top">
                        <span class="task-name">
                            ${escapeHtml(memory.task_id || "Agent Memory")}
                        </span>
                    </div>

                    <div class="task-meta" style="white-space:pre-wrap;margin-top:10px;">
                        ${escapeHtml(memory.memory || memory.content || String(memory))}
                    </div>

                    ${
                        memory.created_at
                            ? `<div class="task-meta" style="margin-top:8px;">
                                Created: ${escapeHtml(memory.created_at)}
                               </div>`
                            : ""
                    }
                </div>
            `).join("");
        }
    } catch (error) {
        if (!document.getElementById("agentExecutions")) return;
        document.getElementById("agentExecutions").innerHTML =
            `<div class="task-meta">Unable to load agent dashboard: ${escapeHtml(error.message)}</div>`;

        document.getElementById("agentMemory").innerHTML =
            `<div class="task-meta">Unable to load agent memory: ${escapeHtml(error.message)}</div>`;
    }
}

async function showExecutionDetails(execution, backAction) {
    const main = document.querySelector(".main");
    if (!main || !execution) return;

    main.innerHTML = `
        <header class="topbar">
            <div>
                <h1>Execution Details</h1>
                <div class="subtitle">Nex AI execution record</div>
            </div>
            <div class="status">
                <span class="dot online"></span>
                Nex AI Online
            </div>
        </header>

        <section class="card">
            <button id="backFromExecutionDetails"
                style="padding:9px 14px;border:0;border-radius:7px;background:#1b2535;color:#fff;cursor:pointer;margin-bottom:18px;">
                ← Back
            </button>

            <div style="display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:20px;">
                <div>
                    <div style="font-size:24px;font-weight:700;">
                        Execution #${escapeHtml(String(execution.id ?? "—"))}
                    </div>
                    <div class="task-meta" style="margin-top:5px;">
                        Task ${escapeHtml(execution.task_id || "Unknown task")}
                    </div>
                </div>
                <span class="badge">
                    ${escapeHtml(execution.status || "unknown")}
                </span>
            </div>

            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:22px;">
                <div class="card">
                    <div class="stat-label">Agent</div>
                    <div style="font-weight:600;margin-top:6px;">
                        ${escapeHtml(execution.agent || "—")}
                    </div>
                </div>

                <div class="card">
                    <div class="stat-label">Attempt</div>
                    <div style="font-weight:600;margin-top:6px;">
                        ${escapeHtml(String(execution.attempt ?? "—"))}
                    </div>
                </div>

                <div class="card">
                    <div class="stat-label">Provider</div>
                    <div style="font-weight:600;margin-top:6px;">
                        ${escapeHtml(execution.provider || "—")}
                    </div>
                </div>

                <div class="card">
                    <div class="stat-label">Created</div>
                    <div style="font-weight:600;margin-top:6px;">
                        ${escapeHtml(execution.created_at || "—")}
                    </div>
                </div>
            </div>

            <div style="margin-bottom:22px;">
                <h2>Recovery</h2>
                <div class="task-meta" style="white-space:pre-wrap;margin-top:10px;">
                    ${escapeHtml(execution.recovery || "No recovery action recorded.")}
                </div>
            </div>

            <div style="margin-bottom:22px;">
                <h2>Failure Analysis</h2>
                <div class="task-meta" style="white-space:pre-wrap;margin-top:10px;">
                    ${escapeHtml(execution.failure_analysis || "No failure analysis recorded.")}
                </div>
            </div>

            <div>
                <h2>Execution Result</h2>
                <div class="task-meta" style="white-space:pre-wrap;margin-top:10px;">
                    ${formatExecutionResult(execution.result)}
                </div>
            </div>
        </section>
    `;

    document.getElementById("backFromExecutionDetails").addEventListener("click", () => {
        if (typeof backAction === "function") {
            backAction();
        }
    });
}
