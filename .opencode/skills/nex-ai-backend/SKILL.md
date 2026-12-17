---
name: nex-ai-backend
description: Use for FastAPI/Python backend work: routes, auth, middleware, Pydantic schemas, and API contracts.
---

# nex-ai-backend

## Purpose
Review and plan backend changes. Implementation requires explicit user authorization. Focus on route declarations, authentication and authorization, middleware, Pydantic request/response schemas, validation, exception handling, and secure API design. Preserve tenant ownership verification on every customer-owned resource.

## When to use
- Adding, modifying, or removing a FastAPI route in `backend/main.py`.
- Changing auth dependencies (`get_current_customer`, `require_service_api_key`) or middleware (`api_key_auth`, `security_headers`).
- Modifying Pydantic models or request/response contracts.
- Reviewing validation, exception handling, or rate-limit behavior.

## Responsibilities
- FastAPI, Python, Pydantic and API architecture.
- Authentication and authorization.
- Route inventory and request/response contracts.
- Middleware, validation, exception handling and secure API design.
- Tenant ownership verification.

## Required inspection procedure
1. Confirm which workspace you are in: `/home/shiva/nex-ai` or `/home/shiva/nex-ai-security-release`.
2. Read `backend/main.py` route declarations and handler bodies before any change.
3. Identify each route's access class: public, public policy-gated, customer JWT, service key only, or device credential.
4. Confirm each customer-owned handler scopes queries with `WHERE owner_id = ?`.
5. Check middleware ordering: `api_key_auth` runs before route dependencies; route dependencies still enforce the credential class independently.
6. Verify Pydantic model constraints (min/max length, forbidden extra fields, strict types) match the intended contract.
7. Run `git status --short` before and after to confirm only intended files changed.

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
- Do not expose service API keys or device credentials in browser-callable paths.
- Do not substitute customer JWT or service API-key auth for device authentication.
- Do not change Git history, branches, or remotes.
- Do not restart services or change deployment configuration.
- Do not launch subagents unless explicitly authorized.
- Do not claim tests passed without actual test output.

## Expected output format
A written backend review or implementation plan containing:
- Route inventory with method, path, access class, and credential requirement.
- Auth dependency and middleware impact analysis.
- Pydantic schema and request/response contract summary.
- Tenant ownership verification status for each affected route.
- Required approvals before implementation.