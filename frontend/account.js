const accountPages = {
    login: ["Sign in", "Access your customer workspace.", "login"],
    register: ["Create account", "Start a new NEX AI workspace.", "register"],
    forgot: ["Request password reset", "Enter your email to request a single-use link.", "forgot-password"],
    resend: ["Resend verification", "Request a new email verification link.", "resend-verification"],
    reset: ["Reset password", "Choose a new password for your account.", "reset-password"],
    verify: ["Verify email", "Confirm this email for your NEX AI account.", "verify-email"]
};

// Where the link in an email leads, after signing in if that is needed.
const linkedPages = { work: "Workforce", approvals: "Approvals", automations: "Automations", help: "Help", platform: "Platform" };
let linkedPage = null;

function openLinkedPage() {
    openNavigation(linkedPage || "Dashboard");
    linkedPage = null;
}

function startAccountFlow() {
    const params = new URLSearchParams(location.hash.slice(1));
    if (location.hash) history.replaceState(null, "", location.pathname + location.search);
    for (const page of ["verify", "reset"]) {
        if (params.has(page)) {
            customerSession.clear();
            renderAuth(page, "", params.get(page));
            return;
        }
    }
    if (Object.hasOwn(linkedPages, params.get("open"))) linkedPage = linkedPages[params.get("open")];
    if (!customerSession.active()) showLoginScreen();
    else if (linkedPage) openLinkedPage();
}

function showLoginScreen(message = "") {
    renderAuth("login", message);
}

function renderAuth(page, notice = "", token = "") {
    const [title, description, route] = accountPages[page];
    const main = document.querySelector(".main");
    document.querySelector(".app").classList.add("auth-logged-out");
    const email = ["login", "register", "forgot", "resend"].includes(page);
    const newPassword = page === "register" || page === "reset";
    main.innerHTML = `
        <section class="card auth-card">
            <div class="logo">Nex<span>AI</span></div>
            <h1>${title}</h1>
            <p class="subtitle">${description}</p>
            <form id="${page}Form" method="post" class="account-form">
                ${email ? `<label>Email<input type="email" name="email" id="${page}Email"
                    maxlength="254" autocomplete="email" required></label>` : ""}
                ${newPassword || page === "login" ? `<label>${newPassword ? "New password" : "Password"}
                    <input type="password" name="password" id="${page}Password" required
                        minlength="${newPassword ? 12 : 1}" maxlength="${newPassword ? 72 : 1024}"
                        autocomplete="${newPassword ? "new-password" : "current-password"}">
                    </label>` : ""}
                ${page === "login" ? `<label id="loginCodeLabel" hidden>Code from your authenticator app, or a recovery code
                    <input name="code" id="loginCode" maxlength="40" autocomplete="one-time-code"
                        autocapitalize="none" spellcheck="false"></label>` : ""}
                ${newPassword ? `<small>At least 12 characters, up to 72 UTF-8 bytes.</small>` : ""}
                <button type="submit" id="${page}Button">${title}</button>
            </form>
            <p class="feedback" id="${page}Message" role="status"></p>
            <nav class="account-links">
                ${page !== "login" ? '<button data-page="login">Back to sign in</button>' : ""}
                ${page === "login" ? `<button data-page="register">Create account</button>
                    <button data-page="forgot">Forgot password?</button>
                    <button data-page="resend">Resend verification</button>` : ""}
                <a href="/pricing.html">View plans</a>
                <a href="/privacy.html">Privacy policy</a>
                <a href="/terms.html">Terms of service</a>
            </nav>
        </section>`;
    main.hidden = false;
    const form = main.querySelector("form");
    const message = main.querySelector(".feedback");
    message.textContent = notice;
    if (page === "register") void addLegalConsent(form);
    main.querySelectorAll("[data-page]").forEach(button => {
        button.onclick = () => renderAuth(button.dataset.page);
    });
    form.onsubmit = async event => {
        event.preventDefault();
        const body = Object.fromEntries(new FormData(form));
        if (page === "verify" || page === "reset") body.token = token;
        if (!body.code) delete body.code;
        if (page === "reset") {
            body.new_password = body.password;
            delete body.password;
        }
        const buttons = main.querySelectorAll("button");
        buttons.forEach(button => button.disabled = true);
        message.textContent = "Please wait…";
        try {
            const result = await customerSession.submit("/auth/" + route, body);
            if (customerSession.active()) {
                document.querySelector(".app").classList.remove("auth-logged-out");
                openLinkedPage();
            } else if (result === "code_required") {
                const code = document.getElementById("loginCode");
                document.getElementById("loginCodeLabel").hidden = false;
                code.required = true;
                code.focus();
                message.textContent = "Two-step sign-in is on. Enter a code.";
            } else if (result === "verified") {
                showLoginScreen("Email verified. Sign in to continue.");
            } else if (result === "password_reset") {
                showLoginScreen("Password reset. Sign in with your new password.");
            } else if (result === "verification_required") {
                showLoginScreen("Please verify your email before signing in. If configured email delivery succeeds, check your inbox for the link.");
            } else {
                showLoginScreen("If your account is eligible and email delivery succeeds, a link will arrive by email.");
            }
        } catch (error) {
            message.textContent = error.message;
        } finally {
            buttons.forEach(button => button.disabled = false);
        }
    };
}

