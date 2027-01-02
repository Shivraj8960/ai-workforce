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
        const connected = health.status === "healthy";
        setText("backendStatus", connected ? "NEX AI connected" : "Backend offline");
        setText("headerBackendStatus", connected ? "Workspace connected" : "Backend offline");
        document.getElementById("statusDot")?.classList.toggle("online", connected);
        document.getElementById("headerStatusDot")?.classList.toggle("online", connected);

        if (customerSession.active()) {
            void loadFirstTask();
            const [workforce, approvalResult] = await Promise.all([
                api("/workforce/status"),
                api("/workforce/approvals").catch(() => ({ approvals: [] })),
            ]);
            if (!people.isConnected) return;
            setText("employeeCount", workforce.statistics.available);
            setText("taskCount", workforce.statistics.total);
            people.innerHTML = workforce.agents.map(agent => `
                <div class="agent">
                    <div class="agent-icon">${escapeHtml(agent.name.charAt(0))}</div>
                    <div><div class="agent-name">${escapeHtml(agent.name)}</div>
                    <div class="agent-status">${escapeHtml(agent.specialty.replaceAll("_", " "))} · ${escapeHtml(agent.state)}</div></div>
                </div>`).join("");
            loadTasks(workforce.tasks);
            const approvals = Array.isArray(approvalResult.approvals) ? approvalResult.approvals : [];
            setText("attentionCount", Number(workforce.statistics.failed || 0) + approvals.length);
            setText("approvalCount", `${approvals.length} item${approvals.length === 1 ? "" : "s"}`);
            renderCommandApprovals(approvals);
            populateCommandTeam(workforce.agents, workforce.providers || [], workforce.planning_provider_enabled);
        }
    } catch (error) {
        setText("backendStatus", "Workspace unavailable");
        setText("headerBackendStatus", "Workspace unavailable");
        document.getElementById("statusDot")?.classList.remove("online");
        document.getElementById("headerStatusDot")?.classList.remove("online");
        setText("commandApprovals", "Unable to load workspace approvals.");
    }
}

function populateCommandTeam(agents, providers, plannerEnabled) {
    const holder = document.getElementById("commandAgents");
    if (holder) {
        holder.innerHTML = agents.length
            ? agents.map(agent => `<label title="${escapeHtml(agent.specialty)}">
                <input type="checkbox" name="agent_names" value="${escapeHtml(agent.name)}">
                <span>${escapeHtml(agent.name)}</span></label>`).join("")
            : "<small>No specialists are available yet.</small>";
    }
    const select = document.getElementById("ccPlanner");
    if (!select) return;
    const oldValue = select.value;
    select.innerHTML = `<option value="">Bounded default</option>${plannerEnabled
        ? providers.map(provider => `<option value="${escapeHtml(provider)}">${escapeHtml(provider)}</option>`).join("")
        : ""}`;
    select.disabled = !plannerEnabled || providers.length === 0;
    select.value = providers.includes(oldValue) && plannerEnabled ? oldValue : "";
    select.title = plannerEnabled
        ? "Optional provider-assisted planning; configured by workspace policy."
        : "Provider-assisted planning is disabled by workspace policy.";
}

function renderCommandApprovals(approvals) {
    const holder = document.getElementById("commandApprovals");
    if (!holder) return;
    holder.innerHTML = approvals.length
        ? approvals.slice(0, 6).map(item => {
            const plan = item.kind === "plan";
            const steps = item.kind === "computer_steps";
            return `<div class="task">
                <div class="task-top">
                    <span class="task-name">${escapeHtml(plan ? item.objective : item.title)}</span>
                    <span class="badge">${plan ? "Plan review" : steps ? "Steps on your computer" : "Tool approval"}</span>
                </div>
                <div class="task-meta">${escapeHtml(plan ? item.status : steps ? item.goal : item.tool || "Typed tool request")}
                    · ${escapeHtml(plan ? item.updated_at : item.project_id || "Waiting for your review")}</div>
                <button type="button" class="agent-open" data-approval-open="${escapeHtml(item.id)}"
                    data-approval-kind="${plan ? "plan" : item.kind === "app" || steps ? "app" : "tool"}">${
                        plan ? "Review plan" : steps ? "Review steps" : item.kind === "app" ? "Review request" : "Open task"} →</button>
            </div>`;
        }).join("")
        : '<div class="task-meta">Nothing is waiting for approval. Draft plans and sensitive actions remain paused until you review them.</div>';
}

function openNavigation(label) {
    const item = [...document.querySelectorAll(".nav-item")]
        .find(button => (button.dataset.view || button.textContent.trim()) === label);
    item?.click();
}

const selectedCommandFileIds = new Set();
let commandAttachmentGeneration = 0;

function setTheme(theme) {
    const light = theme === "light";
    document.documentElement.dataset.theme = light ? "light" : "dark";
    const button = document.getElementById("themeToggle");
    if (button) {
        button.setAttribute("aria-label", `Switch to ${light ? "dark" : "light"} theme`);
        button.title = `Switch to ${light ? "dark" : "light"} theme`;
        button.innerHTML = `<span aria-hidden="true">${light ? "☼" : "◐"}</span>`;
    }
}

function encodeFileBase64(bytes) {
    let binary = "";
    for (let offset = 0; offset < bytes.length; offset += 32768) {
        binary += String.fromCharCode(...bytes.subarray(offset, offset + 32768));
    }
    return btoa(binary);
}

