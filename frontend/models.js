const MODEL_EXECUTION_MODES = [
    ["auto", "Automatic"],
    ["best_quality", "Best measured quality"],
    ["fast", "Fastest measured"],
    ["low_cost", "Lowest configured cost"],
    ["free_tier", "Verified free tier"],
    ["local_only", "Local only"],
    ["manual", "Manual model"],
];
const MODEL_EVALUATION_CASES = [
    ["exact_text_v1", "Text response"],
    ["structured_output_v1", "Structured JSON"],
    ["tool_calling_v1", "Tool calling"],
    ["streaming_v1", "Streaming"],
    ["coding_v1", "Coding smoke test"],
    ["vision_v1", "Vision · synthetic image"],
];

function modelText(value) {
    return escapeHtml(value == null ? "" : String(value));
}

function modelPrice(value) {
    return Number.isSafeInteger(value) && value >= 0
        ? `$${(value / 1000000).toFixed(6)}`
        : "Unknown";
}

function dollars(micros) {
    // An amount below a cent is not nothing.
    if (micros > 0 && micros < 10000) return "under $0.01";
    return (micros / 1000000).toLocaleString("en-US", { style: "currency", currency: "USD" });
}

// Micro-dollars from what a person typed, or null for an empty field.
function limitFrom(input) {
    return input.value.trim() === "" ? null : Math.round(Number(input.value) * 1000000);
}

function modelStatus(value) {
    return String(value || "unverified").replaceAll("_", " ");
}

