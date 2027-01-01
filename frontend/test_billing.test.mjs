import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("./billing.js", import.meta.url), "utf8");

class Element {
    constructor(dataset = {}) {
        this.dataset = dataset;
        this.listeners = {};
        this.disabled = false;
        this.textContent = "";
        this.isConnected = true;
    }

    addEventListener(name, callback) {
        this.listeners[name] = callback;
    }
}

test("billing checkout keeps the selected synthetic provider and reuses an idempotency key after a retryable error", async () => {
    const requests = [];
    let checkoutAttempts = 0;
    const button = new Element({
        planId: "synthetic-plan-1",
        planAmountMinor: "2500",
    });
    const message = new Element();
    const checkoutMessage = new Element();
    const content = new Element();
    content.querySelector = selector => selector === "#billingPaymentProvider"
        ? { value: "stripe" } : null;
    content.querySelectorAll = () => [];

    const elements = new Map([
        ["billingMessage", message],
        ["billingContent", content],
        ["checkoutMessage", checkoutMessage],
    ]);
    const document = {
        querySelector: selector => selector === ".main" ? new Element() : null,
        querySelectorAll: selector => selector === "[data-plan-id]" ? [button] : [],
        getElementById: id => elements.get(id) || null,
    };
    const api = async (path, options = {}) => {
        requests.push({ path, options });
        if (path === "/billing/overview") {
            return {
                organization: null,
                billing_role: "owner",
                can_manage_billing: true,
                is_platform_admin: false,
                payment_provider_enabled: true,
                payment_providers: ["stripe", "razorpay"],
                subscription: null,
                credits: { available: 0 },
                usage_30d: { calls: 0, quantity: 0, cost_micros: 0 },
            };
        }
        if (path === "/billing/plans") {
            return { plans: [{
                id: "synthetic-plan-1",
                name: "Synthetic plan",
                description: "",
                amount_minor: 2500,
                currency: "USD",
                billing_interval: "month",
                credits_per_period: 10,
                seat_limit: 1,
                entitlements: {},
            }] };
        }
        if (path === "/billing/invoices") return { invoices: [] };
        if (path === "/billing/checkouts") return { checkouts: [] };
        if (path === "/billing/checkout") {
            checkoutAttempts += 1;
            if (checkoutAttempts === 1) {
                throw Object.assign(new Error("retryable synthetic test failure"), { status: 503 });
            }
            return {
                status: "requires_payment",
                provider: "stripe",
                checkout_id: "a".repeat(32),
                checkout_url: null,
            };
        }
        throw new Error(`Unexpected billing API request: ${path}`);
    };
    const context = {
        document,
        customerSession: { active: () => true },
        api,
        escapeHtml: value => String(value ?? "")
            .replaceAll("&", "&amp;").replaceAll("<", "&lt;")
            .replaceAll(">", "&gt;").replaceAll('"', "&quot;"),
    };
    await vm.runInNewContext(`${source}\nrenderBilling()`, context);

    await button.listeners.click();
    assert.match(checkoutMessage.textContent, /retryable synthetic test failure/);
    assert.equal(button.disabled, false);
    const firstRequest = requests.find(item => item.path === "/billing/checkout");
    assert.equal(firstRequest.options.body.provider, "stripe");
    assert.equal(firstRequest.options.body.plan_id, "synthetic-plan-1");

    await button.listeners.click();
    const checkoutRequests = requests.filter(item => item.path === "/billing/checkout");
    assert.equal(checkoutRequests.length, 2);
    assert.equal(
        checkoutRequests[0].options.body.idempotency_key,
        checkoutRequests[1].options.body.idempotency_key,
    );
    assert.equal(checkoutMessage.textContent.includes("No provider request or payment occurred"), true);
    assert.equal(
        requests.some(item => item.path.includes("https://") || item.options?.redirect === "follow"),
        false,
    );
});

