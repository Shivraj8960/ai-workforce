import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("./session.js", import.meta.url), "utf8");

function tab(fetch, origin = "https://app.test.invalid", prefix = "") {
    const screens = [];
    const client = vm.runInNewContext(`${source}\n({ api, customerSession, buildApiUrl })`, {
        fetch, URL, AbortSignal, location: new URL(origin),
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