async function renderAccount() {
    if (!customerSession.active()) return;
    const main = document.querySelector(".main");
    main.innerHTML = `
        <header class="topbar"><h1>Account settings</h1></header>
        <div class="account-grid">
            <section class="card"><h2>Profile</h2>
                <p id="profile"></p>
                <p id="accountId" class="task-meta"></p>
                <p class="legal-links"><a href="/privacy.html" target="_blank" rel="noopener">Privacy policy</a><a href="/terms.html" target="_blank" rel="noopener">Terms of service</a></p>
                <button id="verifyAgain" hidden>Send verification email</button>
            </section>
            <section class="card"><h2>Sessions</h2>
                <div id="sessions"></div>
                <button id="logoutAll">Sign out everywhere</button>
            </section>
            <section class="card" id="twoStep"><h2>Two-step sign-in</h2><div></div></section>
            <section class="card"><h2>Emails about your work</h2>
                <label class="account-check"><input type="checkbox" id="workUpdates" disabled>
                    Email me when work is finished or has waited for my approval for a few minutes</label>
                <p id="workUpdatesNote" class="task-meta"></p>
            </section>
            <section class="card"><h2>Change password</h2>
                <form class="account-form" id="changePassword" method="post">
                    <label>Current password<input name="current_password" type="password" required
                        autocomplete="current-password"></label>
                    <label>New password<input name="new_password" type="password" required
                        minlength="12" maxlength="72" autocomplete="new-password"></label>
                    <small>Use 12 or more characters, up to 72 UTF-8 bytes. All sessions will end.</small>
                    <button>Update password</button>
                </form>
            </section>
            <section class="card"><h2>Download your data</h2>
                <p>A ZIP file with your account, projects, tasks, files, knowledge, memory and history.
                    Passwords and the keys of connected apps are not included.</p>
                <form class="account-form" id="exportData" method="post">
                    <label>Current password<input name="current_password" type="password" required
                        autocomplete="current-password"></label>
                    <button>Download my data</button>
                </form>
            </section>
            <section class="card closing" id="closeAccount" hidden><h2>Deactivate account</h2>
                <p>Ends all sessions and revokes devices. A platform administrator must reactivate your account.</p>
                <form class="account-form" id="deactivate" method="post">
                    <label>Current password<input name="current_password" type="password" required
                        autocomplete="current-password"></label>
                    <button class="danger">Deactivate account</button>
                </form>
            </section>
            <section class="card closing" id="eraseAccount" hidden><h2>Delete account permanently</h2>
                <p>Erases your projects, tasks, files, memory, connected apps and computers right away. This cannot be
                    undone, so download your data first. Payment records are kept without your name and address.
                    Older backups contain the data until they are replaced.</p>
                <p>Access that you gave NEX AI at Google or another app can also be removed in the settings of that app.</p>
                <form class="account-form" id="deleteAccount" method="post">
                    <label>Your email address<input name="email" type="email" required autocomplete="off"></label>
                    <label>Current password<input name="current_password" type="password" required
                        autocomplete="current-password"></label>
                    <button class="danger">Delete my account</button>
                </form>
            </section>
        </div>
        <p class="feedback" role="status"></p>`;
    const container = main.querySelector(".account-grid");
    const feedback = main.querySelector(".feedback");
    const report = error => feedback.textContent = error.message;
    document.getElementById("logoutAll").onclick = () => customerSession.logout(true);
    for (const [id, route, question, done] of [
        ["changePassword", "change-password", "", "Password updated. Sign in again."],
        ["deactivate", "deactivate", "Deactivate your account and revoke all devices?", "Account deactivated."],
        ["deleteAccount", "delete", "Delete your account and everything in it? This cannot be undone.",
            "Your account and its data were deleted."],
    ]) {
        const form = document.getElementById(id);
        form.onsubmit = async event => {
            event.preventDefault();
            if (question && !confirm(question)) return;
            const button = form.querySelector("button");
            button.disabled = true;
            try {
                await api("/auth/" + route, {
                    method: "POST", body: Object.fromEntries(new FormData(form)),
                    // Erasing a large account takes longer than the other account actions.
                    signal: AbortSignal.timeout(id === "deleteAccount" ? 120000 : 15000),
                });
                customerSession.clear();
                showLoginScreen(done);
            } catch (error) {
                report(error);
            } finally {
                form.reset();
                button.disabled = false;
            }
        };
    }
    const exportForm = document.getElementById("exportData");
    exportForm.onsubmit = async event => {
        event.preventDefault();
        const button = exportForm.querySelector("button");
        button.disabled = true;
        feedback.textContent = "Collecting your data…";
        try {
            const blob = await customerSession.download("/auth/export", Object.fromEntries(new FormData(exportForm)));
            const link = document.createElement("a");
            link.href = URL.createObjectURL(blob);
            link.download = "nex-ai-data.zip";
            link.click();
            setTimeout(() => URL.revokeObjectURL(link.href), 60000);
            feedback.textContent = "Your data was downloaded. Keep the file in a safe place.";
        } catch (error) {
            report(error);
        } finally {
            exportForm.reset();
            button.disabled = false;
        }
    };
    const updates = document.getElementById("workUpdates");
    const showEmails = (emails, verified) => {
        updates.checked = emails.work_updates;
        updates.disabled = false;
        document.getElementById("workUpdatesNote").textContent = emails.available
            ? "The emails name the work. They never contain results."
            : verified ? "This server has no email delivery yet, so nothing is sent."
                : "Verify your email address first. Until then nothing is sent.";
    };
    try {
        const [me, data, emails, twoStep] = await Promise.all([
            api("/auth/me"), api("/auth/sessions"), api("/auth/emails"), api("/auth/two-step")]);
        if (!container.isConnected) return;
        showTwoStep(document.querySelector("#twoStep div"), twoStep);
        showEmails(emails, me.email_verified);
        updates.onchange = async () => {
            const wanted = updates.checked;
            updates.disabled = true;
            try {
                showEmails(await api("/auth/emails", { method: "PUT", body: { work_updates: wanted } }), me.email_verified);
                feedback.textContent = wanted ? "Emails about your work are on." : "Emails about your work are off.";
            } catch (error) {
                updates.checked = !wanted;
                updates.disabled = false;
                report(error);
            }
        };
        document.getElementById("profile").textContent =
            `${me.email} · ${me.role.replaceAll("_", " ")} · ${me.email_verified ? "Verified" : "Unverified"}`;
        document.getElementById("accountId").textContent = `Account ID: ${me.id}`;
        for (const card of container.querySelectorAll(".closing")) card.hidden = me.role === "platform_admin";
        if (me.email_verified && ["platform_admin", "workspace_admin"].includes(me.role)) {
            addWorkspaceAudit(container);
            if (me.role === "platform_admin") {
                addServerErrors(container);
                addCustomerAdmin(container);
            }
        }
        const verify = document.getElementById("verifyAgain");
        verify.hidden = me.email_verified;
        verify.onclick = async () => {
            try {
                await customerSession.submit("/auth/resend-verification", { email: me.email });
                feedback.textContent = "Request accepted. If email delivery is configured and succeeds, check your inbox for a verification link.";
            } catch (error) {
                report(error);
            }
        };
        for (const session of data.sessions) {
            const row = document.createElement("p");
            row.textContent = `${session.current ? "This session" : "Session"} · Started ${
                new Date(session.created_at * 1000).toLocaleString()} `;
            if (!session.current) {
                const revoke = document.createElement("button");
                revoke.textContent = "Revoke";
                revoke.onclick = async () => {
                    try {
                        await api("/auth/sessions/" + encodeURIComponent(session.id), { method: "DELETE" });
                        row.remove();
                    } catch (error) {
                        report(error);
                    }
                };
                row.append(revoke);
            }
            document.getElementById("sessions").append(row);
        }
    } catch (error) {
        report(error);
    }
}

