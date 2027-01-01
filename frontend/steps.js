// The Computer Agent inside a workflow: choosing a computer for an objective, and the exact steps it asks for.
const STEP_OUTCOMES = {
    done: "done", not_as_expected: "stopped here, the page was not as expected", failed: "not done",
    refused: "not allowed, not done", unknown: "not known whether this happened",
};
const STEP_STATES = {
    waiting: "Waits for you", approved: "Approved, starting", running: "Working on your computer", completed: "All steps done",
    stopped: "Stopped", uncertain: "Outcome unknown", rejected: "Refused by you", withdrawn: "Withdrawn",
};

function computerOption() {
    return `<details class="computer-option"><summary>Let the Computer Agent work in a browser on your computer
            <span class="task-meta">(optional)</span></summary>
        <p class="task-meta" data-computer-note>Loading your computers…</p>
        <div data-computer-fields hidden>
            <label>Computer<select data-computer-id></select></label>
            <label>Websites for this job, separated by commas
                <input data-computer-hosts maxlength="2000" autocomplete="off"></label>
            <fieldset data-computer-sign-ins hidden><legend>Use your saved sign-in (optional)</legend>
                <div data-computer-sign-in-list></div>
                <p class="task-meta">Pages then open in your own account, and what they show goes to your AI provider.
                    Without this, the Computer Agent starts signed out everywhere.</p></fieldset>
            <label>What should it do there?
                <textarea data-computer-goal maxlength="2000" rows="2"
                    placeholder="For example: Find the opening hours on the contact page."></textarea></label>
            <label>When?<select data-computer-when>
                <option value="first">First, so the others can use what it finds</option>
                <option value="last">Last, after the other work is done</option></select></label>
            <p class="task-meta">It writes down every step first. Nothing happens on your computer until you approve those exact steps.</p>
        </div></details>`;
}

async function setUpComputerOption(holder, signal) {
    if (!holder || !customerSession.active()) return;
    holder.innerHTML = computerOption();
    const note = holder.querySelector("[data-computer-note]");
    const select = holder.querySelector("[data-computer-id]");
    try {
        const { computers = [] } = await api("/workforce/computers", signal ? { signal } : {}) || {};
        if (!holder.isConnected) return;
        const ready = computers.filter(item => !item.problem);
        const blocked = computers.filter(item => item.problem).map(item => `${item.name}: ${item.problem}`);
        note.textContent = !computers.length ? "No computer is paired yet. You can pair one on the Devices page."
            : blocked.length ? `${blocked.join(" ")} You can change this on the Devices page.` : "";
        note.hidden = !note.textContent;
        if (!ready.length) return;
        select.innerHTML = '<option value="">Do not use a computer</option>' + ready.map(item =>
            `<option value="${escapeHtml(item.id)}">${escapeHtml(item.name)}${item.connected ? "" : " (not connected now)"}</option>`).join("");
        select.addEventListener("change", () => {
            const chosen = ready.find(item => item.id === select.value);
            holder.querySelector("[data-computer-hosts]").value = (chosen?.hosts || []).join(", ");
            const saved = chosen?.sign_ins || [];
            holder.querySelector("[data-computer-sign-ins]").hidden = !saved.length;
            holder.querySelector("[data-computer-sign-in-list]").innerHTML = saved.map(item =>
                `<label class="computer-sign-in"><input type="checkbox" value="${escapeHtml(item.site)}"> ${escapeHtml(item.site)}
                    <span class="task-meta">until ${escapeHtml(new Date(item.expires_at * 1000).toLocaleDateString())}</span></label>`).join("");
        });
        holder.querySelector("[data-computer-fields]").hidden = false;
    } catch (error) {
        if (holder.isConnected) note.textContent = error.message || "Your computers could not be loaded.";
    }
}

