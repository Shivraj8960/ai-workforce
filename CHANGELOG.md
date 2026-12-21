# Changelog

## Unreleased

- Added synthetic-only Stripe/Razorpay billing orchestration, verified webhook
  normalization, idempotent checkout/refund/subscription lifecycle handling,
  administrator refund review, and provider-operation state history. Live
  payment processing remains disabled; synthetic transports make no network
  requests.
- Added SQLite schema revision 12, an append-only provider-operation event
  ledger with tenant-scoped references and a zero-network-attempt constraint.
- Expanded billing customer/admin surfaces and synthetic backend, concurrency,
  security, migration, and browser regressions.

## v1.0.0-rc.1 — 2026-12-15

Initial release-candidate preparation for the NEX AI 1.0 line. This candidate
consolidates the ten completed development milestones; details and limitations
are in the [release notes](docs/releases/v1.0.0-rc.1.md).

- Added customer-session authentication, tenant-scoped workspace and workforce
  APIs, reviewable workflows, and owner-scoped deliverables.
- Added a separately paired Local Agent with device credentials, capability
  grants, approval gates, bounded browser/file/desktop operations, and
  revocation.
- Added model-provider registry, encrypted customer credential support,
  opt-in discovery/evaluation, knowledge ingestion and retrieval, and
  owner-scoped usage records.
- Added organization, plan, credit, invoice, and billing administration
  surfaces. Paid-plan actions are disabled in the customer UI while payment
  processing is unavailable; online payment processing remains disabled.
- Added SQLite schema revision 10 and offline backup, verification, migration,
  restore, and historical rollback tooling.
- Added HTTPS/Nginx and systemd deployment templates, isolated staging
  verification, dependency constraints, and CI regression coverage.
- Hardened secret/configuration validation, API credential boundaries,
  tenant isolation, upload and WebSocket limits, and graceful shutdown.

### Release-candidate verification

- Backend: 314 passed, plus 4 subtests.
- Local Agent: 46 passed, plus 7 subtests.
- Frontend: 8 passed.
- Isolated local staging: 30 checks passed.
- `pip-audit`: no known vulnerabilities in the isolated test environment or
  declared backend and Local Agent dependencies.

No test skips were reported in the recorded suites. Remote CI, external
provider verification, production deployment, and live database migration were
not performed.
