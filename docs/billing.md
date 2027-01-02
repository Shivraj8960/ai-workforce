# Billing and team workspace

Billing is stored in the application's SQLite database at schema revision 27.
An existing database of an older revision is not migrated automatically at startup; use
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

`NEX_BILLING_PROVIDER` defaults to `disabled`. Paid checkout is unavailable
unless the explicit development-only mock settings are present:

- `NEX_ENV=development`
- `NEX_BILLING_PROVIDER=mock`
- `NEX_BILLING_ALLOW_MOCK=true`
- `NEX_BILLING_WEBHOOK_SECRET` set to at least 32 characters for the local
  signed mock provider
- `NEX_BILLING_SYNTHETIC_STRIPE_WEBHOOK_SECRET` and/or
  `NEX_BILLING_SYNTHETIC_RAZORPAY_WEBHOOK_SECRET` set to at least 32 characters
  before enabling each corresponding synthetic provider

When the API reports payment processing disabled, the customer billing page
keeps zero-price plan selection available but disables paid-plan actions and
labels them unavailable. This does not constitute a checkout or payment flow.

Mock checkout returns no external checkout URL and never charges money. In
development, customers may choose synthetic Stripe or Razorpay checkout; the
application routes those requests only through an in-process deterministic
transport. It constructs provider-shaped requests and fixed responses but
opens no socket, returns no hosted checkout URL, and cannot complete a payment
without a signed synthetic webhook. Recurring subscriptions remain incomplete
until an initial paid-invoice event is verified. Subscription cancellation and
refund requests likewise remain pending until a verified event confirms them.

Mock webhooks accept signed internal events. Synthetic Stripe and Razorpay
webhooks are verified against separate synthetic secrets before JSON parsing
and normalized to the same internal lifecycle. Event IDs and payload hashes
prevent replay and event-ID conflicts. Checkout IDs, amounts, currency,
subscription references, and refund amounts are matched against owner-scoped
server records; browser-supplied payment claims and prices are not accepted.

Billing uses the provider request adapters with an explicitly injected
in-process synthetic transport. Their default HTTPS transports are never used
by billing routes. Standalone HTTP-adapter tests inject mocked transports.
No real provider request or production credential was used.

Revision 10's `billing_synthetic_provider_intents` table stores only a request
digest and immutable `not_submitted` state. Revision 12 adds an owner-scoped,
append-only provider-operation event ledger with constrained transitions,
provider idempotency and payload digests, and foreign keys to checkout,
subscription, and refund records. Both tables enforce `network_attempts=0`;
neither stores credentials or request bodies. The additive migration does not
rewrite billing rows. Startup still rejects an existing database at another
revision; revision-11 databases require the separately approved offline
backup, migration, and recovery workflow. `NEX_BILLING_LIVE_ENABLED=true`
fails startup, and `NEX_BILLING_PROVIDER=stripe|razorpay` remains rejected.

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

Everybody except the owner can leave a team with the same call that removes a member:
`DELETE /billing/organization/members/{id}` with their own ID.

## Sharing inside a team

Every project, employee and file belongs to one customer. Membership alone shows nothing.
A customer shares single things under **Shared with team**, and teammates can look at them
and make their own copy. They can never change, run, approve or delete the original.

| Shared | Teammates see | Never shown |
| --- | --- | --- |
| Project | name, goal, the objective and status of its workflows, task titles with employee and status, accepted deliverables | plans, task descriptions and results, messages, approvals, attached files |
| Employee | name, role, goal, specialty, instructions | memory, history, provider and model settings |
| File | name, size, content | |

- `GET /team/shares` lists what the team shares and what the customer shares.
- `POST /team/shares` takes `kind` (`project`, `employee` or `file`) and `item_id` (the name
  of an employee). Sharing again returns the same share with HTTP 200. The limit is 500 for
  each customer.
- `GET /team/shares/{id}`, `GET /team/shares/{id}/files/{file_id}` and
  `POST /team/shares/{id}/copy` (`file_id` for a file) work for current teammates only.
  Everybody else gets HTTP 404.
- `DELETE /team/shares/{id}` ends a share. Only the person who shared can do it.

A copy belongs to the person who made it, counts against that person's limits and runs with
that person's keys, budget and approvals. It stays when the share ends. An employee's
instructions come from somebody else, so the page shows them before they can be copied.

`backend/team.py` is the only module that reads across customers for teammates. The database
ties a share to the membership of its owner and to the thing itself, so leaving the team or
deleting the thing ends the share at once, and returning does not bring it back. Nothing is
shared by a deactivated account.

## Notifications and pricing

Billing, subscription, refund, and team activity appears in the authenticated
in-app notification list. Only team invitations trigger email in this workspace.

The public `/pricing.html` page displays only active public plans from
`GET /billing/plans`. Customer billing data, invoices, team membership, and
credits remain protected by customer-session authentication and owner-scoped
queries.

## Synthetic verification

Billing tests use temporary databases, synthetic accounts, a loopback SMTP sink,
and signed local payloads. Migration, restore, integrity, and rollback coverage
uses temporary synthetic databases and includes migration to revision 27.
