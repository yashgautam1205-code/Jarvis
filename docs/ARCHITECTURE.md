# JARVIS Architecture

## Components and trust boundaries

```mermaid
flowchart LR
  User[User] --> UI[React renderer]
  UI -->|same-origin API and WebSocket| API[FastAPI backend]
  Electron[Electron main process] -->|starts and supervises| API
  UI -->|validated contextBridge IPC| Electron
  API --> DB[(SQLite)]
  API --> AI[Ollama local or optional OpenAI]
  API --> Tools[Bounded tool registry]
  Tools --> Local[Scoped local tools]
  Tools --> Browser[Playwright and public-network guard]
  API --> Google[Google OAuth, Gmail, Calendar]
  API --> Stripe[Stripe Checkout API]
  API --> PDF[Local PDF extraction and form preparation]
```

The renderer has no Node.js access. Electron IPC is exposed through
`desktop/preload/index.js`; privileged operations stay in the main process or
FastAPI. Browser navigation is routed through backend checks that reject private
and reserved destinations. Documents are processed locally. Google and Stripe
calls are external provider processing and require credentials.

## Agent and workflow execution

```mermaid
sequenceDiagram
  actor U as User
  participant R as React renderer
  participant A as FastAPI
  participant L as Selected LLM
  participant T as Tool registry
  participant D as SQLite
  U->>R: Natural-language request
  R->>A: Chat request
  A->>L: Bounded prompt and available tools
  L-->>A: Response or tool call
  A->>T: Validate and execute allowed tool
  T->>D: Persist execution/audit evidence
  A-->>R: Response and verified local/provider result
```

Chat tool calls use bounded execution. Persistent workflows and `AgentPlan`
records are separate APIs: workflow action definitions, runs, per-action
checkpoints, attempts, and recovery decisions persist in SQLite. Known safe
read-only actions may retry transient errors. Other actions require an
owner-bound approval; an uncertain result is quarantined rather than replayed.
Pause requests take effect between actions, allowing the active action to finish
and be checkpointed. Resume queues the run for the in-process scheduler.

## Approval flow

```mermaid
sequenceDiagram
  actor U as User
  participant UI as React renderer
  participant API as FastAPI
  participant DB as SQLite
  participant P as Provider or tool
  UI->>API: Request consequential action
  API->>DB: Store pending approval with user, category, action, exact parameters, expiry
  API-->>UI: Approval ID and visible action details
  U->>UI: Approve or reject
  UI->>API: Resolve approval
  API->>DB: Record decision
  UI->>API: Repeat exact action with approval ID
  API->>DB: Validate ownership, expiry, exact parameters; atomically consume approval
  API->>P: Execute authorized action
  P-->>API: Provider/tool response
  API->>DB: Persist evidence and audit result
  API-->>UI: Report only verified status
```

The server—not the model or renderer—enforces authorization. Approval records are
single-use, expire after 15 minutes, and bind to the authenticated local user,
action category/name, and canonicalized parameters.

## Authentication

Initial local setup creates one local account. Passwords are hashed with
Argon2id. Successful login issues a random `HttpOnly`, `SameSite=Lax` session
cookie; only a SHA-256 digest is stored in SQLite. Protected requests validate
the session, expiry, revocation state, and trusted origin for mutations.
Sessions are local to the JARVIS instance; this is not multi-tenant identity
management.

## Provider and document paths

- **Google:** the browser authorizes the configured OAuth client; the callback
  validates a one-use state value, exchanges the code server-side, encrypts
  credentials before persistence, and refreshes access tokens server-side.
  Gmail and Calendar endpoints call Google directly. Current automated provider
  tests use mocked responses; live account consent is not verified.
- **Stripe:** test-mode keys only are accepted. An approved request reserves
  cumulative daily spending atomically before creating a Checkout session;
  reservations include all outstanding sessions, even across day boundaries.
  The owner-bound payment record and exact Checkout request are persisted
  before the provider call. Ambiguous responses keep the reservation and are
  exposed in the dashboard and scanned by an in-process background worker.
  The worker uses persisted conditional leases, bounded exponential backoff,
  and a maximum attempt count; it can recover a dead worker after lease expiry.
  A retry reuses the exact approval-derived idempotency key only within a
  23-hour safety window; older unknown requests remain reserved for manual
  investigation.
  Known sessions are retrieved from Stripe and checked against provider
  session ID, approval reference/metadata, amount, and currency. A persisted
  lease prevents concurrent reconciliation across local workers, while
  append-only events record attempts, outcomes, evidence, and reservation
  transitions. Pending, exhausted, and manual-review jobs are visible in the
  dashboard and owner-scoped operations endpoint. The signed webhook receiver accepts
  test-mode events only, verifies timestamped HMAC signatures and exact session
  details, and persists event IDs against replay. Stripe provider behavior has
  not been verified. SQLite leases coordinate local API processes; no external
  worker service or distributed database deployment is configured.
- **Browser:** Playwright work is mediated by the backend public-network guard.
  A local Chromium launch and unit regressions are verified, but a real external
  booking or form submission is not.
- **PDF:** uploaded PDFs are size/type checked, extracted, and prepared locally.
  A filled output is verified by reading its fields. External form submission
  requires a provider integration that is not present.

## Database overview

SQLite stores conversations/messages, memories, settings, local users/sessions,
approval and audit records, connected-account credentials, workflows/runs/action
checkpoints/attempts/recovery events, plans/steps, finance and payment records,
payment spending reservations and reconciliation history, Stripe webhook event IDs, refunds, bookings,
reminders, daily briefings, and document metadata. Schema changes use the
startup migration helper in `backend/app/core/database.py`.

## Verified boundary and limitations

Backend, frontend, and native Electron E2E results are listed in
[`FINAL_A3_COMPLIANCE_REPORT.md`](./FINAL_A3_COMPLIANCE_REPORT.md). Live Google
and Stripe provider verification, production penetration testing, distributed
worker deployment, external booking, and external filing remain incomplete.
Checkout reconciliation runs in-process with persisted leases and bounded
retries; unknown session creation beyond the 23-hour idempotency window is held
for manual review. The Windows installer does not bundle Python or backend
dependencies.