const currentPassword = `<label>Current password<input name="current_password" type="password" required
    autocomplete="current-password"></label>`;
const secondStep = label => `<label>${label}<input name="code" required maxlength="40"
    autocomplete="one-time-code" autocapitalize="none" spellcheck="false"></label>`;

function showTwoStep(card, state) {
    const say = text => card.querySelector(".feedback").textContent = text;
    // Each form sends its fields to one route. A submit button can name another route.
    const handle = done => {
        const form = card.querySelector("form");
        form.onsubmit = async event => {
            event.preventDefault();
            const route = event.submitter?.value || form.dataset.route;
            if (route === "disable" && !confirm("Turn off two-step sign-in? Your password alone will then be enough.")) return;
            const body = Object.fromEntries(new FormData(form));
            const buttons = card.querySelectorAll("button");
            buttons.forEach(button => button.disabled = true);
            say("Please wait…");
            try {
                const result = await api("/auth/two-step/" + route, { method: "POST", body });
                if (card.isConnected) await done(result, route);
            } catch (error) {
                say(error.message);
                buttons.forEach(button => button.disabled = false);
                form.reset();
            }
        };
    };
    if (!state.enabled) {
        card.innerHTML = `<p>Signing in then needs your password and a code from an authenticator app on your phone.
                Somebody who finds out your password still cannot sign in.</p>
            <form class="account-form" data-route="start" method="post">${currentPassword}
                <button>Set up two-step sign-in</button></form>
            <p class="feedback" role="status"></p>`;
        handle(setup => showTwoStepSetup(card, setup, handle));
        return;
    }
    const left = state.recovery_codes_left;
    card.innerHTML = `<p>On. You have ${left} unused recovery ${left === 1 ? "code" : "codes"}.
            ${left < 4 ? "Create new ones before you run out." : ""}</p>
        <form class="account-form" method="post">${currentPassword}${secondStep("Code from your app, or a recovery code")}
            <button value="recovery-codes">Create new recovery codes</button>
            <button value="disable" class="danger">Turn off two-step sign-in</button></form>
        <p class="feedback" role="status"></p>`;
    handle((result, route) => route === "disable"
        ? showTwoStep(card, { enabled: false }) : showRecoveryCodes(card, result.recovery_codes));
}

