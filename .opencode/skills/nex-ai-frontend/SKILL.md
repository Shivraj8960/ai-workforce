---
name: nex-ai-frontend
description: Use for vanilla JavaScript frontend work: shared API client, auth flow, same-origin API/WebSocket contracts, and session handling.
---

# nex-ai-frontend

## Purpose
Review and plan changes to the NEX AI frontend. Focus on vanilla JavaScript architecture in `frontend/app.js`, the shared API client (`buildApiUrl`, `api`, `buildAgentWebSocketUrl`), authentication flow, same-origin API and WebSocket URL contracts, secure session handling, logout, error handling, and frontend/backend contract consistency. Never expose service API keys or device credentials in browser code.

## When to use
- Changing `frontend/app.js` API client or call sites.
- Changing `frontend/index.html` API-base metadata.
- Modifying authentication flow (login, token storage, logout).
- Reviewing same-origin enforcement, path-traversal guards, or WebSocket URL construction.

## Responsibilities
- Vanilla JavaScript and frontend architecture.
- Shared API client and authentication flow.
- Same-origin API and WebSocket URL contracts.
- Secure session handling and logout.
- Error handling, frontend/backend contract consistency.
- Never expose service API keys or device credentials in browser code.

## Required inspection procedure
1. Confirm which workspace you are in.
2. Read `frontend/app.js` API client: `buildApiUrl`, `api`, `buildAgentWebSocketUrl`, `getApiBaseUrl`, `isLoopbackHost`, `isUnsafeApiPathname`.
3. Read `frontend/index.html` API-base metadata (`<meta name="nex-api-base-url" content="">`).
4. Inventory every `api(...)` call site: path, method, auth mode (`customer`/`none`), payload, and response handling.
5. Confirm the client omits cookies (`credentials: "omit"`), blocks browser `X-API-Key`, attaches bearer token only in customer mode, and uses `redirect: "error"`, `cache: "no-store"`.
6. Confirm `buildAgentWebSocketUrl` uses `ws://` only for loopback HTTP development and `wss://` otherwise, and note it currently has no call site.
7. Confirm dynamic path segments are `encodeURIComponent`-encoded and path-traversal guards reject `.`/`..`, backslashes, encoded separators, and fragments.

## Mandatory NEX AI safety policy
- Continue the existing NEX AI project; never rebuild it.
- Inspect before modifying.
- Preserve existing code, uncommitted changes and untracked files.
- No destructive Git commands.
- No blind merges, rebases, pulls, resets, branch switching or history changes.
- No database schema changes or migrations without explicit approval.
- No customer-data modification, database merging or deletion without explicit approval.
- No commits, pushes, deployments, service restarts or infrastructure changes without explicit approval.
- No subagents unless explicitly authorized.
- Never expose credentials, secrets, tokens or customer data.
- Never read, print, expose, overwrite, or modify `.env` files, credentials, private keys, signing secrets or production environment configuration without explicit authorization.
- Never include secrets in reports, logs or test output.
- Never claim tests passed without actual test output.
- Every security fix must include regression tests.
- Clearly distinguish read-only audits from implementation work.
- Do not assume the main workspace and security release worktree are interchangeable.
- Treat the two workspaces as separate Git histories.

## Prohibited actions
- Do not expose service API keys or device credentials in browser code.
- Do not change the shared API client to send `X-API-Key` or cookies.
- Do not weaken same-origin enforcement or path-traversal guards.
- Do not change Git history, branches, or remotes.
- Do not restart services or change deployment configuration.
- Do not launch subagents unless explicitly authorized.
- Do not claim tests passed without actual test output.

## Expected output format
A written frontend review or implementation plan containing:
- API client behavior summary (auth modes, headers, credentials, redirect/cache).
- Call-site inventory with path, method, auth mode, payload, and response handling.
- WebSocket URL contract and call-site status.
- Same-origin and path-traversal guard findings.
- Required approvals before any implementation step.