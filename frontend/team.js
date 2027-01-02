// What people in one team show to each other. Teammates can look and copy, never change.
const SHARE_KINDS = { project: "Project", employee: "Employee", file: "File" };
let teamPageController;

function renderSharedFiles(share, files) {
    return files.map(file => `<div class="billing-member">
        <div><strong>${escapeHtml(file.name)}</strong>
            <div class="task-meta">${Math.ceil(Number(file.size) / 1024)} KB</div></div>
        <div class="wf-buttons"><button type="button" class="wf-secondary" data-team-action="download" data-share="${escapeHtml(share)}"
                data-file="${escapeHtml(file.id)}" data-name="${escapeHtml(file.name)}">Download</button>
            <button type="button" class="wf-secondary" data-team-action="copy" data-share="${escapeHtml(share)}"
                data-file="${escapeHtml(file.id)}">Copy to my files</button></div></div>`).join("");
}

function renderShareDetails(share) {
    if (share.employee) {
        const { role, goal, specialty, instructions } = share.employee;
        return `<p class="task-meta">${escapeHtml(role)} · ${escapeHtml(specialty.replaceAll("_", " "))}</p>
            <p>${escapeHtml(goal)}</p>
            <h4>Instructions</h4><pre class="team-instructions">${escapeHtml(instructions || "None")}</pre>
            <p class="task-meta">Read the instructions first. Your copy follows them, with your limits and approvals.</p>
            <div class="wf-buttons"><button type="button" data-team-action="copy" data-share="${escapeHtml(share.id)}">Add a copy to my employees</button></div>`;
    }
    const project = share.project;
    return `${project ? `<p>${escapeHtml(project.goal)}</p>
        <h4>Work</h4>${project.workflows.map(item =>
            `<p class="task-meta">${escapeHtml(item.objective)} · <b>${escapeHtml(item.status.replaceAll("_", " "))}</b></p>`).join("")
            || '<p class="task-meta">Nothing has been planned yet.</p>'}
        ${project.tasks.length ? `<details class="connection-tools"><summary>Tasks (${
            project.tasks.filter(task => task.status === "completed").length} of ${project.tasks.length} completed)</summary>
            ${project.tasks.map(task => `<p class="task-meta">${escapeHtml(task.title)} · ${escapeHtml(task.assigned_to || "")}
                · ${escapeHtml(task.status)}</p>`).join("")}</details>` : ""}
        <h4>Finished files</h4>` : ""}
        ${renderSharedFiles(share.id, share.files) || '<p class="task-meta">No finished files yet.</p>'}`;
}

