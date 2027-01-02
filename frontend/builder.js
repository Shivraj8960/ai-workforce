/* The visual plan builder. It only prepares a plan: the server checks it on saving, and the
   customer still has to approve the saved plan. */

// Changes to a plan without any page. Every change returns a new plan or throws a readable error.
const planChanges = (() => {
    const WAIT_LIMIT = 16;
    const copy = plan => JSON.parse(JSON.stringify(plan));
    const find = (plan, key) => plan.tasks.find(task => task.key === key);

    // Stages of work: a step stands one stage behind the last step that it waits for.
    function stages(plan) {
        const levels = {};
        const level = (key, path = []) => {
            if (key in levels) return levels[key];
            const waits = (find(plan, key).dependencies || []).filter(item => find(plan, item) && !path.includes(item));
            return levels[key] = waits.length ? 1 + Math.max(...waits.map(item => level(item, [...path, key]))) : 0;
        };
        const result = [];
        for (const task of plan.tasks) (result[level(task.key)] ||= []).push(task.key);
        return result;
    }

    // Every step that waits for this one, directly or through others.
    function followers(plan, key) {
        const found = new Set();
        const queue = [key];
        while (queue.length) {
            const current = queue.pop();
            for (const task of plan.tasks) {
                if (task.dependencies?.includes(current) && !found.has(task.key)) {
                    found.add(task.key);
                    queue.push(task.key);
                }
            }
        }
        return found;
    }

    function wait(task, keys) {
        const all = [...new Set([...(task.dependencies || []), ...keys])];
        if (all.length > WAIT_LIMIT) throw new Error(`“${task.title}” can wait for at most ${WAIT_LIMIT} steps.`);
        task.dependencies = all;
    }

    function connect(plan, from, to) {
        const next = copy(plan);
        const first = find(next, from);
        const second = find(next, to);
        if (!first || !second) throw new Error("This step is no longer in the plan.");
        if (from === to) throw new Error("A step cannot wait for itself.");
        if (second.dependencies?.includes(from)) throw new Error(`“${second.title}” already waits for “${first.title}”.`);
        if (followers(next, to).has(from)) {
            throw new Error(`“${first.title}” already comes after “${second.title}”. Steps cannot wait for each other.`);
        }
        wait(second, [from]);
        return next;
    }

    function disconnect(plan, from, to) {
        const next = copy(plan);
        const task = find(next, to);
        task.dependencies = task.dependencies.filter(key => key !== from);
        return next;
    }

    // Steps that waited for this one wait for what it waited for, so the order of the rest stays.
    // Steps in `keep` go on waiting for it too, because they still need its result.
    function unlink(plan, key, keep = []) {
        const before = find(plan, key).dependencies || [];
        for (const task of plan.tasks) {
            if (!task.dependencies?.includes(key)) continue;
            if (!keep.includes(task.key)) task.dependencies = task.dependencies.filter(item => item !== key);
            wait(task, before);
        }
    }

    const formats = plan => new Set(plan.tasks.flatMap(task => (task.deliverables || []).map(file => file.format)));

    // The plan may only promise files that one of its steps makes.
    function keepPromises(plan) {
        const made = formats(plan);
        plan.expected_deliverables = (plan.expected_deliverables || []).filter(file => made.has(file.format));
        return plan;
    }

    function remove(plan, key) {
        if (plan.tasks.length === 1) throw new Error("A plan needs at least one step.");
        const next = copy(plan);
        unlink(next, key);
        next.tasks = next.tasks.filter(task => task.key !== key);
        return keepPromises(next);
    }

    // Put a step into a stage, or into a new stage in front of it. It then waits for everything in
    // the stage before, and everything in the stage after waits for it.
    function move(plan, key, stage, own = false) {
        const layout = stages(plan);
        const at = layout.findIndex(keys => keys.includes(key));
        // Already there: in this stage, or alone in a stage that touches the gap.
        if (own ? layout[at].length === 1 && (stage === at || stage === at + 1) : stage === at) return plan;
        return place(plan, layout, key, stage, own);
    }

    function place(plan, layout, key, stage, own) {
        const others = index => (layout[index] || []).filter(item => item !== key);
        // Its own stage becomes empty when it stood alone there, so look one further.
        const filled = (index, step) => {
            while (index >= 0 && index < layout.length && !others(index).length) index += step;
            return others(index);
        };
        const before = filled(stage - 1, -1);
        const after = filled(own ? stage : stage + 1, 1);
        const next = copy(plan);
        unlink(next, key, layout.slice(own ? stage : stage + 1).flat());
        const task = find(next, key);
        task.dependencies = [];
        wait(task, before);
        for (const item of after) wait(find(next, item), [key]);
        return next;
    }

    // Without a stage the new step comes last.
    function add(plan, agent, room, stage = stages(plan).length, own = true) {
        const layout = stages(plan);
        const next = copy(plan);
        let number = 1;
        while (find(next, `step-${number}`)) number += 1;
        next.tasks.push({
            key: `step-${number}`, title: "New step", description: "", assigned_to: agent, dependencies: [],
            priority: "medium", tool: null, arguments: {}, allowed_tools: [], review: false,
            completion_criteria: ["Address the assigned task focus."], deliverables: [],
            estimated_tokens: Math.max(256, Math.min(4096, room)), estimated_seconds: 300, retry_limit: 1
        });
        return place(next, layout, next.tasks.at(-1).key, stage, own);
    }

    // An employee keeps only the tools that they may hold themselves.
    function assign(plan, key, agent) {
        const next = copy(plan);
        const task = find(next, key);
        if (fixed(task)) throw new Error(`“${task.title}” can only be done by ${task.assigned_to}.`);
        task.assigned_to = agent.name;
        task.allowed_tools = (task.allowed_tools || []).filter(name =>
            agent.tools.includes(name) || name === "read_attachment" && agent.reads_attachments);
        return next;
    }

    // Work on a computer and typed tools belong to one employee.
    const fixed = task => Boolean(task.computer || task.tool);
    const total = (plan, name) => plan.tasks.reduce((sum, task) => sum + (Number(task[name]) || 0), 0);

    // The estimates of the whole plan follow the changes of its steps.
    function totals(plan, original) {
        const next = copy(plan);
        for (const name of ["estimated_tokens", "estimated_seconds"]) {
            const change = total(plan, name) - total(original, name);
            if (change) next[name] = Math.max(1, original[name] + change, name === "estimated_tokens" ? total(plan, name) : 1);
        }
        if (original.estimated_cost_micros != null) {
            next.estimated_cost_micros = Math.ceil(
                original.estimated_cost_micros * next.estimated_tokens / original.estimated_tokens);
        }
        return next;
    }

    function problems(plan, original, budget, maxTasks = 50) {
        const found = [];
        for (const task of plan.tasks) {
            if (!task.title.trim()) found.push({ key: task.key, text: "A step has no name." });
            if (!task.description.trim()) found.push({ key: task.key, text: `“${task.title}” has no instructions yet.` });
            if (!task.completion_criteria.length) found.push({ key: task.key, text: `“${task.title}” does not say when it is done.` });
            if (!Number.isSafeInteger(task.estimated_tokens) || task.estimated_tokens < 1 || task.estimated_tokens > 200000) {
                found.push({ key: task.key, text: `The token limit of “${task.title}” must be between 1 and 200,000.` });
            }
            for (const file of task.deliverables || []) {
                const stem = file.name.slice(0, -file.format.length - 1);
                if (!file.name.endsWith("." + file.format) || !/^[\p{L}\p{N}_ -]{1,120}$/u.test(stem)) {
                    found.push({ key: task.key, text: `“${file.name}” is not a usable file name. Use letters, numbers, spaces and dashes.` });
                }
            }
        }
        const names = plan.tasks.flatMap(task => (task.deliverables || []).map(file => file.name.toLowerCase()));
        if (new Set(names).size !== names.length) found.push({ text: "Two files have the same name." });
        if (plan.tasks.length > maxTasks) found.push({ text: `A plan can have at most ${maxTasks} steps.` });
        const tokens = totals(plan, original).estimated_tokens;
        if (tokens > budget) {
            found.push({ text: `The steps may use ${tokens.toLocaleString("en-US")} tokens, but this workflow has only ${
                budget.toLocaleString("en-US")}. Lower the token limit of a step.` });
        }
        return found;
    }

    return { stages, followers, connect, disconnect, remove, move, add, assign, totals, problems, keepPromises, fixed, copy, find };
})();

