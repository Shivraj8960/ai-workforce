import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("./session.js", import.meta.url), "utf8");

function tab(fetch, origin = "https://app.test.invalid", prefix = "") {
    const screens = [];
    const client = vm.runInNewContext(`${source}\n({ api, customerSession, buildApiUrl })`, {
        fetch, URL, AbortSignal, AbortController, TextDecoder, TextEncoder, location: new URL(origin),
        document: { querySelector: () => ({ content: prefix }) },
        showLoginScreen: text => screens.push(text),
        setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout
    });
    return { ...client, screens };
}

function session() {
    return {
        status: "authenticated", access_token: randomUUID(), refresh_token: randomUUID(),
        expires_in: 1800, session_expires_at: Math.floor(Date.now() / 1000) + 86400
    };
}

test("only validated same-origin paths and loopback development URLs are allowed", () => {
    const { buildApiUrl } = tab(null, "https://app.test.invalid", "/api");
    assert.equal(buildApiUrl("/tasks/42/history"), "https://app.test.invalid/api/tasks/42/history");
    for (const path of [
        "https://other.invalid", "//other.invalid", "/x/..", "/./x", "/%2e%2e/x", "/x/%252e",
        "/x\\y", "/x%2fy", "/x%5cy", "/tasks#x", "/tasks?x", "/x%00y"
    ]) assert.throws(() => buildApiUrl(path));
    assert.throws(() => tab(null, "http://app.test.invalid").buildApiUrl("/tasks"));
    assert.throws(() => tab(null, undefined, "//other.invalid").buildApiUrl("/tasks"));
    assert.equal(tab(null, "http://127.0.0.1:8080").buildApiUrl("/tasks"), "http://127.0.0.1:8000/tasks");
});

test("public calls omit credentials; only the session supplies customer authorization", async () => {
    const signedIn = session();
    const requests = [];
    const { api, customerSession } = tab(async (url, options) => {
        requests.push({ url, options });
        return Response.json(url.pathname === "/auth/login" ? signedIn : {});
    });
    await assert.rejects(api("/tasks"));
    await customerSession.submit("/auth/login", {});
    await api("/health");
    await assert.rejects(api("/tasks", { headers: { "X-API-Key": randomUUID() } }));
    await assert.rejects(api("/tasks", { headers: { Authorization: randomUUID() } }));
    await assert.rejects(api("/auth/refresh"));
    await api("/tasks");
    assert.equal(requests.length, 3);
    for (const { url, options } of requests) {
        assert.equal(options.credentials, "omit");
        assert.equal(options.redirect, "error");
        assert.equal(options.cache, "no-store");
        assert.equal(options.referrerPolicy, "no-referrer");
        if (url.pathname === "/tasks") {
            assert.ok(options.headers.Authorization === "Bearer " + signedIn.access_token);
        } else {
            assert.equal("Authorization" in options.headers, false);
        }
    }
});

test("public plan catalog is unauthenticated read-only and still omits ambient credentials", async () => {
    const requests = [];
    const { api } = tab(async (url, options) => {
        requests.push({ url, options });
        return Response.json({ plans: [] });
    });
    assert.deepEqual(await api("/billing/plans"), { plans: [] });
    await assert.rejects(api("/billing/plans", { method: "POST", body: {} }));
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url.pathname, "/billing/plans");
    assert.equal(requests[0].options.method, "GET");
    assert.equal(requests[0].options.credentials, "omit");
    assert.equal(requests[0].options.redirect, "error");
    assert.equal(requests[0].options.cache, "no-store");
    assert.equal("Authorization" in requests[0].options.headers, false);
});

test("invitation pagination requires a customer session and only accepts numeric GET offsets", async () => {
    const requests = [];
    const { api, customerSession } = tab(async (url, options) => {
        requests.push({ url, options });
        return Response.json(url.pathname === "/auth/login" ? session() : {});
    });
    const invites = "/billing/organization/invites";
    await assert.rejects(api(invites, { offset: 100 }));
    await customerSession.submit("/auth/login", {});
    await api(invites, { offset: 100 });
    for (const offset of [-1, 1.5, "100", 2147483648]) {
        await assert.rejects(api(invites, { offset }));
    }
    await assert.rejects(api(invites, { method: "POST", offset: 100 }));
    await assert.rejects(api("/billing/invites/accept", { offset: 100 }));
    assert.equal(requests.length, 2);
    assert.equal(requests[1].url.search, "?offset=100");
    assert.ok(requests[1].options.headers.Authorization.startsWith("Bearer "));
    assert.equal(requests[1].options.cache, "no-store");
});

