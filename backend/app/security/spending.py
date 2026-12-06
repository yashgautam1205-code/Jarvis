"""Atomic daily payment-budget reservations."""

from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.memory.models import PaymentSpendingReservation


async def reserve_daily_spending(
    db: AsyncSession,
    approval_id: str,
    amount_minor: int,
    currency: str,
    limit_minor: int | None,
) -> None:
    if db.get_bind().dialect.name != "sqlite":
        raise HTTPException(
            status_code=503,
            detail="Atomic spending reservations require the configured SQLite database",
        )
    if amount_minor <= 0 or (limit_minor is not None and amount_minor > limit_minor):
        raise HTTPException(status_code=403, detail="Payment exceeds the configured daily spending limit")

    await db.commit()
    await db.execute(text("BEGIN IMMEDIATE"))

    if await db.get(PaymentSpendingReservation, approval_id) is not None:
        raise HTTPException(
            status_code=409,
            detail="Payment approval was already consumed and has a spending reservation",
        )

    today = datetime.now(timezone.utc).date().isoformat()
    current_spend = await db.scalar(
        select(func.coalesce(func.sum(PaymentSpendingReservation.amount_minor), 0))
        .where(PaymentSpendingReservation.currency == currency)
        .where(
            or_(
                PaymentSpendingReservation.status == "reserved",
                and_(
                    PaymentSpendingReservation.status == "retained",
                    PaymentSpendingReservation.settled_date == today,
                ),
            )
        )
    )
    if limit_minor is not None and int(current_spend or 0) + amount_minor > limit_minor:
        raise HTTPException(status_code=403, detail="Cumulative daily spending limit would be exceeded")

    db.add(PaymentSpendingReservation(
        approval_id=approval_id,
        spending_date=today,
        currency=currency,
        amount_minor=amount_minor,
        status="reserved",
    ))
    await db.flush()


async def release_daily_spending(db: AsyncSession, approval_id: str | None) -> bool:
    if not approval_id:
        return False
    result = await db.execute(
        update(PaymentSpendingReservation)
        .where(
            PaymentSpendingReservation.approval_id == approval_id,
            PaymentSpendingReservation.status == "reserved",
        )
        .values(status="released")
    )
    return result.rowcount == 1


async def retain_daily_spending(db: AsyncSession, approval_id: str | None) -> None:
    if not approval_id:
        return
    settled_date = datetime.now(timezone.utc).date().isoformat()
    await db.execute(
        update(PaymentSpendingReservation)
        .where(
            PaymentSpendingReservation.approval_id == approval_id,
            PaymentSpendingReservation.status.in_(("reserved", "released")),
        )
        .values(status="retained", settled_date=settled_date)
    )