// Returns null when no computer was chosen. Throws a message for the person when something is missing.
function readComputerOption(holder) {
    const id = holder?.querySelector("[data-computer-id]")?.value;
    if (!id) return null;
    const hosts = holder.querySelector("[data-computer-hosts]").value.split(/[\s,]+/).filter(Boolean);
    const goal = holder.querySelector("[data-computer-goal]").value.trim();
    if (!goal) throw new Error("Describe what the Computer Agent should do on your computer.");
    if (!hosts.length) throw new Error("Enter at least one website for the Computer Agent.");
    const signIns = [...holder.querySelectorAll("[data-computer-sign-in-list] input:checked")].map(item => item.value);
    return { device_record_id: id, hosts, goal, sign_ins: signIns, when: holder.querySelector("[data-computer-when]").value };
}

function renderComputerSteps(item, { stop = false } = {}) {
    const id = escapeHtml(item.id);
    const notRun = ["stopped", "uncertain", "rejected", "withdrawn"].includes(item.status);
    return `<article class="wf-task" data-steps="${id}">
        <div class="wf-task-top"><div><h3>${escapeHtml(item.goal)}</h3>
            <span class="task-meta">${escapeHtml(item.agent)} · ${escapeHtml(item.device_name)} · list ${item.round}
                · ${escapeHtml(item.title)}</span></div>
            <span class="badge">${escapeHtml(STEP_STATES[item.status] || item.status)}</span></div>
        ${item.reason ? `<p class="task-meta"><b>${escapeHtml(item.reason)}</b></p>` : ""}
        ${item.earlier?.length ? `<details class="connection-tools"><summary>Already done for this task (${item.earlier.length})</summary>
            <ol class="task-meta">${item.earlier.map(step =>
                `<li>${escapeHtml(step.text)}: ${escapeHtml(STEP_OUTCOMES[step.outcome] || step.outcome)}</li>`).join("")}</ol></details>` : ""}
        <ol class="computer-steps">${item.steps.map(step => `<li class="${escapeHtml(step.outcome || "open")}">
            <span>${escapeHtml(step.text)}</span>
            ${step.expect ? `<small>The page must then show “${escapeHtml(step.expect)}”.</small>` : ""}
            ${step.outcome ? `<small><b>${escapeHtml(STEP_OUTCOMES[step.outcome] || step.outcome)}</b>${
                step.detail ? ` · ${escapeHtml(step.detail)}` : ""}</small>` : notRun ? "<small>not run</small>" : ""}</li>`).join("")}</ol>
        ${item.open ? `<p class="task-meta">Nothing was done yet. Approving runs exactly these steps, once, and stops at the first surprise.</p>
            <div class="wf-buttons">
                <button type="button" data-steps-decision="approve" data-steps-id="${id}"
                    data-steps-digest="${escapeHtml(item.digest)}">Approve these ${item.steps.length} steps</button>
                <button type="button" class="wf-secondary danger" data-steps-decision="reject" data-steps-id="${id}"
                    data-steps-digest="${escapeHtml(item.digest)}">Refuse</button></div>` : ""}
        ${stop && ["approved", "running"].includes(item.status)
            ? '<div class="wf-buttons"><button type="button" class="danger" data-steps-stop>Stop now</button></div>' : ""}
    </article>`;
}

// Handles the two decision buttons. Returns the text to show.
async function decideComputerSteps(event) {
    const button = event.target.closest("[data-steps-decision]");
    const buttons = button.closest("article").querySelectorAll("button");
    buttons.forEach(item => { item.disabled = true; });
    try {
        const { stepsId, stepsDecision, stepsDigest } = button.dataset;
        await api(`/computer/steps/${encodeURIComponent(stepsId)}/${stepsDecision}`, {
            method: "POST", body: { digest: stepsDigest },
        });
        return stepsDecision === "approve" ? "Approved. The steps are starting on your computer." : "Refused. Nothing was done.";
    } catch (error) {
        buttons.forEach(item => { item.disabled = false; });
        return error.message || "The decision could not be saved.";
    }
}
