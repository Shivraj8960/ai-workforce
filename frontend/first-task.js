// Leads a new customer to the first finished file. The server derives every step from what really
// happened, so the guide never claims progress. This browser only remembers that it was hidden.
let firstTaskTimer;

function firstTaskSteps({ model, work, file, examples }) {
    const status = work?.status;
    const planned = Boolean(work);
    const started = planned && !["draft", "needs_clarification", "approved"].includes(status);
    const open = (label, secondary = "") =>
        `<button type="button" ${secondary && 'class="wf-secondary"'} data-first-task="open">${label}</button>`;
    const review = {
        needs_clarification: ["Your team needs to know more before it can plan. Open the plan and describe the result you want.", "Open the plan"],
        approved: work?.approval_expired
            ? ["Your approval has expired. Open the plan and renew it, then start the work.", "Open the plan"]
            : ["You approved the plan. Nothing runs until you press “Start approved workflow”.", "Open the plan"],
    }[status] || ["Read who does what. Approve the plan if you agree, then start it. Nothing runs before that.", "Review the plan"];
    const result = {
        completed: file
            ? [`Your team finished <strong>${escapeHtml(file.name)}</strong>.`,
                `<button type="button" data-first-task="download">Download the file</button>${open("Open the work", "secondary")}`]
            : ["Your team finished. This work has no file, so read the result there.", open("Open the work")],
        paused: ["The work is paused. Open it to let it continue.", open("Open the work")],
        failed: ["The work failed. Open it to see why and to prepare another try, or describe something else below.", open("See what happened")],
        stopped: ["The work was stopped. Open it to see where it was, or describe something else below.", open("See what happened")],
    }[status] || ["Your team is working. This page updates by itself. If an employee needs your decision, it waits under Approvals.",
        open("Watch the work", "secondary")];
    return [
        { title: "Get an AI model ready", done: model.ready,
            text: model.ready ? "" : escapeHtml(model.message),
            controls: `<button type="button" data-first-task="${model.problem === "permission" ? "permission" : "model"}">${
                model.problem === "permission" ? "Read and decide" : "Open AI Models"}</button>` },
        { title: "Say what you need", done: planned,
            text: "Write it in your own words in the field below, or begin with an example and change it.",
            controls: examples.map((example, index) =>
                `<button type="button" class="wf-secondary" data-first-task="example" data-example="${index}">${escapeHtml(example.label)}</button>`).join("") },
        { title: "Review and start the plan", done: started, text: review[0], controls: open(review[1]) },
        { title: "Get the finished work", done: status === "completed", text: result[0], controls: result[1] },
    ];
}

function firstTaskHtml(data) {
    const steps = firstTaskSteps(data);
    const finished = data.work?.status === "completed";
    const current = finished ? steps.length - 1 : steps.findIndex(step => !step.done);
    return `<div class="card-header"><div><h2 id="firstTaskTitle">${finished ? "Your first task is done" : "Your first task"}</h2>
            <span class="task-meta">${finished ? "Describe the next one below whenever you like." : "Four steps to your first result."}</span></div>
            <button type="button" class="wf-secondary" data-first-task="hide">Hide this guide</button></div>
        <ol class="first-task-steps">${steps.map((step, index) => `
            <li class="${step.done ? "done" : ""} ${index === current ? "current" : ""}" ${index === current ? 'aria-current="step"' : ""}>
                <span class="first-task-mark" aria-hidden="true">${step.done ? "✓" : index + 1}</span>
                <div><strong>${step.title}</strong>${step.done ? '<span class="sr-only"> (done)</span>' : ""}
                    ${index === current ? `<p>${step.text}</p><div class="wf-buttons">${step.controls}</div>` : ""}</div></li>`).join("")}</ol>
        <p class="task-meta" id="firstTaskMessage" role="status" aria-live="polite"></p>`;
}

async function loadFirstTask(background = false) {
    clearTimeout(firstTaskTimer);
    const holder = document.getElementById("firstTask");
    if (!holder || !customerSession.active()) return;
    const again = () => { firstTaskTimer = setTimeout(() => void loadFirstTask(true), 5000); };
    let data;
    try {
        data = document.hidden && background ? null : await api("/first-task", { background });
    } catch {
        if (background && holder.isConnected) again();  // The guide is help, never a reason for an error message.
        return;
    }
    if (!holder.isConnected || !customerSession.active()) return;
    if (!data) return again();
    const hidden = `nex-ai:first-task:${data.customer}`;
    if (!data.show || localStorage.getItem(hidden) === "hidden") {
        holder.hidden = true;
        return;
    }
    const html = firstTaskHtml(data);
    if (holder.shownHtml !== html) holder.innerHTML = holder.shownHtml = html;
    holder.hidden = false;
    holder.onclick = async event => {
        const button = event.target.closest("[data-first-task]");
        if (!button) return;
        const action = button.dataset.firstTask;
        if (action === "hide") {
            clearTimeout(firstTaskTimer);
            localStorage.setItem(hidden, "hidden");
            holder.hidden = true;
        } else if (action === "model") {
            openNavigation("AI Models");
        } else if (action === "permission") {
            window.nexOpenKnowledgeSection = "settings";
            openNavigation("Knowledge");
        } else if (action === "open") {
            window.nexOpenWorkflowId = data.work.id;
            openNavigation("Workforce");
        } else if (action === "example") {
            const field = document.getElementById("ccObjective");
            const written = field.value.trim();
            if (written && !data.examples.some(example => example.objective === written)
                && !window.confirm("Replace what you wrote with this example?")) return;
            field.value = data.examples[Number(button.dataset.example)].objective;
            field.focus();
            field.scrollIntoView({ block: "center" });
        } else if (action === "download") {
            button.disabled = true;
            const message = document.getElementById("firstTaskMessage");
            try {
                const url = URL.createObjectURL(await customerSession.download(data.file.download));
                const link = document.createElement("a");
                link.href = url;
                link.download = data.file.name;
                link.click();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
                message.textContent = "Downloaded.";
            } catch (error) {
                message.textContent = error.message || "The download failed.";
            } finally {
                button.disabled = false;
            }
        }
    };
    if (["queued", "running"].includes(data.work?.status)) again();
}