function showTwoStepSetup(card, setup, handle) {
    card.innerHTML = `<ol class="two-step-setup">
            <li>Install an authenticator app on your phone, for example Google Authenticator, Microsoft Authenticator or Aegis.</li>
            <li>Scan this picture with the app.<div class="two-step-picture"></div>
                <details><summary>I cannot scan it</summary>Type this key into the app: <code></code></details></li>
            <li>Enter the six digits that the app shows.</li>
        </ol>
        <form class="account-form" data-route="confirm" method="post">${secondStep("Code from the app")}
            <button>Turn on</button></form>
        <p class="feedback" role="status"></p>`;
    card.querySelector("code").textContent = setup.secret.match(/.{1,4}/g).join(" ");
    const size = setup.picture.length + 8;  // Readers need an empty border of four squares.
    const picture = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    picture.setAttribute("viewBox", `0 0 ${size} ${size}`);
    picture.setAttribute("role", "img");
    picture.setAttribute("aria-label", "QR code for your authenticator app");
    picture.setAttribute("shape-rendering", "crispEdges");
    const squares = document.createElementNS(picture.namespaceURI, "path");
    squares.setAttribute("d", setup.picture.flatMap((row, y) => [...row].map((dark, x) =>
        dark === "1" ? `M${x + 4} ${y + 4}h1v1h-1z` : "")).join(""));
    picture.append(squares);
    card.querySelector(".two-step-picture").append(picture);
    card.querySelector("input").focus();
    handle(result => showRecoveryCodes(card, result.recovery_codes));
}

