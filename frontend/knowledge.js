/* Session-authenticated knowledge and memory dashboard. */
let knowledgeDashboardTimer = null;
async function renderKnowledgeDashboard(startSection = "documents") {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    if (knowledgeDashboardTimer) clearInterval(knowledgeDashboardTimer);
    let pendingSearchQuery = window.nexKnowledgeSearchQuery || "";
    let pendingAgentFilter = window.nexMemoryAgentFilter || "";
    if (pendingSearchQuery) startSection = "search";
    if (pendingAgentFilter) startSection = "memories";
    delete window.nexKnowledgeSearchQuery;
    delete window.nexMemoryAgentFilter;
    let timer;
    let bases = [];
    let projects = [];
    let agents = [];
    let selectedBase = "";
    let usage = {};
    let settings = {};
    let section = startSection;
    const current = () => main.querySelector("#knowledgeWorkspace")?.isConnected
        && customerSession.active();
    const say = (id, text) => {
        const element = document.getElementById(id);
        if (element?.isConnected) element.textContent = text;
    };
    const esc = value => escapeHtml(value ?? "");
    const fail = error => error.status === 401 ? "" : (error.message || "Request failed.");

    main.innerHTML = `
        <header class="topbar"><div><h1>Knowledge &amp; Memory</h1>
            <div class="subtitle">Tenant-owned documents, project context and agent experience.</div></div>
            <div class="status"><span class="dot online"></span><span>Session protected</span></div>
        </header>
        <section class="stats wf-stats" id="knowledgeStats"></section>
        <section class="card">
            <div class="km-tabs" role="tablist">
                <button type="button" data-km-tab="documents">Knowledge bases</button>
                <button type="button" data-km-tab="search">Search &amp; citations</button>
                <button type="button" data-km-tab="memories">Agent memory</button>
                <button type="button" data-km-tab="settings">Retention &amp; privacy</button>
            </div>
            <div id="knowledgeWorkspace" aria-live="polite">Loading workspace…</div>
        </section>
        <p id="knowledgeMessage" class="wf-message" role="status" aria-live="polite"></p>`;

    const renderStats = () => {
        const target = document.getElementById("knowledgeStats");
        if (!target?.isConnected) return;
        const values = [
            ["Knowledge bases", usage.bases ?? 0],
            ["Documents indexed", usage.indexed ?? 0],
            ["Processing / failed", `${usage.processing ?? 0} / ${usage.failed ?? 0}`],
            ["Memory records", usage.memories ?? 0],
            ["Chunks / embeddings", `${usage.chunks ?? 0} / ${usage.embeddings ?? 0}`],
            ["Stored files", `${((usage.bytes ?? 0) / 1048576).toFixed(2)} MiB`]
        ];
        target.innerHTML = values.map(([label, value]) => `
            <div class="card"><div class="stat-label">${esc(label)}</div>
                <div class="stat-value">${esc(value)}</div></div>`).join("");
    };

    const loadData = async (background = false) => {
        const options = background ? { background: true } : {};
        const [baseData, projectData, workforce, usageData, settingData] = await Promise.all([
            api("/knowledge/bases", options), api("/projects", options),
            api("/workforce/status", options), api("/knowledge/usage", options),
            api("/knowledge/settings", options)
        ]);
        if (!baseData || !projectData || !workforce || !usageData || !settingData) return false;
        bases = baseData.bases || [];
        projects = projectData.projects || [];
        agents = workforce.agents || [];
        usage = usageData.usage || {};
        settings = settingData.settings || {};
        if (!bases.some(base => base.id === selectedBase)) selectedBase = bases[0]?.id || "";
        renderStats();
        return true;
    };

    const projectOptions = (selected = "", empty = "No project") =>
        `<option value="">${esc(empty)}</option>` + projects.map(project =>
            `<option value="${esc(project.id)}" ${project.id === selected ? "selected" : ""}>${esc(project.name)}</option>`
        ).join("");
    const agentOptions = (selected = "") =>
        '<option value="">All agents</option>' + agents.map(agent =>
            `<option value="${esc(agent.name)}" ${agent.name === selected ? "selected" : ""}>${esc(agent.name)}</option>`
        ).join("");
    const baseOptions = (selected = "") =>
        bases.map(base => `<option value="${esc(base.id)}" ${base.id === selected ? "selected" : ""}>
            ${esc(base.name)} · ${esc(base.visibility)}</option>`).join("");

    const loadDocuments = async (background = false) => {
        if (!selectedBase || !current()) return;
        try {
            const response = await api(`/knowledge/bases/${encodeURIComponent(selectedBase)}/documents`,
                background ? { background: true } : {});
            if (!response || !current()) return;
            const target = document.getElementById("kmDocumentList");
            if (!target) return;
            target.innerHTML = response.documents.length ? response.documents.map(doc => `
                <article class="km-item">
                    <div class="km-item-head"><div><b>${esc(doc.name)}</b>
                        <div class="task-meta">${esc(doc.source_type)} · v${doc.current_version} ·
                            ${esc(doc.media_type || "unknown")} · ${doc.extracted_chars || 0} extracted chars</div>
                        ${doc.source_uri ? `<div class="task-meta">${esc(doc.source_uri)}</div>` : ""}
                    </div><span class="badge">${esc(doc.status)} · embeddings ${esc(doc.embedding_state)}</span></div>
                    <div class="km-progress"><progress value="${Number(doc.progress) || 0}" max="100"></progress>
                        <span>${Number(doc.progress) || 0}%</span></div>
                    ${doc.metadata_json ? `<div class="task-meta">Metadata: ${esc(doc.metadata_json)}</div>` : ""}
                    ${doc.error_code || doc.last_error ? `<p class="km-error">Processing issue: ${esc(doc.error_code || doc.last_error)}</p>` : ""}
                    <div class="km-actions">
                        ${["queued", "processing"].includes(doc.status) ? `<button class="wf-secondary" data-km-cancel="${esc(doc.id)}">Cancel</button>` : ""}
                        ${["failed", "cancelled"].includes(doc.status) ? `<button class="wf-secondary" data-km-retry="${esc(doc.id)}">Retry</button>` : ""}
                        ${doc.status === "indexed" ? `<button class="wf-secondary" data-km-reindex="${esc(doc.id)}">Reindex</button>` : ""}
                        <button class="wf-secondary danger" data-km-delete-doc="${esc(doc.id)}">Delete document</button>
                    </div>
                </article>`).join("") : '<p class="task-meta">No documents in this knowledge base.</p>';
        } catch (error) {
            say("knowledgeMessage", fail(error));
        }
    };

    const renderDocuments = () => {
        const base = bases.find(item => item.id === selectedBase);
        document.getElementById("knowledgeWorkspace").innerHTML = `
            <div class="km-grid">
                <section class="km-panel"><h2>Create a knowledge base</h2>
                    <form id="kmCreateBase" class="wf-form">
                        <label>Name<input name="name" maxlength="100" required></label>
                        <label>Description<textarea name="description" maxlength="1000" rows="2"></textarea></label>
                        <label>Project scope<select name="project_id">${projectOptions()}</select></label>
                        <label>Access<select name="visibility">
                            <option value="private">Private to owner</option>
                            <option value="project">Project workforce</option>
                            <option value="shared">Shared workforce (approved)</option>
                        </select></label>
                        <label>Agent restriction<select name="agent_name">${agentOptions()}</select></label>
                        <label>Retention (days)<input name="retention_days" type="number" min="1" max="3650" value="${settings.document_retention_days || 365}"></label>
                        <label class="wf-check"><input name="external_provider_allowed" type="checkbox">
                            Allow external embedding / model providers for this base</label>
                        <button>Create knowledge base</button>
                    </form>
                </section>
                <section class="km-panel"><h2>Document library</h2>
                    <label>Knowledge base<select id="kmBaseSelect">${baseOptions(selectedBase)}</select></label>
                    ${base ? `<form id="kmBaseSettings" class="wf-form">
                        <label>Base name<input name="name" maxlength="100" value="${esc(base.name)}" required></label>
                        <label>Description<textarea name="description" maxlength="1000" rows="2">${esc(base.description)}</textarea></label>
                        <label>Project scope<select name="project_id">${projectOptions(base.project_id)}</select></label>
                        <label>Access<select name="visibility">
                            <option value="private" ${base.visibility === "private" ? "selected" : ""}>Private to owner</option>
                            <option value="project" ${base.visibility === "project" ? "selected" : ""}>Project workforce</option>
                            <option value="shared" ${base.visibility === "shared" ? "selected" : ""}>Shared workforce (approved)</option>
                        </select></label>
                        <label>Agent restriction<select name="agent_name">${agentOptions(base.agent_name || "")}</select></label>
                        <label>Retention (days)<input name="retention_days" type="number" min="1" max="3650" value="${base.retention_days}"></label>
                        <label class="wf-check"><input name="external_provider_allowed" type="checkbox"
                            ${base.external_provider_allowed ? "checked" : ""}>
                            Explicitly allow external providers to receive this base's content</label>
                        <div class="km-actions"><button>Save base settings</button>
                            <button class="wf-secondary danger" type="button" data-km-delete-base="${esc(base.id)}">Delete base</button></div>
                    </form>
                    <h3>Upload a document (PDF, DOCX, text, Markdown, CSV, JSON or source code)</h3>
                    <form id="kmUpload" class="wf-form">
                        <input name="file" type="file" accept=".pdf,.docx,.txt,.md,.markdown,.csv,.json,.py,.js,.ts,.html,.css,.java,.go,.rs,.sql,.xml,.yaml,.yml,.toml">
                        <button>Upload and index</button>
                    </form>
                    <h3>Index a public website</h3>
                    <form id="kmWebsite" class="wf-form">
                        <label>Page name<input name="name" maxlength="150" required placeholder="Documentation page"></label>
                        <label>Public HTTP/HTTPS URL<input name="url" type="url" maxlength="2048" required></label>
                        <button>Queue website ingestion</button>
                    </form>` : '<p class="task-meta">Create or select a knowledge base to manage documents.</p>'}
                    <div id="kmDocumentList" class="km-list"></div>
                </section>
            </div>`;
        document.querySelector('[data-km-tab="documents"]').classList.add("active");
        document.getElementById("kmBaseSelect").addEventListener("change", event => {
            selectedBase = event.target.value;
            renderDocuments();
        });
        document.getElementById("kmCreateBase").addEventListener("submit", async event => {
            event.preventDefault();
            const formElement = event.currentTarget;
            const form = new FormData(formElement);
            const project = form.get("project_id");
            if (form.has("external_provider_allowed")
                && !window.confirm("Confirm that this knowledge base may be sent to external embedding/model providers?")) return;
            try {
                const response = await api("/knowledge/bases", { method: "POST", body: {
                    name: form.get("name"), description: form.get("description"),
                    project_id: project || null, visibility: form.get("visibility"),
                    agent_name: form.get("agent_name") || null,
                    retention_days: Number(form.get("retention_days")),
                    external_provider_allowed: form.has("external_provider_allowed"),
                    confirm_external_sharing: form.has("external_provider_allowed")
                }});
                selectedBase = response.id;
                say("knowledgeMessage", "Knowledge base created.");
                await loadData();
                renderDocuments();
                await loadDocuments();
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        document.getElementById("kmBaseSettings")?.addEventListener("submit", async event => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            const previouslyAllowed = bases.find(item => item.id === selectedBase)?.external_provider_allowed;
            if (form.has("external_provider_allowed") && !previouslyAllowed
                && !window.confirm("Confirm that this knowledge base may be sent to external embedding/model providers?")) return;
            try {
                await api(`/knowledge/bases/${encodeURIComponent(selectedBase)}`, { method: "PUT", body: {
                    name: form.get("name"), description: form.get("description"),
                    project_id: form.get("project_id") || null, visibility: form.get("visibility"),
                    agent_name: form.get("agent_name") || null,
                    retention_days: Number(form.get("retention_days")),
                    external_provider_allowed: form.has("external_provider_allowed"),
                    confirm_external_sharing: form.has("external_provider_allowed") && !previouslyAllowed
                }});
                say("knowledgeMessage", "Knowledge base settings saved.");
                await loadData();
                renderDocuments();
                await loadDocuments();
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        document.getElementById("kmUpload")?.addEventListener("submit", async event => {
            event.preventDefault();
            const formElement = event.currentTarget;
            const file = new FormData(formElement).get("file");
            if (!(file instanceof File) || !file.size) return say("knowledgeMessage", "Choose a file first.");
            if (file.size > 1048576) return say("knowledgeMessage", "Files are limited to 1 MiB.");
            try {
                const bytes = new Uint8Array(await file.arrayBuffer());
                let binary = "";
                for (let offset = 0; offset < bytes.length; offset += 32768) {
                    binary += String.fromCharCode(...bytes.subarray(offset, offset + 32768));
                }
                const result = await api(`/knowledge/bases/${encodeURIComponent(selectedBase)}/documents`, {
                    method: "POST", body: { name: file.name, content_base64: btoa(binary) }
                });
                say("knowledgeMessage", result.duplicate
                    ? "Duplicate document detected; existing index retained."
                    : "Document queued for safe background indexing.");
                formElement.reset();
                await loadData();
                await loadDocuments();
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        document.getElementById("kmWebsite")?.addEventListener("submit", async event => {
            event.preventDefault();
            const formElement = event.currentTarget;
            const form = new FormData(formElement);
            try {
                const response = await api(`/knowledge/bases/${encodeURIComponent(selectedBase)}/websites`, {
                    method: "POST", body: { name: form.get("name"), url: form.get("url") }
                });
                say("knowledgeMessage", response.duplicate
                    ? "Website is already registered in this base."
                    : "Website queued. Only public pages will be fetched.");
                formElement.reset();
                await loadData();
                await loadDocuments();
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        document.getElementById("kmDocumentList").addEventListener("click", async event => {
            const button = event.target.closest("button[data-km-delete-doc],button[data-km-cancel],button[data-km-retry],button[data-km-reindex]");
            if (!button) return;
            const id = button.dataset.kmDeleteDoc || button.dataset.kmCancel
                || button.dataset.kmRetry || button.dataset.kmReindex;
            try {
                if (button.dataset.kmDeleteDoc) {
                    if (!window.confirm("Delete this document, its versions, chunks, embeddings and citations?")) return;
                    await api(`/knowledge/documents/${encodeURIComponent(id)}`, { method: "DELETE" });
                    say("knowledgeMessage", "Document and associated indexes deleted.");
                } else if (button.dataset.kmCancel) {
                    await api(`/knowledge/documents/${encodeURIComponent(id)}/cancel`, { method: "POST", body: {} });
                    say("knowledgeMessage", "Document processing cancelled.");
                } else {
                    await api(`/knowledge/documents/${encodeURIComponent(id)}/${button.dataset.kmRetry ? "retry" : "reindex"}`,
                        { method: "POST", body: {} });
                    say("knowledgeMessage", "Indexing job queued.");
                }
                await loadData();
                await loadDocuments();
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        document.querySelector('[data-km-delete-base]')?.addEventListener("click", async event => {
            if (!window.confirm("Delete this base and all its documents, versions, chunks, embeddings and citations?")) return;
            try {
                await api(`/knowledge/bases/${encodeURIComponent(event.currentTarget.dataset.kmDeleteBase)}`,
                    { method: "DELETE" });
                selectedBase = "";
                await loadData();
                renderDocuments();
                say("knowledgeMessage", "Knowledge base and associated data deleted.");
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        loadDocuments();
    };

    const renderSearch = () => {
        document.getElementById("knowledgeWorkspace").innerHTML = `
            <section class="km-panel"><h2>Search authorized knowledge</h2>
                <form id="kmSearch" class="wf-form">
                    <label>Search query<textarea name="query" maxlength="8000" rows="3" required>${esc(pendingSearchQuery)}</textarea></label>
                    <div class="wf-form-grid">
                        <label>Knowledge base<select name="base_id"><option value="">All your bases</option>${baseOptions()}</select></label>
                        <label>Project filter<select name="project_id">${projectOptions()}</select></label>
                        <label>Agent context<select name="agent">${agentOptions()}</select></label>
                        <label>Top results<input name="top_k" type="number" min="1" max="20" value="8"></label>
                    </div>
                    <button>Search documents and memory</button>
                </form>
                <p class="task-meta" id="kmSearchMode"></p><div id="kmSearchResults" class="km-list"></div>
            </section>
            <section class="km-panel"><h2>Resolve citations for a task</h2>
                <form id="kmCitationForm" class="km-inline">
                    <label>Task ID<input name="task_id" required placeholder="TASK-…"></label>
                    <button>Load source citations</button>
                </form><div id="kmCitationResults" class="km-list"></div>
            </section>`;
        document.querySelector('[data-km-tab="search"]').classList.add("active");
        document.getElementById("kmSearch").addEventListener("submit", async event => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            try {
                const result = await api("/knowledge/search", { method: "POST", body: {
                    query: form.get("query"), base_id: form.get("base_id") || null,
                    project_id: form.get("project_id") || null, agent: form.get("agent") || null,
                    top_k: Number(form.get("top_k")), context_tokens: 1800
                }});
                document.getElementById("kmSearchMode").textContent =
                    `Retrieval mode: ${result.mode}. Sources are owner-scoped and cited from indexed document versions.`;
                const rows = [
                    ...(result.sources || []).map(source => ({ ...source, kind: "document" })),
                    ...(result.memories || []).map(memory => ({ ...memory, kind: `memory · ${memory.memory_type}` }))
                ];
                document.getElementById("kmSearchResults").innerHTML = rows.length ? rows.map(row => `
                    <article class="km-item"><div class="km-item-head"><b>${esc(row.citation_key || row.kind)} · ${esc(row.name || row.provenance)}</b>
                        <span class="badge">${esc(row.score ?? row.kind)}</span></div>
                        <div class="task-meta">${esc(row.base_name || row.project_id || "Tenant memory")} ·
                            ${esc(row.source_uri || row.document_id || row.source_task_id || "")}</div>
                        <p class="km-excerpt">${esc(row.excerpt || "")}</p>
                    </article>`).join("") : '<p class="task-meta">No authorized matching evidence was found.</p>';
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        document.getElementById("kmCitationForm").addEventListener("submit", async event => {
            event.preventDefault();
            const taskId = new FormData(event.currentTarget).get("task_id").trim();
            try {
                const response = await api(`/knowledge/tasks/${encodeURIComponent(taskId)}/citations`);
                document.getElementById("kmCitationResults").innerHTML = response.citations.length
                    ? response.citations.map(item => `<article class="km-item">
                        <b>[${esc(item.citation_key)}] ${esc(item.name)} · v${item.version} · chunk ${item.chunk_index}</b>
                        <p class="km-excerpt">${esc(item.excerpt)}</p></article>`).join("")
                    : '<p class="task-meta">No document citations were recorded for this task.</p>';
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        if (pendingSearchQuery) {
            pendingSearchQuery = "";
            document.getElementById("kmSearch").requestSubmit();
        }
    };

    const renderMemories = async () => {
        document.getElementById("knowledgeWorkspace").innerHTML = `
            <div class="km-grid">
                <section class="km-panel"><h2>Add customer-approved memory</h2>
                    <form id="kmMemoryCreate" class="wf-form">
                        <label>Memory<textarea name="content" maxlength="16000" rows="5" required></textarea></label>
                        <label>Type<select name="memory_type">
                            <option value="preference">Approved preference</option>
                            <option value="customer_correction">Customer correction</option>
                            <option value="conversation">Conversation context</option>
                            <option value="note">Note</option>
                        </select></label>
                        <label>Project scope<select name="project_id">${projectOptions()}</select></label>
                        <label>Agent scope<select name="agent">${agentOptions()}</select></label>
                        <label>Access<select name="visibility"><option value="private">Private</option>
                            <option value="project">Project workforce (requires project)</option></select></label>
                        <label>Retention<select name="retention_policy">
                            <option value="30d">30 days</option><option value="90d">90 days</option>
                            <option value="365d" selected>365 days</option><option value="permanent">Permanent</option>
                        </select></label>
                        <label class="wf-check"><input type="checkbox" name="external_allowed">
                            Allow this memory to be sent to configured external model providers</label>
                        <button>Save memory</button>
                    </form>
                </section>
                <section class="km-panel"><h2>Agent and project memory</h2>
                    <div class="wf-form-grid"><label>Filter agent<select id="kmMemoryAgent">${agentOptions()}</select></label>
                    <label>Filter project<select id="kmMemoryProject">${projectOptions()}</select></label></div>
                    <div id="kmMemoryList" class="km-list">Loading memory…</div>
                </section>
            </div>`;
        document.querySelector('[data-km-tab="memories"]').classList.add("active");
        const list = document.getElementById("kmMemoryList");
        let memories = [];
        const agentFilter = document.getElementById("kmMemoryAgent");
        if (pendingAgentFilter && [...agentFilter.options].some(option => option.value === pendingAgentFilter)) {
            agentFilter.value = pendingAgentFilter;
        }
        pendingAgentFilter = "";
        const loadMemories = async () => {
            try {
                const response = await api("/knowledge/memories");
                memories = response.memories || [];
                const agent = document.getElementById("kmMemoryAgent").value;
                const project = document.getElementById("kmMemoryProject").value;
                const filtered = memories.filter(memory =>
                    (!agent || memory.agent === agent) && (!project || memory.project_id === project));
                list.innerHTML = filtered.length ? filtered.map(memory => `
                    <article class="km-item" data-km-memory="${esc(memory.id)}">
                        <div class="km-item-head"><b>${esc(memory.memory_type)} · ${esc(memory.agent || "all agents")}</b>
                            <span class="badge">${esc(memory.visibility)} · ${esc(memory.embedding_state)}</span></div>
                        <div class="task-meta">${esc(memory.provenance)} · project ${esc(memory.project_id || "none")} ·
                            retention ${esc(memory.retention_policy)} · expires ${esc(memory.expires_at || "never")}</div>
                        <label>Memory text<textarea data-km-content="${esc(memory.id)}" rows="3" maxlength="16000">${esc(memory.content)}</textarea></label>
                        <div class="km-actions"><button class="wf-secondary" data-km-save-memory="${esc(memory.id)}">Save edit</button>
                            ${memory.visibility !== "shared" ? `<button class="wf-secondary" data-km-share-memory="${esc(memory.id)}">Promote to shared knowledge</button>` : ""}
                            <button class="wf-secondary danger" data-km-delete-memory="${esc(memory.id)}">Delete memory</button>
                        </div>
                    </article>`).join("") : '<p class="task-meta">No memory matches this filter.</p>';
            } catch (error) { list.textContent = fail(error); }
        };
        agentFilter.addEventListener("change", loadMemories);
        document.getElementById("kmMemoryProject").addEventListener("change", loadMemories);
        document.getElementById("kmMemoryCreate").addEventListener("submit", async event => {
            event.preventDefault();
            const formElement = event.currentTarget;
            const form = new FormData(formElement);
            const projectId = form.get("project_id");
            if (form.has("external_allowed")
                && !window.confirm("Confirm that this memory may be sent to external providers?")) return;
            try {
                const response = await api("/knowledge/memories", { method: "POST", body: {
                    content: form.get("content"), memory_type: form.get("memory_type"),
                    project_id: projectId || null, agent: form.get("agent") || null,
                    visibility: form.get("visibility"), external_allowed: form.has("external_allowed"),
                    confirm_external_sharing: form.has("external_allowed"),
                    retention_policy: form.get("retention_policy"), retention_days: 365
                }});
                say("knowledgeMessage", response.duplicate ? "Duplicate memory already exists." : "Memory saved.");
                formElement.reset();
                await loadData();
                await loadMemories();
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        list.addEventListener("click", async event => {
            const button = event.target.closest("button[data-km-save-memory],button[data-km-share-memory],button[data-km-delete-memory]");
            if (!button) return;
            const id = button.dataset.kmSaveMemory || button.dataset.kmShareMemory || button.dataset.kmDeleteMemory;
            try {
                if (button.dataset.kmDeleteMemory) {
                    if (!window.confirm("Permanently delete this memory and its search indexes?")) return;
                    await api(`/knowledge/memories/${encodeURIComponent(id)}`, { method: "DELETE" });
                    say("knowledgeMessage", "Memory and its indexes deleted.");
                } else if (button.dataset.kmShareMemory) {
                    if (!window.confirm("Promote this memory to shared workforce knowledge?")) return;
                    await api(`/knowledge/memories/${encodeURIComponent(id)}/share`,
                        { method: "POST", body: { confirm: true } });
                    say("knowledgeMessage", "Memory explicitly promoted to shared knowledge.");
                } else {
                    const content = list.querySelector(`[data-km-content="${CSS.escape(id)}"]`).value;
                    await api(`/knowledge/memories/${encodeURIComponent(id)}`, {
                        method: "PUT", body: { content }
                    });
                    say("knowledgeMessage", "Memory updated and scheduled for reindexing.");
                }
                await loadData();
                await loadMemories();
            } catch (error) { say("knowledgeMessage", fail(error)); }
        });
        await loadMemories();
    };

    const renderSettings = () => {
        document.getElementById("knowledgeWorkspace").innerHTML = `
            <section class="km-panel"><h2>Retention and external-provider privacy</h2>
                <p class="task-meta">External sharing is disabled by default. Local Ollama embeddings remain local.
                    Turning on external context is explicit consent for private project context to be sent to the selected provider.</p>
                <form id="kmSettings" class="wf-form">
                    <label>Default memory retention (days)<input name="memory_retention_days" type="number" min="1" max="3650"
                        value="${settings.memory_retention_days || 365}"></label>
                    <label>Default document retention (days)<input name="document_retention_days" type="number" min="1" max="3650"
                        value="${settings.document_retention_days || 365}"></label>
                    <label class="wf-check"><input name="external_context_allowed" type="checkbox"
                        ${settings.external_context_allowed ? "checked" : ""}>
                        Allow private workspace context to be sent to external model providers</label>
                    <button>Save privacy and retention settings</button>
                    <span id="kmSettingsMessage" class="wf-message" role="status"></span>
                </form>
            </section>
            <section class="km-panel"><h2>Knowledge usage</h2><div id="kmUsageDetails" class="km-list"></div></section>`;
        document.querySelector('[data-km-tab="settings"]').classList.add("active");
        document.getElementById("kmUsageDetails").innerHTML = `
            <p>SQLite FTS chunks: ${esc(usage.chunks ?? 0)}</p>
            <p>Embeddings: ${esc(usage.embeddings ?? 0)} · Memories: ${esc(usage.memories ?? 0)}</p>
            <p>Document bytes: ${((usage.bytes ?? 0) / 1048576).toFixed(2)} MiB of the existing 100 MiB customer workspace quota.</p>
            <p>Queued / failed documents: ${esc(usage.processing ?? 0)} / ${esc(usage.failed ?? 0)}</p>`;
        document.getElementById("kmSettings").addEventListener("submit", async event => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            const external = form.has("external_context_allowed");
            if (external && !window.confirm("Confirm that private workspace context may be sent to external providers?")) return;
            try {
                await api("/knowledge/settings", { method: "PUT", body: {
                    memory_retention_days: Number(form.get("memory_retention_days")),
                    document_retention_days: Number(form.get("document_retention_days")),
                    external_context_allowed: external,
                    confirm_external_sharing: external
                }});
                say("kmSettingsMessage", "Settings saved.");
                say("knowledgeMessage", "Retention and privacy settings updated.");
                await loadData();
            } catch (error) { say("kmSettingsMessage", fail(error)); }
        });
    };

    const renderSection = async () => {
        document.querySelectorAll("[data-km-tab]").forEach(button => button.classList.remove("active"));
        if (section === "search") renderSearch();
        else if (section === "memories") await renderMemories();
        else if (section === "settings") renderSettings();
        else renderDocuments();
    };

    main.querySelectorAll("[data-km-tab]").forEach(button => button.addEventListener("click", async () => {
        section = button.dataset.kmTab;
        await renderSection();
    }));
    try {
        await loadData();
        await renderSection();
        timer = setInterval(async () => {
            if (!current()) {
                clearInterval(timer);
                if (knowledgeDashboardTimer === timer) knowledgeDashboardTimer = null;
                return;
            }
            try {
                await loadData(true);
                if (section === "documents") await loadDocuments(true);
            } catch {}
        }, 4000);
    } catch (error) {
        const workspace = document.getElementById("knowledgeWorkspace");
        if (workspace) workspace.textContent = `Unable to load knowledge workspace: ${fail(error)}`;
    }
    knowledgeDashboardTimer = timer;
}
