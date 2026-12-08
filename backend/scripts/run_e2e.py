"""Run backend regressions and a native Electron renderer E2E journey."""

import asyncio
import argparse
import ctypes
from ctypes import wintypes
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
import urllib.error
import urllib.request
from io import BytesIO
from datetime import datetime, timezone
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, TextStringObject
from playwright.async_api import async_playwright


ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
ELECTRON = ROOT / "node_modules" / "electron" / "dist" / "electron.exe"
PYTHON = Path(sys.executable)


def safe_print(value: str) -> None:
    encoding = sys.stdout.encoding or "utf-8"
    sys.stdout.write(value.encode(encoding, errors="backslashreplace").decode(encoding) + "\n")
    sys.stdout.flush()


def assert_port_free(port: int) -> None:
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as exc:
            raise RuntimeError(f"Required E2E port {port} is already in use") from exc


def wait_http(
    url: str,
    process: subprocess.Popen,
    timeout: float = 45,
    desktop_token: str | None = None,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Process exited before becoming ready: {url}")
        try:
            request = urllib.request.Request(url)
            if desktop_token:
                request.add_header("X-Jarvis-Desktop-Token", desktop_token)
            with urllib.request.urlopen(request, timeout=1) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(0.25)
    raise TimeoutError(f"Service did not become ready: {url}")


async def wait_port_closed(port: int, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.2)
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return
        await asyncio.sleep(0.1)
    raise TimeoutError(f"Port {port} did not close after Electron shutdown")


def stop_process(process: subprocess.Popen | None, *, kill_tree: bool = False) -> None:
    if process is None:
        return
    if kill_tree and os.name == "nt":
        descendants = windows_process_descendants(process.pid)
        for process_id in reversed(descendants):
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"Stop-Process -Id {int(process_id)} -Force -ErrorAction SilentlyContinue",
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
    if process.poll() is None:
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"Stop-Process -Id {int(process.pid)} -Force -ErrorAction SilentlyContinue",
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"Process {process.pid} did not stop after targeted Stop-Process")


def windows_process_descendants(root_pid: int) -> list[int]:
    """Return descendants even if the root process has already exited."""
    if os.name != "nt":
        return []

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid_handle = ctypes.c_void_p(-1).value
    if snapshot == invalid_handle:
        return []
    try:
        entry = ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(entry)
        process_parent: dict[int, int] = {}
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                process_parent[entry.th32ProcessID] = entry.th32ParentProcessID
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
        children: dict[int, list[int]] = {}
        for process_id, parent_id in process_parent.items():
            children.setdefault(parent_id, []).append(process_id)
        descendants: list[int] = []

        def collect(parent_id: int) -> None:
            for process_id in children.get(parent_id, []):
                descendants.append(process_id)
                collect(process_id)

        collect(root_pid)
        return descendants
    finally:
        kernel32.CloseHandle(snapshot)


async def wait_process_tree_closed(root_pid: int, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        descendants = windows_process_descendants(root_pid)
        if not descendants:
            return
        await asyncio.sleep(0.1)
    raise TimeoutError(f"Electron left child processes running after shutdown: {windows_process_descendants(root_pid)}")


def make_form(path: Path) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    field = DictionaryObject({
        NameObject("/FT"): NameObject("/Tx"),
        NameObject("/T"): TextStringObject("applicant_name"),
        NameObject("/V"): TextStringObject(""),
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/Rect"): ArrayObject([
            NumberObject(10), NumberObject(10), NumberObject(150), NumberObject(30),
        ]),
        NameObject("/F"): NumberObject(4),
        NameObject("/P"): page.indirect_reference,
    })
    field_reference = writer._add_object(field)
    page[NameObject("/Annots")] = ArrayObject([field_reference])
    writer._root_object.update({
        NameObject("/AcroForm"): DictionaryObject({
            NameObject("/Fields"): ArrayObject([field_reference]),
        }),
    })
    with path.open("wb") as target:
        writer.write(target)


def update_database(database: Path, query: str, parameters: tuple) -> None:
    connection = sqlite3.connect(database)
    try:
        connection.execute(query, parameters)
        connection.commit()
    finally:
        connection.close()