async function renderModels() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    main.innerHTML = `
        <header class="topbar">
            <div>
                <div class="eyebrow">Model gateway</div>
                <h1>AI Models</h1>
                <p class="subtitle">Route each task with explicit privacy, capability, budget and workspace policies.</p>
            </div>
            <div class="status"><span class="dot online"></span>Authenticated workspace</div>
        </header>
        <section class="card model-spending-card" aria-labelledby="modelSpendingTitle">
            <div class="card-header"><div><h2 id="modelSpendingTitle">Monthly AI spending</h2>
                <span class="task-meta">Estimated from the prices of the models. A month starts on its first day, in UTC.</span>
            </div></div>
            <div id="modelSpending"><span class="task-meta">Loading spending…</span></div>
            <form id="modelSpendingForm" class="model-policy-form" hidden>
                <label>Your monthly limit in US dollars
                    <input name="limit" type="number" min="0" max="1000000" step="0.01" inputmode="decimal"
                        placeholder="No limit">
                </label>
                <button type="submit">Save limit</button>
                <span class="model-message" id="modelSpendingMessage" role="status" aria-live="polite"></span>
            </form>
        </section>
        <section class="card model-policy-card">
            <div class="card-header">
                <div><h2>Routing policy</h2>
                    <span class="task-meta">Private context is sent to external providers only when permitted in Knowledge settings.</span>
                </div>
            </div>
            <form id="modelPolicyForm" class="model-policy-form">
                <label>Execution mode
                    <select name="execution_mode">
                        ${MODEL_EXECUTION_MODES.map(([value, label]) =>
                            `<option value="${value}">${label}</option>`).join("")}
                    </select>
                </label>
                <label data-manual-provider hidden>Manual provider
                    <select name="manual_provider"></select>
                </label>
                <label data-manual-model hidden>Manual model
                    <select name="manual_model"></select>
                </label>
                <label class="model-cache-option">
                    <input type="checkbox" name="response_cache_enabled">
                    <span>Enable short-lived response caching for explicitly cache-safe, non-sensitive requests</span>
                </label>
                <button type="submit">Save routing policy</button>
                <span class="model-message" id="modelPolicyMessage" role="status" aria-live="polite"></span>
            </form>
            <p class="task-meta">Unknown prices, quotas and capabilities remain unknown. Cost-limited routes require configured model prices.</p>
        </section>
        <section class="card model-credentials-card">
            <div class="card-header"><div><h2>Provider credentials</h2>
                <span class="task-meta">Credentials are encrypted at rest and never returned to the browser after saving.</span>
            </div></div>
            <form id="modelCredentialForm" class="model-credential-form">
                <label>Provider
                    <select name="provider">
                        ${[
                            ["openai", "OpenAI"], ["anthropic", "Anthropic"],
                            ["gemini", "Google Gemini"], ["groq", "GroqCloud"],
                            ["nim", "NVIDIA NIM"], ["openrouter", "OpenRouter"],
                            ["deepseek", "DeepSeek"], ["mistral", "Mistral AI"],
                            ["compatible", "OpenAI-compatible"],
                        ].map(([value, label]) => `<option value="${value}">${label}</option>`).join("")}
                    </select>
                </label>
                <label>API key
                    <input name="api_key" type="password" minlength="16" maxlength="8192"
                        autocomplete="new-password" spellcheck="false" required>
                </label>
                <button type="submit">Save encrypted credential</button>
                <span class="model-message" id="modelCredentialMessage" role="status" aria-live="polite"></span>
            </form>
        </section>
        <section class="model-agent-card" aria-labelledby="modelAgentTitle">
            <div class="card-header"><div><h2 id="modelAgentTitle">Agent model preferences</h2>
                <span class="task-meta">A pinned provider/model will not silently fail over to another provider.</span>
            </div></div>
            <div id="modelAgentPreferences" class="model-agent-list"><span class="task-meta">Loading agent settings…</span></div>
        </section>
        <section class="card model-provider-section">
            <div class="card-header"><div><h2>Provider and model registry</h2>
                <span class="task-meta">Discover lists model identifiers only. A separate, opt-in evaluation sends one synthetic request.</span>
            </div></div>
            <div id="modelProviderList" class="model-provider-list"><span class="task-meta">Loading configured providers…</span></div>
        </section>
        <section class="card model-usage-card">
            <div class="card-header"><div><h2>Usage and evaluations</h2>
                <span class="task-meta">Usage is tenant-scoped. Unknown cost is not reported as zero.</span>
            </div></div>
            <div id="modelUsageSummary" class="model-usage-summary"><span class="task-meta">Loading usage…</span></div>
            <div id="modelEvaluations" class="model-evaluation-list"></div>
        </section>`;

    const providerHolder = document.getElementById("modelProviderList");
    const policyForm = document.getElementById("modelPolicyForm");
    const agentHolder = document.getElementById("modelAgentPreferences");
    const credentialForm = document.getElementById("modelCredentialForm");
    let registry;

    const populateManualModels = () => {
        const provider = policyForm.elements.manual_provider.value;
        const select = policyForm.elements.manual_model;
        const models = (registry?.models || []).filter(item =>
            item.provider === provider && item.configuration_status === "configured"
            && item.enabled_by_policy && item.availability !== "unavailable");
        select.innerHTML = models.length
            ? models.map(item => `<option value="${modelText(item.model)}">${modelText(item.model)} · ${modelText(modelStatus(item.availability))}</option>`).join("")
            : '<option value="">No enabled models</option>';
    };

    const applyModeVisibility = () => {
        const manual = policyForm.elements.execution_mode.value === "manual";
        policyForm.querySelector("[data-manual-provider]").hidden = !manual;
        policyForm.querySelector("[data-manual-model]").hidden = !manual;
    };

    const load = async () => {
        const [data, usage, evaluations, agents, spending] = await Promise.all([
            api("/models"),
            api("/models/usage"),
            api("/models/evaluations"),
            api("/agents"),
            api("/models/spending"),
        ]);
        registry = data;
        renderSpending(spending);
        const preferences = data.preferences || {};
        policyForm.elements.execution_mode.value = preferences.execution_mode || "auto";
        policyForm.elements.response_cache_enabled.checked = Boolean(preferences.response_cache_enabled);
        const selectableProviders = (data.providers || []).filter(item =>
            item.enabled_by_policy && item.models.some(model =>
                model.configuration_status === "configured" && model.availability !== "unavailable"));
        policyForm.elements.manual_provider.innerHTML = selectableProviders.length
            ? selectableProviders.map(item =>
                `<option value="${modelText(item.provider)}">${modelText(item.name)}</option>`).join("")
            : '<option value="">No enabled providers</option>';
        if (preferences.manual_provider
            && selectableProviders.some(item => item.provider === preferences.manual_provider)) {
            policyForm.elements.manual_provider.value = preferences.manual_provider;
        }
        populateManualModels();
        if (preferences.manual_model) {
            policyForm.elements.manual_model.value = preferences.manual_model;
        }
        applyModeVisibility();
        renderModelProviders(providerHolder, data.providers || []);
        renderModelAgents(agentHolder, agents.agents || [], data.agent_preferences || [], data.models || []);
        renderModelUsage(usage, evaluations);
    };

    document.getElementById("modelSpendingForm").addEventListener("submit", async event => {
        event.preventDefault();
        const message = document.getElementById("modelSpendingMessage");
        const limit = limitFrom(event.target.elements.limit);
        try {
            renderSpending(await api("/models/spending", { method: "PUT", body: { limit_micros: limit } }));
            message.textContent = limit === null ? "Limit removed." : "Limit saved.";
        } catch (error) {
            message.textContent = error.message || "The limit could not be saved.";
        }
    });
    policyForm.elements.execution_mode.addEventListener("change", applyModeVisibility);
    policyForm.elements.manual_provider.addEventListener("change", populateManualModels);
    policyForm.addEventListener("submit", async event => {
        event.preventDefault();
        const message = document.getElementById("modelPolicyMessage");
        const mode = policyForm.elements.execution_mode.value;
        const body = {
            execution_mode: mode,
            manual_provider: mode === "manual" ? policyForm.elements.manual_provider.value : null,
            manual_model: mode === "manual" ? policyForm.elements.manual_model.value : null,
            response_cache_enabled: policyForm.elements.response_cache_enabled.checked,
        };
        try {
            await api("/models/preferences", { method: "PUT", body });
            message.textContent = "Routing policy saved.";
            await load();
        } catch (error) {
            message.textContent = error.message || "Routing policy could not be saved.";
        }
    });

    credentialForm.addEventListener("submit", async event => {
        event.preventDefault();
        const message = document.getElementById("modelCredentialMessage");
        const provider = credentialForm.elements.provider.value;
        const apiKey = credentialForm.elements.api_key.value;
        try {
            await api("/models/credentials", {
                method: "PUT", body: { provider, api_key: apiKey },
            });
            credentialForm.reset();
            message.textContent = "Encrypted credential saved. The secret was not returned.";
            await load();
        } catch (error) {
            message.textContent = error.message || "Credential could not be saved.";
        }
    });

    agentHolder.addEventListener("change", async event => {
        const select = event.target.closest("[data-agent-model]");
        if (!select) return;
        const message = select.closest("[data-agent-row]")?.querySelector(".model-message");
        const selected = select.value;
        const [provider, ...modelParts] = selected.split("|");
        const body = selected
            ? { provider, model: modelParts.join("|") }
            : { provider: null, model: null };
        try {
            await api(`/models/agents/${encodeURIComponent(select.dataset.agentModel)}`, {
                method: "PUT", body,
            });
            if (message) message.textContent = "Agent preference saved.";
        } catch (error) {
            if (message) message.textContent = error.message || "Agent preference could not be saved.";
            await load();
        }
    });

    providerHolder.addEventListener("click", async event => {
        const removeCredential = event.target.closest("[data-model-remove-credential]");
        if (removeCredential) {
            const provider = removeCredential.dataset.modelRemoveCredential;
            if (!window.confirm(`Remove the encrypted ${provider} credential from this workspace?`)) return;
            try {
                await api(`/models/credentials/${provider}`, { method: "DELETE" });
                await load();
            } catch (error) {
                const message = removeCredential.closest("[data-provider-card]")?.querySelector(".model-message");
                if (message) message.textContent = error.message || "Credential could not be removed.";
            }
            return;
        }
        const discoverButton = event.target.closest("[data-model-discover]");
        if (discoverButton) {
            const provider = discoverButton.dataset.modelDiscover;
            if (!window.confirm(
                `Contact ${provider} to list model identifiers? This does not send an inference prompt.`
            )) return;
            const message = discoverButton.closest("[data-provider-card]")?.querySelector(".model-message");
            discoverButton.disabled = true;
            try {
                const result = await api(`/models/discover/${provider}`, {
                    method: "POST", body: { confirm_discovery: true },
                });
                if (message) message.textContent = `Found ${result.count} model identifier(s); capabilities and prices remain unverified.`;
                await load();
            } catch (error) {
                if (message) message.textContent = error.message || "Model discovery failed.";
                discoverButton.disabled = false;
            }
            return;
        }
        const evaluateButton = event.target.closest("[data-model-evaluate]");
        if (!evaluateButton) return;
        const card = evaluateButton.closest("[data-model-card]");
        const provider = evaluateButton.dataset.provider;
        const model = evaluateButton.dataset.model;
        const caseId = card?.querySelector("[data-evaluation-case]")?.value || "exact_text_v1";
        if (!window.confirm(
            `Send one synthetic ${caseId} inference request to ${provider}/${model}? Provider charges or rate limits may apply. No workspace content will be sent.`
        )) return;
        const message = card?.querySelector(".model-message");
        evaluateButton.disabled = true;
        if (message) message.textContent = "Running the explicitly requested live evaluation…";
        try {
            const result = await api("/models/evaluations", {
                method: "POST",
                body: { provider, model, case_id: caseId, confirm_live: true },
            });
            if (message) message.textContent =
                `${result.outcome} · ${result.latency_ms} ms · cost ${modelPrice(result.cost_micros)}`;
            await load();
        } catch (error) {
            if (message) message.textContent = error.message || "Evaluation failed.";
            evaluateButton.disabled = false;
        }
    });

    try {
        await load();
    } catch (error) {
        providerHolder.textContent = error.message || "Model settings are unavailable.";
        document.getElementById("modelUsageSummary").textContent =
            "Tenant model usage could not be loaded.";
    }
}