test("billing admin UI renders operation states and sends scoped refund decisions and reconciliation actions", async () => {
    const requests = [];
    const approveButton = new Element({
        refundDecision: "approve",
        refundId: "b".repeat(32),
    });
    const refundHolder = new Element();
    refundHolder.buttons = [];
    refundHolder.querySelectorAll = selector => selector === "[data-refund-decision]"
        ? refundHolder.buttons : [];
    Object.defineProperty(refundHolder, "innerHTML", {
        set(value) {
            this.html = value;
            this.buttons = value.includes('data-refund-decision="approve"')
                ? [approveButton] : [];
        },
    });
    const paymentsHolder = new Element();
    const output = new Element();
    const reconcileButton = new Element();
    const content = new Element();
    content.querySelector = () => null;
    content.querySelectorAll = () => [];
    const elements = new Map([
        ["billingMessage", new Element()],
        ["billingContent", content],
        ["billingAdminPayments", paymentsHolder],
        ["billingAdminRefunds", refundHolder],
        ["billingAdminMessage", output],
        ["runBillingReconcile", reconcileButton],
    ]);
    const document = {
        querySelector: selector => selector === ".main" ? new Element() : null,
        querySelectorAll: () => [],
        getElementById: id => elements.get(id) || null,
    };
    const api = async (path, options = {}) => {
        requests.push({ path, options });
        if (path === "/billing/overview") return {
            organization: null,
            billing_role: "owner",
            can_manage_billing: false,
            is_platform_admin: true,
            payment_provider_enabled: false,
            payment_providers: [],
            subscription: null,
            credits: { available: 0 },
            usage_30d: { calls: 0, quantity: 0, cost_micros: 0 },
        };
        if (path === "/billing/plans") return { plans: [] };
        if (path === "/billing/invoices") return { invoices: [] };
        if (path === "/billing/checkouts") return { checkouts: [] };
        if (path === "/billing/admin/payments") return {
            invoices: [],
            provider_operations: [{
                status: "pending",
                email: "synthetic-owner@test.invalid",
                provider: "stripe",
                operation: "checkout",
                event_type: "checkout.synthetic_response",
                source: "synthetic_transport",
                network_attempts: 0,
            }],
        };
        if (path === "/billing/admin/refunds") return { refunds: [{
            id: "b".repeat(32),
            status: "requested",
            approved: false,
            owner_email: "synthetic-owner@test.invalid",
            requester_email: "synthetic-owner@test.invalid",
            reason: "synthetic test",
            amount_minor: 500,
            currency: "USD",
        }] };
        if (path === `/billing/admin/refunds/${"b".repeat(32)}/decision`) {
            return { status: "approved", provider_status: "pending" };
        }
        if (path === "/billing/admin/reconcile") return {
            report: { status: "healthy" },
        };
        throw new Error(`Unexpected billing API request: ${path}`);
    };
    const context = {
        document,
        customerSession: { active: () => true },
        api,
        escapeHtml: value => String(value ?? "")
            .replaceAll("&", "&amp;").replaceAll("<", "&lt;")
            .replaceAll(">", "&gt;").replaceAll('"', "&quot;"),
    };
    await vm.runInNewContext(`${source}\nrenderBilling()`, context);
    await new Promise(resolve => setImmediate(resolve));

    assert.match(paymentsHolder.innerHTML, /Provider operation states/);
    assert.match(paymentsHolder.innerHTML, /Network attempts: 0/);
    assert.match(refundHolder.html, /Refund review/);
    await approveButton.listeners.click();
    assert.equal(
        requests.some(item => item.path === `/billing/admin/refunds/${"b".repeat(32)}/decision`
            && item.options.method === "POST"
            && item.options.body.decision === "approve"),
        true,
    );
    assert.match(output.textContent, /Refund approved\. Provider status: pending\./);

    await reconcileButton.listeners.click({ currentTarget: reconcileButton });
    assert.equal(requests.filter(item => item.path === "/billing/admin/reconcile").length, 1);
    assert.match(output.textContent, /No records were changed/);
});
