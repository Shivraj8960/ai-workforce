---
name: nex-ai-testing
description: Use for pytest/unittest regression, integration, and security testing, frontend Node tests, and test-runner availability checks.
---

# nex-ai-testing

## Purpose
Coordinate testing work for NEX AI. Cover pytest and unittest regression, integration, and security testing; frontend Node tests; test discovery and test-runner availability; and test evidence and failure analysis. Distinguish tests actually executed from tests merely inspected. Never claim tests passed without actual test output.

## When to use
- Reviewing or running `backend/test_*.py` or `frontend/test_app_api.test.mjs`.
- Checking whether pytest or Playwright is available before claiming coverage.
- Distinguishing executed tests from inspected-only tests.
- Planning regression-test recommendations for security fixes.

## Responsibilities
- pytest and unittest.
- Regression, integration and security testing.
- Frontend Node tests.
- Test discovery and test-runner availability.
- Test evidence and failure analysis.
- Distinguish tests actually executed from tests merely inspected.

## Required inspection procedure
1. Confirm which workspace you are in.
2. Inventory test files: `backend/test_legacy_password_compat.py`, `backend/test_phase0_auth_contract.py`, `backend/test_planner_integrity.py`, `backend/test_production_auth_middleware.py`, `backend/test_agent_e2e.py`, `frontend/test_app_api.test.mjs`.
3. Check test-runner availability: `pytest`, `playwright`, Node `node:test`.
4. Label each test as verified (executed with output) or assumed (inspected only).
5. Confirm every security finding has a paired regression-test recommendation.
6. Record actual test output when running tests; never fabricate pass/fail claims.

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
- Do not modify test files without explicit approval.
- Do not claim tests passed without actual test output.
- Do not expose test credentials or customer data.
- Do not change Git history, branches, or remotes.
- Do not restart services or change deployment configuration.
- Do not launch subagents unless explicitly authorized.
- Do not claim tests passed without actual test output.

## Expected output format
A written testing review containing:
- Test inventory with file, framework, and coverage area.
- Test-runner availability check (pytest, Playwright, Node).
- Evidence status for each test (verified vs assumed).
- Regression-test recommendations for security findings.
- Actual test output when tests are executed.