function renderModelProviders(holder, providers) {
    if (!holder) return;
    holder.innerHTML = providers.length ? providers.map(provider => `
        <article class="model-provider-card" data-provider-card>
            <div class="model-provider-heading">
                <div><h3>${modelText(provider.name)}</h3>
                    <span class="model-state">${modelText(provider.configuration_status)}
                        · ${provider.enabled_by_policy ? "enabled by policy" : "policy disabled"}</span>
                </div>
                <span class="model-health ${provider.health?.state === "open" ? "open" : ""}">
                    Circuit ${modelText(provider.health?.state || "closed")}
                </span>
            </div>
            <p class="task-meta">${provider.customer_credential_configured
                ? "A customer credential is encrypted for this workspace."
                : "No customer credential stored."}</p>
            ${provider.customer_credential_configured
                ? `<button type="button" class="wf-secondary" data-model-remove-credential="${modelText(provider.provider)}">Remove encrypted credential</button>`
                : ""}
            ${provider.models.length ? provider.models.map(model => `
                <article class="model-registry-row" data-model-card>
                    <div class="model-registry-title">
                        <strong>${modelText(model.model)}</strong>
                        <span class="model-state">${modelText(modelStatus(model.availability))}</span>
                    </div>
                    <div class="model-facts">
                        <span>Input ${modelPrice(model.pricing?.input_micros_per_million)} / 1M</span>
                        <span>Output ${modelPrice(model.pricing?.output_micros_per_million)} / 1M</span>
                        <span>Free tier ${model.free_tier === true ? "configured" : model.free_tier === false ? "not free" : "unknown"}</span>
                        <span>Context ${Number.isSafeInteger(model.context_window) ? model.context_window.toLocaleString() : "unknown"}</span>
                    </div>
                    <div class="model-capabilities">
                        ${model.capabilities?.length
                            ? model.capabilities.map(item => `<span>${modelText(item.replaceAll("_", " "))}</span>`).join("")
                            : "<span>Capabilities unverified</span>"}
                    </div>
                    <div class="model-actions">
                        <label>Evaluation case
                            <select data-evaluation-case>
                                ${MODEL_EVALUATION_CASES.map(([value, label]) =>
                                    `<option value="${value}">${label}</option>`).join("")}
                            </select>
                        </label>
                        <button type="button" class="wf-secondary" data-provider="${modelText(model.provider)}"
                            data-model="${modelText(model.model)}" data-model-evaluate
                            ${!model.enabled_by_policy || model.availability === "unavailable" ? "disabled" : ""}>
                            Run opt-in live evaluation
                        </button>
                    </div>
                    <span class="model-message" role="status" aria-live="polite"></span>
                </article>`).join("")
                : '<p class="task-meta">No model identifiers are currently listed.</p>'}
            <button type="button" class="wf-secondary" data-model-discover="${modelText(provider.provider)}"
                ${!provider.enabled_by_policy ? "disabled" : ""}>Discover model identifiers</button>
            <span class="model-message" role="status" aria-live="polite"></span>
        </article>`).join("")
        : '<p class="task-meta">No providers are registered.</p>';
}

