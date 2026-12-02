---
name: nex-ai-database
description: Use for SQLite transactions, ownership-scoped queries, BEGIN IMMEDIATE/rollback analysis, and backup/recovery planning.
---

# nex-ai-database

## Purpose
Review and plan changes to the NEX AI database layer. Focus on SQLite usage, `workforce.db`, SQL transactions, ownership-scoped queries, `BEGIN IMMEDIATE` and rollback analysis, foreign keys, indexes, concurrency, and backup/recovery planning. Treat all schema changes and migrations as approval-required.

## When to use
- Changing SQL queries, transaction boundaries, or database access in `backend/main.py`.
- Reviewing ownership-scoped queries (`WHERE owner_id = ?`).
- Analyzing `BEGIN IMMEDIATE`, `commit`, `rollback`, or concurrency behavior.
- Planning database backup, recovery, or migration work.

## Responsibilities
- SQLite, SQL transactions and data integrity.
- Ownership-scoped queries.
- BEGIN IMMEDIATE and rollback analysis.
- Foreign keys, indexes and concurrency.
- Database backup and recovery planning.
- Treat all schema changes and migrations as approval-required.

## Required inspection procedure
1. Confirm which workspace you are in.
2. Read `backend/main.py` database helpers (`get_db`, `init_db`, `_utc_text`, `_utc_now`) and every SQL statement.
3. Confirm `PRAGMA foreign_keys = ON` is set on connections.
4. Confirm each customer-owned query scopes by `owner_id`.
5. Confirm write transactions use `BEGIN IMMEDIATE` and have `try/finally` with `connection.close()`.
6. Confirm error paths use `rollback()` before re-raising.
7. Identify the database file path (`DATABASE = "workforce.db"`) and confirm it was not opened or modified during read-only work.
8. Treat any schema change or migration as requiring explicit approval.

## Mandatory NEX AI safety policy
- Continue the existing NEX AI project; never rebuild it.
- Inspect before modifying.
- Preserve existing code, uncommitted changes and untracked files.
- No destructive Git commands.
- No blind merges, rebases, pulls, resets, branch switching or history changes.
- No database schema changes or migrations without explicit approval.
- Before any explicitly approved schema change, require a documented backup, recovery plan, rollback strategy and verification of backup integrity.
- Never perform a migration without explicit approval.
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
- Do not open, modify, copy, or delete the database file without explicit approval.
- Do not run schema changes or migrations without explicit approval.
- Do not modify customer data or merge databases without explicit approval.
- Do not change Git history, branches, or remotes.
- Do not restart services or change deployment configuration.
- Do not launch subagents unless explicitly authorized.
- Do not claim tests passed without actual test output.

## Expected output format
A written database review or plan containing:
- Database file path and current connection/session settings.
- Transaction and ownership-scoping analysis.
- Rollback and concurrency findings.
- Backup/recovery planning notes.
- Required approvals before any schema or data change.