"""Conservative credit estimates and persistent Olostep usage reservations."""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.memory.models import ResearchOperation

_reservation_lock = asyncio.Lock()
_reservation_lock_loop = None
_ESTIMATES = {
    "olostep_search": 15,
    "olostep_scrape": 1,
    "olostep_answer": 20,
    "olostep_map": 1,
}


class ResearchBudgetExceeded(Exception):
    """Raised before a provider call that would exceed the configured budget."""


def estimate_credits(tool_name: str, parameters: dict[str, Any]) -> int | None:
    """Return a documented forecast, never a provider-reported charge or balance."""
    if tool_name in _ESTIMATES:
        if tool_name == "olostep_scrape":
            formats = parameters.get("formats")
            if formats not in (None, ["markdown"]):
                return None
        return _ESTIMATES[tool_name]
    if tool_name == "olostep_crawl":
        pages = parameters.get("max_pages", 10)
        if isinstance(pages, int) and not isinstance(pages, bool) and 1 <= pages <= 100:
            return pages
        return None
    if tool_name == "search_web":
        pages = parameters.get("max_pages", 4)
        if not isinstance(pages, int) or isinstance(pages, bool) or not 1 <= pages <= 4:
            return None
        # Search has a documented 15-credit base; inline markdown extraction is
        # budgeted at the documented typical one credit per requested page.
        return 15 + pages
    return None


async def reserve_credits(
    db: AsyncSession,
    tool_name: str,
    parameters: dict[str, Any],
    *,
    owner_user_id: str = "local-user",
) -> tuple[str, int, str | None]:
    """Persist an estimate before the external call and enforce the global cap."""
    estimate = estimate_credits(tool_name, parameters)
    if estimate is None:
        raise ResearchBudgetExceeded("The operation has no safe credit estimate and was not started.")

    await db.commit()
    lock = _current_reservation_lock()
    async with lock:
        actual, reserved = await _recent_usage(db)
        if actual + reserved + estimate > settings.olostep_global_credit_budget:
            raise ResearchBudgetExceeded(
                "The configured global Olostep credit budget would be exceeded; no provider request was sent."
            )
        operation = ResearchOperation(
            owner_user_id=owner_user_id,
            operation=_operation_name(tool_name),
            status="pending",
            credits_reserved=estimate,
            usage_status="estimated",
        )
        db.add(operation)
        await db.flush()
        operation_id = operation.id
        await db.commit()

        used_with_reservations = actual + reserved + estimate
        warning = _warning_for_usage(used_with_reservations)
        return operation_id, estimate, warning


def _current_reservation_lock() -> asyncio.Lock:
    global _reservation_lock, _reservation_lock_loop
    loop = asyncio.get_running_loop()
    if _reservation_lock_loop is not loop:
        _reservation_lock = asyncio.Lock()
        _reservation_lock_loop = loop
    return _reservation_lock


async def usage_snapshot(db: AsyncSession) -> tuple[int, int]:
    """Return provider-reported usage and outstanding estimates separately."""
    return await _recent_usage(db)


async def usage_warning(db: AsyncSession) -> str | None:
    actual, reserved = await _recent_usage(db)
    return _warning_for_usage(actual + reserved)


async def mark_reservation_uncertain(db: AsyncSession, operation_id: str) -> None:
    operation = await db.get(ResearchOperation, operation_id)
    if operation is None:
        return
    operation.status = "uncertain"
    operation.usage_status = "unknown"
    operation.completed_at = datetime.now(timezone.utc)


async def _recent_usage(db: AsyncSession) -> tuple[int, int]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.olostep_global_budget_period_days)
    actual, reserved = (
        await db.execute(
            select(
                func.coalesce(func.sum(ResearchOperation.credits_consumed), 0),
                func.coalesce(func.sum(ResearchOperation.credits_reserved), 0),
            ).where(
                ResearchOperation.provider == "olostep",
                ResearchOperation.started_at >= cutoff,
            )
        )
    ).one()
    return int(actual), int(reserved)


def _warning_for_usage(used_with_reservations: int) -> str | None:
    return budget_warning(
        used_with_reservations,
        settings.olostep_global_credit_budget,
        "Olostep usage plus estimated reservations",
    )


def budget_warning(used: int, budget: int, label: str) -> str | None:
    reached = [level for level in (50, 75, 90) if used * 100 / budget >= level]
    if not reached:
        return None
    thresholds = ", ".join(f"{level}%" for level in reached)
    return f"{label} reached configured budget warning thresholds: {thresholds}; actual usage may differ."


def _operation_name(tool_name: str) -> str:
    if tool_name == "search_web":
        return "search"
    return tool_name.removeprefix("olostep_")
