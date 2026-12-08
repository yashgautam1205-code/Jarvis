"""Supported Playwright browser automation with explicit verification."""

from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.memory.models import LocalUser
from app.security.approvals import require_approved_action
from app.security.desktop_access import get_desktop_owner
from app.security.public_network import PublicAddressProxy
from app.tools.web_tools import _guard_public_request, _validate_public_page_url

router = APIRouter()
AUTHORIZED_DEMO_HOSTS = {
    "www.saucedemo.com",
    "saucedemo.com",
    "automationexercise.com",
    "www.automationexercise.com",
    "restful-booker.herokuapp.com",
    "blazedemo.com",
    "the-internet.herokuapp.com",
}


class BrowserNavigateRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4000)
    wait_until: str = Field(default="domcontentloaded", pattern="^(commit|domcontentloaded|load|networkidle)$")


class BrowserAction(BaseModel):
    action: str = Field(pattern="^(click|fill|select|wait|expect_text|expect_url|expect_selected)$")
    selector: str | None = Field(default=None, max_length=2000)
    value: str | None = Field(default=None, max_length=100000)
    timeout_ms: int = Field(default=5000, ge=100, le=60000)


class BrowserWorkflowRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4000)
    actions: list[BrowserAction] = Field(default_factory=list)
    wait_until: str = Field(default="domcontentloaded", pattern="^(commit|domcontentloaded|load|networkidle)$")
    approval_id: str | None = None


@router.get("/browser/status")
async def browser_status():
    try:
        import playwright  # noqa: F401
    except ImportError:
        return {"configured": False, "browser_available": False, "reason": "Playwright package is not installed"}
    try:
        from playwright.async_api import async_playwright
        async with async_playwright() as launcher:
            browser = await launcher.chromium.launch(headless=True)
            await browser.close()
        return {
            "configured": True,
            "browser_available": True,
            "reason": "",
        }
    except Exception as exc:
        return {
            "configured": True,
            "browser_available": False,
            "reason": f"Chromium binary is unavailable. Run `python -m playwright install chromium`. ({type(exc).__name__})",
        }


@router.post("/browser/navigate")
async def browser_navigate(payload: BrowserNavigateRequest, db: AsyncSession = Depends(get_db)):
    valid, reason = await _validate_public_page_url(payload.url)
    if not valid:
        raise HTTPException(status_code=400, detail=reason)
    if not _is_authorized_demo_url(payload.url):
        raise HTTPException(status_code=403, detail="Browser access is restricted to the authorized demo sites")
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="Playwright is not installed") from exc

    try:
        async with PublicAddressProxy() as public_proxy:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    headless=True,
                    args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
                )
                context = await browser.new_context(
                    proxy={"server": public_proxy.address, "bypass": "<-loopback>"},
                )
                await context.route("**/*", _guard_authorized_public_request)
                page = await context.new_page()
                response = await page.goto(payload.url, wait_until=payload.wait_until, timeout=30000)
                title = await page.title()
                final_url = page.url
                if not _is_authorized_demo_url(final_url):
                    raise RuntimeError("The page redirected outside the authorized demo sites.")
                text = await page.locator("body").inner_text(timeout=5000)
                status = response.status if response else None
                await browser.close()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Browser navigation failed: {exc}") from exc

    if status is None or status >= 400:
        raise HTTPException(status_code=502, detail=f"Website did not return a successful response (status {status})")
    return {
        "navigated": True,
        "status": status,
        "title": title[:500],
        "final_url": final_url,
        "text": text[:100000],
        "page_loaded": True,
        "verified": False,
        "provider_verified": False,
    }


