function billingMoney(amount, currency) {
    const exponents = {
        AED: 2, AUD: 2, BHD: 3, BRL: 2, CAD: 2, CHF: 2, CNY: 2, CZK: 2,
        DKK: 2, EUR: 2, GBP: 2, HKD: 2, IDR: 2, ILS: 2, INR: 2, JPY: 0,
        KRW: 0, KWD: 3, MXN: 2, MYR: 2, NOK: 2, NZD: 2, PHP: 2, PLN: 2,
        SEK: 2, SGD: 2, THB: 2, TRY: 2, USD: 2, ZAR: 2,
    };
    if (!Number.isSafeInteger(amount) || !Object.hasOwn(exponents, currency)) {
        return "Price unavailable";
    }
    const value = amount / (10 ** exponents[currency]);
    try {
        return new Intl.NumberFormat(undefined, {
            style: "currency", currency,
        }).format(value);
    } catch {
        return `${currency} ${value.toFixed(exponents[currency])}`;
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
            const [overview, plansData, invoiceData, checkoutData] = await Promise.all([
                api("/billing/overview"),
                api("/billing/plans"),
                api("/billing/invoices"),
                api("/billing/checkouts"),
            ]);
            if (!content.isConnected) return;
            const plans = plansData.plans || [];
            const invoices = invoiceData.invoices || [];
            const checkouts = checkoutData.checkouts || [];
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
                        <div class="task-meta">${escapeHtml(overview.subscription?.cancel_at_period_end
                            ? "Cancellation scheduled" : overview.subscription?.status || "Choose an available plan")}</div>
                        ${organization ? `<div class="task-meta billing-subline">${escapeHtml(organization.name)} · ${escapeHtml(overview.billing_role.replaceAll("_", " "))}</div>` : ""}
                        ${overview.subscription ? `<button id="cancelSubscription" class="wf-secondary billing-cancel"
                            ${overview.can_manage_billing || overview.subscription.cancel_at_period_end ? "" : "disabled"}>
                            ${overview.subscription.cancel_at_period_end ? "Cancellation scheduled" : "Cancel subscription"}</button>` : ""}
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
                            ? "Synthetic checkout simulation is enabled; no real payments are made."
                            : "Online payment processing is currently disabled."}</span></div>
                    </div>
                    ${overview.payment_provider_enabled ? `<label class="task-meta">Synthetic provider
                        <select id="billingPaymentProvider">
                            ${(overview.payment_providers || ["stripe", "razorpay"]).map(provider =>
                                `<option value="${escapeHtml(provider)}">${escapeHtml({
                                    mock: "Local signed mock",
                                    stripe: "Stripe (simulated)",
                                    razorpay: "Razorpay (simulated)",
                                }[provider] || provider)}</option>`
                            ).join("")}
                        </select></label>` : ""}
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
                                data-plan-amount-minor="${Number(plan.amount_minor)}"
                                ${!overview.can_manage_billing || isCurrentPlan || paymentUnavailable ? "disabled" : ""}
                                ${paymentUnavailable ? 'title="Online payment processing is disabled"' : ""}>
                                ${isCurrentPlan ? "Current plan" : paymentUnavailable ? "Unavailable"
                                    : currentPlan ? "Change plan" : "Select plan"}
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
                            ${(invoice.refunds || []).length ? `<div class="task-meta billing-refund-status">${
                                invoice.refunds.map(refund => `${escapeHtml(refund.status.replaceAll("_", " "))}` +
                                    `${refund.approved && refund.status === "requested" ? " · approved, awaiting provider confirmation" : ""}`
                                ).join(" · ")
                            }</div>` : ""}
                        </article>`).join("") : '<p class="task-meta">No invoices yet.</p>'}</div>
                </section>
                <section class="card billing-section">
                    <div class="card-header"><div><h2>Payment attempts</h2>
                        <span class="task-meta">A checkout is not a payment; only a verified provider event updates your plan.</span></div></div>
                    <div class="billing-checkouts">${checkouts.length ? checkouts.map(item => `
                        <article class="billing-invoice"><div><strong>${escapeHtml(item.payment_status.replaceAll("_", " "))}</strong>
                            <div class="task-meta">${escapeHtml(item.provider)} · ${new Date(item.created_at * 1000).toLocaleDateString()}</div></div>
                            <div class="task-meta">${item.payment_status === "pending"
                                ? `Expires ${new Date(item.expires_at * 1000).toLocaleString()}`
                                : "No payment details are stored in the browser."}</div>
                        </article>`).join("") : '<p class="task-meta">No checkout attempts.</p>'}</div>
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
                    <div id="billingAdminPayments"><p class="task-meta">Loading payment activity…</p></div>
                    <div id="billingAdminRefunds"><p class="task-meta">Loading refund requests…</p></div>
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
            bindPlanActions(overview, currentPlan, load);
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
            const [{ members = [] }, me] = await Promise.all([api("/billing/organization/members"), api("/auth/me")]);
            if (!holder.isConnected) return;
            holder.innerHTML = members.map(member => `
                <div class="billing-member"><div><strong>${escapeHtml(member.email)}</strong>
                    <div class="task-meta">${escapeHtml(member.role.replaceAll("_", " "))}</div></div>
                    ${member.role !== "owner" ? `<button type="button" class="wf-secondary"
                        data-remove-member="${escapeHtml(member.member_id)}">${member.member_id === me.id ? "Leave team" : "Remove"}</button>` : ""}</div>`).join("")
                || '<p class="task-meta">No members yet.</p>';
            holder.querySelectorAll("[data-remove-member]").forEach(button => {
                button.addEventListener("click", async () => {
                    if (!window.confirm("End this membership? What this person and the team shared with each other is no longer shared.")) return;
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

    function bindPlanActions(overview, currentPlan, reload) {
        const idempotencyKeys = new WeakMap();
        document.querySelectorAll("[data-plan-id]").forEach(button => {
            button.addEventListener("click", async () => {
                const output = document.getElementById("checkoutMessage");
                button.disabled = true;
                output.textContent = currentPlan
                    ? "Preparing plan change…" : "Preparing synthetic checkout…";
                const provider = Number(button.dataset.planAmountMinor) === 0
                    ? "mock"
                    : content.querySelector("#billingPaymentProvider")?.value || "mock";
                let idempotencyKey = idempotencyKeys.get(button);
                if (!idempotencyKey) {
                    idempotencyKey = globalThis.crypto?.randomUUID?.()
                        || `checkout-${Date.now()}-${Math.random().toString(36).slice(2)}`;
                    idempotencyKeys.set(button, idempotencyKey);
                }
                try {
                    const result = await api(currentPlan
                        ? "/billing/subscription/change" : "/billing/checkout", {
                        method: "POST",
                        body: {
                            plan_id: button.dataset.planId,
                            provider,
                            idempotency_key: idempotencyKey,
                        },
                    });
                    if (result.status === "requires_payment") {
                        idempotencyKeys.delete(button);
                        output.textContent = `Synthetic ${result.provider} checkout is pending. ` +
                            "No provider request or payment occurred; a verified synthetic event is required to activate the plan.";
                        await reload();
                    } else {
                        idempotencyKeys.delete(button);
                        output.textContent = currentPlan ? "Plan changed." : "Plan activated.";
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
            if (overview.subscription?.cancel_at_period_end) return;
            button.disabled = true;
            try {
                const result = await api("/billing/subscription/cancel", { method: "POST" });
                message.textContent = result.status === "scheduled"
                    ? "Cancellation is scheduled; access remains active until provider confirmation."
                    : "Subscription canceled.";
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
                    await reload();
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
        loadAdminPaymentActivity();
        async function loadAdminPaymentActivity() {
            const paymentsHolder = document.getElementById("billingAdminPayments");
            const refundsHolder = document.getElementById("billingAdminRefunds");
            if (!paymentsHolder || !refundsHolder) return;
            try {
                const [payments, refunds] = await Promise.all([
                    api("/billing/admin/payments"),
                    api("/billing/admin/refunds"),
                ]);
                if (!paymentsHolder.isConnected || !refundsHolder.isConnected) return;
                paymentsHolder.innerHTML = `
                    <h3>Recent invoices</h3>
                    ${(payments.invoices || []).length ? payments.invoices.map(invoice => `
                        <article class="billing-invoice">
                            <div><strong>${escapeHtml(invoice.status.replaceAll("_", " "))}</strong>
                                <div class="task-meta">${escapeHtml(invoice.email)} · ${escapeHtml(invoice.plan_name)}</div></div>
                            <div>${billingMoney(invoice.amount_minor, invoice.currency)}</div>
                            <div class="task-meta">${Number(invoice.refund_count)} refund request(s)</div>
                        </article>`).join("") : '<p class="task-meta">No invoices.</p>'}
                    <h3>Provider operation states</h3>
                    ${(payments.provider_operations || []).length ? payments.provider_operations.map(operation => `
                        <article class="billing-invoice">
                            <div><strong>${escapeHtml(operation.status.replaceAll("_", " "))}</strong>
                                <div class="task-meta">${escapeHtml(operation.email)} · ${escapeHtml(operation.provider)} ${escapeHtml(operation.operation.replaceAll("_", " "))}</div></div>
                            <div class="task-meta">${escapeHtml(operation.event_type)} · ${escapeHtml(operation.source)}</div>
                            <div class="task-meta">Network attempts: ${Number(operation.network_attempts)}</div>
                        </article>`).join("") : '<p class="task-meta">No synthetic provider operations.</p>'}`;
                refundsHolder.innerHTML = `
                    <h3>Refund review</h3>
                    ${(refunds.refunds || []).length ? refunds.refunds.map(refund => `
                        <article class="billing-invoice">
                            <div><strong>${escapeHtml(refund.status.replaceAll("_", " "))}</strong>
                                <div class="task-meta">${escapeHtml(refund.owner_email)} · ${escapeHtml(refund.requester_email)}</div>
                                <div class="task-meta">${escapeHtml(refund.reason || "No reason provided")}</div></div>
                            <div>${billingMoney(refund.amount_minor, refund.currency)}</div>
                            ${refund.status === "requested" && !refund.approved ? `
                                <button type="button" class="wf-secondary" data-refund-decision="approve"
                                    data-refund-id="${escapeHtml(refund.id)}">Approve</button>
                                <button type="button" class="wf-secondary" data-refund-decision="reject"
                                    data-refund-id="${escapeHtml(refund.id)}">Reject</button>` :
                                `<div class="task-meta">${refund.approved ? "Approved · awaiting provider confirmation" : "Reviewed"}</div>`}
                        </article>`).join("") : '<p class="task-meta">No refund requests.</p>'}`;
                refundsHolder.querySelectorAll("[data-refund-decision]").forEach(button => {
                    button.addEventListener("click", async () => {
                        button.disabled = true;
                        try {
                            const result = await api(
                                `/billing/admin/refunds/${encodeURIComponent(button.dataset.refundId)}/decision`,
                                { method: "POST", body: { decision: button.dataset.refundDecision } },
                            );
                            output.textContent = `Refund ${result.status}. Provider status: ${result.provider_status}.`;
                            await loadAdminPaymentActivity();
                        } catch (error) {
                            output.textContent = error.message || "Refund review failed.";
                            button.disabled = false;
                        }
                    });
                });
            } catch (error) {
                paymentsHolder.textContent = error.message || "Payment activity is unavailable.";
                refundsHolder.textContent = "Refund requests are unavailable.";
            }
        }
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
