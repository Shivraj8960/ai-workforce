# Billing and team workspace

Billing is stored in the application's SQLite database at schema revision 10.
An existing revision-9 database is not migrated automatically at startup; use
the existing approved offline backup/migration procedure before deploying this
code. No live database migration is part of the implementation or test flow.

## Plans, entitlements, and credits

- The migration creates one zero-price `Free` plan for onboarding. It has one
  seat and no automatically issued credits. Paid plans, prices, credit grants,
  and entitlements are operator-defined; no commercial prices are assumed.
- Platform administrators can add plans at `/billing/admin/plans`. A plan's
  `entitlements` object can define limits such as `workflows.month`; the
  workflow creation route meters that limit atomically. Missing limits remain
  unmetered for backwards compatibility. A plan can additionally set
  `credits_per_workflow` to debit that many credits for each created workflow.
- Credit balances are calculated from immutable, balanced journal transfers.
  Paid invoices grant the plan's configured periodic credit allowance once.
  Usage/refund transfers are idempotent, and wallet debits cannot exceed the
  available balance.
- Reconciliation checks wallet balances, credit grants, refunds, and team seat
  counts. It records a report and does not automatically modify billing data.

## Payment safety

`NEX_BILLING_PROVIDER` defaults to `disabled`. No provider transport is wired
to the billing routes. Paid checkout is unavailable unless the explicit
development-only mock settings are present:

- `NEX_ENV=development`
- `NEX_BILLING_PROVIDER=mock`
- `NEX_BILLING_ALLOW_MOCK=true`
- `NEX_BILLING_WEBHOOK_SECRET` set to at least 32 characters

When the API reports payment processing disabled, the customer billing page
keeps zero-price plan selection available but disables paid-plan actions and
labels them unavailable. This does not constitute a checkout or payment flow.

Mock checkout returns no external checkout URL and never charges money. The
mock webhook accepts signed `checkout.completed`, `invoice.paid`, and
`refund.processed` events. HMAC verification occurs before event parsing;
provider event IDs and payload hashes prevent replay or event-ID conflicts.
Stripe/Razorpay webhook helpers verify only locally generated synthetic
fixtures. Test-mode transport clients also implement Stripe Checkout Session,
refund and subscription-cancel calls, and Razorpay Order, refund and
subscription-cancel calls. Their regression tests inject mocked responses;
they never contact a provider. The transports accept test-mode key prefixes
only and are not registered with billing routes. Explicitly invoking a transport
with its default HTTPS transport can contact the provider's test-mode API, so
do so only with separate authorization. Razorpay uses a deterministic receipt
for reconciliation and never retries an ambiguous request automatically.

The revision-10 `billing_synthetic_provider_intents` table remains strictly
synthetic: it stores only a request digest and immutable `not_submitted` state,
and its constraints require `network_attempts=0`. `NEX_BILLING_LIVE_ENABLED=true`
fails startup, and `NEX_BILLING_PROVIDER=stripe|razorpay` is rejected. No live
payment credentials were configured or read; all transport tests use mocked
responses and synthetic test keys.

## Teams, onboarding, and notifications

Billing onboarding creates a personal organization and its owner membership.
Invitations are email-bound, expire after seven days, and persist only a
SHA-256 token hash. The existing SMTP mailer sends a plain-text and HTML
invitation only to the normalized invited address. The message explains how to
sign in with that address, open Billing & Team, and enter the one-time token.
The token is in the email body, never a URL, and invitation delivery outcomes
are recorded without tokens or recipient addresses.

An invited customer signs in with the matching email address and enters the
token in the Billing & Team “Join a team” form. The token is sent in the
authenticated request body, cleared from the form after submission, and is not
placed in browser storage, analytics, or a URL. On successful SMTP acceptance,
the raw token is not returned to the inviter. If delivery cannot be confirmed,
the server rechecks the session and manager's organization before returning a
still-valid token once for manual sharing. Use **Show token** to reveal it and
share it securely with the named recipient. SMTP acceptance does not confirm
inbox delivery. A failed or interrupted send can be retried from the pending
list; delivery uses the same [SMTP settings](authentication.md) as account mail.

Only the organization owner and billing admins can manage invitations:

- `POST /billing/organization/invites` takes `email` and `role` (`member` by
  default, or `billing_admin`). An active duplicate is rejected. Once expired,
  an invitation can be replaced with a new one, including a different role.
- `GET /billing/organization/invites` returns the latest unaccepted invitation
  per address, including expiry but no secrets. Use `offset` and `has_more`
  for pages of 100. Accepted and superseded grants cannot be renewed.
- `POST /billing/organization/invites/{id}/resend` takes no recipient or role
  overrides. It rotates the token and starts a fresh seven-day expiry, including
  for an expired invitation. Earlier copies stop working even if SMTP fails.
  A concurrent send for the same invitation returns `409`. SMTP runs outside
  the database transaction under the application's single-worker guard.

Resends are limited to three per invitation and 20 per client IP per 15 minutes.
Creation is limited to three per organization/address and 20 per client IP per
hour. A `429` includes `Retry-After`. Both actions require an eligible recipient
and an available seat. Invitations do not reserve seats: `POST /billing/invites/accept`
checks capacity and consumes the token atomically with membership creation.
Team members can see organization billing data; only the owner and billing
admins can manage it.

Billing, subscription, refund, and team activity appears in the authenticated
in-app notification list. Only team invitations trigger email in this workspace.

The public `/pricing.html` page displays only active public plans from
`GET /billing/plans`. Customer billing data, invoices, team membership, and
credits remain protected by customer-session authentication and owner-scoped
queries.

## Synthetic verification

Billing tests use the autouse temporary database fixture, synthetic accounts,
a loopback SMTP sink and signed local payloads. Migration/restore/rollback coverage uses only
temporary synthetic databases and includes migration to revision 10.