function renderModelAgents(holder, agents, preferences, models) {
    if (!holder) return;
    const byName = new Map(preferences.map(item => [item.name.toLowerCase(), item]));
    const available = models.filter(item => item.configuration_status === "configured"
        && item.enabled_by_policy && item.availability !== "unavailable");
    holder.innerHTML = agents.length ? agents.map(agent => {
        const preference = byName.get(agent.name.toLowerCase()) || {};
        const selected = preference.explicitly_pinned
            ? `${preference.provider}|${preference.model}` : "";
        const options = available.map(item => {
            const value = `${item.provider}|${item.model}`;
            return `<option value="${modelText(value)}" ${selected === value ? "selected" : ""}>
                ${modelText(item.provider)} · ${modelText(item.model)} · ${modelText(modelStatus(item.availability))}
            </option>`;
        }).join("");
        return `<div class="model-agent-row" data-agent-row>
            <div><strong>${modelText(agent.name)}</strong>
                <span class="task-meta">${preference.explicitly_pinned
                    ? `${modelText(preference.provider)} · ${modelText(preference.model)}`
                    : "Inherits workspace routing"}</span></div>
            <label class="sr-only" for="model-agent-${modelText(agent.name)}">Model for ${modelText(agent.name)}</label>
            <select id="model-agent-${modelText(agent.name)}" data-agent-model="${modelText(agent.name)}">
                <option value="" ${selected ? "" : "selected"}>Inherit workspace routing</option>
                ${options}
            </select>
            <span class="model-message" role="status" aria-live="polite"></span>
        </div>`;
    }).join("") : '<span class="task-meta">No agents are available.</span>';
}

