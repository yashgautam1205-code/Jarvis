# External Integration Testing

Local tests use mocked HTTP responses where provider credentials are unavailable. A mocked response validates request/response handling only; it is not evidence that Google, Stripe, a booking provider, or a filing service was tested.

## Single-user desktop access

JARVIS opens directly into the dashboard; there is no login or registration
flow and the renderer does not request `/api/auth/status`. Electron binds its
managed backend to `127.0.0.1`, creates a fresh 256-bit access credential per
run, and injects it only into requests from the trusted main renderer. The
credential is not exposed to frontend JavaScript or saved in an environment
file. The backend health endpoint requires this credential. External-backend
E2E mode supplies the same generated credential to the test backend and
Electron. Protected endpoints also reject untrusted origins; Stripe webhooks
continue to rely on signature verification, and the Google OAuth callback
requires its existing one-use, owner-bound state.

The persistent owner identity remains `local-user`. Existing user rows,
sessions, and owner-bound application data are retained; legacy sessions no
longer authorize requests. This mode is intended for the Windows desktop
application, not as a general network-facing API server.

## Google Gemini

Gemini is the only AI provider used by chat. Configure `GEMINI_API_KEY` in a
backend-loaded environment file, keep it out of frontend settings and source
control, and restart the backend after changes. `GEMINI_ENABLED` defaults to
`true`; the default primary and fallback models are `gemini-3.5-flash-lite` and
`gemini-3.8-flash`. Legacy Ollama/OpenAI configuration is retained but is not
used for chat routing.

The authenticated **Settings → Test connection** action makes one minimal
Gemini request; use it only when you explicitly want to verify live access.
Ordinary tests mock the Google SDK and the test harness blocks non-local
network access. Gemini connection status and usage counters are process-local
diagnostics, not persisted billing records or a credit balance. The current
implementation has not been verified against a real Gemini account.

## Google OAuth and Workspace

1. In Google Cloud Console, create a development project, enable the Gmail API and Google Calendar API, configure the OAuth consent screen, and add the dedicated development account as a test user. Create an OAuth client that supports the local redirect flow.
2. Register the exact redirect URI for the app being tested: `http://127.0.0.1:8000/api/integrations/google/callback` by default. A mismatch is reported by Google as `redirect_uri_mismatch`.
3. Configure `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `GOOGLE_TOKEN_ENCRYPTION_KEY` in the backend environment. Never add credentials to the repository or logs. The settings endpoint lists missing variables: `GET /api/integrations/google/status`.
4. Generate a Fernet key locally with:
   `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
5. Start JARVIS and connect Google from Settings. The Electron OAuth window opens the local authorize route with the desktop credential; the callback is validated using its one-use state. Confirm the consent screen lists these scopes: `openid`, `email`, `gmail.readonly`, `gmail.compose`, `gmail.send`, and `calendar`. The Calendar scope grants calendar read/write access. Google may require app verification before external users can authorize sensitive scopes; keep the test app restricted to registered test users.
6. Verify token lifecycle. Access tokens refresh automatically when expired or within 30 seconds of expiry; if Google returns `invalid_grant`, Settings reports that reconnection is required. A rotated refresh token is encrypted and saved. Disconnect from Settings, verify `/api/integrations/google/status` reports `disconnected`, then reconnect. If remote revocation fails, local access is disabled and the status is `revocation_pending`; retry disconnect after fixing connectivity.
7. For each operation, record only a provider-issued identifier and the test result:
   - Gmail read/search and full-message detail
   - Gmail draft after approving the exact draft parameters
   - Gmail send after approving the exact recipient, subject, and body
   - Calendar free/busy and event read
   - Approved Calendar create, reschedule, and cancellation

An approval ID is single-use and bound to the exact action and parameters. If a request changes after approval, create and approve a new request. An HTTP success response alone is not evidence of an external mutation: retrieve the message/event from Google and verify the returned provider ID.

`backend/tests/integration/test_google_oauth.py` uses mocked Google endpoints. It verifies callback state, encrypted token storage, requested scopes, refresh/rotation, revoked-token diagnostics, and revocation retry; it does not authorize a real account. OAuth state is stored as a hash in SQLite, expires after ten minutes, is single-use, and is bound to the local owner. A callback after a backend restart uses the persisted state. Keep the local Fernet key stable while encrypted credentials exist. Changing it makes previously saved credentials unreadable and requires reconnecting Google.

