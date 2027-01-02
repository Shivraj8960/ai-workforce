# Synthetic payment integration verification

A record of the payment work in December 2026. Later changes are in the
[changelog](../CHANGELOG.md).

## Scope

Revision 12 was the only new migration of this work. All database exercises use
disposable synthetic files; no customer database or production configuration
is accessed. Billing remains disabled by default and rejects live configuration.
No real provider requests, deployment, or automatic merge are part of this work.

## Verified isolated dependencies

- Playwright Chromium/headless-shell 1255 reused from the existing isolated
  release artifacts. The complete browser-tree digest matches
  `deploy/release.py`'s pinned SHA-256:
  `55c77d1b8892ab9927bb6bee8fd392767fc9cd6b158eb4cbb00db5683a6e7060`.
  Set `PLAYWRIGHT_BROWSERS_PATH` to that verified `.local-browsers` directory.
  Browser tests explicitly use `chromium_sandbox=True`.
- Restic `0.18.0-1+b4` downloaded using APT and extracted under
  `/tmp/opencode/restic`, without changing system packages. The archive digest
  matches the configured repository's package metadata:
  `4888fb20b272a28b84ac39171b7d7f0d9a58c2aeae51ec28e54684648d66e12c`.
  Add its `usr/bin` directory to the isolated test `PATH`.

## Review and fixes

- Equal-sized partial refunds now have distinct synthetic provider IDs for
  different idempotency keys; retries retain the same ID.
- Recovery of an initially failed invoice activates an incomplete subscription
  and completes its checkout operation atomically with the credit grant.
- Replaying a recurring checkout before its initial paid invoice reports
  pending payment rather than success.
- Checkout-history expiry appends a terminal operation event instead of leaving
  the ledger pending.
- CI runs every frontend Node regression file, including billing controls.
- Documentation now accurately describes injected synthetic transports.

Verified-webhook normalization is separate from business authorization.
Customer mutations retain billing-manager checks and owner-scoped queries;
platform refund decisions recheck platform-admin status inside the transaction.
Provider-resource correlation, immutable intents, unique event references,
append-only ledger triggers, owner-safe foreign keys, integer money and
transactional credit transfers remain enforced. No signature verification,
sandbox, or live-configuration protections were relaxed.

## Regression coverage

The full backend suite includes real sandboxed Chromium browser-auth tests and
a real-browser payment test against the loopback API. It exercises checkout,
initial payment failure/recovery, subscription activation, customer refund
requests, separate administrator approval, provider-confirmed refund,
cancellation and reconciliation. Synthetic HTTPS connections fail the test.

Run all suites without exclusions:

```sh
cd backend
python -B -m pytest -q -rs
cd ..
python -B -m pytest -q -rs local_agent/tests
python -B -m pytest -q -rs deploy/tests
node --test frontend/*.test.mjs
```

Use an isolated environment with `PYTHON_DOTENV_DISABLED=1`, a disposable
`NEX_DATABASE_PATH`, disabled billing defaults, and the verified tool paths
above. `backend/verify_release_staging.py` additionally rehearses revision
11-to-12 migration, verified backups, restore integrity, recovery revocation,
disabled checkout, and graceful shutdown using loopback-only child processes.
The restic integration exercises encrypted repository backup, wrong-password
rejection, retention, verified recovery and refusal to overwrite destinations.
