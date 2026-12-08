# JARVIS Windows Installer Backend Packaging Report

**Validation date:** 2026-12-08  
**Scope:** Windows backend runtime packaging, NSIS build/install, and installed-path verification. No commit, push, reset, or cleanup of existing project artifacts was performed.

## Original problem and root cause

The existing NSIS build copied backend source and `requirements.txt`, but excluded the development virtual environment and did not include a Python runtime. In packaged mode, Electron previously selected the development venv if present and otherwise fell back to `python` on `PATH`. A clean Windows machine without Python and the backend dependencies therefore could install JARVIS but could not start its FastAPI backend.

## Runtime and dependency strategy

Windows packaging now assembles a relocatable 64-bit CPython 3.13.12 runtime from the configured backend build environment. The package contains the interpreter, Python DLLs, VC runtime DLLs, standard library, and installed backend runtime packages. A relative `python313._pth` keeps imports inside the packaged runtime and the sibling backend source directory. A runtime manifest records the Python version and bundled distribution versions.

The runtime build excludes pip, pytest, and Playwright tooling. Packaged Electron starts `resources/backend/runtime/python/python.exe -m uvicorn app.main:app` with `resources/backend` as its working directory. Development startup still supports `JARVIS_PYTHON_PATH`, the development venv, and the existing system-Python fallback.

The application continues to keep its desktop credential in Electron's main process, bind the backend to loopback, and send the credential only for trusted renderer requests. Installed app configuration, SQLite data, and logs remain under the per-user JARVIS data directory. The test launch used an isolated temporary data directory. The installer packages neither `.env`, `backend.env`, databases, nor downloaded voice models; the packaged `.env.example` is sanitized. The existing stable `local-user` owner and approval checks were not changed by the runtime packaging work.

Piper's Python module can run from the bundled interpreter. Its voice model is user-supplied and remains outside the installer.

## Changes implemented

- Added `backend/scripts/package_backend_runtime.py` to build and smoke-check the relocatable runtime, validate secret-like values in `.env.example`, exclude development tools, and produce the runtime manifest.
- Added `scripts/build-electron.js` and updated build scripts to prepare the Windows runtime before electron-builder packages the app. An alternate output directory can be selected so an existing `dist-electron` directory is preserved.
- Changed `electron-builder.json` to package backend application source separately from the generated runtime, without copying backend development data or environment files.
- Updated `desktop/main/index.js` so packaged Windows startup requires the bundled interpreter and sets packaged user-data, database, frontend, logging, and Piper runtime paths. Development interpreter resolution remains available.
- Updated `backend/app/voice/tts.py` to invoke Piper as a module in the bundled runtime and resolve relative voice-model paths under user data.
- Updated `README.md` and the Windows packaging row in `docs/A3_REQUIREMENTS_MATRIX.md` with the runtime strategy and current verification status.
- Removed a credential-like value from `.env.example`; the actual `.env` was not read, changed, or packaged.

## Build and package inspection

| Check | Result |
| --- | --- |
| Frontend production build | Passed as part of `npm.cmd run build:windows`; Vite reported the existing large-chunk warning. |
| Portable runtime assembly | Passed: CPython 3.13.12 x64; smoke-tested 17 backend imports, Uvicorn version, and Piper module invocation. |
| Windows NSIS build | Passed. Installer: `dist-electron-backend-audit/JARVIS Setup 1.0.0.exe` (252,496,425 bytes). Existing `dist-electron` output was not overwritten. |
| Packaged backend contents | Includes `app/`, `runtime/python/python.exe`, Python DLLs, `python313.zip`, `DLLs`, runtime site-packages, and `runtime-manifest.json`; unpacked backend resources total approximately 566.8 MB. |
| Development tooling and local data scan | No `.env`, `backend.env`, `.db`, `.sqlite`, or `.sqlite3` files found in packaged resources. pytest, Playwright, and pip are excluded from the bundled runtime. No absolute `C:\Jarvis` or venv references were found in runtime `.pth` files. |
| Focused backend regression tests | `backend/tests/test_voice.py` and `backend/tests/test_settings.py`: **18 passed**. Pytest emitted two cache-write permission warnings; test results were unaffected. |
| JavaScript syntax and diff checks | `node --check` passed for the Electron main process and build script. `git diff --check` returned exit code 0; Git also warned it could not read pre-existing pytest cache directories. |

## Installed-path backend verification

The NSIS installer completed with exit code 0 and installed into a new temporary directory outside `C:\Jarvis`. The installed backend runtime was then launched from that directory. Its child process PATH contained Windows system directories and the packaged runtime, with Python-specific environment paths removed; it did not use the repository venv or a system Python installation. The test driver itself ran from the repository venv to orchestrate the checks.

- Packaged FastAPI startup and `GET /api/health`: **passed** (200, `trusted-desktop`).
- Packaged dashboard root route: **passed** (200; frontend HTML served from the installed `resources/frontend/dist`).
- Health without the desktop token: **passed security check** (401).
- Approval write with an untrusted Origin: **passed security check** (403).
- Approval creation through the installed backend: **passed** (201).
- Backend process stop followed by a second start: **passed**.
- Approval persistence after restart and database ownership: **passed**; record remained owned by `local-user`.

The smoke test stopped the Python process through Windows process termination, which returned exit code 1; it did not exercise graceful Electron shutdown. Persistence and restart recovery did pass.

## Electron first launch and clean-install status

The installed Electron executable was launched from the isolated NSIS installation with a separate temporary user-data directory and a restricted PATH. It exited before producing Electron main-process startup logs. Captured stderr contained Chromium's `registration_protocol_win.cc` message `CreateFile: Access is denied. (0x5)`. The failure point could not be attributed to the backend or renderer from available logs. No renderer-ready signal, Electron-managed backend log, IPC verification, or dashboard interaction was obtained.

**NSIS installation and installed-backend verification passed; full clean-install verification did not pass.** The installer did not receive a separate clean Windows VM test, and uninstall was not run. Do not treat the direct installed-backend smoke test as an Electron E2E pass.

## Remaining limitations

- Diagnose the installed Electron process exit before claiming first-launch or renderer readiness. The available Chromium access-denied message is insufficient to establish a code-level root cause.
- Repeat the full installer flow on a clean Windows machine or VM, including Electron first launch, dashboard and IPC checks, app restart, data recovery, and uninstall.
- No full backend suite or native Electron E2E suite was rerun as part of this packaging audit; only voice/settings tests and the installed-runtime smoke test were run.
- No live Gemini, Google OAuth, Gmail, Calendar, Stripe, or Olostep operations were performed. Provider credentials were cleared for the backend smoke test.
- Piper and faster-whisper models are not included and need user setup/download.
- The NSIS installer remains unsigned.

## Files changed for this packaging audit

- `.env.example`
- `README.md`
- `docs/A3_REQUIREMENTS_MATRIX.md`
- `backend/app/voice/tts.py`
- `backend/scripts/package_backend_runtime.py` (new)
- `desktop/main/index.js`
- `electron-builder.json`
- `package.json`
- `scripts/build-electron.js` (new)
- `JARVIS_WINDOWS_PACKAGING_REPORT.md` (new)

Other pre-existing modified, staged, and untracked work was preserved. No existing files were reset, reverted, deleted, or committed.