function showRecoveryCodes(card, codes) {
    card.innerHTML = `<p><strong>Save these recovery codes now.</strong> They are shown only this once. Each one signs you in
            a single time if you lose your phone. Keep them away from your password.</p>
        <pre class="two-step-codes"></pre>
        <div class="account-links"><button id="downloadCodes">Download</button><button id="codesSaved">I saved them</button></div>`;
    card.querySelector("pre").textContent = codes.join("\n");
    card.querySelector("#downloadCodes").onclick = () => {
        const link = document.createElement("a");
        link.href = URL.createObjectURL(new Blob([`NEX AI recovery codes\n\n${codes.join("\n")}\n`], { type: "text/plain" }));
        link.download = "nex-ai-recovery-codes.txt";
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 60000);
    };
    card.querySelector("#codesSaved").onclick = () => showTwoStep(card, { enabled: true, recovery_codes_left: codes.length });
}

function addWorkspaceAudit(container) {
    const card = document.createElement("section");
    card.className = "card";
    card.innerHTML = `<h2>Workspace audit</h2>
        <p>Recent changes and security events in your workspace.</p>
        <button>Load activity</button><div class="activity" role="status"></div>`;
    container.append(card);
    const output = card.querySelector(".activity");
    const button = card.querySelector("button");
    button.onclick = async () => {
        button.disabled = true;
        try {
            const { changes, security } = await api("/workspace/audit");
            output.replaceChildren();
            for (const [label, rows] of [["Security", security], ["Changes", changes]]) {
                const heading = document.createElement("h3");
                heading.textContent = label;
                output.append(heading);
                for (const row of rows) {
                    const time = typeof row.created_at === "number"
                        ? new Date(row.created_at * 1000) : new Date(row.created_at.replace(" ", "T") + "Z");
                    const item = document.createElement("p");
                    item.textContent = `${time.toLocaleString()} · ${row.event} ${row.resource_id || ""}`;
                    output.append(item);
                }
            }
            button.textContent = "Refresh activity";
        } catch (error) {
            output.textContent = error.message;
        } finally {
            button.disabled = false;
        }
    };
}

