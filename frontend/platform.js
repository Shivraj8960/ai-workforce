// For the operator: the numbers of the whole platform, unusual use, requests for help, and single accounts.
// The server sends counts and states only, never what customers wrote or stored.
const PLATFORM_SERIES = {
    active: ["Active accounts", value => value.toLocaleString()],
    registered: ["New accounts", value => value.toLocaleString()],
    completed: ["Finished work", value => value.toLocaleString()],
    failed: ["Failed work", value => value.toLocaleString()],
    ai_calls: ["AI calls", value => value.toLocaleString()],
    cost_micros: ["AI cost with your keys", value => dollars(value)],
};
let platformPageController;

// The top of the axis: the next 1, 2 or 5 times a power of ten.
function niceTop(value, whole) {
    if (!value) return 1;
    const power = 10 ** Math.floor(Math.log10(value));
    const top = [1, 2, 5, 10].map(step => step * power).find(step => step >= value);
    return whole ? Math.max(1, Math.round(top)) : top;
}

function renderPlatformChart(days, key) {
    const [label, format] = PLATFORM_SERIES[key];
    const top = key === "cost_micros" ? niceTop(Math.max(...days.map(day => day[key])) / 1e6, false) * 1e6
        : niceTop(Math.max(...days.map(day => day[key])), true);
    const date = day => new Date(day + "T00:00:00Z").toLocaleDateString(undefined, { day: "numeric", month: "short", timeZone: "UTC" });
    return `<div class="day-chart" role="img" aria-label="${label} per day. The table below has all numbers.">
        <span class="day-chart-top">${escapeHtml(format(top))}</span>
        <div class="day-chart-plot">${days.map(day => `<span class="day-chart-slot" data-tip="${escapeHtml(`${date(day.day)}: ${format(day[key])}`)}"><span
            style="height:${(day[key] / top * 100).toFixed(2)}%"></span></span>`).join("")}</div>
        <div class="day-chart-dates"><span>${date(days[0].day)}</span><span>${date(days.at(-1).day)}</span></div>
        <output class="day-chart-tip" hidden></output></div>
        <details class="connection-tools"><summary>All numbers as a table</summary><div class="platform-table"><table>
            <thead><tr><th scope="col">Day</th>${Object.values(PLATFORM_SERIES).map(([name]) => `<th scope="col">${name}</th>`).join("")}</tr></thead>
            <tbody>${days.toReversed().map(day => `<tr><th scope="row">${date(day.day)}</th>${Object.entries(PLATFORM_SERIES).map(([name, [, show]]) =>
                `<td>${escapeHtml(show(day[name]))}</td>`).join("")}</tr>`).join("")}</tbody></table></div></details>`;
}

function renderPlatformAccount(account) {
    const when = seconds => seconds ? escapeHtml(new Date(seconds * 1000).toLocaleString()) : "never";
    const words = text => escapeHtml(text.replaceAll("_", " ").replaceAll(".", ": "));
    const facts = [
        ["Account ID", escapeHtml(account.id)],
        ["State", `${account.is_active ? "Active" : "Deactivated"}, email ${account.email_verified ? "confirmed" : "not confirmed"}, two-step sign-in ${account.two_step ? "on" : "off"}`],
        ["Role", words(account.role)], ["Plan", escapeHtml(account.plan || "None")],
        ["Joined", when(account.created_at)], ["Last seen", when(account.last_seen)],
        ["AI with your keys this month", `${dollars(account.ai_spent_micros)}${account.ai_limit_micros === null ? ", no limit" : ` of ${dollars(account.ai_limit_micros)}`}`],
        ["Outside AI models", account.outside_models_allowed ? "Allowed by the customer" : "Not allowed by the customer. Without a local model, no work can run."],
        ["Files", `${account.files} (${(account.file_bytes / 1048576).toFixed(1)} MiB)`],
        ["Set up", `${account.connected_apps} connected apps, ${account.computers} computers, ${account.automations} automations`],
        ["Work in 30 days", Object.entries(account.workflows).map(([status, count]) => `${count} ${words(status)}`).join(", ") || "None"],
    ];
    return `<h3>${escapeHtml(account.email)}</h3>
        <dl class="platform-facts">${facts.map(([name, value]) => `<div><dt>${name}</dt><dd>${value}</dd></div>`).join("")}</dl>
        <h4>Failed AI calls in 30 days</h4>${account.ai_failures.map(item => `<p class="task-meta">${item.count} × ${words(item.outcome)}
            ${item.provider ? `at ${escapeHtml(item.provider)}` : ""} · last ${when(item.last)}</p>`).join("") || '<p class="task-meta">None.</p>'}
        <h4>Sign-ins and security events in 30 days</h4>${account.events.map(item =>
            `<p class="task-meta">${item.count} × ${words(item.event)} · last ${when(item.last)}</p>`).join("") || '<p class="task-meta">None.</p>'}
        <p class="task-meta">To limit, deactivate or delete it, use Account administration under Account.</p>`;
}

