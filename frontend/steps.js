// The Computer Agent inside a workflow: choosing a computer for an objective, and the exact steps it asks for.
const STEP_OUTCOMES = {
    done: "done", not_as_expected: "stopped here, the page was not as expected", failed: "not done",
    refused: "not allowed, not done", unknown: "not known whether this happened",
};
const STEP_RULES = {
    exact: () => "Do not ask again for exactly these steps on this computer, for 30 days",
    looking: item => `Do not ask again when steps only look at pages on ${item.hosts.join(", ")}, for 30 days`,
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
            <div data-computer-recordings hidden>
                <label>Start from a recording (optional)<select data-computer-recording></select></label>
                <div data-computer-recorded></div></div>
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
            <p class="task-meta">It writes down every step first. Nothing happens on your computer until you approve those exact steps, unless you made a rule for them.</p>
        </div></details>`;
}

async function setUpComputerOption(holder, signal) {
    if (!holder || !customerSession.active()) return;
    holder.innerHTML = computerOption();
    const note = holder.querySelector("[data-computer-note]");
    const select = holder.querySelector("[data-computer-id]");
    try {
        const options = signal ? { signal } : {};
        const [{ computers = [] }, { recordings = [] }] = (await Promise.all([
            api("/workforce/computers", options), api("/computer/recordings", options)])).map(data => data || {});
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
            if (holder.querySelector("[data-computer-recording]").value) useRecording();
        });
        const useRecording = setUpRecordings(holder, recordings);
        holder.querySelector("[data-computer-fields]").hidden = false;
    } catch (error) {
        if (holder.isConnected) note.textContent = error.message || "Your computers could not be loaded.";
    }
}

// Returns a function that fills the form from the chosen recording.
function setUpRecordings(holder, recordings) {
    const select = holder.querySelector("[data-computer-recording]");
    const area = holder.querySelector("[data-computer-recorded]");
    const goal = holder.querySelector("[data-computer-goal]");
    const show = () => {
        holder.querySelector("[data-computer-recordings]").hidden = !recordings.length;
        select.innerHTML = '<option value="">No, write new steps</option>' + recordings.map(item =>
            `<option value="${escapeHtml(item.id)}">${escapeHtml(item.name)}</option>`).join("");
        area.innerHTML = "";
        area.recordedSteps = undefined;
    };
    const chosen = () => recordings.find(item => item.id === select.value);
    const fill = () => {
        const recording = chosen();
        area.recordedSteps = recording?.steps;
        area.innerHTML = recording ? renderRecordedSteps(recording) : "";
        if (!recording) return;
        holder.querySelector("[data-computer-hosts]").value = recording.hosts.join(", ");
        if (!goal.value.trim()) goal.value = `Repeat the recording “${recording.name}” and report the result.`;
        holder.querySelectorAll("[data-computer-sign-in-list] input").forEach(input => {
            input.checked = recording.sign_ins.includes(input.value);
        });
        const missing = recording.sign_ins.filter(site => ![...holder.querySelectorAll(
            "[data-computer-sign-in-list] input")].some(input => input.value === site));
        if (missing.length) area.querySelector("[data-recording-message]").textContent =
            `It was recorded while signed in to ${missing.join(", ")}. This computer has no saved sign-in for that.`;
    };
    select.addEventListener("change", fill);
    area.addEventListener("click", async event => {
        const recording = chosen();
        if (!event.target.closest("[data-recording-delete]") || !recording) return;
        if (!window.confirm(`Delete the recording “${recording.name}”?`)) return;
        try {
            await api(`/computer/recordings/${encodeURIComponent(recording.id)}`, { method: "DELETE" });
            recordings.splice(recordings.indexOf(recording), 1);
            show();
        } catch (error) {
            area.querySelector("[data-recording-message]").textContent = error.message || "The recording could not be deleted.";
        }
    });
    show();
    return fill;
}

const RECORDED_VALUES = { open: "url", fill: "value", select: "value" };

function renderRecordedSteps(recording) {
    return `<ol class="computer-steps">${recording.steps.map((step, index) => `<li><span>${escapeHtml(step.text)}</span>
            ${RECORDED_VALUES[step.do] ? `<input data-recorded-step="${index}" maxlength="2000" autocomplete="off"
                aria-label="Value for step ${index + 1}" value="${escapeHtml(step[RECORDED_VALUES[step.do]])}">` : ""}</li>`).join("")}</ol>
        <p class="task-meta">You can change the addresses and texts for this time. These steps run first, and you approve them like any others.</p>
        <button type="button" class="wf-secondary" data-recording-delete>Delete this recording</button>
        <span class="wf-message" data-recording-message role="status"></span>`;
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
    const area = holder.querySelector("[data-computer-recorded]");
    const steps = (area.recordedSteps || []).map(({ text, ...step }, index) => {
        const input = area.querySelector(`[data-recorded-step="${index}"]`);
        return input ? { ...step, [RECORDED_VALUES[step.do]]: input.value } : step;
    });
    return { device_record_id: id, hosts, goal, sign_ins: signIns, ...(steps.length ? { steps } : {}),
        when: holder.querySelector("[data-computer-when]").value };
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
        ${item.by_rule ? '<p class="task-meta">Approved by a rule you made. You can delete your rules under Approvals.</p>' : ""}
        ${item.open ? `<p class="task-meta">Nothing was done yet. Approving runs exactly these steps, once, and stops at the first surprise.</p>
            ${item.rules?.length ? `<label class="computer-remember">Next time<select data-steps-remember="${id}">
                <option value="">Ask me again</option>${item.rules.map(kind =>
                    `<option value="${escapeHtml(kind)}">${escapeHtml(STEP_RULES[kind](item))}</option>`).join("")}</select></label>` : ""}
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
        const remember = stepsDecision === "approve" && button.closest("article").querySelector("[data-steps-remember]")?.value;
        await api(`/computer/steps/${encodeURIComponent(stepsId)}/${stepsDecision}`, {
            method: "POST", body: { digest: stepsDigest, ...(remember ? { remember } : {}) },
        });
        return stepsDecision === "approve" ? "Approved. The steps are starting on your computer." : "Refused. Nothing was done.";
    } catch (error) {
        buttons.forEach(item => { item.disabled = false; });
        return error.message || "The decision could not be saved.";
    }
}