// What failed inside the server. The list has places in the code and never a customer's texts.
function addServerErrors(container) {
    const card = document.createElement("section");
    card.className = "card server-errors";
    card.innerHTML = `<h2>Server errors</h2><div aria-live="polite">Loading…</div>
        <p class="feedback" role="status"></p>`;
    container.append(card);
    const list = card.querySelector("div"), notice = card.querySelector(".feedback");
    const when = seconds => escapeHtml(new Date(seconds * 1000).toLocaleString());

    async function load() {
        const { errors, alerts } = await api("/admin/errors");
        const open = errors.filter(item => !item.solved_at).length;
        list.innerHTML = `<p>${open ? `${open} ${open === 1 ? "error needs" : "errors need"} a look.` : "Nothing needs a look."}
            ${alerts ? "You get an email about new ones." : "Set NEX_ALERT_EMAIL on the server to get an email about new ones."}</p>
            ${errors.map(item => `<details class="server-error"><summary><strong>${escapeHtml(item.message)}</strong>
                <span class="task-meta">${item.solved_at ? "Solved · " : ""}${item.count} ${item.count === 1 ? "time" : "times"}
                    · last ${when(item.last_seen)}</span></summary>
                <p class="task-meta">${escapeHtml(item.type)} in ${escapeHtml(item.place)}<br>
                    ${item.route ? `Request: ${escapeHtml(item.route)}<br>` : ""}
                    ${item.reference ? `Last reference: ${escapeHtml(item.reference)}<br>` : ""}First ${when(item.first_seen)}</p>
                ${item.detail.length ? `<pre>${escapeHtml(item.detail.map(part =>
                    `${part.type}\n${part.at.map(place => `  ${place}`).join("\n")}`).join("\ncaused by "))}</pre>` : ""}
                ${item.solved_at ? "" : `<button type="button" class="wf-secondary" data-error="${escapeHtml(item.id)}">Mark as solved</button>`}
                </details>`).join("")}`;
    }
    list.onclick = async event => {
        const button = event.target.closest("[data-error]");
        if (!button) return;
        button.disabled = true;
        try {
            await api(`/admin/errors/${encodeURIComponent(button.dataset.error)}/solved`, { method: "POST" });
            await load();
            notice.textContent = "Marked as solved. It comes back if it happens again.";
        } catch (error) {
            notice.textContent = error.message;
            button.disabled = false;
        }
    };
    load().catch(error => { list.textContent = error.message; });
}

