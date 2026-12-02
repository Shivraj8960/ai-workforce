---
name: nex-ai-release-review
description: Use for read-only release readiness audits, Git/HEAD/worktree integrity, Nginx/TLS/systemd alignment, and rollback planning.
---

# nex-ai-release-review

## Purpose
Perform read-only release readiness audits for NEX AI. Verify Git branch, HEAD, and worktree integrity. Review Nginx, TLS, systemd, and deployment alignment. Classify security and operational risks. Plan rollback and recovery. Never deploy or restart services without explicit approval.

## When to use
- Before any release cutover or deployment-related change.
- To verify branch, HEAD, and worktree state against an expected baseline.
- To review Nginx configuration, systemd unit alignment, and Uvicorn settings.
- To plan rollback and recovery for a change.

## Responsibilities
- Read-only release readiness audits.
- Git branch, HEAD and worktree integrity.
- Nginx, TLS, systemd and deployment alignment.
- Security and operational risk classification.
- Rollback and recovery planning.
- Never deploy or restart services without explicit approval.

## Required inspection procedure
1. Confirm which workspace you are in: `/home/shiva/nex-ai` (master) or `/home/shiva/nex-ai-security-release` (security/milestone-1-release).
2. Run `git status --short`, `git branch --show-current`, and `git rev-parse HEAD`; compare against the expected baseline.
3. Confirm existing modified and untracked files are preserved.
4. Review Nginx config (`deploy/nginx/nex-ai.conf`, `/etc/nginx/sites-available/nex-ai`) read-only; do not run `nginx -t` unless authorized.
5. Review systemd unit (`deploy/systemd/nex-ai.service`, `/etc/systemd/system/nex-ai.service`) read-only; do not restart or reload.
6. Confirm Uvicorn loopback bind, trusted proxy IP, WebSocket frame size, ping/timeout settings, and one-worker limitation.
7. Classify security and operational risks; distinguish verified behavior from assumptions.
8. Document rollback and recovery steps; require explicit approval before deploy or restart.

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
- Do not deploy or restart services without explicit approval.
- Do not change Nginx, systemd, firewall, DNS, or database configuration.
- Do not change Git history, branches, or remotes.
- Do not expose credentials, secrets, tokens, or customer data.
- Do not launch subagents unless explicitly authorized.
- Do not claim tests passed without actual test output.

## Expected output format
A written release-readiness report containing:
- Branch, HEAD, and worktree integrity verification.
- `git status --short` before-and-after comparison.
- Nginx/TLS/systemd alignment findings (verified vs assumed).
- Security and operational risk classification.
- Rollback and recovery plan.
- Required approvals before any deploy or restart step.