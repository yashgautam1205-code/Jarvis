"""Durable polling worker for uncertain Stripe Checkout outcomes."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import or_, select, update

from app.core.config import settings
from app.core.database import async_session_factory
from app.core.logging import get_logger
from app.core.payment_reconciliation_policy import (
    LEASE_SECONDS,
    RECOVERABLE_PAYMENT_STATES,
)
from app.memory.models import (
    PaymentRecord,
    PaymentReconciliationEvent,
    PaymentSpendingReservation,
)
from app.security.audit import audit_tool_execution
from app.security.stripe import is_stripe_test_secret

logger = get_logger("finance.reconciliation")

class StripeReconciliationWorker:
    """Poll due jobs; database leases coordinate this process with other workers."""

    def __init__(self, interval_seconds: float | None = None, batch_size: int = 10) -> None:
        self.interval_seconds = interval_seconds or settings.stripe_reconciliation_interval_seconds
        self.batch_size = batch_size
        self._task: asyncio.Task | None = None
        self._stopping = False

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def run_once(self) -> dict[str, int]:
        """Process a bounded batch. Exposed for deterministic recovery checks."""
        if not is_stripe_test_secret(settings.stripe_secret_key):
            return {"discovered": 0, "processed": 0, "exhausted": 0}

        now = datetime.now(timezone.utc)
        stale_creation_cutoff = now - timedelta(seconds=LEASE_SECONDS)
        async with async_session_factory() as db:
            result = await db.execute(
                select(PaymentRecord.id, PaymentRecord.owner_user_id)
                .where(
                    PaymentRecord.provider == "stripe",
                    PaymentRecord.status.in_(RECOVERABLE_PAYMENT_STATES),
                    PaymentRecord.reconciliation_job_status.in_(
                        ("pending", "retrying", "running")
                    ),
                    or_(
                        PaymentRecord.reconciliation_next_attempt_at.is_(None),
                        PaymentRecord.reconciliation_next_attempt_at <= now,
                    ),
                    or_(
                        PaymentRecord.status != "checkout_request_pending",
                        PaymentRecord.updated_at <= stale_creation_cutoff,
                    ),
                    or_(
                        PaymentRecord.reconciliation_job_status != "running",
                        PaymentRecord.reconciliation_lease_token.is_(None),
                        PaymentRecord.reconciliation_lease_expires_at.is_(None),
                        PaymentRecord.reconciliation_lease_expires_at <= now,
                    ),
                )
                .order_by(PaymentRecord.reconciliation_next_attempt_at, PaymentRecord.created_at)
                .limit(self.batch_size)
            )
            candidates = list(result.all())

        processed = 0
        exhausted = 0
        for payment_id, owner_user_id in candidates:
            async with async_session_factory() as db:
                payment = await db.get(PaymentRecord, payment_id)
                if payment is None or payment.owner_user_id != owner_user_id:
                    continue
                if payment.reconciliation_count >= settings.stripe_reconciliation_max_attempts:
                    if await self._mark_exhausted(db, payment, now):
                        exhausted += 1
                    continue

                # _reconcile_payment applies the same owner-scoped conditional lease used by
                # the manual endpoint. The synthetic identity stays scoped to this row owner.
                from app.api.chief_of_staff import _reconcile_payment

                try:
                    await _reconcile_payment(
                        payment_id,
                        db,
                        SimpleNamespace(id=owner_user_id),
                    )
                    processed += 1
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Provider errors are recorded by _reconcile_payment before it raises.
                    # Unexpected errors leave the lease durable and therefore recoverable.
                    logger.exception("Payment reconciliation job failed for %s", payment_id)
        return {"discovered": len(candidates), "processed": processed, "exhausted": exhausted}

    async def _mark_exhausted(self, db, payment: PaymentRecord, now: datetime) -> bool:
        previous_status = payment.status
        evidence = (
            "Automatic Stripe reconciliation reached its configured maximum of "
            f"{settings.stripe_reconciliation_max_attempts} attempts. The payment outcome "
            "remains unresolved and its spending reservation is still held; manual provider review is required."
        )
        result = await db.execute(
            update(PaymentRecord)
            .where(
                PaymentRecord.id == payment.id,
                PaymentRecord.owner_user_id == payment.owner_user_id,
                PaymentRecord.status.in_(RECOVERABLE_PAYMENT_STATES),
                PaymentRecord.reconciliation_count >= settings.stripe_reconciliation_max_attempts,
                or_(
                    PaymentRecord.reconciliation_lease_token.is_(None),
                    PaymentRecord.reconciliation_lease_expires_at.is_(None),
                    PaymentRecord.reconciliation_lease_expires_at <= now,
                ),
            )
            .values(
                reconciliation_job_status="exhausted",
                reconciliation_next_attempt_at=None,
                reconciliation_lease_token=None,
                reconciliation_lease_expires_at=None,
                evidence=evidence,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            await db.rollback()
            return False
        await db.refresh(payment)
        reservation = (
            await db.get(PaymentSpendingReservation, payment.approval_id)
            if payment.approval_id
            else None
        )
        db.add(PaymentReconciliationEvent(
            payment_record_id=payment.id,
            source="worker",
            outcome="maximum_attempts_exhausted",
            previous_status=previous_status,
            status=payment.status,
            provider_reference=payment.provider_session_id,
            reservation_status=reservation.status if reservation else None,
            evidence=evidence,
        ))
        await audit_tool_execution(
            db,
            "finance.stripe.reconciliation.exhausted",
            {"payment_id": payment.id},
            evidence,
            "error",
        )
        await db.commit()
        return True

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                result = await self.run_once()
                if result["discovered"]:
                    logger.info("Stripe reconciliation batch: %s", result)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Stripe reconciliation worker cycle failed")
            await asyncio.sleep(self.interval_seconds)


stripe_reconciliation_worker = StripeReconciliationWorker()
