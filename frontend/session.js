/* Tokens live only in this tab's closure. No ambient credentials or redirects. */
function getApiBaseUrl() {
    const local = ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
    if (location.protocol !== "https:" && !(local && location.protocol === "http:")) {
        throw new Error("Use HTTPS to access NEX AI.");
    }
    const prefix = document.querySelector('meta[name="nex-api-base-url"]')?.content || "";
    if (prefix) {
        if (!/^\/[A-Za-z0-9_-]+(?:\/[A-Za-z0-9_-]+)*$/.test(prefix)) {
            throw new Error("Invalid API prefix.");
        }
        return location.origin + prefix;
    }
    // Existing split-port local development servers.
    if (local && location.protocol === "http:" && ["8080", "5500", "5501"].includes(location.port)) {
        return `http://${location.hostname}:8000`;
    }
    return location.origin;
}

function buildApiUrl(path) {
    if (typeof path !== "string" || !path.startsWith("/") || path.startsWith("//")) {
        throw new Error("Invalid API path.");
    }
    for (const segment of path.slice(1).split("/")) {
        const decoded = decodeURIComponent(segment);
        if (!decoded || decoded === "." || decoded === ".." || /[\\/?#%\x00-\x1f]/.test(decoded)) {
            throw new Error("Invalid API path.");
        }
    }
    return getApiBaseUrl() + path;
}

const customerSession = (() => {
    let credentials = null;
    let rotating = null;
    let generation = 0;
    let timer;
    const activeStreams = new Set();
    const idleMs = 30 * 60 * 1000;
    const expired = "Your session has expired. Please sign in again.";
    function announce(active) {
        if (typeof window === "undefined" || typeof CustomEvent === "undefined") return;
        window.dispatchEvent(new CustomEvent("nex-session", { detail: { active } }));
    }
    const publicRoutes = new Set([
        "/auth/login", "/auth/register", "/auth/verify-email", "/auth/resend-verification",
        "/auth/forgot-password", "/auth/reset-password"
    ]);
    const queries = { "/admin/overview": ["days"], "/admin/support": ["closed", "offset"] };
    const publicReadRoutes = new Set(["/billing/plans", "/legal"]);
    const backgroundRoutes = new Set([
        "/workforce/status", "/first-task", "/legal/acceptance", "/support/requests", "/workflows", "/automations", "/projects", "/knowledge/bases",
        "/workforce/approvals", "/files", "/knowledge/memories", "/knowledge/usage",
        "/knowledge/settings", "/computer/agent/commands", "/billing/overview",
        "/billing/notifications", "/billing/invoices", "/billing/usage",
        "/billing/organization", "/billing/organization/members"
    ]);
    function isBackgroundRoute(path) {
        return backgroundRoutes.has(path)
            || /^\/workflows\/WF-[a-f0-9]{32}$/.test(path)
            || /^\/workflows\/WF-[a-f0-9]{32}\/(?:deliverables|computer|events\/after\/[0-9]{1,18})$/.test(path)
            || /^\/knowledge\/bases\/[a-f0-9]{32}(?:\/documents|\/permissions)?$/.test(path);
    }

    function clear() {
        generation++;
        clearTimeout(timer);
        for (const controller of activeStreams) controller.abort();
        activeStreams.clear();
        rotating = credentials = null;
        announce(false);
    }

    function expire() {
        clear();
        showLoginScreen(expired);
    }

    function active() {
        if (credentials && Date.now() >= credentials.idleUntil) expire();
        return Boolean(credentials);
    }

    function touch() {
        // The idle lock is independent of JWT expiry: an active user can
        // refresh on their next request even if the access JWT just expired.
        credentials.idleUntil = Math.min(Date.now() + idleMs, credentials.deadline);
        clearTimeout(timer);
        timer = setTimeout(expire, credentials.idleUntil - Date.now());
    }

    function accept(data) {
        if (!data.access_token || !data.refresh_token || !(data.expires_in > 0)
            || !Number.isSafeInteger(data.session_expires_at)) {
            throw new Error("Incomplete session response.");
        }
        credentials = {
            access: data.access_token, refresh: data.refresh_token,
            until: Date.now() + data.expires_in * 1000, deadline: data.session_expires_at * 1000
        };
        touch();
        announce(true);
    }

    async function send(path, {
        method = "GET", body, headers: customHeaders, offset, query, signal,
    } = {}, bearer) {
        if (customHeaders) throw new Error("Custom request headers are not permitted.");
        const url = new URL(buildApiUrl(path));
        if (offset !== undefined) {
            if (method !== "GET" || !["/admin/customers", "/billing/organization/invites"].includes(path)
                || !Number.isSafeInteger(offset) || offset < 0 || offset > 2147483647) {
                throw new Error("Invalid page offset.");
            }
            url.searchParams.set("offset", offset);
        }
        // Numbers and switches only. Addresses end up in the logs of web servers.
        for (const [name, value] of Object.entries(query || {})) {
            const listed = method === "GET" ? queries[path]?.includes(name)
                : method === "PUT" && name === "version" && /^\/workflows\/[^/]+\/plan$/.test(path);
            if (!listed
                || !(typeof value === "boolean" || Number.isSafeInteger(value) && value >= 0)) {
                throw new Error("Invalid query.");
            }
            url.searchParams.set(name, value);
        }
        const headers = {};
        if (bearer) headers.Authorization = "Bearer " + bearer;
        if (body !== undefined) headers["Content-Type"] = "application/json";
        const response = await fetch(url, {
            method, headers, body: JSON.stringify(body), credentials: "omit",
            redirect: "error", cache: "no-store", referrerPolicy: "no-referrer",
            signal: signal || (path.startsWith("/auth/") ? AbortSignal.timeout(15000) : undefined)
        });
        const data = await response.json().catch(() => null);
        if (!response.ok) {
            const detail = data?.detail;
            const message = typeof detail === "string" ? detail : detail?.error;
            const error = new Error(message || (response.status === 422
                ? "Check your input and try again." : `Request failed (${response.status}).`));
            error.status = response.status;
            throw error;
        }
        return data;
    }

    async function submit(path, body) {
        if (!publicRoutes.has(path) || (credentials && path !== "/auth/resend-verification")) {
            throw new Error("Invalid account action.");
        }
        const start = generation;
        const data = await send(path, { method: "POST", body });
        if (start !== generation) throw new Error("Account action cancelled.");
        if (data.access_token) {
            clear();
            accept(data);
        }
        return data.status;
    }

    function rotate() {
        if (rotating) return rotating;
        const start = generation;
        rotating = send("/auth/refresh", {
            method: "POST", body: { refresh_token: credentials.refresh }
        }).then(data => {
            if (start === generation) accept(data);
        }).catch(() => {
            if (start === generation) expire();
            throw new Error(expired);
        }).finally(() => {
            if (start === generation) rotating = null;
        });
        return rotating;
    }

    async function request(path, options) {
        if (path === "/health") return send(path, options);
        if (publicReadRoutes.has(path)) {
            if (options?.method && options.method !== "GET" || options?.body !== undefined
                || options?.background) {
                throw new Error("Invalid public request.");
            }
            return send(path, options);
        }
        if (!active() || publicRoutes.has(path) || path === "/auth/refresh") throw new Error(expired);
        // A status poll is not user activity. Never rotate tokens or extend
        // the tab lock while a dashboard is sitting unattended.
        const poll = options?.background === true;
        if (poll) {
            if (!isBackgroundRoute(path) || options.method || options.body) throw new Error("Invalid poll.");
            if (credentials.until - Date.now() < 60000 || rotating) return null;
        }
        const start = generation;
        if (credentials.until - Date.now() < 60000 || rotating) await rotate();
        if (generation !== start) throw new Error(expired);
        const access = credentials.access;
        try {
            const data = await send(path, options, access);
            if (generation !== start || !active()) throw new Error(expired);
            if (!poll) touch();
            return data;
        } catch (error) {
            if (error.status === 401 && generation === start && access === credentials?.access) {
                expire();
            }
            throw error;
        }
    }

    async function download(path, body) {
        const file = body === undefined
            ? /^\/(workflows\/WF-[a-f0-9]{32}\/deliverables\/DEL-|team\/shares\/[a-f0-9]{32}\/files\/)[a-f0-9]{32}$/.test(path)
            : path === "/auth/export";
        if (!active() || !file) throw new Error(expired);
        const start = generation;
        if (credentials.until - Date.now() < 60000 || rotating) await rotate();
        if (generation !== start) throw new Error(expired);
        const access = credentials.access;
        try {
            const response = await fetch(new URL(buildApiUrl(path)), {
                method: body === undefined ? "GET" : "POST", body: JSON.stringify(body),
                headers: {
                    Authorization: "Bearer " + access,
                    ...(body === undefined ? {} : { "Content-Type": "application/json" }),
                },
                credentials: "omit", redirect: "error", cache: "no-store",
                referrerPolicy: "no-referrer"
            });
            if (!response.ok) {
                const data = await response.json().catch(() => null);
                const detail = data?.detail;
                const error = new Error(typeof detail === "string" ? detail : `Request failed (${response.status}).`);
                error.status = response.status;
                throw error;
            }
            if (generation !== start || !active()) throw new Error(expired);
            const blob = await response.blob();
            if (generation !== start || !active()) throw new Error(expired);
            touch();
            return blob;
        } catch (error) {
            if (error.status === 401 && generation === start && access === credentials?.access) expire();
            throw error;
        }
    }

    async function stream(path, { signal, onEvent, after = 0 } = {}) {
        if (!/^\/workflows\/WF-[a-f0-9]{32}\/events\/stream$/.test(path)
            || typeof onEvent !== "function"
            || !Number.isSafeInteger(after) || after < 0) {
            throw new Error("Invalid event stream.");
        }
        if (!active()) throw new Error(expired);
        const start = generation;
        if (credentials.until - Date.now() < 60000 || rotating) await rotate();
        if (generation !== start || !active()) throw new Error(expired);

        const controller = new AbortController();
        const abort = () => controller.abort();
        if (signal?.aborted) abort();
        else signal?.addEventListener("abort", abort, { once: true });
        activeStreams.add(controller);
        const access = credentials.access;
        try {
            const url = new URL(buildApiUrl(path));
            url.searchParams.set("after", String(after));
            const response = await fetch(url, {
                method: "GET",
                headers: { Authorization: "Bearer " + access, Accept: "text/event-stream" },
                credentials: "omit", redirect: "error", cache: "no-store",
                referrerPolicy: "no-referrer", signal: controller.signal,
            });
            if (!response.ok || !response.body) {
                throw new Error(`Event stream unavailable (${response.status}).`);
            }
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = "";
            let fields = { data: [] };
            let frameLength = 0;
            const dispatch = () => {
                if (!fields.data.length) {
                    fields = { data: [] };
                    frameLength = 0;
                    return;
                }
                if (generation !== start || !active()) throw new Error(expired);
                const packet = {
                    id: fields.id || "",
                    event: fields.event || "message",
                    data: fields.data.join("\n"),
                };
                onEvent(packet);
                fields = { data: [] };
                frameLength = 0;
            };
            while (true) {
                if (generation !== start || !active()) throw new Error(expired);
                const { value, done } = await reader.read();
                if (done) break;
                buffer += decoder.decode(value, { stream: true });
                let boundary;
                while ((boundary = buffer.indexOf("\n")) >= 0) {
                    let line = buffer.slice(0, boundary);
                    buffer = buffer.slice(boundary + 1);
                    if (line.endsWith("\r")) line = line.slice(0, -1);
                    const lineBytes = new TextEncoder().encode(line).length;
                    if (lineBytes > 65536) throw new Error("Event stream line exceeds its limit.");
                    if (!line) {
                        dispatch();
                    } else if (!line.startsWith(":")) {
                        frameLength += lineBytes;
                        if (frameLength > 65536) throw new Error("Event stream frame exceeds its limit.");
                        const colon = line.indexOf(":");
                        const field = colon < 0 ? line : line.slice(0, colon);
                        const raw = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
                        if (field === "data") fields.data.push(raw);
                        else if (field === "id" && /^[0-9]{1,18}$/.test(raw)) fields.id = raw;
                        else if (field === "event" && raw.length <= 100) fields.event = raw;
                    }
                }
                if (buffer.length > 65536) throw new Error("Event stream line exceeds its limit.");
            }
            buffer += decoder.decode();
            if (buffer) {
                const line = buffer.replace(/\r$/, "");
                if (line.startsWith("data:")) fields.data.push(line.slice(5).replace(/^ /, ""));
            }
            dispatch();
        } catch (error) {
            if (generation !== start || !active()) throw new Error(expired);
            throw error;
        } finally {
            activeStreams.delete(controller);
            signal?.removeEventListener("abort", abort);
        }
    }

    async function logout(all = false) {
        const start = generation;
        let message = "Signed out.";
        try {
            await request(all ? "/auth/logout-all" : "/auth/logout", { method: "POST" });
        } catch {
            message = "Signed out locally. Server revocation could not be confirmed.";
        } finally {
            if (generation === start) {
                clear();
                showLoginScreen(message);
            }
        }
    }

    return { request, download, stream, submit, logout, clear, active };
})();

const api = customerSession.request;
