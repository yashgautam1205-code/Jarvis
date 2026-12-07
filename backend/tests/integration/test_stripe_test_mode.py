"""Opt-in Stripe test-mode Checkout coverage; never uses live payment credentials."""

import asyncio
import os
import re

import httpx
import pytest

from app.core.config import settings

RUN_STRIPE_INTEGRATION = os.environ.get("JARVIS_RUN_STRIPE_INTEGRATION") == "1"
STRIPE_TEST_KEY_AVAILABLE = bool(
    settings.stripe_secret_key
    and settings.stripe_secret_key.startswith("sk_test_")
)
if not RUN_STRIPE_INTEGRATION:
    INTEGRATION_SKIP_REASON = "Set JARVIS_RUN_STRIPE_INTEGRATION=1 to opt in to Stripe sandbox requests"
elif not STRIPE_TEST_KEY_AVAILABLE:
    INTEGRATION_SKIP_REASON = "Set STRIPE_SECRET_KEY to a Stripe sk_test_... key; live keys are rejected"
else:
    INTEGRATION_SKIP_REASON = ""

pytestmark = pytest.mark.skipif(
    not (RUN_STRIPE_INTEGRATION and STRIPE_TEST_KEY_AVAILABLE),
    reason=INTEGRATION_SKIP_REASON,
)
pytestmark = [
    pytestmark,
    pytest.mark.live_provider(provider="stripe"),
]


async def _create_approved_checkout(client, amount: float):
    payload = {
        "amount": amount,
        "currency": "USD",
        "description": "JARVIS Stripe test-mode integration",
        "success_url": "https://example.com/success?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": "https://example.com/cancel",
    }
    pending = await client.post("/api/finance/payment-provider/checkout", json=payload)
    assert pending.status_code == 202
    approval_id = pending.headers["x-approval-id"]
    approved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200
    created = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**payload, "approval_id": approval_id},
    )
    assert created.status_code == 200
    return created.json()


async def _fill_checkout_card(page, card_number: str) -> None:
    await page.get_by_label(re.compile("Email", re.IGNORECASE)).fill("jarvis-test@example.com")
    field_values = {
        "cardnumber": card_number,
        "exp-date": "12/34",
        "cvc": "123",
    }
    for field_name, value in field_values.items():
        filled = False
        for frame in page.frames:
            locator = frame.locator(f'input[name="{field_name}"]')
            if await locator.count():
                await locator.fill(value)
                filled = True
                break
        assert filled, f"Stripe Checkout did not expose the expected {field_name} test field"

    postal = page.locator('input[name="postal"]')
    if await postal.count():
        await postal.fill("94107")
    await page.get_by_role("button", name=re.compile("pay", re.IGNORECASE)).click()


async def _checkout_with_card(checkout_url: str, card_number: str) -> None:
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.goto(checkout_url, wait_until="domcontentloaded", timeout=60000)
            await _fill_checkout_card(page, card_number)
            if card_number.startswith("4242"):
                await page.get_by_text(re.compile("thank|success", re.IGNORECASE)).wait_for(timeout=60000)
            else:
                await page.get_by_text(re.compile("declin|fail", re.IGNORECASE)).wait_for(timeout=30000)
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("card_number", "expected_status"),
    [
        ("4242424242424242", "paid"),
        ("4000000000000002", "checkout_open"),
    ],
)
async def test_stripe_checkout_success_and_decline_in_test_mode(client, card_number, expected_status):
    checkout = await _create_approved_checkout(client, 5.25)
    await _checkout_with_card(checkout["checkout_url"], card_number)

    verification = None
    for _attempt in range(10):
        response = await client.post(
            f"/api/finance/payments/{checkout['payment_record_id']}/verify"
        )
        assert response.status_code == 200
        verification = response.json()
        if verification["status"] == expected_status:
            break
        await asyncio.sleep(2)
    assert verification["status"] == expected_status
    assert verification["payment_executed"] is (expected_status == "paid")


@pytest.mark.asyncio
async def test_stripe_checkout_expiry_is_provider_verified(client):
    checkout = await _create_approved_checkout(client, 3.75)
    session_id = checkout["session_id"]

    async with httpx.AsyncClient(timeout=30, trust_env=False) as provider:
        expired = await provider.post(
            f"https://api.stripe.com/v1/checkout/sessions/{session_id}/expire",
            auth=(settings.stripe_secret_key, ""),
        )
    assert expired.status_code == 200
    assert expired.json()["status"] == "expired"

    verified = await client.post(
        f"/api/finance/payments/{checkout['payment_record_id']}/verify"
    )
    assert verified.status_code == 200
    assert verified.json()["status"] == "expired"
    assert verified.json()["payment_executed"] is False