function addCustomerAdmin(container) {
    const card = document.createElement("section");
    card.className = "card";
    card.innerHTML = `<h2>Account administration</h2>
        <p>Changing an account’s role or status ends its sessions.</p>
        <button id="loadAccounts">Load accounts</button>
        <div class="account-links" hidden><button id="previousAccounts">Previous</button>
            <button id="nextAccounts">Next</button></div>
        <form class="account-form" id="adminChange" method="post" hidden>
            <label>Account<select name="target" required></select></label>
            <label>Action<select name="action" required></select></label>
            <label hidden>Email address of the account to delete<input type="email" name="email"
                autocomplete="off"></label>
            <label hidden>Monthly AI limit in US dollars<input type="number" name="limit" min="0" max="1000000"
                step="0.01" inputmode="decimal"></label>
            <label>Your current password<input type="password" name="current_password"
                required autocomplete="current-password"></label>
            <button>Apply change</button>
        </form>
        <p class="feedback" role="status"></p>`;
    container.append(card);
    const form = card.querySelector("form");
    const { target, action, email, limit, current_password: password } = form.elements;
    let accounts = [], defaultLimit = null;
    const askDetails = () => {
        email.required = action.value === "delete";
        email.parentElement.hidden = !email.required;
        email.value = "";
        limit.parentElement.hidden = action.value !== "ai-limit";
        const account = accounts.find(row => row.id === target.value);
        if (limit.parentElement.hidden || !account) return;
        limit.placeholder = defaultLimit === null ? "No limit" : `Standard limit: ${dollars(defaultLimit)}`;
        limit.value = account.ai_limit_micros === null ? "" : account.ai_limit_micros / 1000000;
        notice.textContent = `${account.email} used ${dollars(account.ai_spent_micros)} of AI with your keys this month.`;
    };
    action.onchange = askDetails;
    const notice = card.querySelector(".feedback");
    const first = card.querySelector("#loadAccounts");
    const previous = card.querySelector("#previousAccounts");
    const next = card.querySelector("#nextAccounts");
    let offset = 0;

    async function load(page) {
        form.hidden = previous.parentElement.hidden = first.hidden = true;
        form.reset();
        notice.textContent = "Loading accounts…";
        try {
            const data = await api("/admin/customers", { offset: page });
            offset = page;
            previous.disabled = offset === 0;
            next.disabled = !data.has_more;
            previous.parentElement.hidden = previous.disabled && next.disabled;
            defaultLimit = data.default_ai_limit_micros;
            accounts = data.customers.filter(account => account.role !== "platform_admin");
            target.replaceChildren(new Option("Select an account", ""));
            for (const account of accounts) {
                const status = account.is_active ? (account.email_verified ? "verified" : "unverified") : "inactive";
                target.add(new Option(`${account.email} · ${account.role.replaceAll("_", " ")} · ${status}`, account.id));
            }
            action.replaceChildren();
            askDetails();
            target.onchange = () => {
                password.value = "";
                action.replaceChildren(new Option("Select an action", ""));
                const account = accounts.find(row => row.id === target.value);
                askDetails();
                notice.textContent = "";
                if (!account) return;
                if (!account.is_active) action.add(new Option("Delete permanently", "delete"));
                action.add(account.is_active ? new Option("Deactivate", "disable") : new Option("Activate", "enable"));
                if (account.two_step) action.add(new Option("Turn off two-step sign-in", "two-step/disable"));
                if (account.is_active) action.add(new Option("Set monthly AI limit", "ai-limit"));
                if (account.role === "workspace_admin") {
                    action.add(new Option("Remove workspace administrator role", "customer"));
                } else if (account.is_active && account.email_verified) {
                    action.add(new Option("Make workspace administrator", "workspace_admin"));
                }
            };
            form.hidden = accounts.length === 0;
            notice.textContent = accounts.length ? "" : "No editable accounts on this page.";
            first.hidden = accounts.length > 0;
        } catch (error) {
            notice.textContent = error.message;
            first.hidden = false;
        }
    }

    first.onclick = () => load(0);
    previous.onclick = () => load(offset - 50);
    next.onclick = () => load(offset + 50);
    form.onsubmit = async event => {
        event.preventDefault();
        const status = ["enable", "disable"].includes(action.value);
        const erase = action.value === "delete";
        if (erase && !confirm("Delete this account and everything in it? This cannot be undone.")) return;
        const twoStep = action.value === "two-step/disable";
        if (twoStep && !confirm("Did you make sure that the owner of this account is asking? The password alone will then be enough to sign in.")) return;
        const spending = action.value === "ai-limit";
        const operation = twoStep ? action.value : spending ? "ai-limit" : erase ? "delete" : status ? "status" : "role";
        const change = twoStep ? {} : spending ? { limit_micros: limitFrom(limit) } : erase ? { email: email.value } : status ? { active: action.value === "enable" } : { role: action.value };
        const path = `/admin/customers/${encodeURIComponent(target.value)}/${operation}`;
        const button = form.querySelector("button");
        const hasMore = !next.disabled;
        target.disabled = action.disabled = true;
        button.disabled = previous.disabled = next.disabled = true;
        try {
            await api(path, { method: "POST", body: { ...change, current_password: password.value } });
            await load(offset);
            if (!notice.textContent) notice.textContent = "Account updated.";
        } catch (error) {
            notice.textContent = error.message;
            previous.disabled = offset === 0;
            next.disabled = !hasMore;
        } finally {
            password.value = "";
            button.disabled = target.disabled = action.disabled = false;
        }
    };
}
