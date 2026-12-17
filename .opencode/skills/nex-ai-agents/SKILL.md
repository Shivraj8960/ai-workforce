---
name: nex-ai-agents
description: Use for multi-agent orchestration, Local Agent WebSocket, task dependencies, approval lifecycle, and execution state.
---

# nex-ai-agents

## Purpose
Review and plan changes to NEX AI agent orchestration. Cover the built-in agent workflows (Researcher, Analyst, Writer, Designer, Reviewer, Executor), task dependencies, approval lifecycle, execution history, Local Agent WebSocket authentication and command handling, timeouts, retries, heartbeat, recovery, and process-local state limitations. Never enable computer execution or weaken device security without approval.

## When to use
- Changing agent workflows, task dependencies, or execution state.
- Modifying the Local Agent WebSocket (`/computer/agent/ws/{device_id}`) or client (`local_agent_client.py`, `local_agent_protocol.py`).
- Changing approval, pairing, revocation, emergency-stop, or command-dispatch behavior.
- Adjusting timeouts, retries, heartbeat, or recovery logic.

## Responsibilities
- Multi-agent orchestration.
- Researcher, Analyst, Writer, Designer, Reviewer and Executor workflows.
- Task dependencies, approval lifecycle and execution history.
- Local Agent WebSocket authentication and command handling.
- Timeouts, retries, heartbeat, recovery and process-local state limitations.
- Never enable computer execution or weaken device security without approval.

## Required inspection procedure
1. Confirm which workspace you are in.
2. Read `backend/main.py` agent routes (`/computer/agent/...`) and the WebSocket handler.
3. Read `backend/local_agent_client.py` and `backend/local_agent_protocol.py` for URL building, credential exchange, message-size limits, and validation.
4. Confirm the WebSocket requires WSS in production and authenticates via the first JSON frame (`{"type":"authenticate","credential":"..."}`).
5. Confirm device credentials are never placed in the URL or forwarded as HTTP headers.
6. Confirm connection and pending-command state is process-local (one-worker limitation).
7. Confirm computer execution remains disabled unless explicitly approved (`NEX_DESKTOP_EXECUTION_ENABLED` / `NEX_DESKTOP_EXECUTION_PROFILE`).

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
- Do not enable desktop/computer execution without explicit approval.
- Do not weaken device credential or approval checks.
- Do not expose credentials, secrets, tokens, or customer data.
- Do not change Git history, branches, or remotes.
- Do not restart services or change deployment configuration.
- Do not launch subagents unless explicitly authorized.
- Do not claim tests passed without actual test output.

## Expected output format
A written agent review or implementation plan containing:
- Agent workflow and orchestration impact summary.
- Local Agent WebSocket contract analysis (path, upgrade, first-frame auth, timeouts, heartbeat).
- Credential separation and device-security findings.
- Process-local state and one-worker limitation notes.
- Required approvals before any implementation step.