test("workflow dashboards may background-poll only allowlisted tenant read routes", async () => {
    const requests = [];
    const { api, customerSession } = tab(async (url, options) => {
        requests.push({ path: url.pathname, options });
        return Response.json(url.pathname === "/auth/login" ? session() : {});
    });
    await customerSession.submit("/auth/login", session());
    const id = "WF-" + "a".repeat(32);
    await api("/workflows", { background: true });
    await api(`/workflows/${id}`, { background: true });
    await api(`/workflows/${id}/events/after/18`, { background: true });
    await api(`/workflows/${id}/computer`, { background: true });
    await api(`/workflows/${id}/deliverables`, { background: true });
    await assert.rejects(api(`/workflows/${id}/start`, { background: true }));
    await assert.rejects(api("/tasks", { background: true }));
    assert.deepEqual(requests.slice(1).map(item => item.path), [
        "/workflows", `/workflows/${id}`, `/workflows/${id}/events/after/18`,
        `/workflows/${id}/computer`, `/workflows/${id}/deliverables`
    ]);
    assert.ok(requests.slice(1).every(item => item.options.method === "GET"));
    assert.ok(requests.slice(1).every(item => item.options.headers.Authorization.startsWith("Bearer ")));
});

test("deliverable downloads require an allowlisted path and customer bearer session", async () => {
    const requests = [];
    const { customerSession } = tab(async (url, options) => {
        requests.push({ url, options });
        if (url.pathname === "/auth/login") return Response.json(session());
        return new Response("reviewed report", { status: 200 });
    });
    await customerSession.submit("/auth/login", session());
    const workflow = "WF-" + "b".repeat(32);
    const deliverable = "DEL-" + "c".repeat(32);
    const blob = await customerSession.download(`/workflows/${workflow}/deliverables/${deliverable}`);
    assert.equal(await blob.text(), "reviewed report");
    assert.equal(requests.length, 2);
    assert.equal(requests[1].url.pathname, `/workflows/${workflow}/deliverables/${deliverable}`);
    assert.ok(requests[1].options.headers.Authorization.startsWith("Bearer "));
    assert.equal(requests[1].options.credentials, "omit");
    assert.equal(requests[1].options.redirect, "error");
    assert.equal(requests[1].options.cache, "no-store");
    await assert.rejects(customerSession.download(`/workflows/${workflow}/start`));
    await assert.rejects(customerSession.download("https://other.invalid/file"));
    assert.equal(requests.length, 2);
});

test("workflow event streams resume from a validated cursor and use the customer session", async () => {
    const requests = [];
    const { customerSession } = tab(async (url, options) => {
        requests.push({ url, options });
        if (url.pathname === "/auth/login") return Response.json(session());
        const frames = [
            "id: 12\nevent: task.completed\ndata: {\"task_id\":\"",
            "TASK-synthetic\"}\n\n",
        ];
        return new Response(new ReadableStream({
            start(controller) {
                const encoder = new TextEncoder();
                for (const frame of frames) controller.enqueue(encoder.encode(frame));
                controller.close();
            },
        }), { headers: { "Content-Type": "text/event-stream" } });
    });
    await customerSession.submit("/auth/login", {});
    const workflow = "WF-" + "d".repeat(32);
    const events = [];
    await customerSession.stream(`/workflows/${workflow}/events/stream`, {
        after: 8,
        onEvent: event => events.push(event),
    });
    assert.equal(events.length, 1);
    assert.equal(events[0].id, "12");
    assert.equal(events[0].event, "task.completed");
    assert.deepEqual(JSON.parse(events[0].data), { task_id: "TASK-synthetic" });
    assert.equal(requests[1].url.pathname, `/workflows/${workflow}/events/stream`);
    assert.equal(requests[1].url.searchParams.get("after"), "8");
    assert.equal(requests[1].options.headers.Accept, "text/event-stream");
    assert.ok(requests[1].options.headers.Authorization.startsWith("Bearer "));
    assert.equal(requests[1].options.credentials, "omit");
    assert.equal(requests[1].options.redirect, "error");
    assert.equal(requests[1].options.cache, "no-store");
    await assert.rejects(customerSession.stream(`/workflows/${workflow}/events/stream`, {
        after: -1, onEvent() {},
    }));
    await assert.rejects(customerSession.stream("/workflows/WF-invalid/events/stream", {
        onEvent() {},
    }));
    assert.equal(requests.length, 2);
});

test("an old tab request cannot deliver private data or expire the next sign-in", async () => {
    let complete;
    const { api, customerSession, screens } = tab(async url => {
        if (url.pathname === "/tasks") return new Promise(resolve => { complete = resolve; });
        return Response.json(url.pathname === "/auth/login" ? session() : {});
    });
    await customerSession.submit("/auth/login", {});
    const old = api("/tasks");
    await customerSession.logout();
    await customerSession.submit("/auth/login", {});
    complete(Response.json({ tasks: ["previous workspace"] }));
    await assert.rejects(old);
    assert.ok(customerSession.active());
    assert.deepEqual(screens, ["Signed out."]);
});

test("a failed refresh clears the tab once and never replays a protected write", async () => {
    const calls = [];
    const { api, customerSession, screens } = tab(async url => {
        calls.push(url.pathname);
        if (url.pathname === "/auth/login") return Response.json({ ...session(), expires_in: 10 });
        return Response.json({}, { status: 401 });
    });
    await customerSession.submit("/auth/login", {});
    await Promise.all([
        assert.rejects(api("/projects", { method: "POST", body: {} })),
        assert.rejects(api("/tasks"))
    ]);
    assert.deepEqual(calls, ["/auth/login", "/auth/refresh"]);
    assert.equal(customerSession.active(), false);
    assert.equal(screens.length, 1);
});
