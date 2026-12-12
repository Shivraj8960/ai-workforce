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
    const idleMs = 30 * 60 * 1000;
    const expired = "Your session has expired. Please sign in again.";
    const publicRoutes = new Set([
        "/auth/login", "/auth/register", "/auth/verify-email", "/auth/resend-verification",
        "/auth/forgot-password", "/auth/reset-password"
    ]);
    const backgroundRoutes = new Set([
        "/workforce/status", "/workflows", "/projects", "/knowledge/bases",
        "/knowledge/memories", "/knowledge/usage", "/knowledge/settings"
    ]);
    function isBackgroundRoute(path) {
        return backgroundRoutes.has(path)
            || /^\/workflows\/WF-[a-f0-9]{32}$/.test(path)
            || /^\/workflows\/WF-[a-f0-9]{32}\/(?:deliverables|events\/after\/[0-9]{1,18})$/.test(path)
            || /^\/knowledge\/bases\/[a-f0-9]{32}(?:\/documents|\/permissions)?$/.test(path);
    }

    function clear() {
        generation++;
        clearTimeout(timer);
        rotating = credentials = null;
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
    }

    async function send(path, { method = "GET", body, headers: customHeaders, offset } = {}, bearer) {
        if (customHeaders) throw new Error("Custom request headers are not permitted.");
        const url = new URL(buildApiUrl(path));
        if (offset !== undefined) {
            if (path !== "/admin/customers" || !Number.isSafeInteger(offset) || offset < 0) {
                throw new Error("Invalid page offset.");
            }
            url.searchParams.set("offset", offset);
        }
        const headers = {};
        if (bearer) headers.Authorization = "Bearer " + bearer;
        if (body !== undefined) headers["Content-Type"] = "application/json";
        const response = await fetch(url, {
            method, headers, body: JSON.stringify(body), credentials: "omit",
            redirect: "error", cache: "no-store", referrerPolicy: "no-referrer",
            signal: path.startsWith("/auth/") ? AbortSignal.timeout(15000) : undefined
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

    async function download(path) {
        if (!active() || !/^\/workflows\/WF-[a-f0-9]{32}\/deliverables\/DEL-[a-f0-9]{32}$/.test(path)) {
            throw new Error(expired);
        }
        const start = generation;
        if (credentials.until - Date.now() < 60000 || rotating) await rotate();
        if (generation !== start) throw new Error(expired);
        const access = credentials.access;
        try {
            const response = await fetch(new URL(buildApiUrl(path)), {
                method: "GET", headers: { Authorization: "Bearer " + access },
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

    return { request, download, submit, logout, clear, active };
})();

const api = customerSession.request;