def seed_uncertain_payment(database: Path) -> str:
    payment_id = str(uuid.uuid4())
    approval_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "INSERT INTO payment_records "
            "(id, provider, amount, currency, description, status, approval_id, owner_user_id, "
            "evidence, reconciliation_count, reconciliation_job_status, created_at, updated_at) "
            "VALUES (?, 'stripe', 12.5, 'USD', ?, 'outcome_unknown', ?, 'local-user', ?, 0, 'pending', ?, ?)",
            (
                payment_id,
                "E2E uncertain payment",
                approval_id,
                "E2E fixture only; no provider request or payment occurred",
                created_at,
                created_at,
            ),
        )
        connection.execute(
            "INSERT INTO payment_spending_reservations "
            "(approval_id, spending_date, currency, amount_minor, status, created_at) "
            "VALUES (?, ?, 'USD', 1250, 'reserved', ?)",
            (approval_id, datetime.now(timezone.utc).date().isoformat(), created_at),
        )
        connection.execute(
            "INSERT INTO payment_reconciliation_events "
            "(id, payment_record_id, source, outcome, status, reservation_status, evidence, created_at) "
            "VALUES (?, ?, 'e2e', 'fixture_created', 'outcome_unknown', 'reserved', ?, ?)",
            (
                str(uuid.uuid4()),
                payment_id,
                "E2E fixture only; no provider request or payment occurred",
                created_at,
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return payment_id


async def browser_api(page, path: str, method: str = "GET", body=None):
    arguments = {"path": path, "method": method}
    if body is not None:
        arguments["body"] = body
    result = await page.evaluate(
        """async args => {
          const {path, method} = args;
          const hasBody = Object.prototype.hasOwnProperty.call(args, 'body');
          const backendOrigin = window.electronAPI?.isElectron
            ? `http://127.0.0.1:${window.electronAPI.backendPort ?? 8000}`
            : window.location.origin;
          const response = await fetch(`${backendOrigin}/api${path}`, {
            method,
            headers: hasBody ? {'Content-Type': 'application/json'} : {},
            body: hasBody ? JSON.stringify(args.body) : undefined,
          });
          let data = null;
          try { data = await response.json(); } catch {}
          return {
            status: response.status,
            approvalId: response.headers.get('x-approval-id'),
            data,
          };
        }""",
        arguments,
    )
    return result


def recent_log_text(log_path: Path, limit: int = 50) -> str:
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-limit:])
    except OSError as exc:
        return f"Could not read Electron launch log: {exc}"


async def connect_electron(playwright, process, devtools_file: Path, log_path: Path):
    deadline = time.monotonic() + 60
    last_error = None
    browser = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"Electron exited with code {process.returncode} before renderer readiness.\n"
                f"Recent launch log:\n{recent_log_text(log_path)}"
            )
        try:
            if browser is None:
                if not devtools_file.is_file():
                    await asyncio.sleep(0.2)
                    continue
                try:
                    cdp_port = int(devtools_file.read_text(encoding="utf-8").splitlines()[0])
                except (OSError, ValueError, IndexError) as exc:
                    last_error = exc
                    await asyncio.sleep(0.2)
                    continue
                browser = await playwright.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{cdp_port}", timeout=1500,
                )
            for context in browser.contexts:
                for page in context.pages:
                    if page.url.startswith("http://localhost:3000/"):
                        page.on("pageerror", lambda error: safe_print(f"Renderer exception: {error}"))
                        await page.wait_for_function(
                            "() => {"
                            "const root = document.querySelector('#root');"
                            "const dashboardReady = root?.querySelector('[aria-label=\"JARVIS assistant workspace\"]');"
                            "return root?.childElementCount > 0 && dashboardReady"
                            "&& window.electronAPI?.isElectron === true"
                            "&& typeof window.electronAPI?.reportRendererReady === 'function';"
                            "}",
                            timeout=5000,
                        )
                        return browser, context, page
        except Exception as exc:
            last_error = exc
        await asyncio.sleep(0.4)
    raise TimeoutError(
        f"Electron renderer did not become ready within 60 seconds; "
        f"CDP file={devtools_file}, last error={last_error}.\n"
        f"Recent launch log:\n{recent_log_text(log_path)}"
    )


