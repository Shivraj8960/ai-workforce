function escapePricingText(value) {
    return String(value ?? "").replace(/[&<>"']/g, character => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[character]);
}

function pricingMoney(amount, currency) {
    try {
        return new Intl.NumberFormat(undefined, {
            style: "currency", currency: currency || "USD",
        }).format(Number(amount || 0) / 100);
    } catch {
        return `${currency || "USD"} ${(Number(amount || 0) / 100).toFixed(2)}`;
    }
}

document.addEventListener("DOMContentLoaded", async () => {
    const holder = document.getElementById("publicPlans");
    const message = document.getElementById("pricingMessage");
    try {
        const { plans = [] } = await api("/billing/plans");
        holder.innerHTML = plans.length ? plans.map(plan => `
            <article class="billing-plan">
                <div><span class="eyebrow">${escapePricingText(plan.billing_interval)}</span>
                    <h2>${escapePricingText(plan.name)}</h2></div>
                <div class="billing-price">${pricingMoney(plan.amount_minor, plan.currency)}
                    <small>${plan.amount_minor ? ` / ${escapePricingText(plan.billing_interval)}` : " · no charge"}</small></div>
                <p class="task-meta">${escapePricingText(plan.description || "")}</p>
                <ul>
                    <li>${Number(plan.credits_per_period || 0).toLocaleString()} credits per period</li>
                    <li>${Number(plan.seat_limit || 1).toLocaleString()} team seat${Number(plan.seat_limit || 1) === 1 ? "" : "s"}</li>
                    ${Object.entries(plan.entitlements || {}).map(([key, value]) =>
                        `<li>${escapePricingText(key.replaceAll("_", " "))}: ${Number(value).toLocaleString()}</li>`).join("")}
                </ul>
                <a class="billing-plan-link" href="/">Create an account</a>
            </article>`).join("") : '<p class="task-meta">No plans are currently published.</p>';
    } catch (error) {
        holder.textContent = "Plan details are temporarily unavailable.";
        message.textContent = error.message || "Unable to load plans.";
    }
});
