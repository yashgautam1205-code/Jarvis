# JARVIS A3 Implementation Roadmap

## Phase 1 - Audit and baseline
Status: COMPLETED / TESTED LOCALLY

- Inspect the current compliance report, requirements matrix, roadmap, and integration instructions before changing code.
- Preserve existing React, Electron, FastAPI, memory, and voice functionality.
- Run backend tests and the frontend production build.

## Phase 2 - Chief-of-Staff persistence and workflow execution
Status: IMPLEMENTED / TESTED LOCALLY; DISTRIBUTED EXECUTION REMAINS

- Persist workflows, workflow runs, approvals, finance/refunds/documents, bookings, reminders, and plans.
- Support schedules, dependencies, timeouts, pause/resume at action boundaries, cancellation, durable action checkpoints, execution attempts, safe restart recovery, and bounded backoff retries.
- Maintain live-data dashboard APIs and cards.
- Remaining: external process supervision and resilient distributed worker execution.
- Only a conservative read-only tool allowlist is automatically retried; uncertain/consequential actions are quarantined. Manual recovery records evidence and requires explicit non-execution confirmation and fresh approval before retry.

## Phase 3 - Google Workspace
Status: IMPLEMENTED / TESTED LOCALLY; LIVE PROVIDER VERIFICATION BLOCKED

- Implement OAuth authorization/callback, encrypted token storage, refresh, and disconnect/revocation handling.
- Request Gmail read/compose/send and Calendar scopes.
- Require exact-bound, single-use approvals for Gmail drafts/sends and Calendar mutations.
- Add provider connection/status controls; Electron authorization opens in a restricted window.
- Remaining: configure real development credentials and verify provider-confirmed reads, drafts, sends, scheduling, rescheduling, and cancellation with a user-owned test account.

## Phase 4 - Finance, refunds, and documents
Status: PARTIALLY IMPLEMENTED / TESTED LOCALLY; LIVE PROVIDER VERIFICATION BLOCKED

- Require Level 4 exact-bound approval for Stripe Checkout; reject live keys; verify exact provider session details; use an approval-derived idempotency key.
- Enforce atomic cumulative daily reservations across concurrent requests, count outstanding sessions across day boundaries, retain amounts on confirmed payment, and release only on confirmed failure/expiry.
- Verify signed, timestamp-bounded, test-mode-only Stripe webhook events, bind event details to the approved checkout, and prevent event replay.
- Track finance and refund records; require approval before refund follow-up drafts.
- Extract PDFs and prepare forms with Level 5 approval; do not claim external submission without an authenticated provider.
- Preserve the PDF AcroForm when filling; output values are verified by a local regression test.
- Persist owner-bound Checkout records and spending reservations before provider calls. User-visible reconciliation verifies known sessions with Stripe and retries unknown session creation only with the same exact request/key inside a 23-hour safety window. Durable history records provider references and reservation transitions; concurrency leases and early/delayed webhook races are tested.
- Remaining: verify Stripe Checkout and webhook behavior against test mode; manually investigate unknown sessions after the idempotency safety window; refund-status integration; supported filing provider and verified submission.

## Phase 5 - Browser and booking automation
Status: PARTIALLY IMPLEMENTED / TESTED LOCALLY; PROVIDER VERIFICATION BLOCKED

- Support bounded Playwright navigation and element workflows.
- Validate public destinations for navigation and routed browser requests.
- Require approval for booking cancellation and consequential actions.
- Remaining: provider-supported availability, booking, confirmation, and cancellation workflows verified against real services.

## Phase 6 - Security and reliability
Status: IMPLEMENTED / LOCALLY TESTED; PROVIDER AND PENETRATION VERIFICATION REMAIN

- Prevent caller-controlled confirmation bypass through direct tools API.
- Bind approval IDs to exact action/category/parameters and consume once.
- Block private browser destinations and unsafe routed requests.
- Require approval for Gmail drafts; reject email header injection and malformed recipients.
- Verify Stripe Checkout identity/amount/currency before marking paid.
- Add single-user local authentication, owner-bound approvals, 15-minute expiry, atomic one-use consumption, and DNS-pinned browser/network connections.
- Restrict Electron renderer IPC to allowlisted in-app navigation; validate trusted main-frame sender, acknowledge/status results, block external main-window navigation, and apply renderer CSP.
- Add a restricted Google OAuth child window that permits only Google Accounts and the trusted local app origin.
- Add owner-scoped payment history and dashboard reconciliation; preserve reservations on unknown outcomes, verify provider status before finalization/release, and prevent duplicate concurrent checks or paid-state downgrade.
- Add the in-process durable reconciliation worker: uncertain/open job discovery, persisted 60-second leases, expired-lease recovery, bounded backoff/max attempts, owner-scoped job visibility, and held reservations on exhaustion or unresolved provider state.
- Remaining: production penetration test, credential-backed OAuth/provider testing, HTTPS browser proxy testing against a real public service, manual resolution after the safe idempotency window, and distributed worker supervision.

## Phase 7 - Final A3 validation
Status: VALIDATION COMPLETE; 90% MILESTONE NOT MET

- Final backend suite: 182 passed, 3 skipped; focused worker, migration, payment/webhook, and mocked OAuth lifecycle tests: 70 passed.
- Final frontend TypeScript/Vite production build and Windows Electron NSIS package passed.
- Final native Electron E2E passed after diagnosing the inherited `ELECTRON_RUN_AS_NODE=1` environment and switching to dynamic CDP port discovery. The native run verified backend/renderer readiness, IPC and user journeys, restart/recovery, private-network denial, and clean process-tree shutdown.
- NSIS install, two launches, persistence, and uninstall passed in an isolated current-host install/profile. This was not a clean Windows VM; Python/backend dependencies are not bundled and were supplied from the repository venv.
- Stripe live-key rejection, cumulative/concurrent daily reservations, signed test-mode webhook verification, exact payment binding, timeout/lease recovery, bounded retries, maximum-attempt exhaustion, webhook races, reservation transitions, and duplicate event prevention pass local regression tests. Provider test mode remains blocked by missing credentials.
- Stripe gate skipped with the exact requirement `STRIPE_SECRET_KEY=sk_test_...`; `STRIPE_WEBHOOK_SECRET=whsec_...` and all three Google OAuth settings were absent. No live provider call or event occurred.
- The updated internal A3 rubric estimates 65.25/100 evidence-weighted completion. See the final report for calculation and workflow limits.
- Record provider-tested and production-verified results separately from local mocked tests.
- Runner command: `.\backend\.venv\Scripts\python.exe .\backend\scripts\run_e2e.py` (Windows; requires Chromium and free ports 3000/8000; CDP port is dynamic).
