# JARVIS Project Audit

Audit date: 2026-12-06

## Repository baseline

- Application root: `C:\Jarvis`. The separate untracked nested `Jarvis\` directory was inspected as a directory listing only; it is not used as the application source.
- Stack: React 18/TypeScript/Vite, Electron 28, FastAPI, SQLAlchemy async, SQLite, Gemini-only chat routing with the existing tool registry.
- Backend routes and tests, frontend pages/components, Electron main/preload, database models, provider adapters, and A3 documentation were inspected before this audit's implementation changes.

## Prior verification (baseline before this remediation)

- Phase 9 focused planner/tool regressions: **99 passed**. Separate read-only SauceDemo and Automation Exercise catalog smoke tests, Restful Booker synthetic booking-list/detail smoke tests, and a BlazeDemo flight-search smoke test completed against the public demos through JARVIS tools; results explicitly report `provider_verified: false`. The Internet dropdown was selected and value-checked through JARVIS's approved generic browser workflow. These results do not verify a booking mutation, checkout, payment, or other external mutation.
- Current full backend suite: **237 passed, 4 skipped**. Three Stripe sandbox cases require explicit opt-in; the Olostep live smoke test also requires explicit opt-in and credentials.
- Earlier focused worker/payment/webhook and mocked Google OAuth lifecycle tests: **70 passed**; current focused migration/security/authentication/private-network run: **41 passed**.
- Frontend TypeScript/Vite production build: passed; Vite reports the existing >500 kB main-chunk warning.
- Focused migration/security/authentication/private-network regressions: **41 passed**.
- Native Windows Electron E2E: **passed**, covering auth, approval/replay protections, workflow recovery, dashboard/payment/email/calendar states, private-network denial, PDF execution, backend/app restart, tray hide/restore, and reminder delivery while the main window was hidden. This verifies hidden-window lifecycle, not delivery of a native OS notification popup. Google and Stripe provider mutations remain mocked/blocked; no live credentials were used.
- NSIS install, two launches, data persistence, and uninstall passed in an isolated directory/profile on this host. This was not a clean Windows VM; the package does not bundle Python/backend dependencies, so the repository venv was supplied explicitly.
- Earlier Windows NSIS package validation passed at `dist-electron-phase-nextplus1/JARVIS Setup 1.0.0.exe`.
- Stripe provider gate was explicitly opted in and skipped because no `STRIPE_SECRET_KEY=sk_test_...` was configured. Stripe webhook secret and all three Google OAuth settings were absent. No live provider operation was made.
- Python compileall, Electron main/preload Node syntax checks, and `git diff --check`: passed.

## Remediation implementation and validation — 2026-12-06

- **Stripe webhook authentication:** moved only `/api/finance/webhooks/stripe` to a separate router without session authentication. Its existing timestamped HMAC verification, 5-minute tolerance, test-mode restriction, transaction binding, and event-ID idempotency remain mandatory. Anonymous valid/invalid/missing/expired/malformed/duplicate and unsigned-payment-state regressions pass.
- **Olostep test safety:** ordinary tests now start with Olostep disabled and no configured key; tests requiring the provider pass synthetic keys and mocked HTTP responses. The suite blocks non-local socket connections. The separate live smoke requires `JARVIS_RUN_OLOSTEP_INTEGRATION=1` and is marked as a live-provider test. Remediation validation excluded it; no provider request was made.
- **Google OAuth state:** state is stored as a SHA-256 digest in SQLite, bound to the initiating user, expires after ten minutes, and is atomically consumed once. Expired entries are cleaned during authorize/callback handling. Mocked tests cover persistence across request/session boundaries, expiration, replay, owner mismatch, and simultaneous states.
- **PDF workflow:** bounded uploads are stored under the backend-managed document directory without using client paths. Extraction returns selectable text, AcroForm field types/options, and deterministic exact-label suggestions that require user confirmation. Fill rejects missing required fields, unknown fields, unsupported field types, and invalid date formats; Level 5 approval remains required. A separate generated PDF is reopened and checked, with a download URL for review. External filing remains blocked and reports no provider verification.
- **Retention/deletion:** added policy and read-only preview endpoints plus an exact-count/cutoff-bound Level 5 purge. Purge removes old conversations/messages, completed research runs/sources, read/completed notifications and deliveries, and expired managed PDFs; it preserves provider usage, audit/payment records, and workflow recovery history. There is no automatic bulk purge. Individual conversation deletion now removes messages and detaches research runs; memory deletion is permanent.
- **Research contradiction checks:** persistence now records provider publication dates and retrieval timestamps. A deterministic analyzer compares explicit label/value lines, normalizes common quantities/dates/text, flags conflicting source values, reports ambiguous dates and missing structured evidence, assigns low confidence to heuristic claims, and does not count identical excerpts as independent sources. It deliberately does not infer unlabelled claims.
- **OCR/filing assessment:** no local OCR package or Tesseract executable is installed, so OCR was not added or claimed. No authenticated filing provider exists; the submission route remains approval-gated and explicitly blocked rather than simulating success.
- **Validation:** backend suite: **250 passed, 4 skipped**. The Olostep smoke and three Stripe provider cases were skipped without their provider-specific opt-ins. Frontend `npm run build`: **passed**, with the existing main-chunk warning (509.65 kB). The backend test network guard remained enabled; no real provider call was made.
- **Dependency/migration impact:** no dependency changes. SQLite receives additive columns for document output/provenance and source publication date through the existing migration helper; the OAuth state table is created through existing SQLAlchemy `create_all`.
- **Historical incident disclosure:** the prior audit session summary records two likely Olostep searches from an unsafe credential-dependent test; their usage was not captured. This remediation made no further Olostep calls and did not query provider credits.

### Gemini provider integration — follow-up

- **Implementation:** chat now uses the official `google-genai` SDK and GenerateContent API through the existing provider/router, SSE chat endpoint, and central tool registry. `gemini-3.5-flash-lite` is primary and `gemini-3.8-flash` is fallback; complex requests deterministically select the configured fallback. OpenAI and Ollama are not automatic chat fallbacks. Existing Ollama setup controls/configuration remain for compatibility.
- **Safety and behavior:** API keys are loaded as backend `SecretStr` configuration and are not returned by settings endpoints. Provider calls have a configured timeout, SDK transport retries are disabled, and only bounded transient retries/fallback are allowed by the router. Tool arguments are schema-validated before existing registry execution. Failed partial streams emit a reset event before fallback content. The explicit authenticated settings test performs one small live request only when a user invokes it.
- **Evidence:** mocked tests cover GenerateContent and stream conversion, all registered function schemas, usage parsing, missing credentials, timeout/provider errors, quota/rate-limit classification, malformed responses, fallback, settings secrecy, authenticated connection-test routing, and chat/tool streaming. Full backend validation after this follow-up: **264 passed, 4 skipped**. Frontend TypeScript/Vite production build passed with the existing chunk-size warning.
- **Verification boundary:** no Gemini request was made during this implementation or validation. Gemini is implemented and mock-tested, but not verified with a real provider. Usage/latency/fallback counters are in-memory diagnostics only, not persistent billing data.

## Verified architecture and functionality

- Electron starts/supervises the local backend; renderer API calls are same-origin. Preload exposes a constrained IPC API.
- Local single-user authentication uses Argon2id password hashes and revocable, expiring HttpOnly sessions. Consequential actions use exact-parameter, owner-bound, expiring, single-use approvals.
- Chat, conversations, memory, voice foundations, local tools, and system metrics are implemented. Gemini is the only AI provider used for chat; live Gemini access remains unverified.
- Persistent workflows store runs, action checkpoints, attempts, idempotency keys, approval references, and recovery history. Safe read-only actions may retry recognized transient failures. Uncertain consequential actions require review. Pause takes effect after the current action is checkpointed; resume queues the run for the in-process scheduler.
- Google OAuth/Gmail/Calendar routes and encrypted credential persistence exist; callback, refresh, draft, and calendar mutations have mocked tests. Live authorization and provider confirmation remain unverified.
- Stripe Checkout and verification reject live keys. Approved Checkout persists its owner-bound record/reservation before the provider call, uses a stable approval-derived idempotency key, and atomically counts cumulative reservations; outstanding reservations span day boundaries. Unknown outcomes are visible and preserve reservations. The in-process background worker discovers due jobs, retrieves known sessions from Stripe before making a state decision, retries unknown creation only with the exact request/key inside 23 hours, and uses persisted conditional leases with expiry recovery. Backoff and maximum attempts are bounded; exhausted jobs remain held for manual review. Owner-scoped job status and evidence are exposed in the dashboard/API. Signed test-mode webhooks validate exact session details and event IDs prevent replay. Provider test-mode integration remains blocked without credentials.
- Settings now displays Gemini and Google connection/configuration and Stripe test/live-key status. Gemini status excludes API credentials; the explicit connection test is authenticated. A restricted Electron OAuth window allows only the configured local app origin and Google Accounts. Neither Gemini nor the OAuth window has completed a credential-backed authorization in this environment.
- PDF extraction and local form preparation are implemented and tested. Browser SSRF checks have local regression tests. No external filing or booking provider is verified.
- Dashboard now loads persisted active workflow runs, exposes exact-parameter approval review with approve/reject actions, and provides owner-scoped payment status/reconciliation history.
- The existing workflow scheduler now supports bounded daily, weekly, monthly, and interval recurrence with IANA time zones, DST-aware wall-time handling, end dates, occurrence limits, and coalesced missed-occurrence recovery. Persistent delivery rows track channel attempts, leases, failures, retries, and history; reminder, notification, delivery, and preference reads/actions are owner-scoped.
- In-app delivery is persistent. Optional Electron tray operation preserves the process and scheduler while the window is hidden; graceful quit stops the backend. Electron desktop delivery is permission-gated and covered by mocked/retry tests, but native OS popup delivery was not verified. Nothing fires after the entire app process exits; missed occurrences are recovered on the next start.
- Gmail reminder email requires an enabled preference, a connected account with granted `gmail.send` scope, and exact-parameter one-time approval. Mocked Gmail flows and failure/uncertain-outcome handling are tested; no live Gmail send was performed. Ambiguous sends are not automatically retried.
- The Phase 9 planner security increment adds owner-scoped plans, validated acyclic dependencies, dependency ordering, and exact-parameter approval resumption. Browser workflow verification distinguishes page assertions from provider verification.
- The `saucedemo_catalog`, `automationexercise_search`, `restfulbooker_lookup`, and `blazedemo_search` tools are registered in the existing tool registry and only perform read operations. SauceDemo requires backend-only `SAUCEDEMO_USERNAME`/`SAUCEDEMO_PASSWORD`; those credentials are not tool parameters or audit fields. Automation Exercise uses a bounded public GET. Restful Booker reads synthetic booking IDs/details. BlazeDemo validates origin/destination against the site's public form before submitting its read-only flight-search POST; it never clicks a flight-selection button. Returned page/API data is labeled untrusted. Cart, checkout, booking mutations, and flight reservations are not implemented.
- The five explicitly authorized demo surfaces were inspected without order, booking, account, or cart mutations: SauceDemo inventory/sort; Automation Exercise product search; Restful Booker synthetic booking-list/detail GET routes; BlazeDemo public origin/destination and flight-search results; and The Internet's login, dropdown, alerts, and upload pages. Only the first four have JARVIS-specific read-only adapters so far.
- Generic browser navigation/workflow endpoints now reject targets outside the five authorized HTTPS demo domains and block cross-domain page requests. The Internet's dropdown works with approval and a value assertion; alert handling and file uploads are not implemented.

## Internal implementation checklist based on current code

- [x] Re-run backend, frontend, and native Electron E2E baselines.
- [x] Add safe workflow pause/resume, boundary semantics, owner checks, restart handling, and legacy SQLite migration coverage.
- [x] Wire active persisted workflow runs into the dashboard task panel and verify in the native Electron journey.
- [x] Add provider configuration/connection status controls and a restricted Electron OAuth window.
- [x] Reconcile README, add architecture documentation, and rerun the full native E2E runner and Windows NSIS package.
- [x] Reject live Stripe credentials in Checkout and payment verification.
- [x] Enforce cumulative SQLite spending reservations with concurrency, prior-day outstanding-session, and expiry-release regression tests.
- [x] Implement signed, timestamp-limited, test-mode-only Stripe webhook handling with exact payment binding and event replay prevention.
- [x] Persist uncertain Checkout outcomes and reservations; add owner-scoped background discovery, persisted leases, expired-lease recovery, bounded retries/exhaustion, evidence/job visibility, provider-first decisions, and webhook/Checkout race tests.
- [ ] Configure Google development OAuth and verify account authorization, Gmail and Calendar operations, expiry, revocation, and reconnection.
- [ ] Configure Stripe test mode and verify checkout success, failure, expiry, webhooks, and replay cases against Stripe.
- [ ] Implement provider-confirmed booking/refund monitoring and authenticated external filing if those integrations are required for A3.
- [x] Add read-only, bounded SauceDemo and Automation Exercise product searches, Restful Booker synthetic lookups, and BlazeDemo flight search to the existing planner/tool registry, with mocked regressions and separate public-demo smoke tests.
- [x] Restrict generic browser endpoints to the explicitly authorized demo hosts and verify selected dropdown values through the existing approval workflow.
- [ ] Implement explicit-approval cart/checkout and result verification for the shopping demos; implement authorized Restful Booker and BlazeDemo mutations only behind exact approval. No remote mutation has been performed.
- [x] Add persistent reminder delivery, owner-scoped inbox/history/actions, legacy SQLite migration, and mocked scheduler/API regressions.
- [x] Add bounded recurrence and timezone/DST handling, missed-reminder recovery, persistent channel attempts/retries/preferences, approval-gated Gmail reminder delivery, and optional tray-hidden scheduler operation.
- [ ] Verify native operating-system notification popup delivery and live Gmail send with an authorized test account. Delivery while the entire application process is closed is not supported.
- [ ] Add distributed worker supervision and verify reconciliation against Stripe test mode; no exactly-once external side-effect guarantee exists. Unknown Checkout outcomes older than the safe 23-hour retry window and exhausted jobs require manual provider review.
- [ ] Prepare a test-account/synthetic-data demo, pitch material, and a short recording; none are currently verified deliverables.
- [ ] Validate installation/uninstallation and Ollama unavailable-model behavior from a clean Windows install; the installer does not bundle Python or backend dependencies and is unsigned.

## Security-review result and limits

The read-only security review found three Stripe issues: live-key acceptance (MEDIUM), non-cumulative spending limits (MEDIUM), and missing webhook verification (LOW). All three now have local code fixes and regression tests. No new authentication, approval ownership/replay, or SSRF bypass was identified. This is not a production penetration test or provider test.

Residual risks include absent live provider credentials, no production penetration test, no live external HTTPS browser-proxy test, generated-PDF-only adversarial coverage, and in-process rather than distributed scheduling. Unknown Checkout outcomes retain their reservation; records older than the safe retry window require manual provider investigation.

## Completion assessment

For a transparent internal estimate, this audit uses a 100-point, evidence-weighted model: local assistant/platform 12 (9 earned); security and permissions 12 (8); workflow reliability 14 (11); Google 12 (4.5); finance/payments 10 (7); refund/booking/browser 10 (3); documents/forms 8 (5); proactive/dashboard 8 (5); Electron/Windows release 8 (7); tests/documentation/demo readiness 6 (5.75). Total: **65.25/100 (about 65/100)**. Locally mocked integration coverage earns partial credit only; provider-verified or production claims require actual provider evidence. This is an internal estimate, not the Homingo evaluator's official scoring rubric. Neither 90% nor 100% is verified.