async def electron_journey(database: Path, user_data: Path, service_env: dict[str, str]) -> None:
    backend_process = None
    vite_process = None
    electron_process = None
    backend_log = database.with_suffix(".backend.log").open("a", encoding="utf-8")
    async with async_playwright() as playwright:
        try:
            backend_process = subprocess.Popen(
                [
                    str(PYTHON), "-m", "uvicorn", "app.main:app",
                    "--host", "127.0.0.1", "--port", "8000",
                ],
                cwd=BACKEND,
                env=service_env,
                stdout=backend_log,
                stderr=subprocess.STDOUT,
            )
            wait_http(
                "http://127.0.0.1:8000/api/health",
                backend_process,
                desktop_token=service_env["JARVIS_DESKTOP_TOKEN"],
            )

            vite_bin = FRONTEND / "node_modules" / "vite" / "bin" / "vite.js"
            node = shutil.which("node")
            if not node or not vite_bin.is_file() or not ELECTRON.is_file():
                raise RuntimeError("Node, Vite, and the installed Electron executable are required")
            assert_port_free(3000)
            vite_process = subprocess.Popen(
                [node, str(vite_bin), "--host", "127.0.0.1", "--port", "3000", "--strictPort"],
                cwd=FRONTEND,
                env=service_env,
                stdout=backend_log,
                stderr=subprocess.STDOUT,
            )
            wait_http("http://localhost:3000", vite_process)

            user_data.mkdir(parents=True, exist_ok=True)

            def start_electron():
                env = {**service_env, "JARVIS_AUTO_START_BACKEND": "false"}
                env.pop("ELECTRON_RUN_AS_NODE", None)
                env["JARVIS_E2E"] = "1"
                env["JARVIS_USER_DATA_DIR"] = str(user_data)
                electron_dir = str(ELECTRON.parent)
                env["PATH"] = electron_dir + os.pathsep + env.get("PATH", "")
                devtools_file = user_data / "DevToolsActivePort"
                try:
                    devtools_file.unlink()
                except FileNotFoundError:
                    pass
                process = subprocess.Popen(
                    [str(ELECTRON), "--remote-debugging-port=0", str(ROOT)],
                    cwd=ELECTRON.parent,
                    env=env,
                    stdout=backend_log,
                    stderr=subprocess.STDOUT,
                )
                return process, devtools_file

            electron_process, devtools_file = start_electron()
            try:
                browser, context, page = await connect_electron(
                    playwright, electron_process, devtools_file, database.with_suffix(".backend.log"),
                )
            except Exception:
                safe_print(
                    "Electron process state after CDP timeout: "
                    f"{electron_process.poll() if electron_process else 'not started'}"
                )
                raise
            safe_print(f"Electron renderer ready: {page.url}")
            await page.get_by_role("region", name="JARVIS assistant workspace").wait_for(timeout=15000)
            assert await page.locator('input[type="password"]').count() == 0
            safe_print("Dashboard opened directly without a login screen")

            renderer_errors: list[str] = []
            page.on("pageerror", lambda error: renderer_errors.append(str(error)))
            await page.get_by_role("region", name="JARVIS assistant workspace").wait_for(timeout=15000)
            for tab in ("Plan", "Automate", "Research", "Chat"):
                await page.get_by_role("tab", name=tab).click()
                assert await page.get_by_role("tab", name=tab).get_attribute("aria-selected") == "true"
            composer = page.locator(".commandbar-premium textarea")
            await composer.fill("This is a UI-only smoke check.")
            await composer.press("Shift+Enter")
            assert "\n" in await composer.input_value()
            await composer.fill("")
            nav = page.locator(".app-sidebar")
            for label, route, heading in (
                ("Tasks", "/tasks", "Task management"),
                ("Calendar", "/calendar", "Calendar"),
                ("Reminders", "/reminders", "Reminders"),
                ("Approvals", "/approvals", "Approval review"),
                ("Memory", "/memory", "Memory"),
                ("Tools", "/tools", "Registered tools"),
                ("Integrations", "/integrations", "Integrations"),
                ("Settings", "/settings", "Settings"),
            ):
                await nav.get_by_role("button", name=label).click()
                await page.wait_for_url(f"http://localhost:3000{route}", timeout=5000)
                await page.get_by_role("heading", name=heading, exact=True).wait_for(timeout=12000)
            await page.goto("http://localhost:3000/operations")
            await page.get_by_role("heading", name="Operations", exact=True).wait_for(timeout=12000)
            await page.get_by_role("region", name="Payment reconciliation").wait_for(timeout=12000)
            await page.goto("http://localhost:3000/")
            await page.get_by_role("region", name="JARVIS assistant workspace").wait_for(timeout=10000)
            await page.set_viewport_size({"width": 1280, "height": 720})
            dimensions = await page.evaluate("({width: document.documentElement.clientWidth, scrollWidth: document.documentElement.scrollWidth})")
            assert dimensions["scrollWidth"] <= dimensions["width"], f"Dashboard has horizontal overflow at 1280x720: {dimensions}"
            await page.set_viewport_size({"width": 1600, "height": 900})
            if renderer_errors:
                raise AssertionError("Renderer errors during dashboard route smoke test: " + "; ".join(renderer_errors))
            safe_print("Dashboard tabs, chat composition, navigation, operations, responsive layout, and renderer console smoke checks: PASS")

            approval = await browser_api(page, "/approvals", "POST", {
                "action_category": 3,
                "action_name": "e2e.approval",
                "summary": "E2E approval lifecycle",
                "parameters": {"case": "approve"},
            })
            assert approval["status"] == 201
            approval_id = approval["data"]["id"]
            approved = await browser_api(page, f"/approvals/{approval_id}/resolve", "POST", {"decision": "approved"})
            assert approved["status"] == 200 and approved["data"]["status"] == "approved"
            replay = await browser_api(page, f"/approvals/{approval_id}/resolve", "POST", {"decision": "rejected"})
            assert replay["status"] == 409

            ui_rejection = await browser_api(page, "/approvals", "POST", {
                "action_category": 3,
                "action_name": "e2e.approval.ui.reject",
                "summary": "E2E approval UI rejection",
                "parameters": {"recipient": "review@example.test", "body": "Reject this prepared message"},
            })
            assert ui_rejection["status"] == 201

            rejected = await browser_api(page, "/approvals", "POST", {
                "action_category": 3,
                "action_name": "e2e.approval",
                "summary": "E2E rejection",
                "parameters": {"case": "reject"},
            })
            reject_result = await browser_api(
                page, f"/approvals/{rejected['data']['id']}/resolve", "POST", {"decision": "rejected"},
            )
            assert reject_result["status"] == 200
            expired = await browser_api(page, "/approvals", "POST", {
                "action_category": 3,
                "action_name": "e2e.approval",
                "summary": "E2E expiry",
                "parameters": {"case": "expire"},
            })
            update_database(
                database,
                "UPDATE approval_requests SET expires_at = ? WHERE id = ?",
                ("2000-01-01 00:00:00", expired["data"]["id"]),
            )
            expired_result = await browser_api(
                page, f"/approvals/{expired['data']['id']}/resolve", "POST", {"decision": "approved"},
            )
            assert expired_result["status"] == 409

            gmail = await browser_api(page, "/integrations/gmail/drafts", "POST", {
                "to": "e2e@example.com", "subject": "Draft test", "body": "E2E only",
            })
            assert gmail["status"] == 202 and gmail["approvalId"]
            gmail_approval = await browser_api(
                page, f"/approvals/{gmail['approvalId']}/resolve", "POST", {"decision": "approved"},
            )
            assert gmail_approval["status"] == 200

            calendar_payload = {
                "summary": "E2E appointment",
                "start": {"dateTime": "2026-12-06T10:00:00+05:30"},
                "end": {"dateTime": "2026-12-06T10:30:00+05:30"},
            }
            calendar = await browser_api(page, "/integrations/calendar/events", "POST", calendar_payload)
            assert calendar["status"] == 202 and calendar["approvalId"]
            calendar_approval = await browser_api(
                page, f"/approvals/{calendar['approvalId']}/resolve", "POST", {"decision": "approved"},
            )
            assert calendar_approval["status"] == 200
            cancellation = await browser_api(page, "/integrations/calendar/events/e2e-event", "DELETE")
            assert cancellation["status"] == 202 and cancellation["approvalId"]

            form_path = Path(user_data) / "intake.pdf"
            make_form(form_path)
            document = await browser_api(page, "/documents", "POST", {
                "title": "E2E form", "document_type": "form", "source_path": str(form_path),
            })
            document_id = document["data"]["id"]
            fields = {"applicant_name": "JARVIS E2E"}
            fill = await browser_api(page, f"/documents/{document_id}/fill", "POST", {"fields": fields})
            assert fill["status"] == 202 and fill["approvalId"]

            prepared = await browser_api(
                page,
                f"/documents/{document_id}/fill",
                "POST",
                {"fields": fields, "approval_id": fill["approvalId"]},
            )
            assert prepared["status"] == 409

            private_target = await browser_api(page, "/browser/navigate", "POST", {"url": "http://127.0.0.1:8000/"})
            assert private_target["status"] == 400

            workflow = await browser_api(page, "/workflows", "POST", {
                "name": "E2E safe read",
                "actions": [{"name": "get_time", "parameters": {}}],
            })
            workflow_id = workflow["data"]["id"]
            workflow_run = await browser_api(page, f"/workflows/{workflow_id}/run", "POST", {})
            assert workflow_run["status"] == 200 and workflow_run["data"]["status"] == "completed"
            scheduled = await browser_api(page, "/workflows", "POST", {
                "name": "E2E cancellation",
                "schedule_seconds": 3600,
                "actions": [{"name": "get_time", "parameters": {}}],
            })
            cancelled = await browser_api(page, f"/workflows/{scheduled['data']['id']}/cancel", "POST", {})
            assert cancelled["status"] == 200 and cancelled["data"]["cancelled"]

            dashboard_workflow = await browser_api(page, "/workflows", "POST", {
                "name": "E2E dashboard activity",
                "actions": [{"name": "write_file", "parameters": {"path": "unused.txt", "content": "x"}}],
            })
            dashboard_run = await browser_api(
                page,
                f"/workflows/{dashboard_workflow['data']['id']}/run",
                "POST",
                {},
            )
            assert dashboard_run["data"]["status"] == "awaiting_approval"
            paused_run = await browser_api(
                page,
                f"/workflows/{dashboard_workflow['data']['id']}/runs/{dashboard_run['data']['run_id']}/pause",
                "POST",
                {},
            )
            assert paused_run["status"] == 200 and paused_run["data"]["status"] == "paused"
            resumed_run = await browser_api(
                page,
                f"/workflows/{dashboard_workflow['data']['id']}/runs/{dashboard_run['data']['run_id']}/resume",
                "POST",
                {},
            )
            assert resumed_run["status"] == 200 and resumed_run["data"]["resume_queued"] is True

            ipc_result = await page.evaluate(
                "() => window.electronAPI.requestRendererAutomation('navigate-automation')",
            )
            assert ipc_result["accepted"] is True
            await page.wait_for_url("http://localhost:3000/automation", timeout=5000)
            await page.get_by_role("status").filter(has_text="Renderer automation completed").wait_for(timeout=5000)
            denied_ipc = await page.evaluate(
                "() => window.electronAPI.requestRendererAutomation('executeJavaScript')",
            )
            assert denied_ipc["accepted"] is False
            dashboard_ipc = await page.evaluate(
                "() => window.electronAPI.requestRendererAutomation('navigate-dashboard')",
            )
            assert dashboard_ipc["accepted"] is True
            await page.wait_for_url("http://localhost:3000/", timeout=5000)
            await page.get_by_role("status").filter(has_text="Renderer automation completed").wait_for(timeout=5000)
            await page.get_by_role("region", name="JARVIS assistant workspace").wait_for(timeout=10000)
            payment_id = seed_uncertain_payment(database)
            await page.goto("http://localhost:3000/operations")
            await page.get_by_role("heading", name="Operations", exact=True).wait_for(timeout=10000)
            payment_region = page.get_by_role("region", name="Payment reconciliation")
            await payment_region.get_by_text("E2E uncertain payment", exact=False).wait_for(timeout=10000)
            await payment_region.get_by_text("outcome unknown · reservation: reserved", exact=True).wait_for(timeout=5000)
            await payment_region.get_by_text("Status history", exact=True).wait_for(timeout=5000)
            await payment_region.get_by_role("button", name="Reconcile with Stripe").click()
            await page.get_by_role("alert").filter(
                has_text="Stripe test-mode provider verification is not configured",
            ).wait_for(timeout=5000)
            await payment_region.get_by_text("outcome unknown · reservation: reserved", exact=True).wait_for(timeout=5000)
            safe_print(f"Payment reconciliation UI preserved uncertain payment {payment_id} without provider credentials")
            await page.goto("http://localhost:3000/")
            await page.get_by_role("button", name="Review", exact=True).click()
            await page.get_by_role("region", name="Pending approvals").get_by_text(
                "E2E approval UI rejection", exact=True,
            ).wait_for(timeout=10000)
            await page.get_by_role("region", name="Pending approvals").locator("pre").filter(
                has_text="review@example.test",
            ).wait_for(timeout=5000)
            await page.get_by_role(
                "button", name="Reject e2e.approval.ui.reject",
            ).click()
            await page.get_by_role("region", name="Pending approvals").get_by_text(
                "E2E approval UI rejection", exact=True,
            ).wait_for(state="detached", timeout=5000)
            pending_region = page.get_by_role("region", name="Pending approvals")
            await pending_region.get_by_text("Prepare filled PDF for document 'E2E form'", exact=True).wait_for(timeout=5000)
            await pending_region.locator("pre").filter(has_text="JARVIS E2E").wait_for(timeout=5000)
            await pending_region.get_by_role("button", name="Approve document.fill").click()
            await pending_region.get_by_text(
                "Prepare filled PDF for document 'E2E form'", exact=True,
            ).wait_for(state="detached", timeout=5000)
            prepared = await browser_api(
                page,
                f"/documents/{document_id}/fill",
                "POST",
                {"fields": fields, "approval_id": fill["approvalId"]},
            )
            assert prepared["status"] == 200 and prepared["data"]["prepared"]
            pdf_bytes = await page.evaluate(
                """async (url) => {
                  const backendOrigin = window.electronAPI?.isElectron
                    ? `http://127.0.0.1:${window.electronAPI.backendPort ?? 8000}`
                    : window.location.origin;
                  const downloadUrl = url.startsWith('/') ? `${backendOrigin}${url}` : url;
                  const response = await fetch(downloadUrl);
                  if (!response.ok) throw new Error(`Prepared PDF download failed (${response.status})`);
                  return Array.from(new Uint8Array(await response.arrayBuffer()));
                }""",
                prepared["data"]["download_url"],
            )
            assert PdfReader(BytesIO(bytes(pdf_bytes))).get_fields()["applicant_name"]["/V"] == "JARVIS E2E"
            replayed_fill = await browser_api(
                page,
                f"/documents/{document_id}/fill",
                "POST",
                {"fields": fields, "approval_id": fill["approvalId"]},
            )
            assert replayed_fill["status"] == 409
            interrupted_status = await page.evaluate(
                "() => window.electronAPI.getRendererAutomationStatus()",
            )
            assert interrupted_status["state"] == "completed"
            await page.goto("http://localhost:3000/settings")
            await page.get_by_text("GOOGLE WORKSPACE", exact=True).wait_for(timeout=10000)
            await page.get_by_text("Not connected", exact=True).wait_for(timeout=5000)
            assert await page.get_by_role("button", name="Connect Google").is_disabled()
            await page.get_by_text("Not configured", exact=True).wait_for(timeout=5000)

            # Simulate a crash after a safe action checkpoint and an uncertain mutation.
            safe_run_id = workflow_run["data"]["run_id"]
            unsafe = await browser_api(page, "/workflows", "POST", {
                "name": "E2E uncertain mutation",
                "actions": [{"name": "write_file", "parameters": {"path": "unused.txt", "content": "x"}}],
            })
            unsafe_run = await browser_api(page, f"/workflows/{unsafe['data']['id']}/run", "POST", {})
            unsafe_run_id = unsafe_run["data"]["run_id"]
            update_database(
                database,
                "UPDATE workflow_runs SET status='running', completed_at=NULL WHERE id IN (?, ?)",
                (safe_run_id, unsafe_run_id),
            )
            update_database(
                database,
                "UPDATE workflow_action_executions SET status='running' "
                "WHERE workflow_run_id=? AND action_index=0",
                (unsafe_run_id,),
            )

            await page.goto("http://localhost:3000/")
            await page.get_by_role("region", name="JARVIS assistant workspace").wait_for(timeout=10000)
            stop_process(backend_process)
            backend_process = subprocess.Popen(
                [
                    str(PYTHON), "-m", "uvicorn", "app.main:app",
                    "--host", "127.0.0.1", "--port", "8000",
                ],
                cwd=BACKEND,
                env=service_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            )
            wait_http(
                "http://127.0.0.1:8000/api/health",
                backend_process,
                desktop_token=service_env["JARVIS_DESKTOP_TOKEN"],
            )
            await asyncio.sleep(2)
            page = context.pages[0]
            await page.reload()
            try:
                await page.get_by_role("region", name="JARVIS assistant workspace").wait_for(timeout=15000)
            except Exception as exc:
                body = await page.locator("body").inner_text(timeout=2000)
                raise RuntimeError(
                    "Dashboard did not return after backend restart; "
                    f"url={page.url!r}, body={body[:1200]!r}"
                ) from exc
            safe_print("Backend restarted; dashboard remained available without a login session")
            safe_history = await browser_api(page, f"/workflows/{workflow_id}/runs")
            assert safe_history["data"][0]["status"] == "completed"
            assert safe_history["data"][0]["actions"][0]["attempt_count"] == 1
            unsafe_history = await browser_api(page, f"/workflows/{unsafe['data']['id']}/runs")
            assert unsafe_history["data"][0]["status"] == "recovery_review_required"

            tray_result = await page.evaluate(
                "() => window.electronAPI.setTrayEnabled(true)"
            )
            assert tray_result["enabled"], tray_result
            due_reminder = await browser_api(page, "/reminders", "POST", {
                "title": "Electron hidden-window reminder",
                "remind_at": datetime.now(timezone.utc).isoformat(),
            })
            assert due_reminder["status"] == 201, due_reminder
            await page.evaluate("() => window.electronAPI.closeWindow()")
            for _ in range(30):
                recovered = await browser_api(page, "/notifications")
                if any(
                    item["title"] == "Electron hidden-window reminder"
                    for item in recovered.get("data", [])
                ):
                    break
                await asyncio.sleep(1)
            else:
                raise AssertionError("Reminder was not delivered while the Electron window was hidden")
            hidden_state = await page.evaluate(
                "() => window.electronAPI.getTrayEnabled()"
            )
            assert hidden_state["enabled"] and not hidden_state["visible"], hidden_state
            tray_disabled = await page.evaluate(
                "() => window.electronAPI.setTrayEnabled(false)"
            )
            assert not tray_disabled["enabled"] and tray_disabled["visible"], tray_disabled
            safe_print("Tray hide/restore and reminder delivery while hidden: PASS")

            await page.evaluate("() => { window.electronAPI.closeWindow(); return true; }")
            await asyncio.to_thread(electron_process.wait, 10)
            if electron_process.returncode != 0:
                raise RuntimeError(f"Electron exited with code {electron_process.returncode} after graceful shutdown")
            cdp_port = int(devtools_file.read_text(encoding="utf-8").splitlines()[0])
            await wait_port_closed(cdp_port)
            await wait_process_tree_closed(electron_process.pid)
            electron_process = None
            electron_process, devtools_file = start_electron()
            browser, context, page = await connect_electron(
                playwright, electron_process, devtools_file, database.with_suffix(".backend.log"),
            )
            safe_print(f"Electron restarted with renderer state: {(await page.locator('body').inner_text())[:160]}")
            await page.get_by_role("region", name="JARVIS assistant workspace").wait_for(timeout=15000)
            assert await page.locator('input[type="password"]').count() == 0
            restart_health = await browser_api(page, "/health")
            assert restart_health["status"] == 200 and restart_health["data"]["status"] == "online"
            persisted_history = await browser_api(page, f"/workflows/{workflow_id}/runs")
            assert persisted_history["status"] == 200
            assert persisted_history["data"][0]["status"] == "completed"
            second_electron_pid = electron_process.pid
            await page.evaluate("() => { window.electronAPI.closeWindow(); return true; }")
            await asyncio.to_thread(electron_process.wait, 10)
            if electron_process.returncode != 0:
                raise RuntimeError(f"Restarted Electron exited with code {electron_process.returncode} after graceful shutdown")
            cdp_port = int(devtools_file.read_text(encoding="utf-8").splitlines()[0])
            await wait_port_closed(cdp_port)
            await wait_process_tree_closed(second_electron_pid)
            electron_process = None
            safe_print("Electron shutdown closed its CDP listener and child processes")
            safe_print("Native Electron renderer E2E: PASS")
            safe_print("Covered direct dashboard startup, dashboard tabs/navigation/resizing, approval lifecycle/replay, UI-approved PDF execution and verification, payment reconciliation display/error handling, Gmail/Calendar approval gates, private-network denial, workflow pause/resume/cancellation/recovery/idempotent checkpointing, live dashboard data, Google/Stripe status UI, tray hide/restore, reminder delivery while hidden, IPC allowlist/navigation, renderer reload, backend restart, and Electron restart.")
            safe_print("Google and Stripe provider mutations remain mocked/blocked; no live credentials were used.")
            await browser.close()
        finally:
            stop_process(electron_process, kill_tree=True)
            stop_process(vite_process)
            stop_process(backend_process, kill_tree=True)
            backend_log.close()
            log_text = database.with_suffix(".backend.log").read_text(encoding="utf-8", errors="replace")
            errors = [line for line in log_text.splitlines() if "ERROR" in line or "Traceback" in line]
            if errors:
                safe_print("Backend E2E logs:")
                for line in errors[-40:]:
                    safe_print(line)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--skip-backend-suite",
        action="store_true",
        help="Skip pytest (use only while iterating on the Electron journey)",
    )
    arguments = parser.parse_args()
    if os.name != "nt":
        print("The committed native Electron E2E runner currently targets Windows.", file=sys.stderr)
        return 2
    try:
        assert_port_free(8000)
        assert_port_free(3000)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 2

    if not arguments.skip_backend_suite:
        suite = subprocess.run(
            [str(PYTHON), "-m", "pytest", "-q", "tests"],
            cwd=BACKEND,
            check=False,
        )
        if suite.returncode:
            return suite.returncode

    with tempfile.TemporaryDirectory(prefix="jarvis-e2e-") as directory:
        temp = Path(directory)
        database = temp / "jarvis-e2e.db"
        environment = os.environ.copy()
        desktop_token = secrets.token_hex(32)
        environment.update({
            "DATABASE_URL": f"sqlite+aiosqlite:///{database.as_posix()}",
            "DATABASE_PATH": str(database),
            "ALLOWED_DIRECTORIES": str(temp),
            "JARVIS_USER_DATA_DIR": str(temp / "electron-user-data"),
            "JARVIS_AUTO_START_BACKEND": "false",
            "JARVIS_DESKTOP_TOKEN": desktop_token,
            "GOOGLE_CLIENT_ID": "",
            "GOOGLE_CLIENT_SECRET": "",
            "GOOGLE_TOKEN_ENCRYPTION_KEY": "",
            "STRIPE_SECRET_KEY": "",
            "STRIPE_WEBHOOK_SECRET": "",
        })
        try:
            asyncio.run(electron_journey(database, temp / "electron-user-data", environment))
        except Exception as error:
            safe_print(f"Native Electron renderer E2E: FAIL ({type(error).__name__}: {error})")
            traceback.print_exc()
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
