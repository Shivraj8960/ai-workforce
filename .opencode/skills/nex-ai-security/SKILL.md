---
name: nex-ai-security
description: Use for OWASP threat modeling, credential separation, tenant isolation, rate limiting, WebSocket security, and input validation.
---

# nex-ai-security

## Purpose
Perform security-focused reviews of the NEX AI application. Apply OWASP threat modeling and secure-coding principles. Enforce strict separation of customer JWT, service API key, and device credentials. Verify tenant isolation and authorization testing. Ensure every security finding is paired with a regression-test recommendation.

## When to use
- Reviewing authentication, authorization, or credential handling.
- Threat modeling for API routes or the Local Agent WebSocket.
- Checking rate limiting, input validation, secrets handling, or header forwarding.
- Assessing whether a change weakens tenant isolation or device security.

## Responsibilities
- OWASP threat modeling and secure coding.
- Customer/service/device credential separation.
- Tenant isolation and authorization testing.
- Rate limiting, WebSocket security, input validation and secrets handling.
- Pair each security finding with a regression-test recommendation.

## Required inspection procedure
1. Confirm which workspace you are in.
2. Read `backend/main.py` auth middleware (`api_key_auth`), dependencies (`get_current_customer`, `require_service_api_key`), and route handler bodies.
3. Verify each access class has the correct credential requirement:
   - Public: `/health`, `/auth/login`, CORS `OPTIONS`.
   - Customer: bearer JWT with active-customer check and owner scoping.
   - Service-only: `X-API-Key` only (`/`, `/employees`).
   - Device: `X-Device-Credential` on the observation upload route; first-frame credential on the WebSocket.
4. Confirm `X-API-Key` is never forwarded from a public browser listener.
5. Confirm device credentials are never forwarded to ordinary customer API routes.
6. Confirm WebSocket authentication uses the first JSON frame, not an HTTP header.
7. Pair every security finding with a concrete regression-test recommendation.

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
- Do not weaken device security or enable computer execution without explicit approval.
- Do not mix credential classes (customer JWT, service key, device credential).
- Do not expose credentials, secrets, tokens, or customer data.
- Do not change Git history, branches, or remotes.
- Do not restart services or change deployment configuration.
- Do not launch subagents unless explicitly authorized.
- Do not claim tests passed without actual test output.

## Expected output format
A written security review containing:
- Threat model summary for the affected area.
- Credential-class separation analysis.
- Tenant isolation and authorization findings.
- Each security finding paired with a regression-test recommendation.
- Required approvals before any implementation step.