@router.post("/browser/workflow")
async def browser_workflow(
    payload: BrowserWorkflowRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_desktop_owner),
):
    valid, reason = await _validate_public_page_url(payload.url)
    if not valid:
        raise HTTPException(status_code=400, detail=reason)
    if not _is_authorized_demo_url(payload.url):
        raise HTTPException(status_code=403, detail="Browser access is restricted to the authorized demo sites")
    approval = await require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "browser.workflow",
        f"Run browser workflow on {payload.url}",
        payload.model_dump(exclude={"approval_id"}),
    )
    if approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Approval required before browser interaction",
            headers={"X-Approval-ID": approval.id},
        )
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="Playwright is not installed") from exc

    completed = []
    verification_evidence = []
    try:
        async with PublicAddressProxy() as public_proxy:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    headless=True,
                    args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
                )
                context = await browser.new_context(
                    proxy={"server": public_proxy.address, "bypass": "<-loopback>"},
                )
                await context.route("**/*", _guard_authorized_public_request)
                page = await context.new_page()
                response = await page.goto(payload.url, wait_until=payload.wait_until, timeout=30000)
                if response is None or response.status >= 400:
                    raise RuntimeError(f"Initial page response was not successful: {response.status if response else 'none'}")
                if not _is_authorized_demo_url(page.url):
                    raise RuntimeError("The page redirected outside the authorized demo sites.")

                for index, step in enumerate(payload.actions, start=1):
                    if step.action in {"click", "fill", "select", "expect_selected"} and not step.selector:
                        raise RuntimeError(f"Step {index} ({step.action}) requires a selector")
                    if step.action in {"fill", "select", "expect_text", "expect_url", "expect_selected"} and step.value is None:
                        raise RuntimeError(f"Step {index} ({step.action}) requires a value")

                    if step.action == "click":
                        await page.locator(step.selector).click(timeout=step.timeout_ms)
                        completed.append({"index": index, "action": "click", "selector": step.selector, "status": "completed"})
                    elif step.action == "fill":
                        await page.locator(step.selector).fill(step.value, timeout=step.timeout_ms)
                        completed.append({"index": index, "action": "fill", "selector": step.selector, "status": "completed"})
                    elif step.action == "select":
                        await page.locator(step.selector).select_option(step.value, timeout=step.timeout_ms)
                        completed.append({"index": index, "action": "select", "selector": step.selector, "status": "completed"})
                    elif step.action == "wait":
                        await page.wait_for_timeout(step.timeout_ms)
                        completed.append({"index": index, "action": "wait", "status": "completed"})
                    elif step.action == "expect_text":
                        if step.value is None:
                            raise RuntimeError(f"Step {index} (expect_text) requires value")
                        locator = page.locator(step.selector) if step.selector else page.locator("body")
                        await locator.get_by_text(step.value).wait_for(timeout=step.timeout_ms)
                        evidence = {
                            "index": index,
                            "action": "expect_text",
                            "status": "passed",
                            "value": step.value,
                        }
                        verification_evidence.append(evidence)
                        completed.append(evidence)
                    elif step.action == "expect_url":
                        if step.value is None:
                            raise RuntimeError(f"Step {index} (expect_url) requires value")
                        await page.wait_for_url(
                            lambda url: step.value in str(url),
                            timeout=step.timeout_ms,
                        )
                        evidence = {
                            "index": index,
                            "action": "expect_url",
                            "status": "passed",
                            "value": step.value,
                            "observed_url": page.url,
                        }
                        verification_evidence.append(evidence)
                        completed.append(evidence)
                    elif step.action == "expect_selected":
                        locator = page.locator(step.selector)
                        tag_name = await locator.evaluate("(element) => element.tagName")
                        if tag_name != "SELECT":
                            raise RuntimeError(
                                f"Step {index} (expect_selected) only supports select elements"
                            )
                        selected_value = await locator.input_value(timeout=step.timeout_ms)
                        if selected_value != step.value:
                            raise RuntimeError(
                                f"Step {index} expected the requested option to be selected"
                            )
                        evidence = {
                            "index": index,
                            "action": "expect_selected",
                            "selector": step.selector,
                            "status": "passed",
                            "selected_value_matches": True,
                        }
                        verification_evidence.append(evidence)
                        completed.append(evidence)

                title = await page.title()
                final_url = page.url
                text = await page.locator("body").inner_text(timeout=5000)
                await browser.close()
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Browser workflow failed: {exc}") from exc

    return {
        "completed": True,
        **_workflow_verification(completed),
        "verification_evidence": verification_evidence,
        "title": title[:500],
        "final_url": final_url,
        "text": text[:100000],
        "steps": completed,
    }


def _workflow_verification(completed: list[dict]) -> dict[str, bool]:
    page_assertions_passed = any(
        step.get("action") in {"expect_text", "expect_url", "expect_selected"}
        and step.get("status") == "passed"
        for step in completed
    )
    return {
        "verified": page_assertions_passed,
        "provider_verified": False,
    }


def _is_authorized_demo_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and parsed.hostname is not None
        and parsed.hostname.rstrip(".").lower() in AUTHORIZED_DEMO_HOSTS
        and port in (None, 443)
        and parsed.username is None
        and parsed.password is None
    )


async def _guard_authorized_public_request(route) -> None:
    if _is_authorized_demo_url(route.request.url):
        await _guard_public_request(route)
    else:
        await route.abort("blockedbyclient")


