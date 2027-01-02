/* Ratings of finished work and the scores of the AI employees that follow from them. */
const employeeScores = (() => {
    let data = null;

    async function load() {
        try { data = await api("/workforce/scores"); }
        catch { data = null; }  // The pages work without scores.
        document.querySelectorAll("[data-score-of]").forEach(element => {
            element.innerHTML = text(element.dataset.scoreOf, element.dataset.scoreParts === "true");
        });
    }

    const of = name => data?.agents[name];

    function badge(name) {
        const item = of(name);
        if (!item) return "";
        return item.score === null
            ? `<span class="task-meta">No score yet. ${item.jobs} of ${data.enough_jobs} jobs done in ${data.days} days.</span>`
            : `<span class="badge" title="From 0 to 100, for the last ${data.days} days">Score ${item.score}</span>`;
    }

    // What the score is made of, in the words of the customer.
    function parts(name) {
        const item = of(name);
        if (!item || !(item.jobs || item.rated)) return "";
        const lines = [`Finished ${item.finished} of ${item.jobs} ${item.jobs === 1 ? "job" : "jobs"}.`];
        if (item.checked) lines.push(`The Reviewer accepted ${item.first_time} of ${item.checked} the first time.`);
        const few = item.rated < data.enough_rated ? ` Ratings count from ${data.enough_rated} on.` : "";
        lines.push(item.rated ? `You rated ${item.good} of ${item.rated} as good.${few}` : "You have not rated any of this work yet.");
        return `<p class="task-meta">${lines.join(" ")} Outages and limits do not count against an employee.</p>`;
    }

    const text = (name, withParts) => badge(name) + (withParts ? parts(name) : "");
    const line = (name, withParts = false) =>
        `<div class="wf-score" data-score-of="${escapeHtml(name)}" data-score-parts="${withParts}">${text(name, withParts)}</div>`;

    function buttons(taskId, good) {
        const button = (value, text) => `<button type="button" class="wf-secondary" data-rate="${value}"
            aria-pressed="${good === value}">${text}</button>`;
        return `<span class="wf-rating" role="group" aria-label="Rate this work" data-rate-task="${escapeHtml(taskId)}">${
            button(1, "Good work")}${button(0, "Not good")}</span>`;
    }

    document.addEventListener("click", async event => {
        const pressed = event.target.closest("[data-rate]");
        if (!pressed) return;
        const taskId = pressed.closest("[data-rate-task]").dataset.rateTask;
        // Pressing the chosen button again takes the rating back.
        const good = pressed.getAttribute("aria-pressed") === "true" ? null : pressed.dataset.rate === "1";
        const show = update => document.querySelectorAll(`[data-rate-task="${CSS.escape(taskId)}"] [data-rate]`).forEach(update);
        show(button => { button.disabled = true; });
        try {
            await api(`/tasks/${encodeURIComponent(taskId)}/rating`, { method: "POST", body: { good } });
            show(button => {
                button.setAttribute("aria-pressed", String(good !== null && (button.dataset.rate === "1") === good));
                button.removeAttribute("title");
            });
            await load();
        } catch (error) {
            show(button => { button.title = error.message; });
            if (error.status !== 401) window.alert(error.message || "The rating could not be saved.");
        } finally {
            show(button => { button.disabled = false; });
        }
    });
    window.addEventListener("nex-session", event => { if (!event.detail?.active) data = null; });

    return { load, line, buttons };
})();
