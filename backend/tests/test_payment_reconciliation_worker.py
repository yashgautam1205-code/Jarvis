"""Durable Stripe reconciliation worker restart and concurrency regressions."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from app.core.config import settings
from app.core.database import async_session_factory
from app.core.payment_reconciliation_worker import StripeReconciliationWorker
from app.memory.models import (
    PaymentRecord,
    PaymentReconciliationEvent,
    PaymentSpendingReservation,
)


def _paid_session(session_id: str, approval_id: str, amount_minor: int) -> dict:
    return {
        "id": session_id,
        "client_reference_id": approval_id,
        "metadata": {"jarvis_approval_id": approval_id},
        "currency": "usd",
        "amount_total": amount_minor,
        "status": "complete",
        "payment_status": "paid",
    }


@pytest.mark.asyncio
async def test_new_worker_recovers_expired_lease_after_process_crash(
    httpx_mock,
    monkeypatch,
):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_worker")
    now = datetime.now(timezone.utc)
    payment = PaymentRecord(
        provider="stripe",
        amount=7.5,
        currency="USD",
        description="Restart recovery",
        status="outcome_unknown",
        approval_id="approval-worker-restart",
        owner_user_id="local-user",
        idempotency_key="jarvis-checkout-approval-worker-restart",
        success_url="https://example.test/success",
        cancel_url="https://example.test/cancel",
        reconciliation_count=1,
        reconciliation_job_status="running",
        reconciliation_lease_token="lease-abandoned-by-crash",
        reconciliation_lease_expires_at=now - timedelta(seconds=1),
        reconciliation_next_attempt_at=now - timedelta(seconds=1),
    )
    async with async_session_factory() as db:
        await db.execute(
            update(PaymentRecord).values(reconciliation_job_status="manual_review")
        )
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id="approval-worker-restart",
            spending_date=now.date().isoformat(),
            currency="USD",
            amount_minor=750,
            status="reserved",
        ))
        await db.flush()
        db.add(PaymentReconciliationEvent(
            payment_record_id=payment.id,
            source="reconcile",
            outcome="started",
            previous_status="outcome_unknown",
            status="outcome_unknown",
            reservation_status="reserved",
            evidence="Previous worker stopped during provider lookup",
        ))
        await db.commit()
        payment_id = payment.id

    httpx_mock.add_response(
        method="POST",
        url="https://api.stripe.com/v1/checkout/sessions",
        json={
            "id": "cs_test_worker_restart",
            "url": "https://checkout.stripe.com/c/pay/restart",
        },
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.stripe.com/v1/checkout/sessions/cs_test_worker_restart",
        json=_paid_session("cs_test_worker_restart", "approval-worker-restart", 750),
    )

    restarted_worker = StripeReconciliationWorker()
    result = await restarted_worker.run_once()
    assert result == {"discovered": 1, "processed": 1, "exhausted": 0}
    requests = httpx_mock.get_requests()
    assert len(requests) == 2
    assert requests[0].headers["Idempotency-Key"] == "jarvis-checkout-approval-worker-restart"

    async with async_session_factory() as db:
        recovered = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, "approval-worker-restart")
        assert recovered.status == "paid"
        assert recovered.reconciliation_job_status == "complete"
        assert recovered.reconciliation_lease_token is None
        assert recovered.reconciliation_count == 2
        assert reservation.status == "retained"


@pytest.mark.asyncio
async def test_two_workers_do_not_claim_the_same_payment(monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_worker")
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_two_workers",
        amount=4.0,
        currency="USD",
        description="Two worker claim",
        status="checkout_created",
        approval_id="approval-two-workers",
        owner_user_id="local-user",
    )
    async with async_session_factory() as db:
        await db.execute(
            update(PaymentRecord).values(reconciliation_job_status="manual_review")
        )
        db.add(payment)
        await db.commit()

    provider_started = asyncio.Event()
    provider_release = asyncio.Event()
    request_count = 0

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "id": "cs_test_two_workers",
                "client_reference_id": "approval-two-workers",
                "metadata": {"jarvis_approval_id": "approval-two-workers"},
                "currency": "usd",
                "amount_total": 400,
                "status": "open",
                "payment_status": "unpaid",
            }

    class DelayedAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, *args, **kwargs):
            nonlocal request_count
            request_count += 1
            provider_started.set()
            await provider_release.wait()
            return FakeResponse()

    monkeypatch.setattr("httpx.AsyncClient", DelayedAsyncClient)
    first_worker = StripeReconciliationWorker()
    second_worker = StripeReconciliationWorker()
    first_run = asyncio.create_task(first_worker.run_once())
    await asyncio.wait_for(provider_started.wait(), timeout=5)
    second_result = await second_worker.run_once()
    assert second_result["discovered"] == 0
    assert request_count == 1

    provider_release.set()
    first_result = await first_run
    assert first_result == {"discovered": 1, "processed": 1, "exhausted": 0}
    assert request_count == 1


@pytest.mark.asyncio
async def test_extended_stripe_outage_exhausts_retries_and_keeps_reservation(
    httpx_mock,
    monkeypatch,
):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_worker")
    monkeypatch.setattr(settings, "stripe_reconciliation_max_attempts", 3)
    now = datetime.now(timezone.utc)
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_provider_outage",
        amount=12.0,
        currency="USD",
        description="Provider unavailable",
        status="outcome_unknown",
        approval_id="approval-provider-outage",
        owner_user_id="local-user",
    )
    async with async_session_factory() as db:
        await db.execute(
            update(PaymentRecord).values(reconciliation_job_status="manual_review")
        )
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id="approval-provider-outage",
            spending_date=now.date().isoformat(),
            currency="USD",
            amount_minor=1200,
            status="reserved",
        ))
        await db.commit()
        payment_id = payment.id

    url = "https://api.stripe.com/v1/checkout/sessions/cs_test_provider_outage"
    for _ in range(3):
        httpx_mock.add_response(method="GET", url=url, status_code=503, json={"error": "unavailable"})

    worker = StripeReconciliationWorker()
    for attempt in range(3):
        result = await worker.run_once()
        assert result["processed"] == 1
        async with async_session_factory() as db:
            payment = await db.get(PaymentRecord, payment_id)
            if attempt < 2:
                assert payment.reconciliation_job_status == "retrying"
                payment.reconciliation_next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                await db.commit()

    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, "approval-provider-outage")
        assert payment.reconciliation_count == 3
        assert payment.status == "outcome_unknown"
        assert payment.reconciliation_job_status == "exhausted"
        assert payment.reconciliation_next_attempt_at is None
        assert reservation.status == "reserved"
        assert "reservation remains held" in payment.evidence

    no_more_retries = await worker.run_once()
    assert no_more_retries["discovered"] == 0
    assert len(httpx_mock.get_requests()) == 3
