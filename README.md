# J.A.R.V.I.S. — AI Desktop Assistant

A futuristic personal AI desktop assistant inspired by J.A.R.V.I.S. from Marvel's Iron Man. Features a stunning cinematic command center interface, natural AI conversations, voice interaction, Windows automation, persistent memory, and system monitoring.

![JARVIS](https://img.shields.io/badge/JARVIS-AI%20Assistant-00E5FF?style=for-the-badge&logo=robot&logoColor=white)
![Electron](https://img.shields.io/badge/Electron-Desktop-47848F?style=for-the-badge&logo=electron&logoColor=white)
![React](https://img.shields.io/badge/React-Frontend-61DAFB?style=for-the-badge&logo=react&logoColor=black)
![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?style=for-the-badge&logo=fastapi&logoColor=white)

---

## Features

### 🤖 AI Conversations
- Google Gemini is the only AI provider used for chat; configure a backend-only API key
- Primary `gemini-3.5-flash-lite` model with `gemini-3.8-flash` fallback
- Streaming responses and bounded function calling through the existing tool registry
- Conversation context and history
- Bounded tool-calling loop with safe confirmation checks
- Clear setup guidance when Gemini is disabled or its key is missing
- Legacy Ollama and OpenAI settings are retained for compatibility but are not used for chat

### 🔎 Live Web Search
- Keyless HTML search using a configurable search-engine URL, with bounded extraction from accessible pages
- Search failures, blocked pages, and timeouts are reported rather than simulated
- Distinct source links are shown when the search engine exposes extractable results
- Search results are treated as untrusted reference content

### 🎙️ Voice Interaction
- Push-to-talk microphone input
- Speech-to-text transcription
- Text-to-speech responses
- Visual states: idle, listening, thinking, speaking
- Works fully in text-only mode when microphone is unavailable

### 🖥️ Windows Automation
- Available assistant tools include allowlisted application/site launch and scoped
  file operations, where configured and supported
- Actions are validated through security allowlists; consequential actions require
  confirmation
- Windows media-session playback controls and safe system volume keys are available

### 🧭 Personal Chief of Staff
- Persistent workflows with action checkpoints, attempt history, safe read-only
  retries, pause/resume at action boundaries, cancellation, and conservative
  restart recovery
- Uncertain consequential actions are held for evidence-backed manual recovery;
  they are never blindly replayed
- The Automation page shows persisted workflow runs, action attempts, and
  recovery status; the dashboard task panel loads active runs from the backend
- Dashboard approval review displays exact pending action parameters and
  expiry, with explicit approve/reject decisions bound to the stable local owner
- Approval records bind the local owner, exact action parameters,
  expiry, and one-time use
- Local records for bills, expenses, refunds, bookings, reminders, daily
  briefings, plans, and workflow activity
- Reminders support bounded daily, weekly, monthly, and interval recurrence
  with time-zone-aware scheduling, persistent owner-scoped inbox/history, and
  missed-occurrence recovery when JARVIS next starts. Optional tray operation
  keeps the in-process scheduler running while the window is hidden. Electron
  desktop notifications are permission-gated; Gmail reminder email requires
  the authorized Gmail send scope and per-message approval. No reminder is
  delivered after the entire JARVIS process exits, and live Gmail/OS desktop
  delivery has not been verified.
- The current workflow editor starts with a safe time-reading action; configure
  more complex workflows through the backend API
- The planner can search public SauceDemo and Automation Exercise catalogs and
  retrieve synthetic Restful Booker records and search BlazeDemo flights
  through bounded demo-site tools. Cart, checkout, booking creation,
  modification, cancellation, and flight reservations are not yet implemented.
  Configure only public SauceDemo demo-account credentials in the backend
  environment, never personal or production credentials.
- Generic browser workflows are restricted to the five authorized public demo
  sites and require approval for interaction. They can verify selected dropdown
  values; alert handling and file uploads are not yet implemented.
- Google OAuth, Gmail, Calendar, and Stripe Checkout implementations have local
  mocked tests, but live Google authorization and Stripe test-mode execution are
  not verified in this environment
- Settings displays provider configuration and connection state; the Electron
  OAuth window is restricted to Google Accounts and JARVIS's local app origin
- The Windows desktop opens directly into the dashboard with no login screen.
  Electron binds the backend to loopback and injects a per-run credential only
  from the trusted renderer; credentials never enter frontend JavaScript.

### 🧠 Persistent Memory
- Conversation history and long-term memories are stored separately in SQLite
- Relevant saved user preferences and facts can be retrieved across conversations
- Full CRUD: view, search, and delete memories
- Settings persist across restarts
- Saved conversations can be viewed or deleted, but cannot yet be resumed as the
  active chat

### 📊 System Monitoring
- Real-time CPU usage
- RAM utilization
- Disk usage
- Network status
- Battery status (when available)
- All metrics from real system data via psutil

### 🎨 Stunning Interface
- Cinematic JARVIS-inspired HUD design
- Animated AI core orb with state-reactive animations
- Glassmorphism panels with cyan accents
- Particle effects and grid backgrounds
- Smooth Framer Motion transitions
- Dark futuristic color palette

---

## Tech Stack

| Layer | Technologies |
|-------|-------------|
| **Frontend** | React 18, TypeScript, Vite, Tailwind CSS, Framer Motion, Lucide React |
| **Desktop** | Electron (context isolation, secure preload) |
| **Backend** | Python, FastAPI, Pydantic, SQLAlchemy, SQLite |
| **AI** | Google Gemini (`gemini-3.5-flash-lite`, `gemini-3.8-flash` fallback), streaming and function calling |
| **Voice** | Web Audio API, faster-whisper (STT), piper (TTS) |
| **Monitoring** | psutil |
| **Automation** | subprocess, pathlib, validated allowlists |

---

## Prerequisites

- **Node.js** 18+ (recommended: 20+)
- **Python** 3.10+ (recommended: 3.12+)
- **npm** 8+
- **Git**

---

## Installation

### 1. Clone and Enter the Project
```bash
cd c:\Jarvis
```

### 2. Install Frontend Dependencies
```bash
cd frontend
npm install
cd ..
```

### 3. Install Root (Electron) Dependencies
```bash
npm install
```

### 4. Set Up Python Backend
```bash
cd backend
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
cd ..
```

### 5. Configure Environment
```bash
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set `GEMINI_API_KEY` in the backend environment file to enable AI conversations.
The key is never sent to the frontend. The primary/fallback model IDs and
timeouts are configurable there as well. Existing Ollama and OpenAI environment
settings are retained for compatibility but do not select or receive chat
requests. Keyless browser search and YouTube music remain available without a
Gemini key.

---

## Running the Application

### Development Mode (Recommended)

**Terminal 1 — Start the backend:**
```bash
Set-Location C:\Jarvis\backend
.\.venv\Scripts\Activate.ps1
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

**Terminal 2 — Start the frontend + Electron:**
```bash
Set-Location C:\Jarvis
npm run dev
```

### Frontend Only (Browser)
```bash
Set-Location C:\Jarvis\frontend
npm run dev
```
Open http://localhost:3000

### Backend Only
```bash
Set-Location C:\Jarvis\backend
.\.venv\Scripts\Activate.ps1
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

### Local Voice Models

Install the backend dependencies (including faster-whisper and Piper) into the
backend virtual environment:

```powershell
Set-Location C:\Jarvis\backend
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m piper.download_voices --download-dir models en_US-lessac-medium
```

faster-whisper downloads the configured model (`WHISPER_MODEL`, default `base`)
on its first transcription. Piper also requires its CLI and a downloaded `.onnx`
voice model. Set `PIPER_MODEL_PATH` to that model file in the project `.env`;
the default is `backend\models\en_US-lessac-medium.onnx`. Push-to-talk audio is
transcribed by the local backend; it is not duplicated to browser speech
recognition. Text-only chat remains available when voice dependencies are missing.

Push-to-talk remains available as the microphone fallback. Optional “Hey JARVIS”
wake-word detection runs locally and is disabled by default. To enable it, install
the backend requirements, set `WAKE_WORD_ENABLED=true` in `.env`, and restart the
backend. On first enabled startup, openWakeWord downloads the configured model
(`WAKE_WORD_MODEL=hey_jarvis`). Keep microphone access enabled in Windows privacy
settings. If model setup, microphone access, or audio capture fails, the settings
panel reports wake-word detection as unavailable; push-to-talk remains available.
Audio is processed in memory in short frames and is not saved or sent to the
backend's event stream.

Named requests such as “play Him & I on YouTube” use a dedicated JARVIS player
to search YouTube, select a clear result, and attempt autoplay. JARVIS reports
success only after detecting video playback. If results are ambiguous, it asks
for the artist or version; ads, sign-in prompts, unavailable tracks, autoplay
restrictions, and YouTube site changes can prevent verification.

Spotify desktop control does not require a Developer app, OAuth, or credentials.
Run JARVIS in its Electron desktop window to use the `spotify:` Windows protocol
to launch Spotify or open local search results for requests such as “play
Believer by Imagine Dragons.” Select a result in Spotify to start playback.
Pause, resume, next, and previous first use the active Windows media session;
the fallback sends a global media key only after checking that Spotify is
running. Windows may deliver that key to another media app, so JARVIS reports
the command as sent, not as confirmed playback. Spotify track and playlist
HTTPS links can also be opened, but opening a link does not start or verify
playback. The old OAuth player source remains disconnected from the app's
runtime and is not exposed in Spotify Settings.

Once a supported player is active, Windows media controls can request play,
pause, resume, next, previous, and stop. Volume-up/down/mute use Windows
multimedia keys; the resulting volume cannot be verified.

Saved memories are separate from conversation history. Retrieval adds up to five
relevant, non-credential memories to a request; it does not send unrelated saved
facts. Saving or editing a memory requires explicit consent in the memory panel.
Credential-like values are rejected, and memories can be inspected, edited, or
deleted there.

### Configure keyless web search

The default search is keyless and uses a server-rendered DuckDuckGo HTML page.
To use another search engine, set a trusted HTML search URL in the root `.env`.
Use `{query}` as a placeholder for URL-encoded terms:

```env
SEARCH_PROVIDER=custom
SEARCH_ENGINE_URL=https://example.com/search?q={query}
SEARCH_TIMEOUT_SECONDS=10
```

The search page must be publicly reachable and expose result links in its HTML.
JARVIS safely fetches only a small number of distinct public result pages; sites
may block extraction or return content that cannot be parsed. Failed extraction
is reported, and sources are never invented.

### Optional Olostep research

Olostep is disabled by default. To enable it, set `OLOSTEP_ENABLED=true` and
`OLOSTEP_API_KEY` in the backend environment; the key is never returned by
settings or research endpoints. `search_web` keeps its existing interface and
uses the keyless search above when Olostep is disabled or unavailable.

Research requests have configurable query, page, time, and credit limits. The
global credit ceiling applies over a rolling period; the per-task ceiling also
limits a chat research turn. JARVIS reserves documented estimates before a
provider request and reconciles them against provider-reported usage when
available. Estimates and unknown usage are labeled as such; they are not an
account credit balance. Standard markdown scrape estimates are forecasts, and
the provider's reported usage is authoritative.

Estimate bases follow the provider documentation: search has a 15-credit base,
Answers are 20 credits per request, Maps have a 1-credit base plus 1 per each
additional 1,000 URLs, and Crawls are 1 credit per page. Inline markdown
extraction and standard scraping use the documented typical 1-credit-per-page
rate as a forecast, not a guaranteed charge.

Successful provider results may be cached for the configured TTL. Cache entries
are owner-scoped, expire automatically on lookup, and do not cache asynchronous
crawl jobs. To opt into the separate live search smoke test, configure the
backend key, keep Olostep enabled, and set
`JARVIS_RUN_OLOSTEP_INTEGRATION=1` before running
`pytest tests/test_olostep_live_smoke.py`; this makes one real provider request.
Ordinary tests mock Olostep HTTP and block non-local socket connections. Never
set the opt-in variable during routine test runs.

---

## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `GEMINI_ENABLED` | Enable the Gemini chat provider | `true` |
| `GEMINI_API_KEY` | Backend-only Google AI API credential | (unset) |
| `GEMINI_PRIMARY_MODEL` | Primary Gemini model | `gemini-3.5-flash-lite` |
| `GEMINI_FALLBACK_MODEL` | Fallback Gemini model | `gemini-3.8-flash` |
| `GEMINI_REQUEST_TIMEOUT` | Per-request timeout in seconds | `60` |
| `GEMINI_MAX_RETRIES` | Bounded retries for retryable failures | `2` |
| `GEMINI_STREAMING_ENABLED` | Stream Gemini responses to chat | `true` |
| `OLLAMA_BASE_URL` | Legacy Ollama URL; not used for chat routing | `http://localhost:11434/v1` |
| `OLLAMA_MODEL` | Legacy Ollama model setting; not used for chat routing | `qwen3:8b` |
| `OPENAI_API_KEY` | Legacy backend setting; not used for chat routing | (unset) |
| `OPENAI_MODEL` | Legacy model setting; not used for chat routing | `gpt-4o-mini` |
| `BACKEND_HOST` | Backend bind address | `127.0.0.1` |
| `BACKEND_PORT` | Backend port | `8000` |
| `BACKEND_SECRET_KEY` | Secret key for sessions | (change this) |
| `TTS_PROVIDER` | Text-to-speech provider | `piper` |
| `STT_PROVIDER` | Speech-to-text provider | `faster-whisper` |
| `WHISPER_MODEL` | faster-whisper model name | `base` |
| `PIPER_EXECUTABLE` | Piper CLI command or executable path | `piper` |
| `PIPER_MODEL_PATH` | Piper `.onnx` voice model path, relative to `backend` or absolute | `models/en_US-lessac-medium.onnx` |
| `WAKE_WORD_ENABLED` | Enable wake word detection | `false` |
| `WAKE_WORD_MODEL` | openWakeWord model name | `hey_jarvis` |
| `WAKE_WORD_THRESHOLD` | Detection score threshold (0.1–1) | `0.5` |
| `WAKE_WORD_COOLDOWN_SECONDS` | Minimum seconds between detections | `5` |
| `SEARCH_PROVIDER` | Keyless HTML search (`duckduckgo` or `custom`) | `duckduckgo` |
| `SEARCH_ENGINE_URL` | Search URL with `{query}` placeholder | DuckDuckGo HTML |
| `SEARCH_TIMEOUT_SECONDS` | Search request timeout (1–60 seconds) | `10` |
| `OLOSTEP_ENABLED` | Enable the optional Olostep provider | `false` |
| `OLOSTEP_API_KEY` | Backend-only Olostep API credential | (unset) |
| `OLOSTEP_TIMEOUT_SECONDS` | Maximum provider request timeout | `60` |
| `OLOSTEP_GLOBAL_CREDIT_BUDGET` | Configured rolling global usage ceiling | `1000` |
| `OLOSTEP_TASK_CREDIT_BUDGET` | Configured per-chat-task usage ceiling | `50` |
| `OLOSTEP_GLOBAL_BUDGET_PERIOD_DAYS` | Rolling global budget window | `30` |
| `OLOSTEP_CACHE_TTL_SECONDS` | Cache lifetime; `0` disables caching | `900` |
| `JARVIS_WORKSPACE` | Workspace for file operations | `~/JarvisWorkspace` |
| `ALLOWED_DIRS` | Directories the AI can access | `~/Documents,~/Desktop` |
| `LOG_LEVEL` | Logging level | `INFO` |

---

## Running Tests

### Backend Tests
```bash
Set-Location C:\Jarvis\backend
.\.venv\Scripts\python.exe -m pytest tests/ -v
```

The Olostep provider smoke test is skipped unless its explicit integration
opt-in is set. Routine tests use mocked provider responses and a test-level
network guard; do not run provider integration tests for ordinary validation.

### Frontend Type Check and Production Build
```powershell
Set-Location C:\Jarvis\frontend
npm run build
```

The frontend package does not currently define a separate automated test runner.

### Full-stack Windows Electron E2E
```powershell
Set-Location C:\Jarvis
.\backend\.venv\Scripts\python.exe .\backend\scripts\run_e2e.py
```

This runs the backend suite and a native Electron journey using temporary
database and user-data directories. It requires Windows, Node/Electron, installed
Playwright Chromium, and unused loopback ports 3000 and 8000. The E2E runner
selects an available CDP port dynamically. Provider
requests are mocked or blocked; it does not verify live Google or Stripe
behavior. See [integration testing](docs/INTEGRATION_TESTING.md) for provider
setup and test boundaries.

### Windows Installer Build
```powershell
Set-Location C:\Jarvis
$env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'
npm run build:windows
```

The generated NSIS installer is unsigned. Sign it with your organization’s
certificate before distributing it publicly. The installer does not bundle a
Python runtime or the backend's Python packages; install Python and the backend
requirements separately, then configure the application as described above.

---

## Project Structure

```
jarvis/
├── frontend/                 # React/TypeScript frontend
│   ├── src/
│   │   ├── components/       # UI components
│   │   ├── pages/            # Page views
│   │   ├── hooks/            # Custom React hooks
│   │   ├── services/         # API client, WebSocket
│   │   ├── types/            # TypeScript interfaces
│   │   └── styles/           # Global styles
│   ├── package.json
│   └── vite.config.ts
├── desktop/                  # Electron desktop shell
│   ├── main/                 # Main process
│   └── preload/              # Preload scripts
├── backend/                  # Python FastAPI backend
│   ├── app/
│   │   ├── api/              # API route handlers
│   │   ├── ai/               # AI provider integration
│   │   ├── core/             # Config, database, logging
│   │   ├── memory/           # Persistent storage
│   │   ├── monitoring/       # System monitoring
│   │   ├── security/         # Validation, audit logging
│   │   ├── tools/            # Automation tool registry
│   │   └── voice/            # STT/TTS providers
│   ├── tests/                # Backend tests
│   └── requirements.txt
├── .env.example              # Environment template
├── .gitignore
├── package.json              # Root Electron config
└── README.md
```

See the [architecture overview](docs/ARCHITECTURE.md) for component boundaries,
workflow, approval, authentication, and provider flows. The [A3 compliance
report](docs/FINAL_A3_COMPLIANCE_REPORT.md) distinguishes local tests from
provider verification.

---

## Security

- **No arbitrary command execution** — all automation uses validated allowlists
- **Context isolation** — Electron renderer has no direct Node.js access
- **Path validation** — prevents directory traversal attacks
- **Confirmation required** — consequential actions need user approval
- **API keys server-side only** — never exposed to the frontend
- **Parameterized queries** — prevents SQL injection
- **Audit logging** — all tool executions are logged

---

## Gemini AI Setup

Gemini is the only provider used for chat. Add `GEMINI_API_KEY` to a backend
environment file and restart JARVIS; Settings reports whether a key is
configured without returning its value. Use **Settings → Test connection** only
when you explicitly want to make a live provider request. Legacy Ollama and
OpenAI configuration remains available for compatibility but is not used by
chat.

---

## Packaging for Distribution

On Windows, install the Node.js dependencies and prepare the 64-bit Python 3.13
backend build environment, then build the frontend and NSIS installer:

```bash
Set-Location C:\Jarvis
npm install
npm run build:windows
```

The installer is written to `dist-electron/`. The Windows package includes a
relocatable CPython runtime and the backend runtime dependencies copied from
`backend/.venv`; installed JARVIS does not require Python on `PATH`, the source
checkout, or the development virtual environment. The package excludes Python
test tools, `.env` files, `backend.env`, databases, and downloaded voice models.
It includes only the sanitized `.env.example` template. The generated user
configuration is stored at `%APPDATA%\JARVIS\.env`; SQLite data and logs are
stored in the app's per-user data directory. Optional hosted-provider
credentials belong only in this backend environment, never in frontend files.

The Windows build script uses `backend/.venv/Scripts/python.exe` to assemble
the portable runtime. Create that environment and install
`backend/requirements.txt` before running the build. A Piper voice model is not
bundled; set `PIPER_MODEL_PATH` to a user-owned model file to enable local
speech synthesis after installation.

---

## Known Limitations

- Google OAuth, Gmail, and Calendar still need real development credentials and
  a user-authorized test account for provider verification
- Stripe test mode, webhook verification, external booking, and external form
  submission have not been verified against live sandbox providers
- Stripe Checkout and verification reject `sk_live_...` keys; only test-mode
  keys are accepted. Signed webhook and cumulative spending controls have local
  regression coverage but no provider test-mode credentials were available.
  An in-process background worker retries uncertain outcomes with persisted
  leases and bounded backoff; exhausted jobs keep their reservation for review
- Workflow scheduling is in-process; distributed workers and exactly-once
  external-provider execution are not provided
- Daily financial limits aggregate paid-today amounts and outstanding approved
  sessions, including sessions started on a prior day. Uncertain Checkout
  outcomes retain the reservation and may continue limiting spending until
  resolved. The Payments panel shows background-job status and manual review
  remains available when automatic retries are exhausted
- Voice features require additional setup (faster-whisper model download and a user-supplied Piper voice model)
- Wake-word detection is optional, disabled by default, and requires microphone
  permissions plus a one-time model download
- Windows media controls depend on the active player's Global System Media
  Transport Controls support; media command acceptance does not guarantee sound
- The current NSIS package includes Python and backend dependencies, but the installed Electron first-launch flow has not yet passed verification on this host
- Keyless search and page extraction depend on the configured search engine's
  HTML structure and on sites allowing bounded public-page requests
- YouTube automation depends on the site's current page structure, autoplay
  policy, track availability, ads, and sign-in restrictions
- Spotify desktop search requires the installed Windows app and its `spotify:`
  URL protocol registration; media-key delivery is not proof of playback
- Vision/screenshot analysis requires a vision-capable model

---

## License

Private project — All rights reserved.