async function renderPlatform() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    platformPageController?.abort();
    const { signal } = platformPageController = new AbortController();
    main.innerHTML = `
        <header class="topbar"><div><div class="eyebrow">Operator</div><h1>Platform</h1>
            <p class="subtitle">How the whole platform is doing. You see numbers and states here, never the work of customers.</p></div>
            <label class="platform-period">Period<select id="platformDays"><option value="7">7 days</option>
                <option value="30" selected>30 days</option><option value="90">90 days</option></select></label></header>
        <p class="model-message" id="platformMessage" role="status" aria-live="polite"></p>
        <section class="stats" id="platformStats" aria-label="Platform numbers"></section>
        <section class="card"><h2>Unusual use in the last 24 hours</h2><div id="platformUnusual">Loading…</div></section>
        <section class="card wf-gap"><div class="card-header"><h2>Requests for help</h2>
            <label class="platform-period">Show<select id="platformClosed"><option value="">Open</option>
                <option value="1">Closed</option></select></label></div><div id="platformSupport">Loading…</div>
            <div class="account-links" hidden><button type="button" id="supportPrevious">Previous</button>
                <button type="button" id="supportNext">Next</button></div></section>
        <section class="card wf-gap"><div class="card-header"><h2>Day by day</h2>
            <label class="platform-period">Number<select id="platformSeries">${Object.entries(PLATFORM_SERIES).map(([key, [name]]) =>
                `<option value="${key}">${name}</option>`).join("")}</select></label></div>
            <div id="platformChart">Loading…</div><h3>AI providers</h3><div id="platformProviders"></div></section>
        <section class="card wf-gap" id="platformFind"><h2>Look at an account</h2>
            <form class="billing-form" id="platformSearch"><label>Email address or account ID
                <input name="search" maxlength="254" required autocomplete="off"></label><button type="submit">Find</button></form>
            <div id="platformAccount" aria-live="polite"></div></section>`;
    const byId = id => document.getElementById(id);
    const message = byId("platformMessage");
    const report = error => { if (!signal.aborted) message.textContent = error.message; };
    let data, page = 0;

    const draw = () => { byId("platformChart").innerHTML = renderPlatformChart(data.days, byId("platformSeries").value); };
    const load = async () => {
        data = await api("/admin/overview", { query: { days: Number(byId("platformDays").value) }, signal });
        if (signal.aborted) return;
        const { totals, accounts } = data, ended = totals.completed + totals.failed;
        byId("platformStats").innerHTML = [
            ["Active accounts", totals.active.toLocaleString(), `of ${accounts.confirmed.toLocaleString()} confirmed`],
            ["New accounts", totals.registered.toLocaleString(), "in this period"],
            ["Finished work", totals.completed.toLocaleString(), ended ? `${Math.round(totals.completed / ended * 100)}% of all work that ended` : "Nothing ended yet"],
            ["AI cost with your keys", dollars(totals.cost_micros), totals.without_price
                ? `${totals.without_price.toLocaleString()} of ${totals.ai_calls.toLocaleString()} calls have no known price` : `${totals.ai_calls.toLocaleString()} calls`],
        ].map(([label, value, note]) => `<article class="stat-card"><div class="stat-label">${label}</div>
            <div class="stat-value">${escapeHtml(value)}</div><div class="stat-note">${escapeHtml(note)}</div></article>`).join("");
        byId("platformUnusual").innerHTML = data.unusual.map(item => `<div class="billing-member"><div>
            <strong>${escapeHtml(item.email || "Whole platform")}</strong><div class="task-meta">${escapeHtml(item.text)}</div></div>
            <b>${item.count.toLocaleString()} ×</b>${item.customer_id
                ? `<button type="button" class="wf-secondary" data-look="${escapeHtml(item.customer_id)}">Look at the account</button>` : "<span></span>"}</div>`).join("")
            || '<p class="task-meta">Nothing unusual.</p>';
        byId("platformProviders").innerHTML = data.providers.length ? `<div class="platform-table"><table><thead><tr>
            <th scope="col">Provider</th><th scope="col">Calls</th><th scope="col">Failed</th><th scope="col">Average time</th></tr></thead><tbody>
            ${data.providers.map(item => `<tr><th scope="row">${escapeHtml(item.provider)}</th><td>${item.calls.toLocaleString()}</td>
                <td>${item.failed.toLocaleString()} (${Math.round(item.failed / item.calls * 100)}%)</td>
                <td>${item.average_ms === null ? "—" : `${(item.average_ms / 1000).toFixed(1)} s`}</td></tr>`).join("")}</tbody></table></div>`
            : '<p class="task-meta">No AI calls in this period.</p>';
        draw();
    };
    const loadSupport = async () => {
        const queue = await api("/admin/support", { query: { closed: Boolean(byId("platformClosed").value), offset: page }, signal });
        if (signal.aborted) return;
        byId("platformSupport").innerHTML = queue.requests.map(request => renderSupportRequest(request, true)).join("")
            || '<p class="task-meta">No requests.</p>';
        byId("supportPrevious").disabled = page === 0;
        byId("supportNext").disabled = !queue.has_more;
        byId("supportNext").parentElement.hidden = page === 0 && !queue.has_more;
    };
    const look = async id => {
        const holder = byId("platformAccount");
        holder.textContent = "Loading…";
        byId("platformFind").scrollIntoView({ block: "start" });
        try {
            const account = await api(`/admin/customers/${encodeURIComponent(id)}`, { signal });
            holder.innerHTML = renderPlatformAccount(account);
        } catch (error) {
            if (!signal.aborted) holder.textContent = error.message;
        }
    };

    bindSupportRequests(byId("platformSupport"), "/admin/support", message, loadSupport);
    byId("platformDays").onchange = () => load().catch(report);
    byId("platformSeries").onchange = draw;
    byId("platformClosed").onchange = () => { page = 0; loadSupport().catch(report); };
    byId("supportPrevious").onclick = () => { page -= 20; loadSupport().catch(report); };
    byId("supportNext").onclick = () => { page += 20; loadSupport().catch(report); };
    main.querySelectorAll(".card").forEach(card => card.addEventListener("click", event => {
        const button = event.target.closest("[data-look]");
        if (button) void look(button.dataset.look);
    }));
    byId("platformChart").onpointermove = event => {
        const slot = event.target.closest(".day-chart-slot"), tip = byId("platformChart").querySelector(".day-chart-tip");
        tip.hidden = !slot;
        if (!slot) return;
        tip.textContent = slot.dataset.tip;
        const plot = slot.parentElement, middle = slot.offsetLeft + slot.offsetWidth / 2;
        tip.style.left = `${Math.min(Math.max(middle, 50), plot.offsetWidth - 50)}px`;
    };
    byId("platformChart").onpointerleave = () => {
        const tip = byId("platformChart").querySelector(".day-chart-tip");
        if (tip) tip.hidden = true;
    };
    byId("platformSearch").onsubmit = async event => {
        event.preventDefault();
        const holder = byId("platformAccount");
        try {
            const { customers, has_more: more } = await api("/admin/customers/search", {
                method: "POST", body: { text: event.target.elements.search.value }, signal });
            if (customers.length === 1) return void look(customers[0].id);
            holder.innerHTML = customers.length ? customers.map(item => `<div class="billing-member"><strong>${escapeHtml(item.email)}</strong><span></span>
                <button type="button" class="wf-secondary" data-look="${escapeHtml(item.id)}">Look at the account</button></div>`).join("")
                + (more ? '<p class="task-meta">There are more. Enter a longer part of the address.</p>' : "")
                : '<p class="task-meta">No account found.</p>';
        } catch (error) {
            if (!signal.aborted) holder.textContent = error.message;
        }
    };
    load().catch(report);
    loadSupport().catch(report);
}