async function renderCommandAttachments() {
    const holder = document.getElementById("ccAttachmentList");
    const input = document.getElementById("ccAttachments");
    if (!holder || !customerSession.active()) return;
    const generation = ++commandAttachmentGeneration;
    if (input && input.dataset.bound !== "true") {
        input.dataset.bound = "true";
        input.addEventListener("change", async () => {
            const uploads = [...(input.files || [])];
            input.value = "";
            for (const file of uploads) {
                if (file.size < 1 || file.size > 10485760) {
                    setText("commandMessage", `${file.name}: files must be between 1 byte and 10 MiB.`);
                    continue;
                }
                if (!/\.(pdf|docx|txt|md|markdown|csv|json|py|js|ts|html|css|java|go|rs|sql|xml|yaml|yml|toml)$/i.test(file.name)) {
                    setText("commandMessage", `${file.name}: choose a PDF, Word (.docx) or UTF-8 text file.`);
                    continue;
                }
                try {
                    const bytes = new Uint8Array(await file.arrayBuffer());
                    if (!/\.(pdf|docx)$/i.test(file.name)) {
                        const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
                        if (text.includes("\0")) throw new Error("Binary content is not supported.");
                    }
                    const result = await api("/files", {
                        method: "POST",
                        body: { name: file.name, content_base64: encodeFileBase64(bytes) },
                    });
                    if (selectedCommandFileIds.size < 10) selectedCommandFileIds.add(result.id);
                    setText("commandMessage", `${file.name} uploaded to this workspace.`);
                } catch (error) {
                    setText("commandMessage", `${file.name}: ${error.message || "Upload failed."}`);
                }
            }
            await renderCommandAttachments();
        });
    }
    try {
        const { files = [] } = await api("/files");
        if (!holder.isConnected || generation !== commandAttachmentGeneration) return;
        const selected = new Set(selectedCommandFileIds);
        selectedCommandFileIds.clear();
        for (const file of files) {
            if (selected.has(file.id)) selectedCommandFileIds.add(file.id);
        }
        holder.innerHTML = files.length ? files.map(file => `
            <label class="attachment-item" title="${escapeHtml(file.name)} · ${Number(file.size)} bytes">
                <input type="checkbox" value="${escapeHtml(file.id)}"
                    ${selectedCommandFileIds.has(file.id) ? "checked" : ""}>
                <span>${escapeHtml(file.name)}</span>
                <small>${Math.ceil(Number(file.size || 0) / 1024)} KB</small>
            </label>`).join("") : '<span class="task-meta">No workspace files uploaded.</span>';
        holder.querySelectorAll("input[type=checkbox]").forEach(checkbox => {
            checkbox.addEventListener("change", () => {
                if (checkbox.checked) selectedCommandFileIds.add(checkbox.value);
                else selectedCommandFileIds.delete(checkbox.value);
                if (selectedCommandFileIds.size > 10) {
                    checkbox.checked = false;
                    selectedCommandFileIds.delete(checkbox.value);
                    setText("commandMessage", "A workflow can include up to 10 files.");
                }
            });
        });
    } catch (error) {
        holder.textContent = error.message || "Workspace files are unavailable.";
    }
}