function renderSpending(data) {
    const holder = document.getElementById("modelSpending");
    const form = document.getElementById("modelSpendingForm");
    if (!holder || !form) return;
    // The limit with the least room left decides when work stops.
    const limits = [
        [data.limit_micros, data.spent_micros, "Your limit"],
        [data.platform_limit_micros, data.platform_spent_micros, "Limit of this service"],
    ].filter(([limit]) => limit != null).sort((a, b) => (a[0] - a[1]) - (b[0] - b[1]));
    const notes = [];
    if (data.state === "reached") {
        notes.push("The limit is reached. New AI work stops until next month, or until the limit is raised.");
    } else if (data.state === "near") {
        notes.push("The limit is almost reached. New AI work stops when it is.");
    }
    if (data.held_micros) notes.push(`${dollars(data.held_micros)} of this is set aside for work that is running.`);
    if (data.unknown_cost_calls) {
        notes.push(data.unknown_cost_calls === 1 ? "1 call is not included, because its price is not known."
            : `${data.unknown_cost_calls.toLocaleString()} calls are not included, because their price is not known.`);
    }
    if (data.team && !data.can_change) {
        notes.push("Your team shares one limit. The people who manage its billing can change it.");
    }
    if (data.unpriced.length) {
        notes.push(`${data.limited ? "Cannot be used while a limit is set" : "With a limit, these cannot be used"}, because no price is configured: ${data.unpriced.join(", ")}.`);
    }
    const stats = [[dollars(data.spent_micros), data.team && !data.can_change ? "Your share this month" : "Spent this month"],
        ...limits.map(([limit, , name]) => [dollars(limit), name])];
    if (limits.length) stats.push([dollars(Math.max(0, limits[0][0] - limits[0][1])), "Left"]);
    holder.innerHTML = `
        <div class="model-usage-summary">
            ${stats.map(([value, name]) =>
                `<div class="model-usage-stat"><strong>${modelText(value)}</strong><span>${modelText(name)}</span></div>`).join("")}
        </div>
        ${limits.length ? `<progress class="model-spending-bar" data-state="${modelText(data.state)}"
            aria-label="Used part of the limit" max="${Math.max(1, limits[0][0])}"
            value="${limits[0][0] ? Math.min(limits[0][0], limits[0][1]) : 1}"></progress>` : ""}
        ${notes.map(note => `<p class="task-meta">${modelText(note)}</p>`).join("")}`;
    form.hidden = !data.can_change;
    form.elements.limit.value = data.limit_micros == null ? "" : data.limit_micros / 1000000;
}

function renderModelUsage(usage, evaluations) {
    const summary = document.getElementById("modelUsageSummary");
    const results = document.getElementById("modelEvaluations");
    if (summary) {
        const totals = usage?.totals || {};
        summary.innerHTML = `
            <div class="model-usage-stat"><strong>${Number(totals.calls || 0).toLocaleString()}</strong><span>Calls</span></div>
            <div class="model-usage-stat"><strong>${Number(totals.completed || 0).toLocaleString()}</strong><span>Completed</span></div>
            <div class="model-usage-stat"><strong>${modelPrice(totals.known_cost_micros)}</strong><span>Known configured cost</span></div>
            <div class="model-usage-stat"><strong>${Number(totals.unknown_cost_calls || 0).toLocaleString()}</strong><span>Calls with unknown cost</span></div>
            <div class="model-usage-stat"><strong>${Number(totals.cache_hits || 0).toLocaleString()}</strong><span>Cache hits</span></div>`;
    }
    if (!results) return;
    const items = evaluations?.evaluations || [];
    results.innerHTML = items.length ? `
        <h3>Recent evaluations</h3>
        <div class="model-evaluation-table">
            ${items.map(item => `<div class="model-evaluation-row">
                <span>${modelText(item.provider)} · ${modelText(item.model)}</span>
                <span>${modelText(item.case_id.replaceAll("_", " "))}</span>
                <span>${modelText(item.outcome)}</span>
                <span>${item.latency_ms == null ? "—" : `${Number(item.latency_ms)} ms`}</span>
                <span>${modelPrice(item.cost_micros)}</span>
            </div>`).join("")}
        </div>` : '<p class="task-meta">No model evaluations have been recorded.</p>';
}