## Olostep test safety

Ordinary tests use `pytest-httpx` mocks for every Olostep request. Missing-key
tests explicitly clear the test settings and assert that no request is sent.
The test suite blocks non-local socket connections, so accidental live
provider access fails before connecting. The separate smoke test is skipped
unless `JARVIS_RUN_OLOSTEP_INTEGRATION=1` is set; it also requires a configured
backend key and `OLOSTEP_ENABLED=true`. Do not set that variable for ordinary
test runs. No Olostep integration test is evidence of real-provider success
unless it was explicitly opted into and a real response was recorded.

## PDF handling and data retention

`POST /api/documents/extract` accepts a bounded PDF upload, stores the original
under the backend's managed document directory, extracts selectable text and
AcroForm fields, and returns deterministic exact-label mapping suggestions for
user confirmation. Scanned PDFs are identified as lacking selectable text;
local OCR is not installed or claimed. `POST /api/documents/{id}/fill` rejects
unknown/unsupported fields and missing required values, requires the existing
Level 5 approval, creates a separate output without overwriting the original,
and reopens the result to verify submitted field values. Review/download the
result at the returned `download_url`. External filing remains blocked because
no authenticated filing provider is configured.

`GET /api/data-retention/policy` describes current retention and preserved
records. `POST /api/data-retention/preview` is read-only. Purging eligible
conversations (365 days), completed research runs (90 days), read/completed
notifications (90 days), and documents (365 days) requires a Level 5 approval
bound to the exact counts and cutoffs. There is no automatic deletion.
Provider-usage records, payment records, audit logs, and workflow recovery
history are retained. User-managed memory and individual conversations also
have authenticated deletion endpoints.

## Stripe test mode

The backend accepts `sk_test_...` keys only for Checkout creation and
verification. Live keys are rejected. Cumulative daily spending is atomically
reserved for approved Checkout amounts, counting paid-today amounts and every
outstanding session (including sessions created on prior days). Confirmed
expiry/payment failure releases the reservation; uncertain outcomes retain it.

1. Use only a Stripe `sk_test_...` key; never put it in source control or expose it in logs. Live `sk_live_...` keys are rejected.
2. Set `STRIPE_SECRET_KEY` in the backend environment. To receive actual test-mode webhooks locally, install and authenticate Stripe CLI with the development Stripe account, then run `stripe listen --forward-to http://127.0.0.1:8000/api/finance/webhooks/stripe`. Copy the listener's `whsec_...` value to `STRIPE_WEBHOOK_SECRET` and restart JARVIS. Do not use Stripe CLI live forwarding.
3. Configure the spending threshold and currency in JARVIS permissions.
4. Create an exact-bound Level 4 approval for the Checkout amount, currency, description, and return URLs.
5. Create a Checkout session and confirm its provider session ID and HTTPS Checkout URL are recorded. JARVIS persists the owner-bound payment record and spending reservation before contacting Stripe. A created session is not a completed payment.
6. Complete the session using Stripe test payment details and required authentication.
7. Retrieve the session through Stripe and verify session ID, amount, currency, and `payment_status` before accepting a paid state.
8. Confirm a completion/expiry/failure event reaches the local endpoint. For actual-checkout verification, use the JARVIS-created Checkout session; generic CLI fixture events usually do not carry that payment's approval metadata and cannot prove it was reconciled. Inspect the payment's status history and confirm an event with source `webhook` is present.
9. The local regression suite covers invalid/stale signatures, live-mode event rejection, exact session binding, and duplicate event replay. Those signed fixtures are not a substitute for Stripe-delivered events.

Never use live keys, bypass Checkout authentication, collect card details, or store OTP/PIN values. Locally mocked Stripe tests do not count as Stripe test-mode verification. The API accepts only `livemode: false` webhook events, verifies Stripe's timestamped HMAC signature with a 5-minute tolerance, and persists event IDs for replay prevention.

### Checkout reconciliation and reservations