// The window of the builder. Dragging uses pointer events, so it works with a finger as well.
// Everything that can be dragged can also be chosen in the panel of a step.
async function openPlanBuilder(workflowId, { signal, onSaved }) {
    const route = `/workflows/${encodeURIComponent(workflowId)}`;
    const [{ workflow }, options] = await Promise.all([api(route), api("/workforce/plan-options")]);
    if (signal.aborted || !customerSession.active()) return;
    if (!["draft", "needs_clarification"].includes(workflow.status)) {
        throw new Error("This plan is approved and can no longer be changed.");
    }
    const original = workflow.plan;
    // After a replan, steps of the first run are part of its record and have to stay.
    const kept = new Set(workflow.replans ? original.tasks.map(task => task.key) : []);
    const agents = options.agents.filter(agent => agent.specialty !== "computer_agent");
    const attachments = original.tasks.some(task => task.allowed_tools?.includes("read_attachment"));
    let plan = planChanges.copy(original);
    let history = [];
    let selected = null;
    let drag = null;
    let saving = false;
    const closed = new AbortController();

    const dialog = document.createElement("dialog");
    dialog.className = "workspace-dialog plan-builder";
    dialog.setAttribute("aria-labelledby", "planBuilderTitle");
    dialog.innerHTML = `
        <div class="pb-head"><div><h2 id="planBuilderTitle">Plan builder</h2>
            <p class="task-meta">Drag a step to another stage. Drag its round handle to a step that should wait for it.
                Drag an employee onto a step, or into the plan for a new step. Without dragging, choose a step to change it.</p></div>
            <button type="button" class="icon-button" data-pb="close" aria-label="Close the plan builder">×</button></div>
        <div class="pb-people" role="group" aria-label="Employees">${agents.map(agent => `
            <button type="button" class="pb-person" data-pb-person="${escapeHtml(agent.name)}"
                title="Add a step for ${escapeHtml(agent.name)}"><span aria-hidden="true">+</span> ${escapeHtml(agent.name)}</button>`).join("")}</div>
        <div class="pb-body"><div class="pb-canvas" tabindex="-1"></div><div class="pb-panel"></div></div>
        <div class="pb-foot"><div class="pb-state"><p class="pb-tokens task-meta"></p><ul class="pb-problems"></ul>
            <p class="wf-message" role="status" aria-live="polite"></p></div>
            <div class="wf-buttons"><button type="button" class="wf-secondary" data-pb="undo">Undo</button>
                <button type="button" data-pb="save">Save plan</button></div>
            <div class="pb-discard" hidden><span>Your changes are not saved.</span>
                <button type="button" class="wf-secondary" data-pb="stay">Keep editing</button>
                <button type="button" class="wf-secondary" data-pb="discard">Discard changes</button></div></div>`;
    const canvas = dialog.querySelector(".pb-canvas");
    const panel = dialog.querySelector(".pb-panel");
    const part = name => dialog.querySelector(name);
    const say = text => { part(".wf-message").textContent = text; };
    const task = key => planChanges.find(plan, key);
    const title = key => task(key)?.title || key;
    const changed = () => JSON.stringify(plan) !== JSON.stringify(original);
    const names = keys => keys.map(key => `“${title(key)}”`).join(", ");

    function drawLines() {
        const svg = canvas.querySelector("svg");
        if (!svg) return;
        const board = canvas.querySelector(".pb-board");
        svg.setAttribute("width", board.scrollWidth);
        svg.setAttribute("height", board.scrollHeight);
        const origin = board.getBoundingClientRect();
        const place = Object.fromEntries([...board.querySelectorAll("[data-pb-step]")].map(card => {
            const box = card.getBoundingClientRect();
            return [card.dataset.pbStep, {
                left: box.left - origin.left, right: box.right - origin.left, top: box.top - origin.top,
                middle: box.top - origin.top + box.height / 2
            }];
        }));
        svg.innerHTML = plan.tasks.flatMap(item => (item.dependencies || []).filter(key => place[key]).map(key => {
            const from = place[key];
            const to = place[item.key];
            const bend = Math.max(18, (to.left - from.right) / 2);
            // A line that skips a stage goes over the cards in between, or it would disappear behind them.
            const between = Object.values(place).filter(card => card.left > from.right && card.right < to.left);
            const over = between.length ? (Math.min(from.middle, to.middle) - Math.min(...between.map(card => card.top)) + 16) / .75 : 0;
            const [start, end] = [from.middle - Math.max(0, over), to.middle - Math.max(0, over)];
            const line = `M${from.right} ${from.middle}C${from.right + bend} ${start} ${to.left - bend} ${end} ${to.left} ${to.middle}`;
            const active = selected === key || selected === item.key ? " active" : "";
            return `<g class="pb-line${active}" data-pb-from="${escapeHtml(key)}" data-pb-to="${escapeHtml(item.key)}">
                <title>${escapeHtml(`${item.title} waits for ${title(key)}. Click to remove this connection.`)}</title>
                <path class="pb-line-reach" d="${line}"/><path class="pb-line-mark" d="${line}"/></g>`;
        })).join("");
    }

    function drawBoard() {
        const layout = planChanges.stages(plan);
        const top = canvas.scrollTop;
        const left = canvas.scrollLeft;
        const gap = (index, text) => `<div class="pb-gap" data-pb-gap="${index}"><span>${text}</span></div>`;
        canvas.innerHTML = `<div class="pb-board"><svg aria-hidden="true"></svg>${layout.map((keys, index) => `
            ${gap(index, index ? "New stage in between" : "New first stage")}
            <section class="pb-stage" data-pb-stage="${index}" aria-label="Stage ${index + 1}"><h3>Stage ${index + 1}</h3>${keys.map(key => {
                const item = task(key);
                return `<article class="pb-step${selected === key ? " selected" : ""}" data-pb-step="${escapeHtml(key)}">
                    <span class="pb-grip" aria-hidden="true">⠿</span>
                    <button type="button" class="pb-open" data-pb-open="${escapeHtml(key)}" data-pb-focus="open-${escapeHtml(key)}"
                        aria-pressed="${selected === key}">${escapeHtml(item.title || "Step without a name")}</button>
                    <small>${escapeHtml(item.assigned_to)}${item.review ? " · checked by the Reviewer" : ""}</small>
                    ${item.deliverables?.length ? `<small>Makes ${item.deliverables.map(file => escapeHtml(file.name)).join(", ")}</small>` : ""}
                    ${item.dependencies?.length ? `<small class="pb-waits">Waits for ${item.dependencies.map(name => escapeHtml(title(name))).join(", ")}</small>` : ""}
                    <span class="pb-handle" data-pb-handle="${escapeHtml(key)}" aria-hidden="true" title="Drag to the step that should wait for this one"></span>
                </article>`;
            }).join("")}</section>`).join("")}${gap(layout.length, "New last stage")}</div>`;
        canvas.scrollTop = top;
        canvas.scrollLeft = left;
        drawLines();
    }

    function drawPanel() {
        const item = selected && task(selected);
        if (!item) {
            panel.innerHTML = '<p class="task-meta">Choose a step to change its name, instructions, employee, order, files and tools.</p>';
            return;
        }
        const key = item.key;
        const layout = planChanges.stages(plan);
        const at = layout.findIndex(keys => keys.includes(key));
        const later = planChanges.followers(plan, key);
        const fixed = planChanges.fixed(item);
        const agent = agents.find(entry => entry.name === item.assigned_to);
        const tools = [...new Set([...(item.allowed_tools || []), ...(agent && !fixed ? agent.tools : []),
            ...(agent?.reads_attachments && attachments && !fixed ? ["read_attachment"] : [])])];
        const people = agents.some(entry => entry.name === item.assigned_to) ? agents : [{ name: item.assigned_to }, ...agents];
        const box = (kind, value, text, checked, disabled = false) => `<label class="wf-check"><input type="checkbox"
            data-pb-${kind}="${escapeHtml(value)}" data-pb-focus="${kind}-${escapeHtml(value)}"
            ${checked ? "checked" : ""} ${disabled ? "disabled" : ""}> ${escapeHtml(text)}</label>`;
        panel.innerHTML = `<form class="wf-form" novalidate>
            <label>Name<input data-pb-field="title" maxlength="200" value="${escapeHtml(item.title)}"></label>
            <label>Instructions<textarea data-pb-field="description" maxlength="16000" rows="7">${escapeHtml(item.description)}</textarea></label>
            <label>Employee<select data-pb-agent data-pb-focus="agent" ${fixed ? "disabled" : ""}>${people.map(entry => `
                <option value="${escapeHtml(entry.name)}" ${entry.name === item.assigned_to ? "selected" : ""}>${escapeHtml(entry.name)}</option>`).join("")}</select></label>
            ${item.computer ? '<p class="task-meta">This step works on your computer. It asks you before every list of steps.</p>' : ""}
            <label>Stage<select data-pb-move data-pb-focus="move">${layout.map((keys, index) => `
                <option value="gap-${index}">${index ? `New stage between ${index} and ${index + 1}` : "New first stage"}</option>
                <option value="stage-${index}" ${index === at ? "selected" : ""}>Stage ${index + 1}</option>`).join("")}
                <option value="gap-${layout.length}">New last stage</option></select></label>
            <fieldset><legend>Waits for</legend>${plan.tasks.filter(other => other.key !== key).map(other =>
                box("wait", other.key, other.title + (later.has(other.key) ? " (comes later)" : ""),
                    item.dependencies?.includes(other.key), later.has(other.key))).join("") || '<p class="task-meta">There is no other step.</p>'}</fieldset>
            <label>It is done when (one line each)<textarea data-pb-field="completion_criteria" rows="3">${
                escapeHtml(item.completion_criteria.join("\n"))}</textarea></label>
            <label>Token limit<input type="number" data-pb-field="estimated_tokens" min="1" max="200000" value="${item.estimated_tokens}"></label>
            ${fixed ? "" : box("review", "on", "The Reviewer checks the result", item.review, Boolean(item.deliverables?.length))}
            ${tools.length ? `<fieldset><legend>May use on its own</legend>${tools.map(name => box("tool", name,
                name.startsWith("app:") ? `Your app ${name.slice(4)}` : name.replaceAll("_", " "), item.allowed_tools?.includes(name))).join("")}</fieldset>` : ""}
            ${fixed ? "" : `<fieldset><legend>Files it makes</legend>${(item.deliverables || []).map((file, index) => `
                <div class="pb-file"><input data-pb-file="${index}" aria-label="File name" maxlength="150" value="${escapeHtml(file.name)}">
                    <button type="button" class="wf-secondary" data-pb-drop="${index}" aria-label="Remove ${escapeHtml(file.name)}">×</button></div>`).join("")}
                ${(item.deliverables || []).length < 8 ? `<select data-pb-newfile data-pb-focus="newfile" aria-label="Add a file">
                    <option value="">Add a file…</option>${options.formats.map(format => `<option>${escapeHtml(format)}</option>`).join("")}</select>` : ""}</fieldset>`}
            ${kept.has(key) ? '<p class="task-meta">This step is part of the first run and cannot be removed.</p>'
                : '<button type="button" class="wf-secondary" data-pb="remove">Remove this step</button>'}</form>`;
    }

    function drawState() {
        const found = planChanges.problems(plan, original, workflow.token_budget, options.max_tasks);
        part(".pb-tokens").textContent = `${plan.tasks.length} ${plan.tasks.length === 1 ? "step" : "steps"} · up to ${
            planChanges.totals(plan, original).estimated_tokens.toLocaleString("en-US")} of ${
            workflow.token_budget.toLocaleString("en-US")} tokens`;
        part(".pb-problems").innerHTML = found.map(item => `<li>${item.key
            ? `<button type="button" class="pb-problem" data-pb-open="${escapeHtml(item.key)}">${escapeHtml(item.text)}</button>`
            : escapeHtml(item.text)}</li>`).join("");
        part("[data-pb=undo]").disabled = saving || !history.length;
        part("[data-pb=save]").disabled = saving || !changed() || Boolean(found.length);
        if (!changed()) part(".pb-discard").hidden = true;
    }

    // Redrawing replaces the element that has the focus. Keyboard users stay where they were.
    function draw({ withPanel = true } = {}) {
        const focus = document.activeElement?.dataset?.pbFocus;
        const inside = dialog.contains(document.activeElement);
        if (selected && !task(selected)) selected = null;
        drawBoard();
        if (withPanel) drawPanel();
        drawState();
        if (!inside || dialog.contains(document.activeElement) && document.activeElement !== dialog) return;
        const again = focus && dialog.querySelector(`[data-pb-focus="${CSS.escape(focus)}"]`);
        (again && !again.disabled ? again : canvas).focus({ preventScroll: true });
    }

    function change(make, text, settings) {
        if (saving) return;
        try {
            const next = make(plan);
            if (JSON.stringify(next) === JSON.stringify(plan)) return;
            history = [...history.slice(-49), { plan, selected }];
            plan = next;
            say(typeof text === "function" ? text() : text || "");
        } catch (error) {
            say(error.message);
        }
        draw(settings);
    }

    const edit = (make, text, settings) => change(before => {
        const next = planChanges.copy(before);
        make(planChanges.find(next, selected), next);
        return next;
    }, text, settings);

    function select(key) {
        if (selected === key) return;
        selected = key;
        draw();
        if (key && matchMedia("(max-width: 800px)").matches) panel.scrollIntoView({ block: "start" });
    }

    const place = (key, stage, own) => change(before => planChanges.move(before, key, stage, own), () => {
        const waits = task(key).dependencies;
        const next = plan.tasks.filter(item => item.dependencies?.includes(key)).map(item => item.key);
        return `“${title(key)}” ${waits.length ? `waits for ${names(waits)}` : "starts right away"}.${
            next.length ? ` ${names(next)} ${next.length === 1 ? "waits" : "wait"} for it.` : ""}`;
    });

    function add(name, stage, own) {
        if (plan.tasks.length >= options.max_tasks) return say(`A plan can have at most ${options.max_tasks} steps.`);
        const room = workflow.token_budget - planChanges.totals(plan, original).estimated_tokens;
        const count = plan.tasks.length;
        change(before => planChanges.add(before, name, room, stage, own), `A new step for ${name}. Write its instructions.`);
        if (plan.tasks.length === count) return;
        select(plan.tasks.at(-1).key);
        panel.querySelector("[data-pb-field=title]")?.select();
    }

    const give = (key, name) => change(before => planChanges.assign(before, key, agents.find(agent => agent.name === name)),
        () => `“${title(key)}” is now done by ${name}.`);

    function requestClose() {
        if (saving) return;
        if (!changed()) return dialog.close();
        part(".pb-discard").hidden = false;
        part("[data-pb=stay]").focus();
    }

    async function save() {
        saving = true;
        drawState();
        say("Saving…");
        try {
            await api(`${route}/plan`, {
                method: "PUT", body: planChanges.totals(plan, original), query: { version: workflow.version }
            });
            dialog.close();
            await onSaved();
        } catch (error) {
            say(error.message || "The plan could not be saved.");
        } finally {
            saving = false;
            if (dialog.isConnected) drawState();
        }
    }

    dialog.addEventListener("click", event => {
        const target = event.target;
        const line = target.closest("[data-pb-from]");
        const action = target.closest("[data-pb]")?.dataset.pb;
        const open = target.closest("[data-pb-open]")?.dataset.pbOpen;
        const person = target.closest("[data-pb-person]")?.dataset.pbPerson;
        const drop = target.closest("[data-pb-drop]")?.dataset.pbDrop;
        if (saving) return;
        if (open) select(open);
        else if (person) add(person);
        else if (line) {
            const { pbFrom: from, pbTo: to } = line.dataset;
            change(before => planChanges.disconnect(before, from, to), () => `“${title(to)}” no longer waits for “${title(from)}”.`);
        } else if (drop) {
            edit((item, next) => { item.deliverables.splice(Number(drop), 1); planChanges.keepPromises(next); }, "The file is removed from the plan.");
        } else if (action === "remove") {
            const name = title(selected);
            change(before => planChanges.remove(before, selected), `“${name}” is removed.`);
        } else if (action === "undo") {
            ({ plan, selected } = history.pop());
            say("Undone.");
            draw();
        } else if (action === "save") void save();
        else if (action === "close") requestClose();
        else if (action === "stay") part(".pb-discard").hidden = true;
        else if (action === "discard") dialog.close();
    });

    dialog.addEventListener("change", event => {
        const target = event.target;
        const data = target.dataset;
        if (data.pbField) {
            const field = data.pbField;
            // The panel stays as it is, so that the next field can be used right away.
            edit(item => {
                item[field] = field === "estimated_tokens" ? Number(target.value)
                    : field === "completion_criteria" ? target.value.split("\n").map(text => text.trim()).filter(Boolean)
                        : target.value.trim();
            }, "", { withPanel: false });
        } else if (data.pbAgent !== undefined) give(selected, target.value);
        else if (data.pbMove !== undefined) {
            const [kind, index] = target.value.split("-");
            place(selected, Number(index), kind === "gap");
        } else if (data.pbWait) {
            const from = data.pbWait;
            if (target.checked) change(before => planChanges.connect(before, from, selected), () => `“${title(selected)}” waits for “${title(from)}”.`);
            else change(before => planChanges.disconnect(before, from, selected), () => `“${title(selected)}” no longer waits for “${title(from)}”.`);
        } else if (data.pbReview) edit(item => { item.review = target.checked; });
        else if (data.pbTool) {
            edit(item => {
                item.allowed_tools = (item.allowed_tools || []).filter(name => name !== data.pbTool);
                if (target.checked) item.allowed_tools.push(data.pbTool);
            });
        } else if (data.pbFile) {
            edit(item => { item.deliverables[data.pbFile].name = target.value.trim(); }, "", { withPanel: false });
        } else if (data.pbNewfile !== undefined && target.value) {
            const used = new Set(plan.tasks.flatMap(item => (item.deliverables || []).map(file => file.name.toLowerCase())));
            let name = `result.${target.value}`;
            for (let number = 2; used.has(name); number += 1) name = `result-${number}.${target.value}`;
            edit(item => {
                (item.deliverables ||= []).push({
                    name, format: target.value, criteria: ["The artifact is non-empty and matches its declared format."]
                });
                item.review = true;
            }, "The Reviewer checks every step that makes a file.");
        }
    });
    dialog.addEventListener("submit", event => event.preventDefault());

    // Where the pointer is, and what dropping there would do.
    function dropTarget(x, y) {
        const element = document.elementFromPoint(x, y);
        if (!element || !canvas.contains(element)) return null;
        const step = element.closest("[data-pb-step]");
        if (drag.kind === "handle") return step && step.dataset.pbStep !== drag.value ? step : null;
        return drag.kind === "person" && step || element.closest("[data-pb-gap], [data-pb-stage]");
    }

    function endDrag(finish) {
        const ended = drag;
        drag = null;
        if (!ended) return;
        clearInterval(ended.scroll);
        ended.ghost?.remove();
        dialog.classList.remove("pb-dragging", "pb-connecting");
        dialog.querySelectorAll(".pb-over").forEach(item => item.classList.remove("pb-over"));
        const target = finish && ended.target;
        if (!target?.isConnected) return;
        const { pbStep, pbGap, pbStage } = target.dataset;
        if (ended.kind === "handle") {
            change(before => planChanges.connect(before, ended.value, pbStep), () => `“${title(pbStep)}” waits for “${title(ended.value)}”.`);
        } else if (pbStep) give(pbStep, ended.value);
        else {
            const own = pbGap !== undefined;
            const stage = Number(own ? pbGap : pbStage);
            if (ended.kind === "person") add(ended.value, stage, own);
            else place(ended.value, stage, own);
        }
    }

    function moveDrag(event) {
        if (!drag || event.pointerId !== drag.pointer) return;
        drag.x = event.clientX;
        drag.y = event.clientY;
        if (!drag.ghost) {
            if (Math.hypot(drag.x - drag.startX, drag.y - drag.startY) < 6) return;
            if (drag.still) { drag = null; return; }
            drag.ghost = document.createElement("div");
            drag.ghost.className = "pb-ghost";
            drag.ghost.textContent = drag.kind === "handle" ? `Waits for “${title(drag.value)}”` : drag.kind === "step" ? title(drag.value) : drag.value;
            dialog.append(drag.ghost);
            dialog.classList.add("pb-dragging");
            dialog.classList.toggle("pb-connecting", drag.kind === "handle");
            drawLines();
            // Near an edge the plan scrolls, also while the pointer rests there.
            drag.scroll = setInterval(() => {
                const box = canvas.getBoundingClientRect();
                const step = (at, low, high) => at < low + 36 ? -14 : at > high - 36 ? 14 : 0;
                canvas.scrollBy(step(drag.x, box.left, box.right), step(drag.y, box.top, box.bottom));
            }, 30);
        }
        event.preventDefault();
        drag.ghost.style.transform = `translate(${drag.x + 12}px, ${drag.y + 12}px)`;
        const target = dropTarget(drag.x, drag.y);
        if (target !== drag.target) {
            drag.target?.classList.remove("pb-over");
            target?.classList.add("pb-over");
            drag.target = target;
        }
    }

    dialog.addEventListener("pointerdown", event => {
        if (event.button !== 0 || !event.isPrimary || saving || drag) return;
        const handle = event.target.closest("[data-pb-handle]");
        const person = event.target.closest("[data-pb-person]");
        const step = event.target.closest("[data-pb-step]");
        // A finger on the card itself scrolls. It drags by the grip and the round handle.
        if (!handle && !person && !step) return;
        drag = {
            kind: handle ? "handle" : person ? "person" : "step",
            value: handle?.dataset.pbHandle || person?.dataset.pbPerson || step.dataset.pbStep,
            still: !handle && !person && event.pointerType !== "mouse" && !event.target.closest(".pb-grip"),
            pointer: event.pointerId, startX: event.clientX, startY: event.clientY, target: null
        };
    });
    const listen = { signal: closed.signal };
    window.addEventListener("pointermove", moveDrag, { ...listen, passive: false });
    window.addEventListener("pointerup", event => {
        if (!drag || event.pointerId !== drag.pointer) return;
        const { ghost: moved, kind, value } = drag;
        endDrag(true);
        // Leaving a text field redraws the cards, and then the browser reports no click on them.
        if (!moved && kind === "step") select(value);
        // The click that follows a drag is not a click on what lies under the pointer.
        if (moved) {
            const swallow = click => { click.stopPropagation(); click.preventDefault(); };
            window.addEventListener("click", swallow, { capture: true, once: true });
            setTimeout(() => window.removeEventListener("click", swallow, { capture: true }), 0);
        }
    }, listen);
    window.addEventListener("pointercancel", () => endDrag(false), listen);
    window.addEventListener("resize", drawLines, listen);
    window.addEventListener("nex-session", event => { if (!event.detail?.active) dialog.close(); }, listen);
    window.addEventListener("beforeunload", event => { if (changed()) event.preventDefault(); }, listen);
    signal.addEventListener("abort", () => dialog.close(), listen);
    dialog.addEventListener("keydown", event => {
        if (event.key !== "Escape") return;
        event.preventDefault();
        if (drag?.ghost) endDrag(false);
        else requestClose();
    });
    dialog.addEventListener("cancel", event => { event.preventDefault(); requestClose(); });
    dialog.addEventListener("close", () => { endDrag(false); closed.abort(); dialog.remove(); });

    document.body.append(dialog);
    dialog.showModal();
    draw();
    canvas.focus({ preventScroll: true });
}
