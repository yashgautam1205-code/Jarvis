"""Parameter-bound, single-use approval handling."""

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.memory.models import ApprovalRequest
from app.security.audit import audit_tool_execution

APPROVAL_TTL = timedelta(minutes=15)


def canonical_parameters(parameters: dict[str, Any]) -> str:
    return json.dumps(parameters, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


async def require_approved_action(
    db: AsyncSession,
    owner_user_id: str,
    approval_id: str | None,
    action_name: str,
    summary: str,
    parameters: dict[str, Any],
    action_category: int = 3,
) -> ApprovalRequest:
    expected_parameters = canonical_parameters(parameters)
    if not approval_id:
        approval = ApprovalRequest(
            action_category=action_category,
            owner_user_id=owner_user_id,
            action_name=action_name,
            summary=summary,
            parameters=expected_parameters,
            expires_at=datetime.now(timezone.utc) + APPROVAL_TTL,
        )
        db.add(approval)
        await db.flush()
        await audit_tool_execution(db, action_name, parameters, "Approval requested", "pending")
        await db.commit()
        return approval

    result = await db.execute(
        select(ApprovalRequest).where(
            ApprovalRequest.id == approval_id,
            ApprovalRequest.owner_user_id == owner_user_id,
        )
    )
    approval = result.scalar_one_or_none()
    if not approval:
        raise HTTPException(status_code=404, detail="Approval request not found")
    if approval.status != "approved":
        raise HTTPException(status_code=409, detail="Approval has not been granted or was already consumed")
    now = datetime.now(timezone.utc)
    expires_at = approval.expires_at
    if expires_at is None:
        raise HTTPException(status_code=409, detail="Approval has expired; request a new approval")
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now:
        approval.status = "expired"
        await db.commit()
        raise HTTPException(status_code=409, detail="Approval has expired; request a new approval")
    if approval.action_name != action_name or approval.action_category != action_category:
        raise HTTPException(status_code=409, detail="Approval does not authorize this action")
    try:
        stored_parameters = json.loads(approval.parameters or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=409, detail="Approval parameters are invalid") from exc
    if canonical_parameters(stored_parameters) != expected_parameters:
        raise HTTPException(status_code=409, detail="Approval does not match these exact action parameters")

    claimed = await db.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.id == approval_id)
        .where(ApprovalRequest.owner_user_id == owner_user_id)
        .where(ApprovalRequest.status == "approved")
        .where(ApprovalRequest.expires_at > now)
        .values(status="consumed", resolved_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Approval was already consumed")
    approval.status = "consumed"
    approval.resolved_at = datetime.now(timezone.utc)
    await db.commit()
    return approval