- Inspect owner-scoped payment records in the dashboard's **Payments** panel or `GET /api/finance/payments`. `GET /api/finance/reconciliation/jobs` reports pending, exhausted, and manual-review jobs for the signed-in owner.
- A timeout, server error, malformed provider response, closed browser, or delayed webhook is not treated as payment success or confirmed failure. The record remains `outcome_unknown` and the reservation stays active.
- The in-process background worker discovers pending and uncertain jobs, and also polls known open Checkout sessions for eventual payment/expiry. It uses persisted 60-second leases, so another local worker cannot claim an active job and an expired lease can be recovered after a process crash/restart.
- For an unknown request with no session ID, a worker or user-triggered reconciliation can re-submit only the exact persisted Checkout parameters with the original approval-derived `Idempotency-Key`. This is allowed for less than 23 hours from record creation. Once that safety window has elapsed, JARVIS does not send another create request; it leaves the reservation held for manual Stripe-dashboard investigation.
- If a session ID is known, reconciliation retrieves the session from Stripe and verifies its ID, approval/client reference, metadata, amount, and currency. Transient outcomes use bounded backoff (15 seconds, 1 minute, 5 minutes, 15 minutes, 30 minutes, then at most hourly) and stop after `STRIPE_RECONCILIATION_MAX_ATTEMPTS` (default 8). Exhausted jobs are visible for manual review; the reservation stays held.
- A confirmed paid session retains the reservation. A confirmed unpaid expired session or signed asynchronous-payment-failure event releases it. An open/unpaid Checkout, ordinary card decline, provider error, mismatch, or unresolved state does not release the reservation. An abandoned open session remains reserved until Stripe confirms expiry.
- Webhook delivery may arrive before the Checkout response or after a manual status check. Signed events are correlated to a still-pending record by exact approval reference and transaction details; a late failure/expiry event cannot downgrade a previously confirmed paid state.
- Reconciliation events retain timestamps, previous/current statuses, provider references, reservation state, evidence, and outcome. No retry path creates a new approval or idempotency key, and no local timeout alone releases budget.

The reconciliation tests use mocked HTTP responses and locally signed webhook bodies. They cover timeout recovery, duplicate submission, worker restart after lease expiry, competing workers, extended Stripe outage, retry exhaustion, delayed/duplicate webhooks, provider-confirmed success/expiry, mismatched details, owner isolation, and the 23-hour retry cutoff; these are not provider verification.

The Stripe test-mode suite is opt-in and creates real test-mode Checkout sessions. In PowerShell set `JARVIS_RUN_STRIPE_INTEGRATION=1` and `STRIPE_SECRET_KEY` to an `sk_test_...` value, then run `\.venv\Scripts\python.exe -m pytest -q tests/integration/test_stripe_test_mode.py` from `backend`. If opt-in or the test key is missing, pytest reports the exact missing requirement and skips the provider cases. Do not pass a live key. This suite does not fabricate provider success; it requires actual Stripe API responses and a browser-driven test Checkout.

## Playwright and browser workflows

Install Chromium once:

`python -m playwright install chromium`

Check `/api/browser/status` before running `/api/browser/workflow`. Browser navigation/workflows are restricted to the five authorized HTTPS demo domains: SauceDemo, Automation Exercise, Restful Booker, BlazeDemo, and The Internet. Targets must also resolve to public IP addresses; private, loopback, and cross-domain page requests are blocked. Interactions require exact-parameter approval. Do not attempt to bypass OTP, CAPTCHA, access controls, or payment authentication.

Use explicit selectors, validate form values, capture the site confirmation, and verify final records at the site/provider. The `expect_selected` action checks a select element's actual value. Do not mark a booking, submission, or other website mutation complete based only on a click or page transition. Alert handling and file upload actions are not implemented.

### Authorized demo catalog searches

The `saucedemo_catalog` read-only tool is restricted to the public SauceDemo site. Configure `SAUCEDEMO_USERNAME` and `SAUCEDEMO_PASSWORD` in the backend environment to use it; values are loaded as backend-only secrets and are not tool parameters or audit fields. It searches product names, applies the site's verified sort options, and returns displayed names/prices as untrusted page data.

The `automationexercise_search` tool retrieves the public, server-rendered product-search page with a bounded GET request over the existing public-only HTTP transport. This avoids submitting any cart or account forms; returned names and prices remain untrusted page data. Both tools report `provider_verified: false`, and neither adds cart items nor places orders. Checkout/cart workflows are not yet implemented.