function setupWorkspaceChrome() {
    const app = document.querySelector(".app");
    const themeButton = document.getElementById("themeToggle");
    const sidebarButton = document.getElementById("sidebarToggle");
    const searchDialog = document.getElementById("globalSearchDialog");
    const searchForm = document.getElementById("globalSearchForm");
    const searchInput = document.getElementById("globalSearchInput");
    const searchResults = document.getElementById("globalSearchResults");
    const notificationDialog = document.getElementById("notificationsDialog");
    const notificationList = document.getElementById("notificationList");
    const notificationCount = document.getElementById("notificationCount");
    let ownerId = "";
    let notificationItems = [];
    let notificationTimer = null;
    let notificationRequest = null;
    let searchRequest = null;

    setTheme(localStorage.getItem("nex-ai:theme") === "light" ? "light" : "dark");
    if (localStorage.getItem("nex-ai:sidebar") === "collapsed") {
        app.classList.add("sidebar-collapsed");
        sidebarButton?.setAttribute("aria-expanded", "false");
        sidebarButton?.setAttribute("aria-label", "Expand navigation");
        if (sidebarButton?.lastElementChild) sidebarButton.lastElementChild.textContent = "Expand navigation";
    }
    themeButton?.addEventListener("click", () => {
        const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
        setTheme(next);
        localStorage.setItem("nex-ai:theme", next);
    });
    sidebarButton?.addEventListener("click", () => {
        const collapsed = app.classList.toggle("sidebar-collapsed");
        sidebarButton.setAttribute("aria-expanded", String(!collapsed));
        sidebarButton.setAttribute("aria-label", `${collapsed ? "Expand" : "Collapse"} navigation`);
        if (sidebarButton.lastElementChild) {
            sidebarButton.lastElementChild.textContent = `${collapsed ? "Expand" : "Collapse"} navigation`;
        }
        localStorage.setItem("nex-ai:sidebar", collapsed ? "collapsed" : "expanded");
    });

    const openDialog = dialog => {
        if (customerSession.active() && dialog && !dialog.open) dialog.showModal();
    };
    document.getElementById("globalSearchOpen")?.addEventListener("click", () => {
        openDialog(searchDialog);
        searchInput?.focus();
    });
    document.getElementById("notificationsOpen")?.addEventListener("click", () => {
        openDialog(notificationDialog);
        void refreshNotifications(false);
    });
    document.getElementById("profileSignOut")?.addEventListener("click", () => customerSession.logout());
    document.querySelectorAll("[data-profile-view]").forEach(button => {
        button.addEventListener("click", () => {
            button.closest("details")?.removeAttribute("open");
            openNavigation(button.dataset.profileView);
        });
    });
    document.addEventListener("keydown", event => {
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
            event.preventDefault();
            openDialog(searchDialog);
            searchInput?.focus();
        }
        if (event.key === "Escape") {
            document.querySelector(".profile-menu")?.removeAttribute("open");
        }
    });

    const readNotificationIds = () => {
        if (!ownerId) return new Set();
        try {
            return new Set(JSON.parse(localStorage.getItem(`nex-ai:notifications:${ownerId}`) || "[]"));
        } catch {
            return new Set();
        }
    };
    const renderNotifications = () => {
        const read = readNotificationIds();
        const isRead = item => item.read || read.has(item.key);
        const unread = notificationItems.filter(item => !isRead(item));
        notificationCount.hidden = unread.length === 0;
        notificationCount.textContent = unread.length > 99 ? "99+" : String(unread.length);
        document.getElementById("notificationsOpen")?.setAttribute(
            "aria-label", unread.length ? `${unread.length} unread notifications` : "Notifications",
        );
        if (!notificationList) return;
        notificationList.innerHTML = notificationItems.length ? notificationItems.map(item => `
            <button type="button" class="notification-item ${isRead(item) ? "" : "unread"}"
                data-notification-view="${escapeHtml(item.view)}"
                data-notification-id="${escapeHtml(item.id || "")}"
                data-notification-query="${escapeHtml(item.query || "")}">
                <strong>${escapeHtml(item.title)}</strong>
                <span>${escapeHtml(item.detail)}</span>
                <small>${escapeHtml(item.when || "Workspace update")} · ${isRead(item) ? "Read" : "Unread"}</small>
            </button>`).join("") : '<div class="task-meta">No workflow or approval updates are available yet.</div>';
    };
    async function refreshNotifications(background = true) {
        if (!customerSession.active()) return;
        notificationRequest?.abort();
        notificationRequest = new AbortController();
        try {
            if (!ownerId) {
                const me = await api("/auth/me", { signal: notificationRequest.signal });
                ownerId = me.id;
                const profile = document.getElementById("profileMenuLabel");
                if (profile) profile.textContent = me.email;
                // Only hides a page that would be empty. The server checks the role on every request.
                document.querySelector('.nav-item[data-view="Platform"]').hidden =
                    !(me.role === "platform_admin" && me.email_verified);
                const avatar = document.querySelector(".profile-avatar");
                if (avatar) avatar.textContent = String(me.email || "N").slice(0, 1).toUpperCase();
            }
            const options = background ? { background: true, signal: notificationRequest.signal } : {
                signal: notificationRequest.signal,
            };
            const [approvalData, workflowData, commandData] = await Promise.all([
                api("/workforce/approvals", options),
                api("/workflows", options),
                api("/computer/agent/commands", options),
            ]);
            if (!approvalData || !workflowData || !customerSession.active()) return;
            const approvals = (approvalData.approvals || []).map(item => ({
                key: `approval:${item.kind}:${item.id}:${item.status || item.approval_status || ""}`,
                id: item.id,
                view: item.kind === "plan" ? "Workforce" : "Approvals",
                title: item.kind === "plan" ? "Workflow plan needs review"
                    : item.kind === "computer_steps" ? "The Computer Agent asks to do some steps on your computer"
                        : item.kind === "app" ? "A change in a connected app needs your approval" : "A tool action needs your approval",
                detail: item.kind === "plan" ? item.objective : `${item.title} · ${item.goal || item.tool || "typed action"}`,
                when: item.updated_at || "Approval pending",
            }));
            const workflows = (workflowData.workflows || [])
                .filter(item => ["failed", "paused", "completed", "needs_clarification"].includes(item.status))
                .slice(0, 20)
                .map(item => ({
                    key: `workflow:${item.id}:${item.status}:${item.updated_at}`,
                    id: item.id,
                    view: "Workforce",
                    title: `Workflow ${item.status.replaceAll("_", " ")}`,
                    detail: item.objective,
                    when: item.updated_at,
                }));
            const deviceApprovals = (commandData.commands || [])
                .filter(item => item.state === "awaiting_approval")
                .map(item => ({
                    key: `computer:${item.id}:${item.state}`,
                    id: item.id,
                    view: "Approvals",
                    title: "Local Agent action needs approval",
                    detail: `${item.action} · ${item.device_name || "paired device"}`,
                    when: item.created_at,
                }));
            const automationData = await api("/automations", options).catch(() => ({ automations: [] }));
            const paused = (automationData?.automations || []).filter(item => item.paused_reason).map(item => ({
                key: `automation:${item.id}:${item.runs[0]?.id || ""}`,
                id: item.id,
                view: "Automations",
                title: "An automation was paused",
                detail: `${item.name} · ${item.paused_reason}`,
                when: item.runs[0] ? new Date(item.runs[0].created_at * 1000).toLocaleString() : "",
            }));
            const supportData = await api("/support/requests", options).catch(() => null);
            const answers = (supportData?.requests || []).filter(item => item.status === "answered").map(item => ({
                key: `support:${item.id}:${item.updated_at}`,
                id: item.id,
                view: "Help",
                title: "Your request for help was answered",
                detail: item.subject,
                when: new Date(item.updated_at * 1000).toLocaleString(),
            }));
            const billingData = await api("/billing/notifications", options)
                .catch(() => ({ notifications: [] }));
            const billing = (billingData.notifications || []).map(item => ({
                key: `billing:${item.id}`,
                id: item.id,
                view: "Billing & Team",
                title: item.title,
                detail: item.detail,
                when: item.created_at,
                billing: true,
                read: Boolean(item.read_at),
            }));
            notificationItems = [...approvals, ...deviceApprovals, ...answers, ...paused, ...workflows, ...billing].slice(0, 50);
            renderNotifications();
        } catch (error) {
            if (error.name !== "AbortError" && notificationList?.isConnected) {
                notificationList.textContent = error.message || "Notifications are unavailable.";
            }
        }
    }
    notificationList?.addEventListener("click", event => {
        const item = event.target.closest("[data-notification-view]");
        if (!item) return;
        const found = notificationItems.find(value => value.id === item.dataset.notificationId);
        if (!found) return;
        if (found.billing) {
            void api(`/billing/notifications/${encodeURIComponent(found.id)}/read`, { method: "POST" })
                .catch(() => {});
        }
        const read = readNotificationIds();
        read.add(found.key);
        localStorage.setItem(`nex-ai:notifications:${ownerId}`, JSON.stringify([...read].slice(-100)));
        renderNotifications();
        notificationDialog.close();
        if (found.id?.startsWith("WF-")) window.nexOpenWorkflowId = found.id;
        openNavigation(found.view);
    });
    document.getElementById("notificationsMarkRead")?.addEventListener("click", () => {
        if (!ownerId) return;
        void api("/billing/notifications/read-all", { method: "POST" }).catch(() => {});
        const read = readNotificationIds();
        for (const item of notificationItems) read.add(item.key);
        localStorage.setItem(`nex-ai:notifications:${ownerId}`, JSON.stringify([...read].slice(-100)));
        renderNotifications();
    });
    searchForm?.addEventListener("submit", async event => {
        event.preventDefault();
        const query = searchInput.value.trim();
        if (!query) return;
        searchRequest?.abort();
        searchRequest = new AbortController();
        const { signal } = searchRequest;
        searchResults.textContent = "Searching workspace data…";
        try {
            const [workforce, projects, workflows, evidence] = await Promise.all([
                api("/workforce/status", { background: true, signal }),
                api("/projects", { background: true, signal }),
                api("/workflows", { background: true, signal }),
                api("/knowledge/search", {
                    method: "POST", signal,
                    body: { query, top_k: 5, context_tokens: 600 },
                }).catch(() => null),
            ]);
            if (signal.aborted || !searchResults.isConnected) return;
            const term = query.toLocaleLowerCase();
            const entries = [];
            for (const project of projects?.projects || []) {
                if (`${project.name} ${project.goal}`.toLocaleLowerCase().includes(term)) {
                    entries.push({ type: "Project", title: project.name, detail: project.goal, view: "Customer Workspace" });
                }
            }
            for (const task of workforce?.tasks || []) {
                if (`${task.title} ${task.id} ${task.assigned_to || ""}`.toLocaleLowerCase().includes(term)) {
                    entries.push({ type: "Task", title: task.title, detail: `${task.id} · ${task.state} · ${task.assigned_to || "Unassigned"}`, view: "Tasks" });
                }
            }
            for (const agent of workforce?.agents || []) {
                if (`${agent.name} ${agent.specialty} ${agent.goal}`.toLocaleLowerCase().includes(term)) {
                    entries.push({ type: "Agent", title: agent.name, detail: `${agent.specialty} · ${agent.state}`, view: "Agents" });
                }
            }
            for (const workflow of workflows?.workflows || []) {
                if (`${workflow.objective} ${workflow.id} ${workflow.status}`.toLocaleLowerCase().includes(term)) {
                    entries.push({ type: "Workflow", title: workflow.objective, detail: `${workflow.id} · ${workflow.status}`, view: "Workforce", id: workflow.id });
                }
            }
            for (const source of evidence?.sources || []) {
                entries.push({ type: "Knowledge source", title: source.name || source.citation_key || "Authorized source",
                    detail: source.excerpt || source.source_uri || "Indexed workspace evidence", view: "Knowledge", query });
            }
            for (const memory of evidence?.memories || []) {
                entries.push({ type: "Workspace memory", title: memory.memory_type || "Memory",
                    detail: memory.excerpt || memory.content || "Authorized workspace memory", view: "Memory", query });
            }
            searchResults.innerHTML = entries.length ? entries.slice(0, 30).map(item => `
                <button type="button" class="search-result" data-search-view="${escapeHtml(item.view)}"
                    data-search-id="${escapeHtml(item.id || "")}" data-search-query="${escapeHtml(item.query || "")}">
                    <strong>${escapeHtml(item.title)}</strong>
                    <small>${escapeHtml(item.type)} · ${escapeHtml(item.detail)}</small>
                </button>`).join("") : '<div class="task-meta">No matching projects, tasks, agents, workflows, or authorized knowledge were found.</div>';
        } catch (error) {
            if (error.name !== "AbortError") searchResults.textContent = error.message || "Search failed.";
        }
    });
    searchResults?.addEventListener("click", event => {
        const item = event.target.closest("[data-search-view]");
        if (!item) return;
        searchDialog.close();
        if (item.dataset.searchId.startsWith("WF-")) window.nexOpenWorkflowId = item.dataset.searchId;
        if (item.dataset.searchQuery) window.nexKnowledgeSearchQuery = item.dataset.searchQuery;
        openNavigation(item.dataset.searchView);
    });

    window.addEventListener("nex-session", event => {
        if (!event.detail?.active) {
            clearInterval(notificationTimer);
            notificationTimer = null;
            notificationRequest?.abort();
            searchRequest?.abort();
            ownerId = "";
            notificationItems = [];
            document.querySelector('.nav-item[data-view="Platform"]').hidden = true;
            notificationCount.hidden = true;
            if (searchDialog?.open) searchDialog.close();
            if (notificationDialog?.open) notificationDialog.close();
            document.querySelector(".profile-menu")?.removeAttribute("open");
            selectedCommandFileIds.clear();
            return;
        }
        void refreshNotifications(false);
        if (notificationTimer) clearInterval(notificationTimer);
        notificationTimer = setInterval(() => void refreshNotifications(true), 30000);
        if (document.getElementById("commandGoalForm")) void renderCommandAttachments();
    });
    document.getElementById("commandGoalForm")?.addEventListener("submit", () => {
        searchRequest?.abort();
    });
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

        function bindDashboardControls() {
            const form = document.getElementById("commandGoalForm");
            if (form && !form.dataset.bound) {
                form.dataset.bound = "true";
                form.addEventListener("submit", async event => {
                    event.preventDefault();
                    const objective = document.getElementById("ccObjective").value.trim();
                    if (!objective) return;
                    const button = document.getElementById("ccSubmit");
                    const message = document.getElementById("commandMessage");
                    const body = {
                        objective,
                        token_budget: Number(document.getElementById("ccBudget").value),
                        parallelism: 2,
                        planner_provider: document.getElementById("ccPlanner").value || null,
                        attachment_ids: [...selectedCommandFileIds],
                    };
                    if (body.attachment_ids.length > 10) {
                        message.textContent = "A workflow can include up to 10 attachments.";
                        return;
                    }
                    const selected = [...form.querySelectorAll('input[name="agent_names"]:checked')]
                        .map(input => input.value);
                    if (selected.length) body.agent_names = selected;
                    try {
                        const computer = readComputerOption(document.getElementById("ccComputer"));
                        if (computer) body.computer = computer;
                    } catch (error) {
                        message.textContent = error.message;
                        return;
                    }
                    button.disabled = true;
                    message.textContent = "Preparing a plan for your review…";
                    try {
                        const result = await api("/workflows/analyze", { method: "POST", body });
                        if (!result?.workflow?.id) throw new Error("The plan could not be opened.");
                        window.nexOpenWorkflowId = result.workflow.id;
                        message.textContent = "Plan ready. Execution is paused until you approve it.";
                        openNavigation("Workforce");
                    } catch (error) {
                        message.textContent = error.message || "Plan creation failed.";
                    } finally {
                        if (button.isConnected) button.disabled = false;
                    }
                });
            }
            const openWorkforceButton = document.getElementById("openWorkforce");
            if (openWorkforceButton && !openWorkforceButton.dataset.bound) {
                openWorkforceButton.dataset.bound = "true";
                openWorkforceButton.addEventListener("click", () => openNavigation("Workforce"));
            }
            const openAgentsButton = document.getElementById("openAgents");
            if (openAgentsButton && !openAgentsButton.dataset.bound) {
                openAgentsButton.dataset.bound = "true";
                openAgentsButton.addEventListener("click", () => openNavigation("Agents"));
            }
            const approvals = document.getElementById("commandApprovals");
            if (approvals && !approvals.dataset.bound) {
                approvals.dataset.bound = "true";
                approvals.addEventListener("click", event => {
                    const button = event.target.closest("[data-approval-open]");
                    if (!button) return;
                    if (button.dataset.approvalKind === "app") {
                        openNavigation("Approvals");
                        return;
                    }
                    if (button.dataset.approvalKind === "plan") {
                        window.nexOpenWorkflowId = button.dataset.approvalOpen;
                    } else {
                        delete window.nexOpenWorkflowId;
                    }
                    openNavigation("Workforce");
                });
            }
            if (customerSession.active()) {
                void renderCommandAttachments();
                void setUpComputerOption(document.getElementById("ccComputer"));
            }
        }

        bindDashboardControls();

        document.querySelectorAll(".nav-item").forEach(item => {
            item.addEventListener("click", () => {
                if (!customerSession.active()) return;
                document.querySelectorAll(".nav-item")
                    .forEach(nav => nav.classList.remove("active"));

                item.classList.add("active");

                if (item.textContent.trim() === "Workforce") {
                    renderWorkforce();
                } else if (item.textContent.trim() === "Automations") {
                    renderAutomations();
                } else if (item.textContent.trim() === "Tasks") {
                    renderAllTasks();
                } else if (item.textContent.trim() === "Agents") {
                    renderAgents();
                } else if (item.textContent.trim() === "AI Models") {
                    renderModels();
                } else if (item.textContent.trim() === "Connected apps") {
                    renderConnections();
                } else if (item.textContent.trim() === "Memory") {
                    renderKnowledgeDashboard("memories");
                } else if (item.textContent.trim() === "Knowledge") {
                    renderKnowledgeDashboard(window.nexOpenKnowledgeSection || "documents");
                    delete window.nexOpenKnowledgeSection;
                } else if (item.textContent.trim() === "Execution") {
                    renderExecution();
                } else if (item.textContent.trim() === "Devices") {
                    renderComputerDashboard();
                } else if (item.textContent.trim() === "Customer Workspace") {
                  renderCustomerWorkspace();
                } else if (item.textContent.trim() === "Projects & Kanban") {
                    renderProjects();
                } else if (item.textContent.trim() === "Approvals") {
                    renderApprovals();
                } else if (item.textContent.trim() === "Deliverables") {
                    renderDeliverables();
                } else if (item.textContent.trim() === "Account") {
                    renderAccount();
                } else if (item.textContent.trim() === "Help") {
                    renderHelp();
                } else if (item.textContent.trim() === "Platform") {
                    renderPlatform();
                } else if (item.textContent.trim() === "Shared with team") {
                    renderTeam();
                } else if (item.textContent.trim() === "Billing & Team") {
                    renderBilling();
                } else if (item.textContent.trim() === "Dashboard") {
                    main.innerHTML = dashboardHTML;
                    bindDashboardControls();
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
        setupWorkspaceChrome();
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

let projectsPageController;
let approvalsPageController;
let deliverablesPageController;

async function renderProjects() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    projectsPageController?.abort();
    const controller = projectsPageController = new AbortController();
    const { signal } = controller;
    main.innerHTML = `
        <header class="topbar"><div><div class="eyebrow">Workspace planning</div><h1>Projects &amp; Kanban</h1>
            <p class="subtitle">Projects, task status, and the dependency structure of saved workflows.</p></div>
            <button type="button" class="wf-secondary" id="projectCreateShortcut">New project</button></header>
        <section class="card"><div class="km-tabs" role="tablist" aria-label="Project views">
            <button type="button" data-project-tab="projects" aria-selected="true">Projects</button>
            <button type="button" data-project-tab="kanban" aria-selected="false">Kanban board</button>
            <button type="button" data-project-tab="workflows" aria-selected="false">Workflow maps</button>
        </div><div id="projectsWorkspace" aria-live="polite">Loading projects and task status…</div></section>
        <p id="projectsMessage" class="wf-message" role="status" aria-live="polite"></p>`;
    document.getElementById("projectCreateShortcut").addEventListener("click", () =>
        openNavigation("Customer Workspace"));
    const workspace = document.getElementById("projectsWorkspace");
    const say = text => { if (workspace.isConnected) setText("projectsMessage", text); };
    let projects = [];
    let tasks = [];
    let workflows = [];
    let activeTab = "projects";
    let selectedProject = "";

    const statusOf = task => task.state || task.status || "unknown";
    const laneOf = task => {
        const state = statusOf(task);
        if (["completed", "done"].includes(state)) return "completed";
        if (["failed", "cancelled", "rejected"].includes(state)) return "attention";
        if (["running", "paused", "waiting"].includes(state)) return "active";
        return "ready";
    };
    const renderProjectsList = () => {
        const selected = projects.find(item => item.id === selectedProject);
        const projectTasks = tasks.filter(task => task.project_id === selectedProject);
        workspace.innerHTML = `
            <div class="content-grid">
                <section class="km-panel"><h2>Your projects</h2>
                    <p class="task-meta">${projects.length} saved project${projects.length === 1 ? "" : "s"}</p>
                    ${projects.length ? projects.map(project => {
                        const items = tasks.filter(task => task.project_id === project.id);
                        const completed = items.filter(task => statusOf(task) === "completed").length;
                        return `<article class="wf-task">
                            <div class="wf-task-top"><div><h3>${escapeHtml(project.name)}</h3>
                                <span class="task-meta">${items.length} tasks · ${completed} completed</span></div>
                                <span class="badge">${escapeHtml(project.status || "active")}</span></div>
                            <p class="task-meta">${escapeHtml(project.goal)}</p>
                            <button type="button" class="wf-secondary" data-project-open="${escapeHtml(project.id)}">Open project</button>
                        </article>`;
                    }).join("") : '<p class="task-meta">No projects have been saved yet. Create one to start organizing work.</p>'}
                </section>
                <section class="km-panel" id="projectDetail">
                    ${selected ? `<h2>${escapeHtml(selected.name)}</h2>
                        <p>${escapeHtml(selected.goal)}</p>
                        <div class="wf-metrics"><span>${projectTasks.length} tasks</span>
                        <span>${projectTasks.filter(task => statusOf(task) === "completed").length} completed</span>
                        <span>${projectTasks.filter(task => statusOf(task) === "failed").length} failed</span></div>
                        <div class="wf-buttons"><button type="button" class="wf-secondary" data-project-kanban="${escapeHtml(selectedProject)}">View project Kanban</button>
                            <button type="button" class="wf-secondary" data-project-customer>Project workspace</button></div>
                        <div class="workflow-timeline wf-gap">${projectTasks.length ? projectTasks.map(task => `
                            <div class="workflow-step"><span class="workflow-step-marker">${escapeHtml(String(task.progress ?? "•"))}</span>
                                <div class="workflow-step-body"><strong>${escapeHtml(task.title || task.id)}</strong>
                                    <p>${escapeHtml(task.assigned_to || "Unassigned")} · ${escapeHtml(statusOf(task))} · ${escapeHtml(task.phase || "Ready")}</p></div></div>
                        `).join("") : '<p class="task-meta">This project has no tasks yet.</p>'}</div>`
                        : '<h2>Project details</h2><p class="task-meta">Choose a project to view its current task state.</p>'}
                </section>
            </div>`;
    };
    const renderKanban = filterProject => {
        const columns = [
            ["ready", "Ready"], ["active", "In progress"], ["completed", "Completed"], ["attention", "Needs attention"],
        ];
        const visibleTasks = filterProject ? tasks.filter(task => task.project_id === filterProject) : tasks;
        workspace.innerHTML = `
            <div class="card-header"><div><h2>Task board</h2><span class="task-meta">Server states only; actions use the task control API.</span></div>
                <label class="task-meta">Project<select id="kanbanProjectFilter"><option value="">All projects</option>
                    ${projects.map(project => `<option value="${escapeHtml(project.id)}">${escapeHtml(project.name)}</option>`).join("")}
                </select></label></div>
            <div class="wf-kanban">${columns.map(([lane, title]) => {
                const items = visibleTasks.filter(task => laneOf(task) === lane);
                return `<section class="kanban-column"><h2>${title}<span class="view">${items.length}</span></h2>
                    ${items.length ? items.map(task => {
                        const id = escapeHtml(task.id);
                        const state = statusOf(task);
                        const action = state === "paused" ? "resume"
                            : ["assigned", "waiting", "running"].includes(state) ? "pause" : "";
                        return `<article class="wf-task" data-kanban-task="${id}">
                            <div class="wf-task-top"><div><h3>${escapeHtml(task.title || "Untitled task")}</h3>
                                <span class="task-meta">${escapeHtml(task.id)} · ${escapeHtml(task.assigned_to || "Unassigned")}</span></div>
                                <span class="badge wf-state-${escapeHtml(state)}">${escapeHtml(state)}</span></div>
                            <p class="task-meta">${escapeHtml(task.project_id ? (projects.find(p => p.id === task.project_id)?.name || task.project_id) : "No project")}</p>
                            ${task.approval_status === "awaiting_approval" ? '<p class="task-meta">Waiting for human approval.</p>' : ""}
                            <div class="wf-buttons">
                                ${state === "assigned" && task.approval_status !== "awaiting_approval"
                                    ? '<button class="wf-secondary" data-kanban-action="execute">Run</button>' : ""}
                                ${action ? `<button class="wf-secondary" data-kanban-action="${action}">${action === "resume" ? "Resume" : "Pause"}</button>` : ""}
                                ${["assigned", "waiting", "running", "paused"].includes(state)
                                    ? '<button class="wf-secondary danger" data-kanban-action="cancel">Cancel</button>' : ""}
                                ${task.approval_status === "awaiting_approval"
                                    ? '<button class="wf-secondary" data-kanban-approval>Review approval</button>' : ""}
                            </div>
                        </article>`;
                    }).join("") : '<p class="task-meta">No tasks in this state.</p>'}
                </section>`;
            }).join("")}</div>`;
        const filter = document.getElementById("kanbanProjectFilter");
        if (filter) filter.value = filterProject || "";
    };
    const renderWorkflowMaps = () => {
        workspace.innerHTML = workflows.length ? workflows.map(workflow => `
            <article class="wf-task">
                <div class="wf-task-top"><div><h2>${escapeHtml(workflow.objective)}</h2>
                    <span class="task-meta">${escapeHtml(workflow.id)} · ${workflow.task_counts.total} tasks · ${workflow.progress}%</span></div>
                    <span class="badge wf-state-${escapeHtml(workflow.status)}">${escapeHtml(workflow.status)}</span></div>
                <div class="workflow-timeline wf-gap">${(workflow.plan?.tasks || []).map((task, index) => `
                    <div class="workflow-step"><span class="workflow-step-marker">${index + 1}</span>
                        <div class="workflow-step-body"><strong>${escapeHtml(task.title)}</strong>
                            <p>${escapeHtml(task.assigned_to)} · ${escapeHtml(task.key)} · ${task.estimated_tokens} estimated tokens</p>
                            <p>${task.dependencies?.length ? `Depends on: ${task.dependencies.map(escapeHtml).join(", ")}` : "No dependencies"}${task.tool ? ` · ${escapeHtml(task.tool)} tool` : ""}</p>
                        </div></div>`).join("")}</div>
                <button type="button" class="wf-secondary" data-workflow-review="${escapeHtml(workflow.id)}">Open workflow controls</button>
            </article>`).join("") : '<p class="task-meta">No workflows have been created.</p>';
    };
    const renderTab = () => {
        document.querySelectorAll("[data-project-tab]").forEach(button => {
            const active = button.dataset.projectTab === activeTab;
            button.classList.toggle("active", active);
            button.setAttribute("aria-selected", String(active));
        });
        if (activeTab === "kanban") renderKanban("");
        else if (activeTab === "workflows") renderWorkflowMaps();
        else renderProjectsList();
    };
    try {
        const [projectData, taskData, workflowData] = await Promise.all([
            api("/projects", { signal }), api("/tasks", { signal }), api("/workflows", { signal }),
        ]);
        if (signal.aborted || !workspace.isConnected) return;
        projects = projectData.projects || [];
        tasks = taskData.tasks || [];
        workflows = workflowData.workflows || [];
        selectedProject = projects[0]?.id || "";
        renderTab();
        main.querySelectorAll("[data-project-tab]").forEach(button => button.addEventListener("click", () => {
            activeTab = button.dataset.projectTab;
            renderTab();
        }));
        workspace.addEventListener("click", async event => {
            const open = event.target.closest("[data-project-open]");
            const kanban = event.target.closest("[data-project-kanban]");
            const action = event.target.closest("[data-kanban-action]");
            const approval = event.target.closest("[data-kanban-approval]");
            const workflow = event.target.closest("[data-workflow-review]");
            if (open) { selectedProject = open.dataset.projectOpen; renderProjectsList(); return; }
            if (kanban) { activeTab = "kanban"; renderTab(); document.getElementById("kanbanProjectFilter").value = kanban.dataset.projectKanban; renderKanban(kanban.dataset.projectKanban); return; }
            if (event.target.closest("[data-project-customer]")) { openNavigation("Customer Workspace"); return; }
            if (workflow) { window.nexOpenWorkflowId = workflow.dataset.workflowReview; openNavigation("Workforce"); return; }
            if (approval) { openNavigation("Approvals"); return; }
            if (action) {
                const card = action.closest("[data-kanban-task]");
                const id = card?.dataset.kanbanTask;
                if (!id) return;
                action.disabled = true;
                try {
                    if (action.dataset.kanbanAction === "execute") {
                        await api(`/tasks/${encodeURIComponent(id)}/execute`, { method: "POST" });
                    } else {
                        await api(`/tasks/${encodeURIComponent(id)}/${action.dataset.kanbanAction}`, { method: "POST" });
                    }
                    const taskData = await api("/tasks", { signal });
                    tasks = taskData.tasks || [];
                    renderKanban(document.getElementById("kanbanProjectFilter")?.value || "");
                    say(`Task ${id} updated.`);
                } catch (error) {
                    say(error.message || "Task control failed.");
                    action.disabled = false;
                }
            }
        });
        workspace.addEventListener("change", event => {
            if (event.target.id === "kanbanProjectFilter") renderKanban(event.target.value);
        });
    } catch (error) {
        if (error.name !== "AbortError" && workspace.isConnected) {
            workspace.textContent = error.message || "Projects are unavailable.";
        }
    }
}

async function renderApprovals() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    approvalsPageController?.abort();
    const controller = approvalsPageController = new AbortController();
    const { signal } = controller;
    main.innerHTML = `
        <header class="topbar"><div><div class="eyebrow">Decisions</div><h1>Approval center</h1>
            <p class="subtitle">Review exact workflow plans, typed tool requests, and local-device actions before they proceed.</p></div></header>
        <section class="stats wf-stats" id="approvalSummary"></section>
        <section class="card"><div class="card-header"><div><h2>Items requiring your attention</h2>
            <span class="task-meta">Approving an item authorizes only the server-recorded request shown below.</span></div>
            <button class="wf-secondary" id="approvalRefresh">Refresh</button></div>
            <p class="model-message" id="approvalMessage" role="status" aria-live="polite"></p>
            <div id="approvalWorkspace" aria-live="polite">Loading approval queue…</div></section>
        <section class="card wf-gap" id="approvalRules" hidden></section>`;
    const holder = document.getElementById("approvalWorkspace");
    const count = document.getElementById("approvalSummary");
    const ruleHolder = document.getElementById("approvalRules");
    const load = async () => {
        holder.textContent = "Loading approval queue…";
        try {
            const [approvalData, commandData, ruleData] = await Promise.all([
                api("/workforce/approvals", { signal }),
                api("/computer/agent/commands", { signal }),
                api("/computer/rules", { signal }),
            ]);
            if (signal.aborted || !holder.isConnected) return;
            ruleHolder.innerHTML = renderComputerRules(ruleData.rules || []);
            ruleHolder.hidden = !ruleHolder.innerHTML;
            const approvals = approvalData.approvals || [];
            const commands = (commandData.commands || []).filter(command =>
                ["awaiting_approval", "approved", "dispatched", "acknowledged", "executing"].includes(command.state));
            count.innerHTML = `<div class="card"><div class="stat-label">Plans to review</div><div class="stat-value">${approvals.filter(item => item.kind === "plan").length}</div></div>
                <div class="card"><div class="stat-label">Tool requests</div><div class="stat-value">${approvals.filter(item => item.kind === "tool").length}</div></div>
                <div class="card"><div class="stat-label">App changes</div><div class="stat-value">${approvals.filter(item => item.kind === "app").length}</div></div>
                <div class="card"><div class="stat-label">Computer steps</div><div class="stat-value">${approvals.filter(item => item.kind === "computer_steps").length}</div></div>
                <div class="card"><div class="stat-label">Local actions</div><div class="stat-value">${commands.length}</div></div>`;
            const rows = [
                ...approvals.map(item => ({ ...item, source: "workflow" })),
                ...commands.map(item => ({ ...item, source: "computer", kind: "computer" })),
            ];
            holder.innerHTML = rows.length ? rows.map(item => {
                if (item.source === "workflow" && item.kind === "plan") {
                    return `<article class="wf-task"><div class="wf-task-top"><div><h3>${escapeHtml(item.objective)}</h3>
                        <span class="task-meta">${escapeHtml(item.id)} · updated ${escapeHtml(item.updated_at)}</span></div>
                        <span class="badge">Plan review</span></div>
                        <p class="task-meta">Execution remains paused until you inspect and approve the exact plan.</p>
                        <button class="wf-secondary" type="button" data-approval-plan="${escapeHtml(item.id)}">Review plan</button></article>`;
                }
                if (item.kind === "app") {
                    return `<article class="wf-task"><div class="wf-task-top"><div><h3>${escapeHtml(item.app)} · ${escapeHtml(item.tool)}</h3>
                        <span class="task-meta">${escapeHtml(item.host)} · asked by ${escapeHtml(item.agent)} · ${escapeHtml(item.workflow_id)}
                            · until ${escapeHtml(new Date(item.expires_at * 1000).toLocaleString())}</span></div>
                        <span class="badge">App change</span></div>
                        <p class="task-meta">Nothing was sent yet. Approving sends exactly this to the app, once.</p>
                        <pre class="computer-result">${escapeHtml(JSON.stringify(item.arguments, null, 2))}</pre>
                        <div class="wf-buttons"><button type="button" data-approval-app="approve" data-approval-id="${escapeHtml(item.id)}"
                            data-approval-digest="${escapeHtml(item.digest)}">Approve and send</button>
                        <button type="button" class="wf-secondary danger" data-approval-app="reject" data-approval-id="${escapeHtml(item.id)}"
                            data-approval-digest="${escapeHtml(item.digest)}">Reject</button></div></article>`;
                }
                if (item.kind === "computer_steps") return renderComputerSteps(item);
                if (item.source === "workflow") {
                    return `<article class="wf-task"><div class="wf-task-top"><div><h3>${escapeHtml(item.title)}</h3>
                        <span class="task-meta">${escapeHtml(item.id)} · ${escapeHtml(item.project_id || "Workspace")}</span></div>
                        <span class="badge">Tool approval</span></div>
                        <p class="task-meta">Requested tool: ${escapeHtml(item.tool || "typed tool request")}</p>
                        <details><summary>Inspect exact request parameters</summary><pre class="computer-result">${escapeHtml(JSON.stringify(item.arguments || {}, null, 2))}</pre></details>
                        <div class="wf-buttons"><button type="button" data-approval-task="approve" data-approval-id="${escapeHtml(item.id)}">Approve exact request</button>
                        <button type="button" class="wf-secondary danger" data-approval-task="reject" data-approval-id="${escapeHtml(item.id)}">Reject request</button></div></article>`;
                }
                const canApprove = item.state === "awaiting_approval";
                return `<article class="wf-task"><div class="wf-task-top"><div><h3>${escapeHtml(item.action)}</h3>
                    <span class="task-meta">${escapeHtml(item.device_name || item.device_record_id)} · ${escapeHtml(item.id)} · ${escapeHtml(item.state)}</span></div>
                    <span class="badge">Local Agent action</span></div>
                    <p class="task-meta">The action runs on your paired device. Inspect its exact parameters before approving.</p>
                    <details><summary>Inspect exact local action</summary><pre class="computer-result">${escapeHtml(JSON.stringify({
                        parameters: item.parameters, required_permissions: item.required_permissions,
                        workflow_id: item.workflow_id, task_id: item.task_id,
                    }, null, 2))}</pre></details>
                    ${canApprove ? `<button type="button" data-approval-computer="approve" data-approval-id="${escapeHtml(item.id)}"
                        data-approval-action="${escapeHtml(item.action)}" data-approval-parameters="${escapeHtml(JSON.stringify(item.parameters || {}))}">Approve and dispatch exact action</button>`
                        : '<p class="task-meta">This action has already been approved; check Devices for its latest execution state.</p>'}
                    ${["awaiting_approval", "approved", "dispatched", "acknowledged", "executing"].includes(item.state)
                        ? `<button type="button" class="wf-secondary danger" data-approval-computer="cancel" data-approval-id="${escapeHtml(item.id)}">Deny / cancel</button>` : ""}
                </article>`;
            }).join("") : '<p class="task-meta">No plans or sensitive actions are waiting for approval.</p>';
        } catch (error) {
            if (!signal.aborted) holder.textContent = error.message || "Approvals are unavailable.";
        }
    };
    document.getElementById("approvalRefresh").addEventListener("click", load);
    ruleHolder.addEventListener("click", async event => {
        const button = event.target.closest("[data-rule-delete]");
        if (!button) return;
        button.disabled = true;
        let text = "Rule deleted. You will be asked again.";
        try { await api(`/computer/rules/${encodeURIComponent(button.dataset.ruleDelete)}`, { method: "DELETE" }); }
        catch (error) { text = error.message || "The rule could not be deleted."; }
        if (signal.aborted) return;
        await load();
        document.getElementById("approvalMessage").textContent = text;
    });
    holder.addEventListener("click", async event => {
        const plan = event.target.closest("[data-approval-plan]");
        const task = event.target.closest("[data-approval-task]");
        const computer = event.target.closest("[data-approval-computer]");
        const change = event.target.closest("[data-approval-app]");
        const decided = event.target.closest("[data-steps-decision]") && await decideComputerSteps(event);
        if (decided) {
            if (signal.aborted) return;
            await load();
            document.getElementById("approvalMessage").textContent = decided;
            return;
        }
        if (change) {
            const message = document.getElementById("approvalMessage");
            const article = change.closest("article");
            article.querySelectorAll("button").forEach(button => { button.disabled = true; });
            message.textContent = change.dataset.approvalApp === "approve" ? "Sending to the app…" : "Rejecting…";
            let text;
            try {
                const done = await api(`/connections/actions/${encodeURIComponent(change.dataset.approvalId)}/${change.dataset.approvalApp}`, {
                    method: "POST", body: { digest: change.dataset.approvalDigest },
                });
                text = done.status === "rejected" ? "Rejected. Nothing was sent."
                    : done.status === "completed" ? `Done. The app answered: ${done.result}`
                        : done.status === "unknown" ? `It is not known whether the app did this. ${done.result}`
                            : done.status === "pending" ? `Not sent, still waiting. ${done.result}` : `The app did not do it. ${done.result}`;
            } catch (error) { text = error.message; }
            if (signal.aborted) return;
            await load();
            message.textContent = text.slice(0, 1500);
            return;
        }
        if (plan) {
            window.nexOpenWorkflowId = plan.dataset.approvalPlan;
            openNavigation("Workforce");
            return;
        }
        if (task) {
            const taskId = task.dataset.approvalId;
            const decision = task.dataset.approvalTask;
            if (!window.confirm(`${decision === "approve" ? "Approve" : "Reject"} this exact tool request for task ${taskId}?`)) return;
            task.disabled = true;
            try {
                await api(`/tasks/${encodeURIComponent(taskId)}/${decision}`, { method: "POST" });
                await load();
            } catch (error) { task.disabled = false; window.alert(error.message); }
            return;
        }
        if (computer) {
            const id = computer.dataset.approvalId;
            const action = computer.dataset.approvalComputer;
            const message = action === "approve"
                ? `Approve and dispatch ${computer.dataset.approvalAction} with these exact parameters?\n\n${JSON.stringify(JSON.parse(computer.dataset.approvalParameters || "{}"), null, 2)}`
                : "Deny or cancel this exact local action?";
            if (!window.confirm(message)) return;
            computer.disabled = true;
            try {
                await api(`/computer/agent/commands/${encodeURIComponent(id)}/${action}`, { method: "POST" });
                await load();
            } catch (error) { computer.disabled = false; window.alert(error.message); }
        }
    });
    await load();
}

async function renderDeliverables() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    deliverablesPageController?.abort();
    const controller = deliverablesPageController = new AbortController();
    const { signal } = controller;
    main.innerHTML = `
        <header class="topbar"><div><div class="eyebrow">Published work</div><h1>Deliverables</h1>
            <p class="subtitle">Reviewed artifacts created by your saved workflows, with integrity metadata and authenticated downloads.</p></div></header>
        <section class="card"><div id="deliverablesWorkspace" aria-live="polite">Loading saved workflow artifacts…</div></section>
        <dialog id="deliverablePreviewDialog" class="workspace-dialog" aria-labelledby="deliverablePreviewTitle">
            <form method="dialog" class="dialog-close-row"><button class="icon-button" aria-label="Close preview">×</button></form>
            <h2 id="deliverablePreviewTitle">Deliverable preview</h2><pre id="deliverablePreview" class="deliverable-preview"></pre>
            <div class="wf-buttons"><button type="button" id="deliverableSave">Download</button></div>
        </dialog>`;
    const holder = document.getElementById("deliverablesWorkspace");
    try {
        const { workflows = [] } = await api("/workflows", { signal });
        if (signal.aborted || !holder.isConnected) return;
        const results = await Promise.allSettled(workflows.slice(0, 30).map(async workflow => ({
            workflow,
            response: await api(`/workflows/${encodeURIComponent(workflow.id)}/deliverables`, { signal }),
        })));
        if (signal.aborted || !holder.isConnected) return;
        const entries = results.filter(result => result.status === "fulfilled")
            .flatMap(result => (result.value.response.deliverables || []).map(deliverable => ({
                workflow: result.value.workflow, deliverable,
            })));
        holder.innerHTML = entries.length ? entries.map(({ workflow, deliverable }) => `
            <article class="deliverable-row"><div><strong>${escapeHtml(deliverable.name || deliverable.format)}</strong>
                <div class="task-meta">${escapeHtml(workflow.objective)}</div>
                <div class="task-meta">${escapeHtml(deliverable.format)} · ${Number(deliverable.size)} bytes ·
                    ${deliverable.accepted ? "Reviewer accepted" : "Review pending"} · SHA-256 ${escapeHtml(deliverable.sha256)}</div>
                <div class="task-meta">${escapeHtml(deliverable.created_at)} · ${escapeHtml(workflow.id)}</div></div>
                <div class="wf-buttons"><button type="button" data-deliverable-preview="${escapeHtml(deliverable.download)}"
                    data-deliverable-name="${escapeHtml(deliverable.name || deliverable.format)}"
                    data-deliverable-type="${escapeHtml(deliverable.content_type || "")}">Preview / download</button>
                    ${deliverable.accepted ? employeeScores.buttons(deliverable.task_id, deliverable.good) : ""}</div>
            </article>`).join("") : '<p class="task-meta">No deliverables have been published by your workflows yet.</p>';
    } catch (error) {
        if (!signal.aborted) holder.textContent = error.message || "Deliverables are unavailable.";
    }
    const save = (blob, name) => {
        const url = URL.createObjectURL(blob);
        const anchor = document.createElement("a");
        anchor.href = url;
        anchor.download = name;
        anchor.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
    holder.addEventListener("click", async event => {
        const button = event.target.closest("[data-deliverable-preview]");
        if (!button) return;
        button.disabled = true;
        try {
            const blob = await customerSession.download(button.dataset.deliverablePreview);
            const safeName = button.dataset.deliverableName || "deliverable";
            const contentType = button.dataset.deliverableType;
            if (contentType.startsWith("text/") || contentType === "application/json") {
                const preview = document.getElementById("deliverablePreview");
                const dialog = document.getElementById("deliverablePreviewDialog");
                document.getElementById("deliverablePreviewTitle").textContent = safeName;
                // Always text: generated HTML must never run inside the signed-in app.
                preview.textContent = (await blob.text()).slice(0, 64000);
                document.getElementById("deliverableSave").onclick = () => save(blob, safeName);
                dialog.showModal();
            } else {
                save(blob, safeName);
            }
        } catch (error) {
            window.alert(error.message || "Download failed.");
        } finally {
            if (button.isConnected) button.disabled = false;
        }
    });
}
