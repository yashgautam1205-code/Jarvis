# JARVIS Single-User Desktop Mode Report

**Validation date:** 2026-12-07  
**Scope:** Continue Copilot's in-progress login removal and validate the native desktop flow. No architecture replacement, commit, or push was performed.

## Assessment and outcome

Copilot had removed the login gate and account controls, added a per-run Electron desktop credential, and changed protected routes to resolve the stable `local-user` owner. The original account model already used the ID `local-user`; startup now creates that row only when absent, so the transition does not rewrite owner IDs or reassign existing records. Approval ownership and the existing approval checks remain in place.

The main incomplete integration was in the native E2E harness. Its API and PDF requests used Vite's same-origin proxy, which cannot receive Electron's main-process credential injection. After aligning those requests with the direct backend URL, the native journey found that CORS did not expose the `X-Approval-ID` header required by approval workflows. CORS now exposes only that response header to configured renderer origins. The restart checkpoint also now returns to the dashboard before checking dashboard readiness.

## Completed work

- Removed the login/setup gate and account UI. Electron opens directly to the dashboard.
- Retained the stable local owner identity. Legacy session rows remain in the database but no longer authorize API calls.
- Kept the desktop credential in Electron's main process. The preload exposes the backend port, not the credential; trusted renderer HTTP and WebSocket requests receive the credential through Electron's request hook.
- Protected private API and voice routes with the desktop credential and owner lookup. HTTP mutations require an allowed origin. The wake-word WebSocket checks both origin and credential.
- Kept the Stripe webhook signature verification and the Google callback's expiring, single-use, owner-bound OAuth state.
- Kept approval ownership, expiry, exact-parameter binding, and one-time consumption checks.
- Exposed `X-Approval-ID` through CORS so the renderer can continue its approval review flow over the direct backend connection.
- Updated the E2E API and PDF download helpers to use the trusted backend endpoint, and strengthened post-restart health and persisted-workflow checks.
- Preserved the pre-existing untracked `pytest-phase-*` fixture directories and their PDFs. No `.env` file or credentials were changed.

## Validation results

| Check | Result |
| --- | --- |
| Focused auth, migration, and mocked Google OAuth tests | 23 passed |
| Full backend suite, final run | 261 passed, 4 skipped |
| Frontend production build (`npm.cmd run build:frontend`) | Passed; Vite reports the existing 569 kB main chunk warning |
| Native Electron E2E (`backend/scripts/run_e2e.py --skip-backend-suite`) | **Passed** outside the restricted process sandbox |
| Native E2E coverage | Direct dashboard launch; approvals and replay; Gmail/Calendar approval gates; PDF approval, fill, and download; payment reconciliation UI; private-network denial; workflow recovery; backend restart; tray/reminder flow; Electron restart; backend health and persisted workflow after Electron restart; CDP/process-tree shutdown checks |
| `git diff --check` | Passed; no whitespace errors |
| Electron main/preload JavaScript syntax checks | Passed |

The default sandboxed Electron attempt failed before renderer readiness: Chromium's GPU child exited with Windows status `0xC0000135`, followed by Electron renderer exit code `49`. Running the native E2E outside that process sandbox allowed Chromium to start and the complete journey to pass. This is an environment limitation observed during validation, not a backend-only test pass.

One Electron process, PID `30668`, was already present after validation. It points to this repository's Electron binary, has no window title, and ports 3000/8000 were not listening. Its recorded start time predates this validation; Windows process metadata access was denied, so its parent and command line could not be confirmed. It was left running to avoid terminating a potentially unrelated user process. The processes created by the successful E2E each exited, and their CDP ports closed.

## Provider and packaging status

The E2E harness explicitly supplied empty Stripe and Google credentials. No live Stripe, Gmail, Calendar, or OAuth provider interaction was performed. Provider verification remains unclaimed. Live verification needs:

- Stripe test secret and webhook signing secret, plus Stripe CLI forwarding to the local webhook endpoint.
- Google OAuth client ID and client secret, a stable token encryption key, Gmail and Calendar APIs enabled, the test account registered on the OAuth consent screen, and the exact local callback URI registered.

The existing integration guide contains setup steps. Windows NSIS packaging and installation were not rerun in this continuation, and no clean-install or uninstall verification is claimed. The previously recorded packaging result is not substituted for a current install test.

## A3 status and remaining limitations

The updated [A3 requirements matrix](docs/A3_REQUIREMENTS_MATRIX.md) marks single-user desktop trust as locally implemented and tested. Approval, route protection, desktop startup, backend restart recovery, and renderer restart have local test evidence. Live provider verification, clean Windows installation, external penetration testing, and same-OS-user malware resistance remain unverified. Local processes running as the same OS account remain within the desktop trust boundary.

**Evidence-weighted project estimate: 64/100**, up from the previously recorded 63/100. The small increase reflects the full backend pass and genuine native Electron journey. Provider and clean-install evidence remain outstanding.

## Files changed

**Existing Copilot work retained:**

- Backend: `backend/app/security/auth.py` (removed), `backend/app/security/desktop_access.py` (added), `backend/app/core/config.py`, `backend/app/core/database.py`, `backend/app/main.py`, `backend/app/api/browser.py`, `backend/app/api/chief_of_staff.py`, `backend/app/api/google.py`, `backend/app/api/health.py`, `backend/app/api/voice.py`, `backend/scripts/run_e2e.py`, `backend/tests/conftest.py`, `backend/tests/test_auth.py`.
- Electron: `desktop/main/backend-manager.js`, `desktop/main/index.js`, `desktop/preload/index.js`.
- Frontend: `frontend/src/App.tsx`, `frontend/src/components/AuthGate.tsx` (removed), `frontend/src/components/TopBar.tsx`, `frontend/src/services/apiBase.ts`, `frontend/src/styles/globals.css`, `frontend/src/vite-env.d.ts`.
- Documentation: `README.md`, `docs/A3_REQUIREMENTS_MATRIX.md`, `docs/ARCHITECTURE.md`, `docs/INTEGRATION_TESTING.md`.

**Changes in this continuation:**

- `backend/app/main.py`: expose the approval ID response header to configured CORS origins.
- `backend/scripts/run_e2e.py`: route E2E API/PDF requests through Electron's trusted backend path and verify dashboard/backend recovery after restarts.
- `JARVIS_SINGLE_USER_DESKTOP_REPORT.md`: this report.

No staged changes or commits were created. The pre-existing untracked `pytest-phase-*` files remain untouched.