async function renderTeam() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    teamPageController?.abort();
    const { signal } = teamPageController = new AbortController();
    main.innerHTML = `
        <header class="topbar"><div><div class="eyebrow">Team</div><h1>Shared with team</h1>
            <p class="subtitle">Show projects, employees and files to your teammates. They can look and make a copy, but never change yours.</p></div></header>
        <p class="model-message" id="teamMessage" role="status" aria-live="polite"></p>
        <div id="teamWorkspace" aria-live="polite">Loading…</div>`;
    const holder = document.getElementById("teamWorkspace");
    const message = document.getElementById("teamMessage");
    let choices = {};

    const fit = form => {
        const items = choices[form.elements.kind.value];
        form.elements.item_id.innerHTML = items.map(([id, name]) =>
            `<option value="${escapeHtml(id)}">${escapeHtml(name)}</option>`).join("")
            || '<option value="">Nothing left to share</option>';
        form.querySelector("button").disabled = !items.length;
        document.getElementById("teamShareHint").textContent = {
            project: "Teammates see its goal, what you asked for, the tasks with their status, and the finished files, now and later.",
            employee: "Teammates see its role, goal and instructions. Its memory and history stay private.",
            file: "Teammates can open and copy this file.",
        }[form.elements.kind.value];
    };

    const load = async () => {
        const data = await api("/team/shares", { signal });
        if (!data.team) {
            if (!signal.aborted) holder.innerHTML = `<section class="card"><h2>You are not in a team yet</h2>
                <p class="task-meta">Create a team and invite people, or join one with an invitation.</p>
                <div class="wf-buttons"><button type="button" data-team-action="billing">Open Billing &amp; Team</button></div></section>`;
            return;
        }
        const [projects, agents, files] = await Promise.all([
            api("/projects", { signal }), api("/agents", { signal }), api("/files", { signal })]);
        if (signal.aborted || !holder.isConnected) return;
        const left = (kind, items) => items.filter(([id]) =>
            !data.mine.some(share => share.kind === kind && share.item_id === id));
        choices = {
            project: left("project", projects.projects.map(item => [item.id, item.name])),
            employee: left("employee", agents.agents.filter(item => !["planner", "computer_agent"].includes(item.specialty))
                .map(item => [item.name, item.name])),
            file: left("file", files.files.map(item => [item.id, item.name])),
        };
        const date = share => escapeHtml(new Date(share.created_at * 1000).toLocaleDateString());
        holder.innerHTML = `
            <section class="card"><div class="card-header"><div><h2>From your teammates</h2>
                <span class="task-meta">${escapeHtml(data.team)}</span></div></div>
                ${data.shared.map(share => `<details class="team-share" data-share-details="${escapeHtml(share.id)}">
                    <summary><strong>${escapeHtml(share.name)}</strong>
                        <span class="task-meta">${SHARE_KINDS[share.kind]} · ${escapeHtml(share.shared_by)} · ${date(share)}</span></summary>
                    <div class="team-share-body">Loading…</div></details>`).join("")
                    || '<p class="task-meta">Your teammates have not shared anything yet.</p>'}</section>
            <section class="card"><h2>Share something of yours</h2>
                <form id="teamShare" class="billing-form">
                    <label>What <select name="kind">${Object.entries(SHARE_KINDS).map(([kind, name]) =>
                        `<option value="${kind}">${name}</option>`).join("")}</select></label>
                    <label>Which one <select name="item_id" required></select></label>
                    <button type="submit">Share with the team</button></form>
                <p class="task-meta" id="teamShareHint"></p></section>
            <section class="card"><h2>Shared by you</h2>
                ${data.mine.map(share => `<div class="billing-member"><div><strong>${escapeHtml(share.name)}</strong>
                    <div class="task-meta">${SHARE_KINDS[share.kind]} · ${date(share)}</div></div>
                    <button type="button" class="wf-secondary" data-team-action="stop" data-share="${escapeHtml(share.id)}"
                        data-name="${escapeHtml(share.name)}">Stop sharing</button></div>`).join("")
                    || '<p class="task-meta">You share nothing.</p>'}</section>`;
        fit(document.getElementById("teamShare"));
    };

    const run = async (control, work) => {
        control.disabled = true;
        message.textContent = "Working…";
        try {
            const text = await work();
            if (!signal.aborted) message.textContent = text;
        } catch (error) {
            if (!signal.aborted) message.textContent = error.message || "That did not work.";
        } finally {
            if (control.isConnected) control.disabled = false;
        }
    };

    holder.addEventListener("change", event => {
        if (event.target.name === "kind") fit(event.target.form);
    });
    // The event does not bubble, so it is caught on its way down.
    holder.addEventListener("toggle", async event => {
        const item = event.target.closest("[data-share-details]");
        if (!item?.open || event.target !== item) return;
        const body = item.querySelector(".team-share-body");
        try {
            const share = await api(`/team/shares/${encodeURIComponent(item.dataset.shareDetails)}`, { signal });
            body.innerHTML = renderShareDetails(share);
        } catch (error) {
            if (!signal.aborted) body.textContent = error.message || "This is not available.";
        }
    }, true);
    holder.addEventListener("submit", event => {
        event.preventDefault();
        const { kind, item_id: item } = event.target.elements;
        const name = item.selectedOptions[0].textContent;
        void run(event.target.querySelector("button"), async () => {
            await api("/team/shares", { method: "POST", body: { kind: kind.value, item_id: item.value } });
            await load();
            return `${name} is shared with your team.`;
        });
    });
    holder.addEventListener("click", event => {
        const button = event.target.closest("[data-team-action]");
        if (!button) return;
        const { teamAction: action, share, file, name } = button.dataset;
        if (action === "billing") return openNavigation("Billing & Team");
        if (action === "stop" && !window.confirm(`Stop sharing ${name}? Copies that teammates already made stay with them.`)) return;
        void run(button, async () => {
            const path = `/team/shares/${encodeURIComponent(share)}`;
            if (action === "stop") {
                await api(path, { method: "DELETE" });
                await load();
                return `${name} is no longer shared.`;
            }
            if (action === "copy") {
                const copy = await api(`${path}/copy`, { method: "POST", body: file ? { file_id: file } : {} });
                return copy.kind === "file" ? `Copied to your files as ${copy.name}.` : `${copy.name} is now one of your employees.`;
            }
            const url = URL.createObjectURL(await customerSession.download(`${path}/files/${encodeURIComponent(file)}`));
            const link = document.createElement("a");
            link.href = url;
            link.download = name;
            link.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
            return "Downloaded.";
        });
    });
    try { await load(); } catch (error) {
        if (!signal.aborted) holder.textContent = error.message || "Sharing is unavailable.";
    }
}