// One form for each task whose steps are over and where something worked.
function renderRecordingForms(lists) {
    const tasks = new Map();
    for (const item of lists) {
        const task = tasks.get(item.task_id) || { done: 0 };
        task.done += item.steps.filter(step => step.outcome === "done").length;
        tasks.set(item.task_id, task);
    }
    return [...tasks].filter(([, task]) => task.done).map(([id, task]) => `
        <form class="wf-form" data-record-task="${escapeHtml(id)}"><label>Save ${task.done === 1
            ? "the step" : `the ${task.done} steps`} that worked as a recording
            <input name="name" maxlength="120" required autocomplete="off" placeholder="For example: Weekly price check"></label>
            <p class="task-meta">Typed texts are saved too. You can choose the recording the next time you let the Computer Agent work.</p>
            <div class="wf-buttons"><button class="wf-secondary">Save recording</button></div></form>`).join("");
}

async function saveRecording(form) {
    const name = new FormData(form).get("name").trim();
    await api("/computer/recordings", { method: "POST", body: { task_id: form.dataset.recordTask, name } });
    form.reset();
    return `Saved as “${name}”. Choose it when you let the Computer Agent work again.`;
}

function renderComputerRules(rules) {
    if (!rules.length) return "";
    const day = value => escapeHtml(new Date(value * 1000).toLocaleDateString());
    return `<div class="card-header"><div><h2>Steps you are not asked about again</h2>
            <span class="task-meta">You made these rules while approving. Forms are never sent without asking you.</span></div></div>
        ${rules.map(rule => `<article class="wf-task"><div class="wf-task-top"><div><h3>${rule.kind === "exact"
            ? `Exactly these steps: ${escapeHtml(rule.label)}` : "Only looking at pages"}</h3>
            <span class="task-meta">${escapeHtml(rule.device_name)} · ${rule.hosts.map(escapeHtml).join(", ")} · until ${day(rule.expires_at)}
                · ${rule.uses ? `used ${rule.uses === 1 ? "once" : `${Number(rule.uses)} times`}, last on ${day(rule.last_used_at)}`
                    : "not used yet"}</span></div>
            <button type="button" class="wf-secondary danger" data-rule-delete="${escapeHtml(rule.id)}">Delete rule</button></div>
        </article>`).join("")}`;
}