The `restfulbooker_lookup` tool uses only the public synthetic API's `GET /booking` and `GET /booking/{id}` endpoints. It does not create, modify, or cancel bookings. Returned records are untrusted demo data, and a read response is not evidence that a real-world reservation exists.

The `blazedemo_search` tool reads the public form's allowed origin/destination options and submits only the form's read-only `POST /reserve.php` flight search. It validates the returned route and flight rows; it never selects a flight or submits `purchase.php`. A search result is not a reservation or purchase confirmation.

## Local regression checks

From `backend`:

`.\.venv\Scripts\python.exe -m pytest -q`

Routine backend tests include mocked Google/Olostep calls and a non-local
network guard. Do not set `JARVIS_RUN_OLOSTEP_INTEGRATION=1` or
`JARVIS_RUN_STRIPE_INTEGRATION=1` for this command. The real-provider suites
are opt-in and are excluded from remediation validation.

From `frontend`:

`npm run build`

Record local mocked, provider-tested, and production-verified results separately in the A3 compliance report.

## Full-stack Windows E2E runner

From the repository root, run:

`.\backend\.venv\Scripts\python.exe .\backend\scripts\run_e2e.py`

By default this runs the complete backend pytest suite, starts FastAPI and Vite against a temporary SQLite database, launches the native Electron renderer with a temporary user-data directory, and drives the journey over Chromium's local CDP endpoint. It requires Windows, installed Chromium, Node/Electron, and unused loopback ports 3000 and 8000; CDP selects an available port dynamically. It never uses the repository's normal database and blanks Google/Stripe credentials in the test backend. `--skip-backend-suite` is for local E2E iteration only; it is not the complete validation command.

The backend tests use mocked Google APIs for OAuth callback/token refresh and Gmail draft/Calendar event mutations. The native renderer run verifies approval gates and does not invoke live Google. Stripe provider tests require both explicit `JARVIS_RUN_STRIPE_INTEGRATION=1` opt-in and an `sk_test_...` key; live `sk_live_...` values do not enable them. Never supply production keys to test runs.

## Current verification boundary

- Final Phase Next+1 validation (2026-12-06): backend 182 passed/3 skipped; native Electron E2E passed with backend health, renderer/auth readiness, IPC and workflow checks, restart/recovery, private-network denial, and process-tree shutdown. Frontend production build and NSIS package passed. An isolated NSIS install, two launches with persisted data, and uninstall passed on the current Windows host; this was not a clean VM and Python/backend dependencies were supplied from the repository venv.
- Premium dashboard validation (2026-12-07): full backend suite 264 passed/4 skipped; native Electron E2E passed after running Electron outside the restricted process sandbox (the sandboxed Chromium renderer exited with code 49/`0xC0000135`). The passing journey includes dashboard tabs/navigation, chat composition, 1280×720 overflow, approval/PDF/payment UI, IPC, backend/Electron restart, and process cleanup. Frontend production build and a new NSIS artifact passed. The latest installer was not installed in a clean Windows VM; no Stripe, Google, Gmail, Calendar, or Olostep provider call was made.
- Provider verification remains blocked: no Stripe test key/webhook secret or Google client ID, client secret, and token encryption key were configured. No provider interaction is claimed.

- Google OAuth callback, refresh-token expiry handling, encrypted credential persistence, and one-use OAuth state are locally tested against mocked endpoints; live account consent and provider requests were not verified.
- The final native renderer journey verified direct dashboard startup without a login screen, desktop access, approval lifecycle/replay, Gmail/Calendar approval gates, PDF form value verification, private-network denial, workflow pause/resume/cancel/recovery, payment reconciliation behavior with Stripe credentials absent, IPC allowlisting, renderer reload, and backend/Electron restart. Navigation is acknowledged only after the target route is observed; interrupted automation reports a visible failure status.
- Restart recovery automatically resumes safe read-only actions and skips completed checkpoints. Uncertain actions require evidence-backed manual resolution; consequential retries require a fresh approval. Scheduling/recovery remains in-process, not distributed.
- No live Google or Stripe test-mode credentials were available. No live Gmail/Calendar mutation, Stripe checkout, external booking, or form submission is claimed.
