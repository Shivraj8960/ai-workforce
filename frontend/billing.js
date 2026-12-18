function billingMoney(amount, currency) {
    const value = Number(amount || 0) / 100;
    try {
        return new Intl.NumberFormat(undefined, {
            style: "currency", currency: currency || "USD",
        }).format(value);
    } catch {
        return `${currency || "USD"} ${value.toFixed(2)}`;
    }
}

async function renderBilling() {
    const main = document.querySelector(".main");
    if (!main || !customerSession.active()) return;
    main.innerHTML = `
        <header class="topbar"><div><div class="eyebrow">Workspace account</div>
            <h1>Billing &amp; Team</h1>
            <p class="subtitle">Manage plans, credit allowances, invoices, and organization members.</p>
        </div><span class="view">Private to your organization</span></header>
        <section class="card"><p id="billingMessage" class="task-meta">Loading billing details…</p></section>
        <div id="billingContent"></div>`;
    const message = document.getElementById("billingMessage");
    const content = document.getElementById("billingContent");

    async function load() {
        message.textContent = "Loading billing details…";
        try {
            const [overview, plansData, invoiceData] = await Promise.all([
                api("/billing/overview"),
                api("/billing/plans"),
                api("/billing/invoices"),
            ]);
            if (!content.isConnected) return;
            const plans = plansData.plans || [];
            const invoices = invoiceData.invoices || [];
            const organization = overview.organization;
            const currentPlan = overview.plan;
            content.innerHTML = `
                ${organization ? "" : `<section class="card billing-onboarding">
                    <h2>Set up your organization</h2>
                    <p class="task-meta">Create the billing workspace for your team. This does not start a paid subscription.</p>
                    <form id="billingOnboarding" class="billing-form">
                        <label>Organization name<input name="name" maxlength="120" required></label>
                        <button type="submit">Create organization</button>
                    </form>
                </section>
                <section class="card billing-section">
                    <h2>Join a team</h2>
                    <p class="task-meta">Sign in with the invited email address and enter the token from your latest invitation.</p>
                    <form id="billingAcceptInvite" class="billing-form" method="post" autocomplete="off">
                        <label>One-time invitation token<input id="billingInviteToken" type="password"
                            maxlength="128" autocomplete="off" spellcheck="false" required></label>
                        <button type="submit">Accept invitation</button>
                    </form>
                    <p id="billingAcceptInviteMessage" class="feedback" role="status"></p>
                </section>`}
                <section class="billing-summary">
                    <article class="card">
                        <div class="stat-label">Current plan</div>
                        <div class="stat-value">${escapeHtml(currentPlan?.name || "No plan")}</div>
                        <div class="task-meta">${escapeHtml(overview.subscription?.status || "Choose an available plan")}</div>
                        ${organization ? `<div class="task-meta billing-subline">${escapeHtml(organization.name)} · ${escapeHtml(overview.billing_role.replaceAll("_", " "))}</div>` : ""}
                        ${overview.subscription ? `<button id="cancelSubscription" class="wf-secondary billing-cancel"
                            ${overview.can_manage_billing ? "" : "disabled"}>Cancel subscription</button>` : ""}
                    </article>
                    <article class="card"><div class="stat-label">Available credits</div>
                        <div class="stat-value">${Number(overview.credits?.available || 0).toLocaleString()}</div>
                        <div class="task-meta">Credits are issued from the configured plan allowance.</div></article>
                    <article class="card"><div class="stat-label">Model usage · last 30 days</div>
                        <div class="stat-value">${Number(overview.usage_30d?.quantity || 0).toLocaleString()}</div>
                        <div class="task-meta">${Number(overview.usage_30d?.calls || 0).toLocaleString()} calls
                            · ${Number(overview.usage_30d?.cost_micros || 0).toLocaleString()} cost micros</div></article>
                </section>
                <section class="card billing-section">
                    <div class="card-header"><div><h2>Available plans</h2>
                        <span class="task-meta">${overview.payment_provider_enabled
                            ? "Synthetic payment mode is enabled in development."
                            : "Online payment processing is currently disabled."}</span></div>
                    </div>
                    <div class="billing-plan-grid">${plans.length ? plans.map(plan => {
                        const paymentUnavailable = Number(plan.amount_minor) > 0
                            && !overview.payment_provider_enabled;
                        const isCurrentPlan = currentPlan?.id === plan.id;
                        return `<article class="billing-plan">
                            <div><span class="eyebrow">${escapeHtml(plan.billing_interval)}</span>
                                <h3>${escapeHtml(plan.name)}</h3></div>
                            <div class="billing-price">${billingMoney(plan.amount_minor, plan.currency)}
                                <small>${plan.amount_minor ? ` / ${escapeHtml(plan.billing_interval)}` : " · no charge"}</small></div>
                            <p class="task-meta">${escapeHtml(plan.description || "")}</p>
                            <ul>${[
                                `${Number(plan.credits_per_period || 0).toLocaleString()} credits per period`,
                                `${Number(plan.seat_limit || 1).toLocaleString()} team seat${Number(plan.seat_limit || 1) === 1 ? "" : "s"}`,
                                ...Object.entries(plan.entitlements || {}).map(([key, value]) =>
                                    `${key.replaceAll("_", " ")}: ${Number(value).toLocaleString()}`),
                            ].map(value => `<li>${escapeHtml(value)}</li>`).join("")}</ul>
                            <button type="button" data-plan-id="${escapeHtml(plan.id)}"
                                ${!overview.can_manage_billing || isCurrentPlan || paymentUnavailable ? "disabled" : ""}
                                ${paymentUnavailable ? 'title="Online payment processing is disabled"' : ""}>
                                ${isCurrentPlan ? "Current plan" : paymentUnavailable ? "Unavailable" : "Select plan"}
                            </button>
                        </article>`;
                    }).join("") : '<p class="task-meta">No plans are currently available.</p>'}</div>
                    <p id="checkoutMessage" class="feedback" role="status"></p>
                </section>
                <section class="card billing-section">
                    <div class="card-header"><div><h2>Invoices</h2><span class="task-meta">Most recent billing records</span></div></div>
                    <div class="billing-invoices">${invoices.length ? invoices.map(invoice => `
                        <article class="billing-invoice"><div><strong>${escapeHtml(invoice.status.replaceAll("_", " "))}</strong>
                            <div class="task-meta">${new Date(Number(invoice.created_at) * 1000).toLocaleDateString()}
                                · ${Number(invoice.credits_granted).toLocaleString()} credits</div></div>
                            <div>${billingMoney(invoice.amount_minor, invoice.currency)}</div>
                            ${["paid", "partially_refunded"].includes(invoice.status)
                                ? `<button type="button" class="wf-secondary" data-refund-id="${escapeHtml(invoice.id)}">Request refund</button>`
                                : ""}
                        </article>`).join("") : '<p class="task-meta">No invoices yet.</p>'}</div>
                </section>
                ${organization ? `<section class="card billing-section">
                    <div class="card-header"><div><h2>Organization members</h2>
                        <span class="task-meta">Team access follows your seat allowance.</span></div></div>
                    <div id="billingMembers"><p class="task-meta">Loading members…</p></div>
                    ${overview.can_manage_billing ? `<form id="billingInvite" class="billing-form billing-invite" method="post">
                        <label>Invite by email<input name="email" type="email" maxlength="254" required></label>
                        <label>Role<select name="role"><option value="member">Member</option>
                            <option value="billing_admin">Billing admin</option></select></label>
                        <button type="submit">Send invitation</button>
                    </form><p class="task-meta">Resending issues a new token and invalidates earlier copies.</p>
                    <p id="billingInviteMessage" class="feedback" role="status"></p>
                    <div id="billingManualInvite" class="billing-form" hidden>
                        <label>One-time token for secure sharing<input type="password" readonly
                            autocomplete="off" spellcheck="false"></label>
                        <button type="button" class="wf-secondary">Show token</button>
                    </div>
                    <div id="billingInvites">
                        <p class="task-meta">Loading pending invitations…</p>
                    </div>` : ""}
                </section>` : ""}
                ${overview.is_platform_admin ? `<section class="card billing-section">
                    <div class="card-header"><div><h2>Platform billing controls</h2>
                        <span class="task-meta">Plan changes are operator-managed; reconciliation is read-only.</span></div>
                        <button type="button" class="wf-secondary" id="runBillingReconcile">Run reconciliation</button></div>
                    <form id="billingCreatePlan" class="billing-admin-form">
                        <label>Plan slug<input name="slug" pattern="[a-z0-9][a-z0-9-]{0,62}[a-z0-9]?" maxlength="64" required></label>
                        <label>Name<input name="name" maxlength="100" required></label>
                        <label>Price in minor units<input name="amount_minor" type="number" min="0" max="1000000000000" required></label>
                        <label>Credits per period<input name="credits_per_period" type="number" min="0" required></label>
                        <label>Seats<input name="seat_limit" type="number" min="1" max="1000000" value="1" required></label>
                        <label>Interval<select name="billing_interval"><option>month</option><option>year</option><option>once</option></select></label>
                        <label>Entitlements (JSON)<input name="entitlements" value="{}" maxlength="4096"></label>
                        <button type="submit">Create plan</button>
                    </form><p id="billingAdminMessage" class="feedback" role="status"></p>
                </section>` : ""}`;
            message.textContent = "";
            bindPlanActions(overview, load);
            bindOnboarding();
            bindAcceptInvite(load);
            bindInvites();
            bindAdmin();
            if (organization) await loadMembers();
        } catch (error) {
            message.textContent = error.message || "Billing details are unavailable.";
        }
    }

    async function loadMembers() {
        const holder = document.getElementById("billingMembers");
        if (!holder) return;
        try {
            const { members = [] } = await api("/billing/organization/members");
            if (!holder.isConnected) return;
            holder.innerHTML = members.map(member => `
                <div class="billing-member"><div><strong>${escapeHtml(member.email)}</strong>
                    <div class="task-meta">${escapeHtml(member.role.replaceAll("_", " "))}</div></div>
                    ${member.role !== "owner" ? `<button type="button" class="wf-secondary"
                        data-remove-member="${escapeHtml(member.member_id)}">Remove</button>` : ""}</div>`).join("")
                || '<p class="task-meta">No members yet.</p>';
            holder.querySelectorAll("[data-remove-member]").forEach(button => {
                button.addEventListener("click", async () => {
                    button.disabled = true;
                    try {
                        await api(`/billing/organization/members/${encodeURIComponent(button.dataset.removeMember)}`,
                            { method: "DELETE" });
                        await load();
                    } catch (error) {
                        button.disabled = false;
                        message.textContent = error.message;
                    }
                });
            });
        } catch (error) {
            holder.textContent = error.message || "Organization members are unavailable.";
        }
    }

    function bindInvites() {
        const form = content.querySelector("#billingInvite");
        if (!form) return;
        const submit = form.querySelector("button");
        const holder = content.querySelector("#billingInvites");
        const output = content.querySelector("#billingInviteMessage");
        const manual = content.querySelector("#billingManualInvite");
        const fallback = manual.querySelector("input");
        const toggle = manual.querySelector("button");
        const path = "/billing/organization/invites";
        let listRequest = 0;

        toggle.addEventListener("click", () => {
            const reveal = fallback.type === "password";
            fallback.type = reveal ? "text" : "password";
            toggle.textContent = reveal ? "Hide token" : "Show token";
            if (reveal) fallback.select();
        });

        async function loadInvites(offset = 0) {
            const request = ++listRequest;
            try {
                const { invites, has_more } = await api(path, offset ? { offset } : {});
                if (!holder.isConnected || request !== listRequest) return;
                const rows = invites.map(invite => {
                    const expiration = new Date(invite.expires_at * 1000).toLocaleDateString();
                    const status = invite.expired ? "Expired · resend to renew" : `Expires ${expiration}`;
                    return `<div class="billing-member">
                        <div><strong>${escapeHtml(invite.email)}</strong>
                            <div class="task-meta">${escapeHtml(invite.role.replaceAll("_", " "))} · ${escapeHtml(status)}</div></div>
                        <button type="button" class="wf-secondary" data-resend-invite="${escapeHtml(invite.id)}">
                            Resend email</button>
                    </div>`;
                }).join("");
                holder.innerHTML = rows || '<p class="task-meta">No pending invitations.</p>';
                if (offset || has_more) {
                    holder.insertAdjacentHTML("beforeend", `
                        <button type="button" class="wf-secondary" data-previous ${offset ? "" : "disabled"}>Previous</button>
                        <button type="button" class="wf-secondary" data-next ${has_more ? "" : "disabled"}>Next</button>`);
                    holder.querySelector("[data-previous]").onclick = () => loadInvites(offset - 100);
                    holder.querySelector("[data-next]").onclick = () => loadInvites(offset + 100);
                }
            } catch {
                if (request === listRequest) {
                    holder.textContent = "Pending invitations are unavailable. Reopen Billing & Team to try again.";
                }
            }
        }

        async function sendInvite(id) {
            if (submit.disabled) return;
            submit.disabled = true;
            holder.inert = true;
            manual.hidden = true;
            fallback.type = "password";
            fallback.value = "";
            toggle.textContent = "Show token";
            output.textContent = "Sending invitation email…";
            try {
                const result = id
                    ? await api(`${path}/${encodeURIComponent(id)}/resend`, { method: "POST" })
                    : await api(path, { method: "POST", body: Object.fromEntries(new FormData(form)) });
                if (!form.isConnected) return;
                if (!id) form.reset();
                if (result.delivery_status === "sent") {
                    output.textContent = `The mail server accepted the ${id ? "updated " : ""}invitation for ${result.email}. ` +
                        "Ask the recipient to check their inbox and spam folder.";
                } else {
                    output.textContent = `Email delivery could not be confirmed for ${result.email}. ` +
                        "Resend the email or share the one-time token securely with this recipient only.";
                    // Keep the secret out of the live region, HTML attributes and form submissions.
                    fallback.value = result.invite_token;
                    manual.hidden = false;
                }
                await loadInvites();
            } catch (error) {
                output.textContent = invitationErrorMessage(error, Boolean(id));
            } finally {
                submit.disabled = false;
                holder.inert = false;
            }
        }

        form.addEventListener("submit", event => {
            event.preventDefault();
            sendInvite();
        });
        holder.addEventListener("click", event => {
            const button = event.target.closest("[data-resend-invite]");
            if (button) sendInvite(button.dataset.resendInvite);
        });
        loadInvites();
    }

    function invitationErrorMessage(error, resent) {
        if (error.status === 429) {
            return `Invitation email limit reached. Wait before trying to ${resent ? "resend" : "invite"} again.`;
        }
        if (error.status === 403) {
            return "Only organization owners and billing admins can send invitation emails.";
        }
        if (error.status === 404 && resent) {
            return "This invitation is no longer pending. Refresh the page and check the invitation list.";
        }
        if (error.status === 409 && !resent && /pending invitation/i.test(error.message || "")) {
            return "An invitation already exists for this address. Use Resend email in the pending list.";
        }
        if (error.status === 409 || error.status === 422) return error.message;
        return "Could not confirm the invitation. Reopen Billing & Team and check the pending list before retrying.";
    }

    function bindOnboarding() {
        document.getElementById("billingOnboarding")?.addEventListener("submit", async event => {
            event.preventDefault();
            const form = event.currentTarget;
            const button = form.querySelector("button");
            button.disabled = true;
            try {
                await api("/billing/onboarding", {
                    method: "POST", body: Object.fromEntries(new FormData(form)),
                });
                await load();
            } catch (error) {
                message.textContent = error.message || "Organization setup failed.";
                button.disabled = false;
            }
        });
    }

    function bindAcceptInvite(reload) {
        const form = document.getElementById("billingAcceptInvite");
        const output = document.getElementById("billingAcceptInviteMessage");
        form?.addEventListener("submit", async event => {
            event.preventDefault();
            const button = form.querySelector("button");
            if (button.disabled) return;
            const input = form.querySelector("#billingInviteToken");
            const token = input.value.trim();
            input.value = "";
            button.disabled = true;
            output.textContent = "Accepting invitation…";
            try {
                await api("/billing/invites/accept", {
                    method: "POST", body: { token },
                });
                await reload();
                message.textContent = "Team invitation accepted.";
            } catch (error) {
                output.textContent = error.message || "Invitation could not be accepted.";
            } finally {
                button.disabled = false;
            }
        });
    }

    function bindPlanActions(overview, reload) {
        document.querySelectorAll("[data-plan-id]").forEach(button => {
            button.addEventListener("click", async () => {
                const output = document.getElementById("checkoutMessage");
                button.disabled = true;
                output.textContent = "Preparing plan…";
                try {
                    const result = await api("/billing/checkout", {
                        method: "POST", body: { plan_id: button.dataset.planId },
                    });
                    if (result.status === "requires_payment") {
                        output.textContent = "A checkout session was prepared, but no payment was taken. Configure an approved provider to continue.";
                    } else {
                        output.textContent = "Plan activated.";
                        await reload();
                    }
                } catch (error) {
                    output.textContent = error.message || "Plan selection failed.";
                    button.disabled = false;
                }
            });
        });
        document.getElementById("cancelSubscription")?.addEventListener("click", async event => {
            const button = event.currentTarget;
            button.disabled = true;
            try {
                await api("/billing/subscription/cancel", { method: "POST" });
                await reload();
            } catch (error) {
                message.textContent = error.message || "Cancellation failed.";
                button.disabled = false;
            }
        });
        document.querySelectorAll("[data-refund-id]").forEach(button => {
            button.addEventListener("click", async () => {
                button.disabled = true;
                try {
                    await api(`/billing/invoices/${encodeURIComponent(button.dataset.refundId)}/refund-requests`, {
                        method: "POST", body: { reason: "Requested from billing dashboard" },
                    });
                    message.textContent = "Refund request submitted for review.";
                } catch (error) {
                    message.textContent = error.message || "Refund request failed.";
                    button.disabled = false;
                }
            });
        });
    }

    function bindAdmin() {
        const form = document.getElementById("billingCreatePlan");
        const output = document.getElementById("billingAdminMessage");
        form?.addEventListener("submit", async event => {
            event.preventDefault();
            const values = Object.fromEntries(new FormData(form));
            let entitlements;
            try {
                entitlements = JSON.parse(values.entitlements || "{}");
                if (!entitlements || Array.isArray(entitlements) || typeof entitlements !== "object") {
                    throw new Error("Entitlements must be a JSON object.");
                }
            } catch {
                output.textContent = "Enter entitlements as a JSON object.";
                return;
            }
            const body = {
                slug: values.slug,
                name: values.name,
                description: "",
                amount_minor: Number(values.amount_minor),
                credits_per_period: Number(values.credits_per_period),
                seat_limit: Number(values.seat_limit),
                billing_interval: values.billing_interval,
                currency: "USD",
                is_public: true,
                entitlements,
            };
            try {
                await api("/billing/admin/plans", { method: "POST", body });
                output.textContent = "Plan created.";
                form.reset();
                await load();
            } catch (error) {
                output.textContent = error.message || "Plan creation failed.";
            }
        });
        document.getElementById("runBillingReconcile")?.addEventListener("click", async event => {
            const button = event.currentTarget;
            button.disabled = true;
            try {
                const result = await api("/billing/admin/reconcile", { method: "POST" });
                output.textContent = `Reconciliation: ${result.report.status}. No records were changed.`;
            } catch (error) {
                output.textContent = error.message || "Reconciliation failed.";
            } finally {
                button.disabled = false;
            }
        });
    }

    await load();
}
