"""Persistent Chief-of-Staff task, approval, workflow and data APIs."""

import json
import re
import uuid
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from app.core.database import get_db
from app.core.config import settings
from app.memory.models import (
    AgentPlan,
    AgentPlanStep,
    Booking,
    Reminder,
    ReminderNotification,
    NotificationDelivery,
    NotificationPreference,
    DailyBriefing,
    PaymentRecord,
    PaymentReconciliationEvent,
    PaymentSpendingReservation,
    StripeWebhookEvent,
    ApprovalRequest,
    ConnectedAccount,
    DocumentRecord,
    FinanceItem,
    RefundItem,
    Setting,
    Workflow,
    WorkflowActionExecution,
    WorkflowExecutionAttempt,
    WorkflowRecoveryEvent,
    WorkflowRun,
    LocalUser,
    Conversation,
    Message,
    ResearchRun,
    ResearchSource,
    ResearchOperation,
    ResearchCacheEntry,
)
from app.security.audit import audit_tool_execution
from app.security.approvals import APPROVAL_TTL, canonical_parameters, require_approved_action
from app.security.desktop_access import get_desktop_owner as get_current_user
from app.security.spending import release_daily_spending, reserve_daily_spending, retain_daily_spending
from app.security.stripe import is_stripe_test_secret, verify_stripe_webhook_signature
from app.tools.registry import tool_registry
from app.core.workflow_engine import execute_workflow_run
from app.core.payment_reconciliation_policy import LEASE_SECONDS, retry_delay_seconds
from app.services.reminder_recurrence import get_timezone, normalize_local_datetime

router = APIRouter()
stripe_webhook_router = APIRouter()


class ApprovalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_category: int = Field(ge=1, le=5)
    action_name: str = Field(min_length=1, max_length=100)
    summary: str = Field(min_length=1, max_length=2000)
    parameters: dict[str, Any] = Field(default_factory=dict)


class ApprovalResolve(BaseModel):
    decision: str = Field(pattern="^(approved|rejected|revoked)$")


class WorkflowCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=4000)
    trigger_type: str = Field(default="manual", pattern="^(manual|schedule|event)$")
    trigger_config: dict[str, Any] = Field(default_factory=dict)
    actions: list[dict[str, Any]] = Field(default_factory=list)
    enabled: bool = True
    schedule_seconds: Optional[int] = Field(default=None, ge=60, le=31_536_000)
    dependencies: list[str] = Field(default_factory=list)
    max_retries: int = Field(default=3, ge=0, le=10)
    timeout_seconds: int = Field(default=300, ge=1, le=3600)


class WorkflowRecoveryRequest(BaseModel):
    resolution: str = Field(pattern="^(retry|mark_completed|cancel)$")
    evidence: str = Field(min_length=8, max_length=4000)
    confirm_not_executed: bool = False


class ConnectedAccountCreate(BaseModel):
    provider: str = Field(min_length=1, max_length=50)
    account_label: Optional[str] = Field(default=None, max_length=255)


class FinanceItemCreate(BaseModel):
    item_type: str = Field(pattern="^(bill|receipt|expense|recurring)$")
    title: str = Field(min_length=1, max_length=255)
    amount: Optional[float] = Field(default=None, ge=0)
    currency: str = Field(default="USD", min_length=3, max_length=10)
    due_at: Optional[datetime] = None
    status: str = Field(default="pending", max_length=20)
    evidence: Optional[str] = None


class RefundItemCreate(BaseModel):
    merchant: str = Field(min_length=1, max_length=255)
    order_id: Optional[str] = Field(default=None, max_length=255)
    amount: Optional[float] = Field(default=None, ge=0)
    currency: str = Field(default="USD", min_length=3, max_length=10)
    status: str = Field(default="tracking", max_length=30)
    evidence: Optional[str] = None
    next_follow_up_at: Optional[datetime] = None


class DocumentCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    document_type: str = Field(default="document", max_length=50)
    source_path: Optional[str] = None
    summary: Optional[str] = None


class AgentPlanStepCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: uuid.UUID | None = None
    agent: str = Field(default="orchestrator", min_length=1, max_length=50)
    action: str = Field(min_length=1, max_length=100)
    parameters: dict[str, Any] = Field(default_factory=dict)
    dependencies: list[uuid.UUID] = Field(default_factory=list, max_length=50)


class AgentPlanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    original_request: str = Field(min_length=1, max_length=20000)
    steps: list[AgentPlanStepCreate] = Field(min_length=1, max_length=50)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _document_storage_root() -> Path:
    root = Path(settings.database_path).resolve().parent / "documents"
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def _pdf_field_details(fields: dict[str, Any]) -> list[dict[str, Any]]:
    details = []
    for name, field in fields.items():
        field_type = str(field.get("/FT", ""))
        raw_options = field.get("/Opt", [])
        options = []
        if isinstance(raw_options, (list, tuple)):
            for option in raw_options:
                if isinstance(option, (list, tuple)) and option:
                    options.append(str(option[0]))
                else:
                    options.append(str(option))
        flags = int(field.get("/Ff", 0) or 0)
        details.append({
            "name": name,
            "label": str(field.get("/TU") or field.get("/T") or name),
            "type": field_type,
            "required": bool(flags & 2),
            "current_value": str(field.get("/V", "")),
            "options": options,
        })
    return details


def _pdf_mapping_suggestions(fields: dict[str, Any], text: str) -> list[dict[str, Any]]:
    lines = text.splitlines()
    suggestions = []
    for name, field in fields.items():
        label = str(field.get("/TU") or field.get("/T") or name)
        normalized_label = " ".join(re.sub(r"[^a-z0-9]+", " ", label.lower()).split())
        matches = []
        for line in lines:
            match = re.match(r"^\s*(.*?)\s*[:\-]\s*(.*?)\s*$", line)
            if not match:
                continue
            candidate_label = " ".join(
                re.sub(r"[^a-z0-9]+", " ", match.group(1).lower()).split()
            )
            value = match.group(2).strip()
            if candidate_label == normalized_label and value:
                matches.append(value)
        unique_matches = list(dict.fromkeys(matches))
        if len(unique_matches) == 1:
            suggestions.append({
                "field": name,
                "suggested_value": unique_matches[0],
                "source": "extracted_text_unconfirmed",
                "requires_user_confirmation": True,
            })
        elif len(unique_matches) > 1:
            suggestions.append({
                "field": name,
                "suggested_value": None,
                "source": "extracted_text",
                "status": "ambiguous",
                "requires_user_confirmation": True,
            })
        else:
            suggestions.append({
                "field": name,
                "suggested_value": None,
                "source": None,
                "status": "needs_user_input",
                "requires_user_confirmation": True,
            })
    return suggestions


def _retention_cutoffs() -> dict[str, datetime]:
    today = datetime.now(timezone.utc).date()
    periods = {
        "conversations": 365,
        "research_runs": 90,
        "notifications": 90,
        "documents": 365,
    }
    return {
        name: datetime.combine(today - timedelta(days=days), datetime.min.time(), timezone.utc)
        for name, days in periods.items()
    }


async def _retention_counts(
    db: AsyncSession,
    owner_user_id: str,
    cutoffs: dict[str, datetime],
) -> dict[str, int]:
    conversation_count = await db.scalar(
        select(func.count(Conversation.id)).where(
            Conversation.updated_at < cutoffs["conversations"]
        )
    )
    research_count = await db.scalar(
        select(func.count(ResearchRun.id)).where(
            ResearchRun.owner_user_id == owner_user_id,
            ResearchRun.created_at < cutoffs["research_runs"],
            ResearchRun.status.notin_(("pending", "running", "in_progress")),
        )
    )
    notification_count = await db.scalar(
        select(func.count(ReminderNotification.id)).where(
            ReminderNotification.owner_user_id == owner_user_id,
            ReminderNotification.delivered_at < cutoffs["notifications"],
            or_(
                ReminderNotification.read_at.is_not(None),
                ReminderNotification.completed_at.is_not(None),
            ),
        )
    )
    document_count = await db.scalar(
        select(func.count(DocumentRecord.id)).where(
            DocumentRecord.updated_at < cutoffs["documents"]
        )
    )
    return {
        "conversations": int(conversation_count or 0),
        "research_runs": int(research_count or 0),
        "notifications": int(notification_count or 0),
        "documents": int(document_count or 0),
    }


@router.get("/approvals")
async def list_approvals(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.owner_user_id == current_user.id)
        .order_by(ApprovalRequest.created_at.desc())
    )
    return [
        {
            "id": item.id,
            "action_category": item.action_category,
            "action_name": item.action_name,
            "summary": item.summary,
            "parameters": json.loads(item.parameters) if item.parameters else {},
            "status": item.status,
            "created_at": item.created_at.isoformat(),
            "expires_at": item.expires_at.isoformat() if item.expires_at else None,
            "resolved_at": item.resolved_at.isoformat() if item.resolved_at else None,
        }
        for item in result.scalars().all()
    ]


@router.post("/approvals", status_code=201)
async def create_approval(
    payload: ApprovalCreate,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    item = ApprovalRequest(
        owner_user_id=current_user.id,
        action_category=payload.action_category,
        action_name=payload.action_name,
        summary=payload.summary,
        parameters=json.dumps(payload.parameters),
    )
    db.add(item)
    await db.flush()
    await audit_tool_execution(db, payload.action_name, payload.parameters, "Approval requested", "pending")
    await db.commit()
    return {"id": item.id, "status": item.status}


@router.post("/approvals/{approval_id}/resolve")
async def resolve_approval(
    approval_id: str,
    payload: ApprovalResolve,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(ApprovalRequest).where(
            ApprovalRequest.id == approval_id,
            ApprovalRequest.owner_user_id == current_user.id,
        )
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Approval request not found")
    if item.status != "pending":
        raise HTTPException(status_code=409, detail="Approval request already resolved")
    if item.expires_at is None or (
        item.expires_at.replace(tzinfo=timezone.utc)
        if item.expires_at.tzinfo is None
        else item.expires_at
    ) <= _utcnow():
        item.status = "expired"
        await db.commit()
        raise HTTPException(status_code=409, detail="Approval has expired; request a new approval")
    item.status = payload.decision
    item.resolved_at = _utcnow()
    await db.flush()
    await audit_tool_execution(db, item.action_name, json.loads(item.parameters or "{}"), payload.decision, payload.decision)
    await db.commit()
    return {
        "id": item.id,
        "status": item.status,
        "expires_at": item.expires_at.isoformat() if item.expires_at else None,
    }


@router.get("/workflows")
async def list_workflows(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(Workflow).order_by(Workflow.created_at.desc()))
    return [
        {
            "id": item.id,
            "name": item.name,
            "description": item.description,
            "trigger_type": item.trigger_type,
            "trigger_config": json.loads(item.trigger_config),
            "actions": json.loads(item.actions),
            "enabled": item.enabled,
            "next_run_at": item.next_run_at.isoformat() if item.next_run_at else None,
            "schedule_seconds": item.schedule_seconds,
            "dependencies": json.loads(item.dependencies),
            "retry_count": item.retry_count,
            "max_retries": item.max_retries,
            "timeout_seconds": item.timeout_seconds,
        }
        for item in result.scalars().all()
    ]


@router.post("/workflows", status_code=201)
async def create_workflow(
    payload: WorkflowCreate,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    item = Workflow(
        name=payload.name,
        description=payload.description,
        trigger_type=payload.trigger_type,
        trigger_config=json.dumps(payload.trigger_config),
        actions=json.dumps(payload.actions),
        enabled=payload.enabled,
        schedule_seconds=payload.schedule_seconds,
        dependencies=json.dumps(payload.dependencies),
        max_retries=payload.max_retries,
        timeout_seconds=payload.timeout_seconds,
        next_run_at=_utcnow() if payload.schedule_seconds else None,
    )
    db.add(item)
    await db.flush()
    await audit_tool_execution(db, "workflow.create", {"name": payload.name}, "Workflow created", "success")
    await db.commit()
    return {"id": item.id, "name": item.name, "enabled": item.enabled}


@router.post("/workflows/{workflow_id}/run")
async def run_workflow(
    workflow_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(Workflow).where(Workflow.id == workflow_id))
    workflow = result.scalar_one_or_none()
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")
    if not workflow.enabled:
        raise HTTPException(status_code=409, detail="Workflow is disabled")

    run = WorkflowRun(
        workflow_id=workflow.id,
        owner_user_id=current_user.id,
        status="pending",
        progress=0,
        started_at=_utcnow(),
        timeout_seconds=workflow.timeout_seconds,
    )
    db.add(run)
    await db.commit()
    result = await execute_workflow_run(db, workflow, run)
    await audit_tool_execution(db, "workflow.run", {"workflow_id": workflow_id}, run.result or run.error or "", run.status)
    await db.commit()
    return result


@router.get("/workflows/{workflow_id}/runs")
async def list_workflow_runs(
    workflow_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_id == workflow_id)
        .where(WorkflowRun.owner_user_id == current_user.id)
        .order_by(WorkflowRun.created_at.desc())
    )
    runs = list(result.scalars().all())
    output = []
    for run in runs:
        action_result = await db.execute(
            select(WorkflowActionExecution)
            .where(WorkflowActionExecution.workflow_run_id == run.id)
            .order_by(WorkflowActionExecution.action_index)
        )
        action_states = list(action_result.scalars().all())
        actions = []
        for state in action_states:
            attempts_result = await db.execute(
                select(WorkflowExecutionAttempt)
                .where(WorkflowExecutionAttempt.action_execution_id == state.id)
                .order_by(WorkflowExecutionAttempt.attempt_number)
            )
            attempts = list(attempts_result.scalars().all())
            actions.append({
                "action_index": state.action_index,
                "action_name": state.action_name,
                "status": state.status,
                "attempt_count": state.attempt_count,
                "approval_id": state.approval_id,
                "error": state.error,
                "attempts": [
                    {
                        "attempt_number": attempt.attempt_number,
                        "outcome": attempt.outcome,
                        "error": attempt.error,
                        "is_recovery": attempt.is_recovery,
                        "started_at": attempt.started_at.isoformat(),
                        "completed_at": attempt.completed_at.isoformat() if attempt.completed_at else None,
                    }
                    for attempt in attempts
                ],
            })
        recovery_result = await db.execute(
            select(WorkflowRecoveryEvent, WorkflowActionExecution.action_index)
            .join(
                WorkflowActionExecution,
                WorkflowActionExecution.id == WorkflowRecoveryEvent.action_execution_id,
            )
            .where(WorkflowRecoveryEvent.workflow_run_id == run.id)
            .order_by(WorkflowRecoveryEvent.created_at)
        )
        recovery_events = [
            {
                "action_index": action_index,
                "resolution": event.resolution,
                "evidence": event.evidence,
                "created_at": event.created_at.isoformat(),
            }
            for event, action_index in recovery_result.all()
        ]
        output.append({
            "id": run.id,
            "status": run.status,
            "progress": run.progress,
            "error": run.error,
            "created_at": run.created_at.isoformat(),
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "actions": actions,
            "recovery_history": recovery_events,
        })
    return output


@router.post("/workflows/{workflow_id}/runs/{run_id}/pause")
async def pause_workflow_run(
    workflow_id: str,
    run_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(WorkflowRun)
        .where(
            WorkflowRun.id == run_id,
            WorkflowRun.workflow_id == workflow_id,
            WorkflowRun.owner_user_id == current_user.id,
        )
    )
    run = result.scalar_one_or_none()
    if run is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if run.status == "paused":
        return {"run_id": run.id, "status": run.status, "pause_requested": False}
    if run.status not in {"pending", "running", "awaiting_approval", "recovery_pending"}:
        raise HTTPException(status_code=409, detail="Workflow run cannot be paused in its current state")

    run.pause_requested = True
    if run.status != "running":
        run.status = "paused"
        run.completed_at = None
        run.error = "Paused by user"
    await audit_tool_execution(
        db,
        "workflow.run.pause",
        {"workflow_id": workflow_id, "run_id": run_id},
        "Workflow pause requested; an active action will finish before pausing",
        "success",
    )
    await db.commit()
    return {
        "run_id": run.id,
        "status": run.status,
        "pause_requested": run.status == "running",
    }


@router.post("/workflows/{workflow_id}/runs/{run_id}/resume")
async def resume_workflow_run(
    workflow_id: str,
    run_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(Workflow, WorkflowRun)
        .join(WorkflowRun, WorkflowRun.workflow_id == Workflow.id)
        .where(
            Workflow.id == workflow_id,
            WorkflowRun.id == run_id,
            WorkflowRun.owner_user_id == current_user.id,
        )
    )
    pair = result.one_or_none()
    if pair is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    workflow, run = pair
    if run.status != "paused":
        raise HTTPException(status_code=409, detail="Workflow run is not paused")
    if not workflow.enabled or workflow.cancelled_at:
        raise HTTPException(status_code=409, detail="Workflow is disabled or cancelled")

    run.pause_requested = False
    run.status = "recovery_pending"
    run.completed_at = None
    run.error = None
    await audit_tool_execution(
        db,
        "workflow.run.resume",
        {"workflow_id": workflow_id, "run_id": run_id},
        "Workflow resume queued for the persistent scheduler",
        "success",
    )
    await db.commit()
    return {"run_id": run.id, "status": run.status, "resume_queued": True}


@router.post("/workflows/{workflow_id}/runs/{run_id}/recover")
async def recover_workflow_run(
    workflow_id: str,
    run_id: str,
    payload: WorkflowRecoveryRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(Workflow, WorkflowRun)
        .join(WorkflowRun, WorkflowRun.workflow_id == Workflow.id)
        .where(Workflow.id == workflow_id, WorkflowRun.id == run_id)
        .where(WorkflowRun.owner_user_id == current_user.id)
    )
    pair = result.one_or_none()
    if pair is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    workflow, run = pair
    state_result = await db.execute(
        select(WorkflowActionExecution)
        .where(WorkflowActionExecution.workflow_run_id == run.id)
        .where(WorkflowActionExecution.status == "recovery_review_required")
        .order_by(WorkflowActionExecution.action_index)
    )
    state = state_result.scalars().first()
    if run.status != "recovery_review_required" or state is None:
        raise HTTPException(status_code=409, detail="This workflow run does not require manual recovery")

    db.add(WorkflowRecoveryEvent(
        workflow_run_id=run.id,
        action_execution_id=state.id,
        owner_user_id=current_user.id,
        resolution=payload.resolution,
        evidence=payload.evidence,
    ))
    await audit_tool_execution(
        db,
        "workflow.recovery.resolve",
        {"workflow_id": workflow.id, "run_id": run.id, "resolution": payload.resolution},
        "Manual workflow recovery decision recorded",
        "success",
    )

    if payload.resolution == "cancel":
        state.status = "cancelled"
        state.error = payload.evidence
        run.status = "cancelled"
        run.pause_requested = False
        run.error = payload.evidence
        run.completed_at = _utcnow()
        await db.commit()
        return {"run_id": run.id, "status": run.status}

    if payload.resolution == "mark_completed":
        state.status = "completed"
        state.result = json.dumps({"manually_verified": True, "evidence": payload.evidence})
        state.error = None
        run.pause_requested = False
        run.status = "recovery_pending"
        run.error = None
        await db.commit()
        return await execute_workflow_run(db, workflow, run, is_recovery=True)

    if not payload.confirm_not_executed:
        raise HTTPException(
            status_code=400,
            detail="Confirm that the external action did not execute before requesting a retry",
        )
    state.status = "pending"
    state.error = f"User verified not executed: {payload.evidence}"
    state.approval_id = None
    run.pause_requested = False
    run.status = "recovery_pending"
    run.error = None
    run.cancellation_requested = False
    await db.commit()
    return await execute_workflow_run(db, workflow, run, is_recovery=True)


@router.patch("/workflows/{workflow_id}")
async def update_workflow(
    workflow_id: str,
    enabled: bool,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(Workflow).where(Workflow.id == workflow_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Workflow not found")
    item.enabled = enabled
    await db.flush()
    await db.commit()
    return {"id": item.id, "enabled": item.enabled}


@router.delete("/workflows/{workflow_id}")
async def delete_workflow(
    workflow_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(Workflow).where(Workflow.id == workflow_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Workflow not found")
    await db.delete(item)
    await db.commit()
    return {"deleted": True}


@router.get("/accounts")
async def list_accounts(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(ConnectedAccount).order_by(ConnectedAccount.created_at.desc()))
    return [
        {"id": item.id, "provider": item.provider, "account_label": item.account_label, "status": item.status, "scopes": json.loads(item.scopes) if item.scopes else []}
        for item in result.scalars().all()
    ]


@router.post("/accounts", status_code=201)
async def create_account(payload: ConnectedAccountCreate, db: AsyncSession = Depends(get_db)):
    item = ConnectedAccount(provider=payload.provider.lower(), account_label=payload.account_label)
    db.add(item)
    await db.flush()
    await db.commit()
    return {"id": item.id, "provider": item.provider, "status": item.status}


@router.get("/finance")
async def list_finance(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(FinanceItem).order_by(FinanceItem.created_at.desc()))
    return [
        {"id": item.id, "item_type": item.item_type, "title": item.title, "amount": item.amount, "currency": item.currency, "due_at": item.due_at.isoformat() if item.due_at else None, "status": item.status}
        for item in result.scalars().all()
    ]


@router.post("/finance", status_code=201)
async def create_finance(payload: FinanceItemCreate, db: AsyncSession = Depends(get_db)):
    item = FinanceItem(**payload.model_dump())
    db.add(item)
    await db.flush()
    await db.commit()
    return {"id": item.id, "status": item.status}


class PaymentRequest(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    amount: float = Field(gt=0)
    currency: str = Field(default="USD", min_length=3, max_length=10)
    payee: str = Field(min_length=1, max_length=255)
    evidence: str | None = None


class RefundUpdate(BaseModel):
    status: str = Field(min_length=1, max_length=30)
    evidence: str | None = None
    next_follow_up_at: datetime | None = None


class RefundFollowUp(BaseModel):
    recipient: str = Field(min_length=3, max_length=500)
    subject: str = Field(min_length=1, max_length=998)
    body: str = Field(min_length=1, max_length=100000)
    approval_id: str | None = None


class PDFFillRequest(BaseModel):
    fields: dict[str, str] = Field(default_factory=dict, max_length=200)
    approval_id: str | None = None

    @field_validator("fields")
    @classmethod
    def validate_pdf_field_values(cls, values: dict[str, str]) -> dict[str, str]:
        if any(
            not name or len(name) > 200 or len(value) > 4096 or "\x00" in value
            for name, value in values.items()
        ):
            raise ValueError("PDF field names or values exceed the supported limits")
        return values


class DocumentSubmitRequest(BaseModel):
    destination: str = Field(min_length=3, max_length=2000)
    approval_id: str | None = None


class RetentionPurgeRequest(BaseModel):
    approval_id: str | None = None


class BookingCreate(BaseModel):
    provider: str = Field(min_length=1, max_length=100)
    service: str = Field(min_length=1, max_length=255)
    scheduled_at: Optional[datetime] = None
    timezone: str = Field(default="UTC", max_length=100)


class BookingConfirm(BaseModel):
    confirmation_id: str = Field(min_length=1, max_length=255)
    evidence: str = Field(min_length=1, max_length=4000)


class BookingCancel(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)
    approval_id: str | None = None


class ReminderCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    details: Optional[str] = Field(default=None, max_length=4000)
    remind_at: datetime
    timezone: str = Field(default="UTC", min_length=1, max_length=100)
    recurrence: Literal["daily", "weekly", "monthly", "interval"] | None = None
    weekdays: list[int] | None = Field(default=None, min_length=1, max_length=7)
    interval_minutes: int | None = Field(default=None, ge=1, le=525600)
    ends_at: datetime | None = None
    max_occurrences: int | None = Field(default=None, ge=1, le=10000)
    source_type: Optional[str] = Field(default=None, max_length=50)
    source_id: Optional[str] = Field(default=None, max_length=36)

    @model_validator(mode="after")
    def validate_recurrence(self):
        try:
            get_timezone(self.timezone)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        if self.weekdays is not None and (
            self.recurrence != "weekly"
            or any(day < 0 or day > 6 for day in self.weekdays)
            or len(set(self.weekdays)) != len(self.weekdays)
        ):
            raise ValueError("Weekdays are only valid for weekly recurrence and must be unique values from 0 to 6")
        if self.recurrence == "weekly" and not self.weekdays:
            raise ValueError("Weekly recurrence requires at least one weekday")
        if self.recurrence == "interval" and self.interval_minutes is None:
            raise ValueError("Custom interval recurrence requires interval_minutes")
        if self.recurrence != "interval" and self.interval_minutes is not None:
            raise ValueError("interval_minutes is only valid for custom interval recurrence")
        if self.recurrence is None and (self.weekdays or self.ends_at or self.max_occurrences):
            raise ValueError("Recurrence limits and weekdays require a recurrence rule")
        tz = get_timezone(self.timezone)
        try:
            start = normalize_local_datetime(self.remind_at, tz)
            if self.ends_at is not None:
                end = normalize_local_datetime(self.ends_at, tz)
                if end <= start:
                    raise ValueError("ends_at must be later than remind_at")
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return self


class ReminderSnooze(BaseModel):
    minutes: int = Field(ge=5, le=10080)


class NotificationPreferencesUpdate(BaseModel):
    enabled_channels: list[Literal["in_app", "desktop", "email"]] = Field(
        min_length=1, max_length=3
    )
    timezone: str = Field(min_length=1, max_length=100)
    quiet_hours_start: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    quiet_hours_end: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    priority: Literal["low", "normal", "high"] = "normal"
    snooze_minutes: int = Field(default=5, ge=5, le=10080)

    @model_validator(mode="after")
    def validate_preferences(self):
        if len(set(self.enabled_channels)) != len(self.enabled_channels):
            raise ValueError("Notification channels must be unique")
        if ("in_app" not in self.enabled_channels):
            raise ValueError("In-app notifications cannot be disabled")
        if (self.quiet_hours_start is None) != (self.quiet_hours_end is None):
            raise ValueError("Both quiet-hours times must be provided together")
        try:
            get_timezone(self.timezone)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return self


class DesktopDeliveryAck(BaseModel):
    success: bool
    error: str | None = Field(default=None, max_length=300)


class SpendingLimitRequest(BaseModel):
    daily_limit: float = Field(gt=0)
    currency: str = Field(default="USD", min_length=3, max_length=10)


class PaymentCheckoutRequest(BaseModel):
    amount: float = Field(gt=0)
    currency: str = Field(default="USD", min_length=3, max_length=10)
    description: str = Field(min_length=1, max_length=500)
    success_url: str = Field(min_length=10, max_length=2000)
    cancel_url: str = Field(min_length=10, max_length=2000)
    approval_id: str | None = None


def _amount_to_minor(amount: float | Decimal) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@router.post("/finance/payment-request", status_code=201)
async def create_payment_request(
    payload: PaymentRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    limit_result = await db.execute(select(Setting).where(Setting.key == "finance.daily_limit"))
    limit_setting = limit_result.scalar_one_or_none()
    currency_result = await db.execute(select(Setting).where(Setting.key == "finance.currency"))
    currency_setting = currency_result.scalar_one_or_none()
    if currency_setting and payload.currency.upper() != currency_setting.value.upper():
        raise HTTPException(
            status_code=403,
            detail=f"Payment currency must match the configured spending-limit currency ({currency_setting.value})",
        )
    if limit_setting:
        try:
            limit = float(limit_setting.value)
        except ValueError:
            limit = 0.0
        if payload.amount > limit:
            raise HTTPException(
                status_code=403,
                detail=f"Payment exceeds the configured daily spending limit of {limit:.2f}",
            )
    approval = ApprovalRequest(
        owner_user_id=current_user.id,
        action_category=4,
        action_name="finance.payment",
        summary=f"Payment of {payload.amount:.2f} {payload.currency} to {payload.payee}",
        parameters=json.dumps(payload.model_dump()),
    )
    db.add(approval)
    await db.flush()
    await audit_tool_execution(
        db,
        "finance.payment.request",
        {"amount": payload.amount, "currency": payload.currency, "payee": payload.payee},
        "Payment approval requested; no payment provider executed",
        "pending",
    )
    await db.commit()
    return {
        "approval_id": approval.id,
        "status": "pending",
        "executed": False,
        "message": "No payment was executed. A configured regulated payment provider is required.",
    }


@router.get("/finance/payment-provider/status")
async def payment_provider_status():
    from app.core.config import settings
    test_mode = is_stripe_test_secret(settings.stripe_secret_key)
    webhook_configured = bool(
        settings.stripe_webhook_secret
        and settings.stripe_webhook_secret.startswith("whsec_")
    )
    return {
        "configured": test_mode,
        "webhook_configured": webhook_configured,
        "provider_test_verification_ready": test_mode and webhook_configured,
        "missing": [
            name
            for name, present in (
                ("STRIPE_SECRET_KEY (sk_test_...)", test_mode),
                ("STRIPE_WEBHOOK_SECRET (whsec_...)", webhook_configured),
            )
            if not present
        ],
        "executed": False,
        "provider": "stripe" if test_mode else None,
        "test_mode": test_mode,
        "test_mode_required": True,
        "background_reconciliation_enabled": test_mode,
        "reconciliation_interval_seconds": settings.stripe_reconciliation_interval_seconds,
        "reconciliation_max_attempts": settings.stripe_reconciliation_max_attempts,
        "limitations": [
            "No banking credentials are collected or stored",
            "Checkout accepts Stripe test-mode credentials only",
            "Level 4 payment approval is mandatory",
            "Cumulative daily spending limits include outstanding reservations",
            "Unresolved reservations remain held after automatic retries are exhausted",
        ],
    }


async def _record_payment_event(
    db: AsyncSession,
    payment: PaymentRecord,
    source: str,
    outcome: str,
    previous_status: str | None,
) -> None:
    reservation = (
        await db.get(PaymentSpendingReservation, payment.approval_id)
        if payment.approval_id
        else None
    )
    db.add(PaymentReconciliationEvent(
        payment_record_id=payment.id,
        source=source,
        outcome=outcome,
        previous_status=previous_status,
        status=payment.status,
        provider_reference=payment.provider_session_id,
        reservation_status=reservation.status if reservation else None,
        evidence=payment.evidence or outcome,
    ))


def _stripe_checkout_payload(payment: PaymentRecord) -> dict[str, str]:
    if not payment.approval_id or not payment.success_url or not payment.cancel_url:
        raise ValueError("Stored Checkout request is incomplete")
    return {
        "mode": "payment",
        "client_reference_id": payment.approval_id,
        "metadata[jarvis_approval_id]": payment.approval_id,
        "success_url": payment.success_url,
        "cancel_url": payment.cancel_url,
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": payment.currency.lower(),
        "line_items[0][price_data][unit_amount]": str(_amount_to_minor(payment.amount)),
        "line_items[0][price_data][product_data][name]": payment.description,
    }


def _valid_checkout_session_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.startswith("cs_")
        and len(value) <= 255
        and all(
            (character.isascii() and character.isalnum()) or character == "_"
            for character in value
        )
    )


def _valid_checkout_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.hostname == "checkout.stripe.com"


async def _finish_payment_reconciliation(
    db: AsyncSession,
    payment: PaymentRecord,
    lease_token: str,
    status: str,
    evidence: str,
    provider_session_id: str | None = None,
    checkout_url: str | None = None,
    error_detail: str | None = None,
):
    await db.refresh(payment)
    if payment.reconciliation_lease_token != lease_token:
        return {
            "id": payment.id,
            "status": payment.status,
            "payment_executed": payment.status == "paid",
            "evidence": payment.evidence,
            "reconciliation_in_progress": payment.reconciliation_lease_token is not None,
        }

    previous_status = payment.status
    if provider_session_id:
        payment.provider_session_id = provider_session_id
    if checkout_url and _valid_checkout_url(checkout_url):
        payment.checkout_url = checkout_url

    terminal_statuses = {"paid", "expired", "failed", "creation_failed"}
    if payment.status == "paid":
        final_status = "paid"
    elif status == "paid":
        final_status = "paid"
    elif payment.status in terminal_statuses:
        final_status = payment.status
    else:
        final_status = status

    payment.status = final_status
    if previous_status not in {"paid", "expired", "failed", "creation_failed"} or final_status == "paid":
        payment.evidence = evidence
    if final_status == "paid":
        await retain_daily_spending(db, payment.approval_id)
    elif final_status in {"expired", "failed", "creation_failed"}:
        await release_daily_spending(db, payment.approval_id)

    now = _utcnow()
    payment.last_reconciled_at = now
    payment.reconciliation_lease_token = None
    payment.reconciliation_lease_expires_at = None
    payment.updated_at = now
    if payment.status in {"paid", "expired", "failed", "creation_failed"}:
        payment.reconciliation_job_status = "complete"
        payment.reconciliation_next_attempt_at = None
    elif payment.status == "verification_failed":
        payment.reconciliation_job_status = "manual_review"
        payment.reconciliation_next_attempt_at = None
    elif payment.reconciliation_count >= settings.stripe_reconciliation_max_attempts:
        payment.reconciliation_job_status = "exhausted"
        payment.reconciliation_next_attempt_at = None
        payment.evidence = (
            f"{evidence} Automatic reconciliation reached its configured maximum of "
            f"{settings.stripe_reconciliation_max_attempts} attempts; the reservation remains held "
            "until manual provider review."
        )
    else:
        payment.reconciliation_job_status = "retrying"
        payment.reconciliation_next_attempt_at = now + timedelta(
            seconds=retry_delay_seconds(payment.reconciliation_count)
        )
    event_outcome = "retry_exhausted" if payment.reconciliation_job_status == "exhausted" else final_status
    await _record_payment_event(
        db,
        payment,
        "reconcile",
        event_outcome,
        previous_status,
    )
    await audit_tool_execution(
        db,
        "finance.stripe.reconcile",
        {"payment_id": payment.id},
        payment.evidence or evidence,
        "success" if final_status in {"paid", "expired", "failed", "checkout_open"} else "error",
    )
    await db.commit()
    if error_detail and payment.status != "paid":
        raise HTTPException(status_code=502, detail=error_detail)
    return {
        "id": payment.id,
        "status": payment.status,
        "payment_executed": payment.status == "paid",
        "evidence": payment.evidence,
        "reconciliation_job_status": payment.reconciliation_job_status,
        "reconciliation_next_attempt_at": (
            payment.reconciliation_next_attempt_at.isoformat()
            if payment.reconciliation_next_attempt_at
            else None
        ),
        "provider_session_id": payment.provider_session_id,
        "checkout_url": payment.checkout_url,
        "reconciliation_in_progress": False,
    }


async def _finish_checkout_creation(
    db: AsyncSession,
    payment: PaymentRecord,
    status: str,
    evidence: str,
    outcome: str,
    provider_session_id: str | None = None,
    checkout_url: str | None = None,
) -> str:
    await db.refresh(payment)
    previous_status = payment.status
    reference_conflict = bool(
        payment.provider_session_id
        and provider_session_id
        and payment.provider_session_id != provider_session_id
    )
    terminal_statuses = {"paid", "expired", "failed", "creation_failed"}
    preserve_current = (
        previous_status in terminal_statuses
        or previous_status in {"checkout_open", "verification_failed"}
        or (previous_status == "checkout_created" and status == "outcome_unknown")
    )
    if reference_conflict and previous_status != "paid":
        payment.status = "verification_failed"
        payment.evidence = "Stripe returned a conflicting Checkout session reference"
        outcome = "session_reference_conflict"
    elif not preserve_current:
        payment.status = status
        payment.evidence = evidence
    if provider_session_id and not reference_conflict and not payment.provider_session_id:
        payment.provider_session_id = provider_session_id
    if checkout_url and _valid_checkout_url(checkout_url):
        payment.checkout_url = checkout_url

    if payment.status == "paid":
        await retain_daily_spending(db, payment.approval_id)
    elif payment.status == "creation_failed":
        await release_daily_spending(db, payment.approval_id)
    now = _utcnow()
    payment.reconciliation_lease_token = None
    payment.reconciliation_lease_expires_at = None
    if payment.status in terminal_statuses:
        payment.reconciliation_job_status = "complete"
        payment.reconciliation_next_attempt_at = None
    elif payment.status == "verification_failed":
        payment.reconciliation_job_status = "manual_review"
        payment.reconciliation_next_attempt_at = None
    else:
        payment.reconciliation_job_status = "retrying"
        payment.reconciliation_next_attempt_at = now + timedelta(
            seconds=retry_delay_seconds(1)
        )
    payment.updated_at = now
    await _record_payment_event(
        db,
        payment,
        "checkout",
        outcome if not preserve_current else "late_response_ignored",
        previous_status,
    )
    await audit_tool_execution(
        db,
        "finance.stripe.checkout",
        {"payment_id": payment.id},
        payment.evidence or evidence,
        "success" if payment.status in {"paid", "checkout_created", "checkout_open"} else "error",
    )
    await db.commit()
    return payment.status


def _checkout_creation_response(payment: PaymentRecord) -> dict[str, Any]:
    confirmed_session = payment.status in {"checkout_created", "checkout_open", "paid"}
    return {
        "checkout_created": confirmed_session,
        "payment_executed": payment.status == "paid",
        "payment_record_id": payment.id,
        "session_id": payment.provider_session_id,
        "checkout_url": payment.checkout_url,
        "status": payment.status,
        "message": payment.evidence,
    }


@router.post("/finance/payment-provider/checkout")
async def create_payment_checkout(
    payload: PaymentCheckoutRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    if not settings.stripe_secret_key:
        raise HTTPException(status_code=503, detail="Stripe payment provider is not configured")
    if not is_stripe_test_secret(settings.stripe_secret_key):
        raise HTTPException(
            status_code=503,
            detail="Stripe Checkout is restricted to test-mode credentials; live keys are not accepted",
        )

    limit_result = await db.execute(select(Setting).where(Setting.key == "finance.daily_limit"))
    limit_setting = limit_result.scalar_one_or_none()
    currency_result = await db.execute(select(Setting).where(Setting.key == "finance.currency"))
    currency_setting = currency_result.scalar_one_or_none()
    if currency_setting and payload.currency.upper() != currency_setting.value.upper():
        raise HTTPException(
            status_code=403,
            detail=f"Payment currency must match the configured spending-limit currency ({currency_setting.value})",
        )
    limit_minor: int | None = None
    if limit_setting:
        try:
            limit_minor = _amount_to_minor(Decimal(limit_setting.value))
        except (InvalidOperation, ValueError):
            limit_minor = 0
        if _amount_to_minor(payload.amount) > limit_minor:
            raise HTTPException(status_code=403, detail="Payment exceeds the configured daily spending limit")

    approval_summary = f"Create Stripe Checkout for {payload.amount:.2f} {payload.currency}"
    approval_parameters = payload.model_dump(exclude={"approval_id"})
    if not payload.approval_id:
        approval = await require_approved_action(
            db,
            current_user.id,
            None,
            "finance.stripe.checkout",
            approval_summary,
            approval_parameters,
            4,
        )
        raise HTTPException(
            status_code=202,
            detail="Level 4 approval required",
            headers={"X-Approval-ID": approval.id},
        )

    from urllib.parse import urlsplit
    for url in (payload.success_url, payload.cancel_url):
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise HTTPException(status_code=400, detail="Checkout return URL is invalid")

    await reserve_daily_spending(
        db,
        payload.approval_id,
        _amount_to_minor(payload.amount),
        payload.currency.upper(),
        limit_minor,
    )
    idempotency_key = f"jarvis-checkout-{payload.approval_id}"
    payment_record = PaymentRecord(
        provider="stripe",
        amount=payload.amount,
        currency=payload.currency.upper(),
        description=payload.description,
        status="checkout_request_pending",
        approval_id=payload.approval_id,
        owner_user_id=current_user.id,
        idempotency_key=idempotency_key,
        success_url=payload.success_url,
        cancel_url=payload.cancel_url,
        evidence="Approved Checkout request is durably recorded; provider outcome pending",
    )
    db.add(payment_record)
    await db.flush()
    await _record_payment_event(
        db,
        payment_record,
        "checkout",
        "request_recorded",
        None,
    )
    approval = await require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "finance.stripe.checkout",
        approval_summary,
        approval_parameters,
        4,
    )

    # The payment identity, exact provider request, and reservation must survive a
    # process crash before the external request is sent. Recovery reuses this key.
    await db.commit()

    import httpx
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                "https://api.stripe.com/v1/checkout/sessions",
                auth=(settings.stripe_secret_key, ""),
                headers={"Idempotency-Key": idempotency_key},
                data=_stripe_checkout_payload(payment_record),
            )
    except httpx.RequestError:
        await _finish_checkout_creation(
            db,
            payment_record,
            "outcome_unknown",
            "Stripe did not return a definitive Checkout response; the reservation is held "
            "until provider reconciliation",
            "provider_response_uncertain",
        )
        result = _checkout_creation_response(payment_record)
        if result["payment_executed"]:
            return result
        return JSONResponse(
            status_code=202,
            content=result,
        )
    if response.status_code < 200 or response.status_code >= 300:
        is_definitive_rejection = response.status_code < 500
        if response.status_code < 500:
            status = "creation_failed"
            evidence = "Stripe definitively rejected Checkout creation; no payment session was created"
            outcome = "creation_failed"
        else:
            status = "outcome_unknown"
            evidence = (
                "Stripe returned a server error during Checkout creation; the reservation is held "
                "until provider reconciliation"
            )
            outcome = "provider_response_uncertain"
        await _finish_checkout_creation(
            db,
            payment_record,
            status,
            evidence,
            outcome,
        )
        result = _checkout_creation_response(payment_record)
        if result["payment_executed"] or result["checkout_created"]:
            return result
        if not is_definitive_rejection:
            return JSONResponse(
                status_code=202,
                content=result,
            )
        raise HTTPException(status_code=502, detail="Stripe Checkout session could not be created")
    try:
        session = response.json()
    except ValueError:
        await _finish_checkout_creation(
            db,
            payment_record,
            "outcome_unknown",
            "Stripe returned malformed Checkout data; the reservation is held until reconciliation",
            "provider_response_uncertain",
        )
        result = _checkout_creation_response(payment_record)
        if result["payment_executed"] or result["checkout_created"]:
            return result
        return JSONResponse(
            status_code=202,
            content=result,
        )
    if not isinstance(session, dict) or not _valid_checkout_session_id(session.get("id")):
        await _finish_checkout_creation(
            db,
            payment_record,
            "outcome_unknown",
            "Stripe did not return a valid Checkout session reference; the reservation is held "
            "until reconciliation",
            "provider_response_uncertain",
        )
        result = _checkout_creation_response(payment_record)
        if result["payment_executed"] or result["checkout_created"]:
            return result
        return JSONResponse(
            status_code=202,
            content=result,
        )
    session_url = session.get("url")
    if not _valid_checkout_url(session_url):
        await _finish_checkout_creation(
            db,
            payment_record,
            "outcome_unknown",
            "Stripe created a session but did not return an acceptable hosted Checkout URL; "
            "the reservation is held until reconciliation",
            "checkout_url_unavailable",
            session["id"],
        )
        result = _checkout_creation_response(payment_record)
        if result["payment_executed"] or result["checkout_created"]:
            return result
        return JSONResponse(
            status_code=202,
            content=result,
        )
    await _finish_checkout_creation(
        db,
        payment_record,
        "checkout_created",
        "Stripe Checkout session created; payment has not been completed",
        "checkout_created",
        session["id"],
        session_url,
    )
    return _checkout_creation_response(payment_record)


@router.get("/finance/payments")
async def list_payments(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(PaymentRecord)
        .where(PaymentRecord.owner_user_id == current_user.id)
        .order_by(PaymentRecord.created_at.desc())
        .limit(50)
    )
    payments = result.scalars().all()
    if not payments:
        return []
    payment_ids = [item.id for item in payments]
    reservation_ids = [item.approval_id for item in payments if item.approval_id]
    reservations = {}
    if reservation_ids:
        reservation_result = await db.execute(
            select(PaymentSpendingReservation).where(
                PaymentSpendingReservation.approval_id.in_(reservation_ids)
            )
        )
        reservations = {
            item.approval_id: item.status
            for item in reservation_result.scalars().all()
        }
    event_result = await db.execute(
        select(PaymentReconciliationEvent)
        .where(PaymentReconciliationEvent.payment_record_id.in_(payment_ids))
        .order_by(PaymentReconciliationEvent.created_at.desc())
        .limit(200)
    )
    history_by_payment: dict[str, list[dict[str, Any]]] = {}
    for event in event_result.scalars().all():
        history = history_by_payment.setdefault(event.payment_record_id, [])
        if len(history) < 10:
            history.append({
                "source": event.source,
                "outcome": event.outcome,
                "status": event.status,
                "reservation_status": event.reservation_status,
                "evidence": event.evidence,
                "created_at": event.created_at.isoformat(),
            })
    return [
        {
            "id": item.id,
            "provider": item.provider,
            "provider_session_id": item.provider_session_id,
            "amount": item.amount,
            "currency": item.currency,
            "description": item.description,
            "status": item.status,
            "approval_id": item.approval_id,
            "evidence": item.evidence,
            "checkout_url": item.checkout_url,
            "reservation_status": reservations.get(item.approval_id),
            "last_reconciled_at": item.last_reconciled_at.isoformat() if item.last_reconciled_at else None,
            "reconciliation_count": item.reconciliation_count,
            "reconciliation_in_progress": item.reconciliation_lease_token is not None,
            "reconciliation_job_status": item.reconciliation_job_status,
            "reconciliation_next_attempt_at": (
                item.reconciliation_next_attempt_at.isoformat()
                if item.reconciliation_next_attempt_at
                else None
            ),
            "reconciliation_max_attempts": settings.stripe_reconciliation_max_attempts,
            "reconciliation_history": history_by_payment.get(item.id, []),
        }
        for item in payments
    ]


@router.get("/finance/reconciliation/jobs")
async def list_reconciliation_jobs(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    counts_result = await db.execute(
        select(PaymentRecord.reconciliation_job_status, func.count(PaymentRecord.id))
        .where(PaymentRecord.owner_user_id == current_user.id)
        .group_by(PaymentRecord.reconciliation_job_status)
    )
    counts = dict(counts_result.all())
    result = await db.execute(
        select(PaymentRecord)
        .where(
            PaymentRecord.owner_user_id == current_user.id,
            PaymentRecord.reconciliation_job_status.in_(
                ("pending", "retrying", "running", "exhausted", "manual_review")
            ),
        )
        .order_by(PaymentRecord.updated_at.desc())
        .limit(100)
    )
    payments = list(result.scalars().all())
    return {
        "pending_count": sum(counts.get(status, 0) for status in ("pending", "retrying", "running")),
        "failed_count": sum(counts.get(status, 0) for status in ("exhausted", "manual_review")),
        "max_attempts": settings.stripe_reconciliation_max_attempts,
        "jobs": [
            {
                "payment_id": item.id,
                "payment_status": item.status,
                "job_status": item.reconciliation_job_status,
                "attempts": item.reconciliation_count,
                "next_attempt_at": (
                    item.reconciliation_next_attempt_at.isoformat()
                    if item.reconciliation_next_attempt_at
                    else None
                ),
                "lease_expires_at": (
                    item.reconciliation_lease_expires_at.isoformat()
                    if item.reconciliation_lease_expires_at
                    else None
                ),
                "provider_session_id": item.provider_session_id,
                "evidence": item.evidence,
            }
            for item in payments
        ],
    }


async def _reconcile_payment(
    payment_id: str,
    db: AsyncSession,
    current_user: LocalUser,
):
    result = await db.execute(
        select(PaymentRecord).where(
            PaymentRecord.id == payment_id,
            PaymentRecord.owner_user_id == current_user.id,
        )
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment record not found")
    terminal_statuses = {"paid", "expired", "failed", "creation_failed"}
    if payment.status in terminal_statuses:
        return {
            "id": payment.id,
            "status": payment.status,
            "payment_executed": payment.status == "paid",
            "evidence": payment.evidence,
            "reconciliation_in_progress": False,
        }
    if not is_stripe_test_secret(settings.stripe_secret_key):
        raise HTTPException(status_code=503, detail="Stripe test-mode provider verification is not configured")

    now = _utcnow()
    previous_status = payment.status
    previous_evidence = payment.evidence
    lease_token = str(uuid.uuid4())
    claim = await db.execute(
        update(PaymentRecord)
        .where(
            PaymentRecord.id == payment.id,
            PaymentRecord.owner_user_id == current_user.id,
            PaymentRecord.status.notin_(terminal_statuses),
            or_(
                PaymentRecord.reconciliation_lease_token.is_(None),
                PaymentRecord.reconciliation_lease_expires_at.is_(None),
                PaymentRecord.reconciliation_lease_expires_at <= now,
            ),
        )
        .values(
            reconciliation_lease_token=lease_token,
            reconciliation_lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
            reconciliation_count=PaymentRecord.reconciliation_count + 1,
            reconciliation_job_status="running",
            reconciliation_next_attempt_at=None,
            last_reconciled_at=now,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if claim.rowcount != 1:
        await db.rollback()
        await db.refresh(payment)
        return JSONResponse(
            status_code=202,
            content={
                "id": payment_id,
                "status": payment.status,
                "payment_executed": payment.status == "paid",
                "evidence": payment.evidence or previous_evidence,
                "reconciliation_in_progress": payment.reconciliation_lease_token is not None,
            },
        )
    await db.refresh(payment)
    await _record_payment_event(
        db,
        payment,
        "reconcile",
        "started",
        previous_status,
    )
    await db.commit()

    import httpx

    provider_session_id = payment.provider_session_id
    checkout_url = payment.checkout_url
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            if not provider_session_id:
                created_at = payment.created_at
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)
                if _utcnow() - created_at >= timedelta(hours=23):
                    return await _finish_payment_reconciliation(
                        db,
                        payment,
                        lease_token,
                        "outcome_unknown",
                        "The safe Stripe idempotency window has elapsed; no new Checkout request "
                        "was sent. Manual provider investigation is required before releasing funds.",
                    )
                if (
                    not payment.idempotency_key
                    or payment.idempotency_key != f"jarvis-checkout-{payment.approval_id}"
                    or not payment.success_url
                    or not payment.cancel_url
                ):
                    return await _finish_payment_reconciliation(
                        db,
                        payment,
                        lease_token,
                        "outcome_unknown",
                        "The stored Checkout request is incomplete; the reservation remains held "
                        "for manual reconciliation.",
                    )
                create_response = await client.post(
                    "https://api.stripe.com/v1/checkout/sessions",
                    auth=(settings.stripe_secret_key, ""),
                    headers={"Idempotency-Key": payment.idempotency_key},
                    data=_stripe_checkout_payload(payment),
                )
                if 400 <= create_response.status_code < 500:
                    return await _finish_payment_reconciliation(
                        db,
                        payment,
                        lease_token,
                        "creation_failed",
                        "Stripe definitively rejected the stored Checkout request; no payment session "
                        "was created and its reservation was released.",
                        error_detail="Stripe rejected Checkout creation; the payment was not executed",
                    )
                if create_response.status_code < 200 or create_response.status_code >= 300:
                    return await _finish_payment_reconciliation(
                        db,
                        payment,
                        lease_token,
                        "outcome_unknown",
                        "Stripe did not confirm the stored Checkout request; the reservation remains held.",
                    )
                try:
                    created_session = create_response.json()
                except ValueError:
                    created_session = None
                if not isinstance(created_session, dict) or not _valid_checkout_session_id(
                    created_session.get("id")
                ):
                    return await _finish_payment_reconciliation(
                        db,
                        payment,
                        lease_token,
                        "outcome_unknown",
                        "Stripe did not return a valid session reference for the idempotent request; "
                        "the reservation remains held.",
                    )
                provider_session_id = created_session["id"]
                if _valid_checkout_url(created_session.get("url")):
                    checkout_url = created_session["url"]

            if not _valid_checkout_session_id(provider_session_id):
                return await _finish_payment_reconciliation(
                    db,
                    payment,
                    lease_token,
                    "outcome_unknown",
                    "The stored Stripe session reference is invalid; the reservation remains held.",
                )
            response = await client.get(
                f"https://api.stripe.com/v1/checkout/sessions/{provider_session_id}",
                auth=(settings.stripe_secret_key, ""),
            )
    except httpx.RequestError:
        return await _finish_payment_reconciliation(
            db,
            payment,
            lease_token,
            "outcome_unknown",
            "Stripe did not return a definitive reconciliation result; the spending reservation remains held.",
            provider_session_id,
            checkout_url,
        )

    if response.status_code < 200 or response.status_code >= 300:
        return await _finish_payment_reconciliation(
            db,
            payment,
            lease_token,
            "outcome_unknown",
            "Stripe session status could not be confirmed; the spending reservation remains held.",
            provider_session_id,
            checkout_url,
        )
    try:
        session = response.json()
    except ValueError:
        session = None
    if not isinstance(session, dict):
        return await _finish_payment_reconciliation(
            db,
            payment,
            lease_token,
            "outcome_unknown",
            "Stripe returned malformed session data; the spending reservation remains held.",
            provider_session_id,
            checkout_url,
        )

    metadata = session.get("metadata")
    if (
        session.get("id") != provider_session_id
        or session.get("client_reference_id") != payment.approval_id
        or not isinstance(metadata, dict)
        or metadata.get("jarvis_approval_id") != payment.approval_id
        or str(session.get("currency", "")).upper() != payment.currency.upper()
        or session.get("amount_total") != _amount_to_minor(payment.amount)
    ):
        return await _finish_payment_reconciliation(
            db,
            payment,
            lease_token,
            "verification_failed",
            "Stripe session details did not match the authorized payment; the reservation remains held.",
            provider_session_id,
            checkout_url,
            "Stripe session details did not match the authorized payment",
        )

    payment_status = session.get("payment_status")
    session_status = session.get("status")
    if session_status == "complete" and payment_status == "paid":
        status = "paid"
        evidence = f"Stripe confirmed payment for session {provider_session_id}"
    elif session_status == "expired" and payment_status != "paid":
        status = "expired"
        evidence = f"Stripe confirmed unpaid Checkout session {provider_session_id} expired"
    elif session_status == "open" and payment_status == "unpaid":
        status = "checkout_open"
        evidence = "Stripe confirmed the Checkout session remains open and unpaid; reservation retained"
    else:
        status = "outcome_unknown"
        evidence = (
            "Stripe returned an unresolved Checkout state "
            f"({session_status}/{payment_status}); the spending reservation remains held"
        )
    return await _finish_payment_reconciliation(
        db,
        payment,
        lease_token,
        status,
        evidence,
        provider_session_id,
        session.get("url") if _valid_checkout_url(session.get("url")) else checkout_url,
    )


@router.post("/finance/payments/{payment_id}/verify")
async def verify_payment(
    payment_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    return await _reconcile_payment(payment_id, db, current_user)


@router.post("/finance/payments/{payment_id}/reconcile")
async def reconcile_payment(
    payment_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    return await _reconcile_payment(payment_id, db, current_user)


@stripe_webhook_router.post("/finance/webhooks/stripe")
async def receive_stripe_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    secret = settings.stripe_webhook_secret
    if not secret or not secret.startswith("whsec_"):
        raise HTTPException(status_code=503, detail="Stripe webhook signature verification is not configured")

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > 1_000_000:
                raise HTTPException(status_code=413, detail="Stripe webhook payload is too large")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc

    raw_body = await request.body()
    if len(raw_body) > 1_000_000:
        raise HTTPException(status_code=413, detail="Stripe webhook payload is too large")
    if not verify_stripe_webhook_signature(
        raw_body,
        request.headers.get("stripe-signature"),
        secret,
    ):
        raise HTTPException(status_code=400, detail="Stripe webhook signature is invalid or expired")
    try:
        event = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Stripe webhook payload is invalid JSON") from exc
    if (
        not isinstance(event, dict)
        or not isinstance(event.get("id"), str)
        or not 1 <= len(event["id"]) <= 255
        or not isinstance(event.get("type"), str)
        or not 1 <= len(event["type"]) <= 100
    ):
        raise HTTPException(status_code=400, detail="Stripe webhook event is missing its ID or type")
    if event.get("livemode") is not False:
        raise HTTPException(status_code=400, detail="Only Stripe test-mode webhook events are accepted")

    event_id = event["id"]
    event_type = event["type"]
    if await db.get(StripeWebhookEvent, event_id) is not None:
        return {"received": True, "duplicate": True}

    webhook_record = StripeWebhookEvent(id=event_id, event_type=event_type)
    db.add(webhook_record)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        return {"received": True, "duplicate": True}

    processed = False
    data = event.get("data")
    session = data.get("object") if isinstance(data, dict) else None
    supported_events = {
        "checkout.session.completed",
        "checkout.session.expired",
        "checkout.session.async_payment_failed",
    }
    if event_type in supported_events:
        if not isinstance(session, dict) or not _valid_checkout_session_id(session.get("id")):
            raise HTTPException(status_code=400, detail="Stripe Checkout event has no session object")
        result = await db.execute(
            select(PaymentRecord).where(
                PaymentRecord.provider == "stripe",
                PaymentRecord.provider_session_id == session["id"],
            ).limit(1)
        )
        payment = result.scalar_one_or_none()
        if payment is None and isinstance(session.get("client_reference_id"), str):
            fallback_result = await db.execute(
                select(PaymentRecord)
                .where(
                    PaymentRecord.provider == "stripe",
                    PaymentRecord.approval_id == session["client_reference_id"],
                )
                .order_by(PaymentRecord.created_at.desc())
                .limit(10)
            )
            metadata = session.get("metadata")
            payment = next(
                (
                    candidate
                    for candidate in fallback_result.scalars().all()
                    if isinstance(metadata, dict)
                    and metadata.get("jarvis_approval_id") == candidate.approval_id
                    and str(session.get("currency", "")).upper() == candidate.currency.upper()
                    and session.get("amount_total") == _amount_to_minor(candidate.amount)
                ),
                None,
            )
        if payment is not None:
            expected_amount = _amount_to_minor(payment.amount)
            metadata = session.get("metadata")
            previous_status = payment.status
            if (
                session.get("client_reference_id") != payment.approval_id
                or not isinstance(metadata, dict)
                or metadata.get("jarvis_approval_id") != payment.approval_id
                or str(session.get("currency", "")).upper() != payment.currency.upper()
                or session.get("amount_total") != expected_amount
            ):
                if payment.status not in {"paid", "expired", "failed", "creation_failed"}:
                    payment.status = "verification_failed"
                    payment.evidence = "Stripe webhook session details did not match the authorized payment"
                    payment.reconciliation_job_status = "manual_review"
                    payment.reconciliation_next_attempt_at = None
                    payment.reconciliation_lease_token = None
                    payment.reconciliation_lease_expires_at = None
                await audit_tool_execution(
                    db,
                    "finance.stripe.webhook",
                    {"event_id": event_id, "payment_id": payment.id},
                    payment.evidence,
                    "error",
                )
            elif event_type == "checkout.session.completed" and session.get("payment_status") == "paid":
                payment.provider_session_id = session["id"]
                if _valid_checkout_url(session.get("url")):
                    payment.checkout_url = session["url"]
                payment.status = "paid"
                payment.evidence = f"Stripe webhook confirmed paid for session {payment.provider_session_id}"
                payment.reconciliation_job_status = "complete"
                payment.reconciliation_next_attempt_at = None
                await retain_daily_spending(db, payment.approval_id)
                payment.reconciliation_lease_token = None
                payment.reconciliation_lease_expires_at = None
                processed = True
            elif event_type == "checkout.session.expired":
                payment.provider_session_id = session["id"]
                event_conflict = (
                    session.get("status") != "expired"
                    or session.get("payment_status") == "paid"
                )
                if event_conflict:
                    if payment.status not in {"paid", "expired", "failed", "creation_failed"}:
                        payment.status = "verification_failed"
                        payment.evidence = "Stripe expiration event conflicted with the Checkout session state"
                        payment.reconciliation_job_status = "manual_review"
                        payment.reconciliation_next_attempt_at = None
                        payment.reconciliation_lease_token = None
                        payment.reconciliation_lease_expires_at = None
                else:
                    if payment.status not in {"paid", "expired", "failed", "creation_failed"}:
                        payment.status = "expired"
                        payment.evidence = f"Stripe webhook confirmed Checkout session {payment.provider_session_id} expired unpaid"
                        payment.reconciliation_job_status = "complete"
                        payment.reconciliation_next_attempt_at = None
                        await release_daily_spending(db, payment.approval_id)
                        payment.reconciliation_lease_token = None
                        payment.reconciliation_lease_expires_at = None
                    processed = True
            elif event_type == "checkout.session.async_payment_failed":
                payment.provider_session_id = session["id"]
                event_conflict = (
                    session.get("status") != "complete"
                    or session.get("payment_status") != "unpaid"
                )
                if event_conflict:
                    if payment.status not in {"paid", "expired", "failed", "creation_failed"}:
                        payment.status = "verification_failed"
                        payment.evidence = "Stripe failure event conflicted with the Checkout session payment state"
                        payment.reconciliation_job_status = "manual_review"
                        payment.reconciliation_next_attempt_at = None
                        payment.reconciliation_lease_token = None
                        payment.reconciliation_lease_expires_at = None
                else:
                    if payment.status not in {"paid", "expired", "failed", "creation_failed"}:
                        payment.status = "failed"
                        payment.evidence = f"Stripe webhook confirmed payment failure for session {payment.provider_session_id}"
                        payment.reconciliation_job_status = "complete"
                        payment.reconciliation_next_attempt_at = None
                        await release_daily_spending(db, payment.approval_id)
                        payment.reconciliation_lease_token = None
                        payment.reconciliation_lease_expires_at = None
                    processed = True
            else:
                payment.provider_session_id = session["id"]
                if _valid_checkout_url(session.get("url")):
                    payment.checkout_url = session["url"]
                if payment.status not in {"paid", "expired", "failed", "creation_failed"}:
                    payment.status = "checkout_open"
                    payment.evidence = "Stripe Checkout completion event did not confirm a paid payment"
                    payment.reconciliation_job_status = "retrying"
                    payment.reconciliation_next_attempt_at = _utcnow() + timedelta(
                        seconds=retry_delay_seconds(1)
                    )
                processed = True
            payment.updated_at = _utcnow()
            await _record_payment_event(
                db,
                payment,
                "webhook",
                event_type,
                previous_status,
            )
            await audit_tool_execution(
                db,
                "finance.stripe.webhook",
                {"event_id": event_id, "payment_id": payment.id},
                payment.evidence or "Stripe event recorded",
                "success" if processed else "error",
            )

    await db.commit()
    return {"received": True, "duplicate": False, "processed": processed}


@router.patch("/refunds/{refund_id}")
async def update_refund(refund_id: str, payload: RefundUpdate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(RefundItem).where(RefundItem.id == refund_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Refund not found")
    item.status = payload.status
    if payload.evidence is not None:
        item.evidence = payload.evidence
    item.next_follow_up_at = payload.next_follow_up_at
    await db.flush()
    await audit_tool_execution(db, "refund.status.update", {"refund_id": refund_id}, payload.status, "success")
    await db.commit()
    return {"id": item.id, "status": item.status}


@router.post("/refunds/{refund_id}/follow-up")
async def refund_follow_up(
    refund_id: str,
    payload: RefundFollowUp,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(RefundItem).where(RefundItem.id == refund_id))
    refund = result.scalar_one_or_none()
    if not refund:
        raise HTTPException(status_code=404, detail="Refund not found")
    from app.api.google import _create_gmail_draft, _encoded_email
    _encoded_email(payload.recipient, payload.subject, payload.body)

    draft_parameters = {
        "refund_id": refund_id,
        "merchant": refund.merchant,
        "order_id": refund.order_id,
        "to": payload.recipient,
        "subject": payload.subject,
        "body": payload.body,
    }
    approval = await require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "refund.follow_up.draft",
        f"Send refund follow-up for {refund.merchant}",
        draft_parameters,
    )
    if approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Approval required; resend after approval",
            headers={"X-Approval-ID": approval.id},
        )

    draft_response = await _create_gmail_draft(
        payload.recipient,
        payload.subject,
        payload.body,
        db,
    )
    refund.next_follow_up_at = None
    await db.flush()
    await audit_tool_execution(db, "refund.follow_up", {"refund_id": refund_id}, "Refund follow-up draft created", "success")
    await db.commit()
    return draft_response


@router.post("/documents/extract")
async def extract_document(file: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    if not file.filename:
        raise HTTPException(status_code=400, detail="A PDF file is required")
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=415, detail="Only PDF documents are supported")
    content = await file.read(25 * 1024 * 1024 + 1)
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF exceeds the 25 MB limit")
    try:
        from io import BytesIO
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(content))
        if reader.is_encrypted:
            raise HTTPException(status_code=422, detail="Encrypted PDFs are not supported")
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        form_fields = reader.get_fields() or {}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail="PDF could not be parsed") from exc
    summary = " ".join(text.split())[:2000]
    filename = file.filename.replace("\\", "/").rsplit("/", 1)[-1]
    from app.security.validator import sanitize_filename
    safe_filename = sanitize_filename(filename) or "uploaded.pdf"
    source_path = _document_storage_root() / f"{uuid.uuid4().hex}.pdf"
    record = DocumentRecord(
        title=safe_filename,
        document_type="pdf",
        source_path=str(source_path),
        summary=summary,
        status="extracted",
    )
    created_source = False
    try:
        with source_path.open("xb") as handle:
            created_source = True
            handle.write(content)
        db.add(record)
        await db.flush()
        await audit_tool_execution(
            db,
            "document.extract",
            {"document_id": record.id},
            "PDF text and form fields extracted",
            "success",
        )
        await db.commit()
    except Exception:
        if created_source:
            source_path.unlink(missing_ok=True)
        raise
    return {
        "document_id": record.id,
        "filename": safe_filename,
        "page_count": len(reader.pages),
        "text": text[:100000],
        "summary": summary,
        "selectable_text_present": bool(text.strip()),
        "ocr_supported": False,
        "fields": _pdf_field_details(form_fields),
        "mapping_suggestions": _pdf_mapping_suggestions(form_fields, text),
    }


@router.get("/documents/{document_id}/file")
async def download_document(document_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(DocumentRecord).where(DocumentRecord.id == document_id))
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="Document not found")
    file_path = record.generated_path or record.source_path
    if not file_path:
        raise HTTPException(status_code=404, detail="Document file is not available")
    from app.security.validator import sanitize_filename, validate_path
    valid, reason = validate_path(file_path)
    if not valid:
        raise HTTPException(status_code=403, detail=reason)
    path = Path(file_path).resolve()
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Document file is not available")
    filename = sanitize_filename(record.title) or "document.pdf"
    if record.generated_path:
        filename = f"{Path(filename).stem}-completed.pdf"
    return FileResponse(str(path), media_type="application/pdf", filename=filename)


@router.post("/documents/{document_id}/fill")
async def fill_document(
    document_id: str,
    payload: PDFFillRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(DocumentRecord).where(DocumentRecord.id == document_id))
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="Document not found")
    if not record.source_path:
        raise HTTPException(status_code=409, detail="Document source path is not configured")
    if record.generated_path:
        raise HTTPException(status_code=409, detail="Document has already been prepared")

    source = Path(record.source_path)
    from app.security.validator import validate_path
    valid, reason = validate_path(str(source))
    if not valid:
        raise HTTPException(status_code=403, detail=reason)
    if not source.is_file():
        raise HTTPException(status_code=404, detail="Document source file is not available")
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(source))
        pdf_fields = reader.get_fields() or {}
    except Exception as exc:
        raise HTTPException(status_code=422, detail="PDF form could not be read") from exc
    if not pdf_fields:
        raise HTTPException(status_code=409, detail="PDF does not contain fillable form fields")
    unknown_fields = sorted(set(payload.fields) - set(pdf_fields))
    if unknown_fields:
        raise HTTPException(
            status_code=422,
            detail={"message": "One or more fields are not present in the PDF", "fields": unknown_fields},
        )
    for field_name, value in payload.fields.items():
        field = pdf_fields[field_name]
        field_type = str(field.get("/FT", ""))
        if field_type not in {"/Tx", "/Ch"}:
            raise HTTPException(
                status_code=422,
                detail=f"PDF field '{field_name}' has unsupported type {field_type or 'unknown'}",
            )
        if len(value) > 4096 or "\x00" in value:
            raise HTTPException(status_code=422, detail=f"PDF field '{field_name}' has an invalid value")
        label = re.sub(
            r"[_-]+",
            " ",
            str(field.get("/TU") or field.get("/T") or field_name).lower(),
        )
        if re.search(r"\b(date|dob|birth)\b", label):
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"PDF date field '{field_name}' must use YYYY-MM-DD",
                ) from exc
        options = _pdf_field_details({field_name: field})[0]["options"]
        if field_type == "/Ch" and options and value not in options:
            raise HTTPException(
                status_code=422,
                detail=f"PDF field '{field_name}' must match one of its listed options",
            )
    missing_fields = [
        name
        for name, field in pdf_fields.items()
        if int(field.get("/Ff", 0) or 0) & 2
        and not (
            payload.fields[name].strip()
            if name in payload.fields
            else str(field.get("/V", "")).strip()
        )
    ]
    if missing_fields:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Required fields need user-provided values",
                "missing_fields": missing_fields,
            },
        )

    approval = await require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "document.fill",
        f"Prepare filled PDF for document '{record.title}'",
        {"document_id": document_id, "fields": payload.fields},
        5,
    )
    if approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Level 5 approval required",
            headers={"X-Approval-ID": approval.id},
        )

    output = source.with_name(f"{source.stem}-filled-{uuid.uuid4().hex}.pdf")
    valid_output, reason_output = validate_path(str(output))
    if not valid_output:
        raise HTTPException(status_code=403, detail=reason_output)
    created_output = False
    try:
        from pypdf import PdfReader, PdfWriter
        writer = PdfWriter()
        writer.clone_document_from_reader(reader)
        for page in writer.pages:
            writer.update_page_form_field_values(page, payload.fields)
        with output.open("xb") as handle:
            created_output = True
            writer.write(handle)
        verified_fields = PdfReader(str(output)).get_fields() or {}
        if any(
            name not in verified_fields
            or str(verified_fields[name].get("/V", "")) != value
            for name, value in payload.fields.items()
        ):
            raise ValueError("Completed PDF did not retain all requested field values")
    except HTTPException:
        if created_output:
            output.unlink(missing_ok=True)
        raise
    except Exception as exc:
        if created_output:
            output.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail=f"PDF form could not be filled: {exc}") from exc

    record.status = "prepared"
    record.generated_path = str(output)
    record.field_sources = json.dumps({
        field_name: "user_confirmed" for field_name in payload.fields
    })
    try:
        await db.flush()
        await audit_tool_execution(
            db,
            "document.fill",
            {"document_id": document_id, "field_names": list(payload.fields)},
            "Completed PDF created and verified",
            "success",
        )
        await db.commit()
    except Exception:
        if created_output:
            output.unlink(missing_ok=True)
        raise
    return {
        "prepared": True,
        "document_id": document_id,
        "download_url": f"/api/documents/{document_id}/file",
        "field_sources": json.loads(record.field_sources),
    }


@router.post("/documents/{document_id}/submit")
async def submit_document(
    document_id: str,
    payload: DocumentSubmitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(DocumentRecord).where(DocumentRecord.id == document_id))
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="Document not found")
    if record.status != "prepared":
        raise HTTPException(status_code=409, detail="Document must be prepared and reviewed before submission")
    approval = await require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "document.submit",
        f"Submit document '{record.title}' to {payload.destination}",
        {"document_id": document_id, "destination": payload.destination},
        5,
    )
    if approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Level 5 approval required",
            headers={"X-Approval-ID": approval.id},
        )

    record.status = "submission_blocked"
    await db.flush()
    await audit_tool_execution(
        db,
        "document.submit",
        {"document_id": document_id, "destination": payload.destination},
        "Submission blocked: no authenticated external filing provider is configured",
        "pending",
    )
    await db.commit()
    return {
        "submitted": False,
        "status": record.status,
        "external_provider_verified": False,
        "message": "The document was approved but external submission is blocked until a supported filing provider is configured.",
    }


@router.get("/data-retention/policy")
async def data_retention_policy():
    return {
        "automatic_deletion": False,
        "user_approval_required": True,
        "policies": {
            "conversations": {"retention_days": 365, "basis": "last updated"},
            "research_runs": {"retention_days": 90, "basis": "created; active runs preserved"},
            "notifications": {
                "retention_days": 90,
                "basis": "delivery date; unread notifications preserved",
            },
            "documents": {"retention_days": 365, "basis": "last updated"},
            "research_cache": {
                "retention": "configured cache TTL",
                "automatic_on_lookup": True,
            },
            "oauth_state": {"retention": "10 minutes", "single_use": True},
            "memories": {
                "retention": "until user deletion",
                "deletion_endpoint": "/api/memories/{memory_id}",
            },
            "workflow_history": {
                "retention": "retained for operational recovery",
                "automatic_deletion": False,
            },
        },
        "preserved_records": [
            "audit logs",
            "payment and webhook records",
            "workflow recovery history",
            "provider usage records",
            "connected-account credentials",
        ],
        "scope_note": (
            "The local JARVIS installation has one authenticated account; "
            "conversation and document records are scoped to that account."
        ),
    }


@router.post("/data-retention/preview")
async def preview_data_retention(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    cutoffs = _retention_cutoffs()
    return {
        "eligible_records": await _retention_counts(db, current_user.id, cutoffs),
        "cutoffs": {name: value.isoformat() for name, value in cutoffs.items()},
        "deleted": False,
    }


@router.post("/data-retention/purge")
async def purge_expired_user_data(
    payload: RetentionPurgeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    cutoffs = _retention_cutoffs()
    counts = await _retention_counts(db, current_user.id, cutoffs)
    parameters = {
        "eligible_records": counts,
        "cutoffs": {name: value.isoformat() for name, value in cutoffs.items()},
    }
    approval = await require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "data.retention.purge",
        f"Delete expired JARVIS data: {counts}",
        parameters,
        5,
    )
    if approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Level 5 approval required to delete expired data",
            headers={"X-Approval-ID": approval.id},
        )

    conversation_ids = list((
        await db.execute(
            select(Conversation.id).where(
                Conversation.updated_at < cutoffs["conversations"]
            )
        )
    ).scalars().all())
    if conversation_ids:
        await db.execute(
            update(ResearchRun)
            .where(ResearchRun.conversation_id.in_(conversation_ids))
            .values(conversation_id=None)
        )
        await db.execute(delete(Message).where(Message.conversation_id.in_(conversation_ids)))
        await db.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))

    research_ids = list((
        await db.execute(
            select(ResearchRun.id).where(
                ResearchRun.owner_user_id == current_user.id,
                ResearchRun.created_at < cutoffs["research_runs"],
                ResearchRun.status.notin_(("pending", "running", "in_progress")),
            )
        )
    ).scalars().all())
    if research_ids:
        await db.execute(
            delete(ResearchSource).where(ResearchSource.research_run_id.in_(research_ids))
        )
        await db.execute(
            update(ResearchOperation)
            .where(ResearchOperation.research_run_id.in_(research_ids))
            .values(research_run_id=None)
        )
        await db.execute(delete(ResearchRun).where(ResearchRun.id.in_(research_ids)))

    old_notifications = list((
        await db.execute(
            select(ReminderNotification.id).where(
                ReminderNotification.owner_user_id == current_user.id,
                ReminderNotification.delivered_at < cutoffs["notifications"],
                or_(
                    ReminderNotification.read_at.is_not(None),
                    ReminderNotification.completed_at.is_not(None),
                ),
            )
        )
    ).scalars().all())
    if old_notifications:
        await db.execute(
            delete(NotificationDelivery).where(
                NotificationDelivery.notification_id.in_(old_notifications)
            )
        )
        await db.execute(
            delete(ReminderNotification).where(
                ReminderNotification.id.in_(old_notifications)
            )
        )

    old_documents = list((
        await db.execute(
            select(DocumentRecord).where(
                DocumentRecord.updated_at < cutoffs["documents"]
            )
        )
    ).scalars().all())
    managed_root = _document_storage_root()
    managed_files: set[Path] = set()
    for document in old_documents:
        for stored_path in (document.source_path, document.generated_path):
            if not stored_path:
                continue
            try:
                candidate = Path(stored_path).resolve(strict=True)
                candidate.relative_to(managed_root)
            except (OSError, ValueError):
                continue
            if candidate.is_file():
                managed_files.add(candidate)
    if old_documents:
        await db.execute(
            delete(DocumentRecord).where(
                DocumentRecord.updated_at < cutoffs["documents"]
            ).execution_options(synchronize_session=False)
        )

    now = datetime.now(timezone.utc)
    await db.execute(
        delete(ResearchCacheEntry).where(
            ResearchCacheEntry.owner_user_id == current_user.id,
            ResearchCacheEntry.expires_at <= now,
        )
    )
    from app.memory.models import OAuthState
    await db.execute(
        delete(OAuthState).where(
            OAuthState.owner_user_id == current_user.id,
            OAuthState.expires_at <= now,
        )
    )
    await audit_tool_execution(
        db,
        "data.retention.purge",
        parameters,
        "Expired user data deleted; operational records retained",
        "success",
    )
    await db.commit()

    files_deleted = 0
    files_pending_cleanup = 0
    for path in managed_files:
        try:
            path.unlink()
            files_deleted += 1
        except FileNotFoundError:
            continue
        except OSError:
            files_pending_cleanup += 1
    return {
        "deleted": True,
        "records": counts,
        "managed_files_deleted": files_deleted,
        "managed_files_pending_cleanup": files_pending_cleanup,
        "preserved_records": ["audit logs", "payment records", "provider usage"],
    }


@router.get("/permissions")
async def permissions_status(db: AsyncSession = Depends(get_db)):
    setting_result = await db.execute(
        select(Setting).where(Setting.key.in_(["finance.daily_limit", "finance.currency"]))
    )
    values = {item.key: item.value for item in setting_result.scalars().all()}
    return {
        "levels": {
            "1": "Read-only",
            "2": "Reversible",
            "3": "External communication",
            "4": "Financial transaction",
            "5": "Legally significant or irreversible",
        },
        "approval_rules": {
            "1": "No approval required unless scope expands",
            "2": "Confirmation required",
            "3": "Explicit approval required",
            "4": "Explicit approval, verified payee and spending limit required",
            "5": "Explicit approval and audit record required",
        },
        "daily_spending_limit": float(values.get("finance.daily_limit", "0")),
        "currency": values.get("finance.currency", "USD"),
    }


@router.put("/permissions/spending-limit")
async def set_spending_limit(payload: SpendingLimitRequest, db: AsyncSession = Depends(get_db)):
    existing_limit = await db.execute(select(Setting).where(Setting.key == "finance.daily_limit"))
    limit_setting = existing_limit.scalar_one_or_none()
    if limit_setting:
        limit_setting.value = str(payload.daily_limit)
    else:
        db.add(Setting(key="finance.daily_limit", value=str(payload.daily_limit)))
    existing_currency = await db.execute(select(Setting).where(Setting.key == "finance.currency"))
    currency_setting = existing_currency.scalar_one_or_none()
    if currency_setting:
        currency_setting.value = payload.currency
    else:
        db.add(Setting(key="finance.currency", value=payload.currency))
    await db.flush()
    await audit_tool_execution(db, "permissions.spending_limit.update", {"daily_limit": payload.daily_limit, "currency": payload.currency}, "Spending limit updated", "success")
    await db.commit()
    return {"daily_spending_limit": payload.daily_limit, "currency": payload.currency}


@router.get("/refunds")
async def list_refunds(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(RefundItem).order_by(RefundItem.created_at.desc()))
    return [
        {"id": item.id, "merchant": item.merchant, "order_id": item.order_id, "amount": item.amount, "currency": item.currency, "status": item.status, "next_follow_up_at": item.next_follow_up_at.isoformat() if item.next_follow_up_at else None}
        for item in result.scalars().all()
    ]


@router.post("/refunds", status_code=201)
async def create_refund(payload: RefundItemCreate, db: AsyncSession = Depends(get_db)):
    item = RefundItem(**payload.model_dump())
    db.add(item)
    await db.flush()
    await db.commit()
    return {"id": item.id, "status": item.status}


@router.get("/documents")
async def list_documents(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(DocumentRecord).order_by(DocumentRecord.created_at.desc()))
    return [
        {
            "id": item.id,
            "title": item.title,
            "document_type": item.document_type,
            "summary": item.summary,
            "status": item.status,
            "download_url": f"/api/documents/{item.id}/file"
            if item.generated_path or item.source_path else None,
        }
        for item in result.scalars().all()
    ]


@router.post("/documents", status_code=201)
async def create_document(payload: DocumentCreate, db: AsyncSession = Depends(get_db)):
    item = DocumentRecord(**payload.model_dump())
    db.add(item)
    await db.flush()
    await db.commit()
    return {"id": item.id, "status": item.status}


@router.get("/plans")
async def list_plans(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    plan_result = await db.execute(
        select(AgentPlan)
        .where(AgentPlan.owner_user_id == current_user.id)
        .order_by(AgentPlan.created_at.desc())
    )
    plans = []
    for plan in plan_result.scalars().all():
        step_result = await db.execute(
            select(AgentPlanStep)
            .where(AgentPlanStep.plan_id == plan.id)
            .order_by(AgentPlanStep.created_at)
        )
        plans.append({
            "id": plan.id,
            "original_request": plan.original_request,
            "status": plan.status,
            "summary": plan.summary,
            "result": json.loads(plan.result) if plan.result else None,
            "steps": [
                {
                    "id": step.id,
                    "agent": step.agent,
                    "action": step.action,
                    "dependencies": json.loads(step.dependencies),
                    "status": step.status,
                    "result": json.loads(step.result) if step.result else None,
                    "error": step.error,
                    "approval_id": step.approval_id,
                }
                for step in step_result.scalars().all()
            ],
            "created_at": plan.created_at.isoformat(),
        })
    return plans


@router.post("/plans", status_code=201)
async def create_plan(
    payload: AgentPlanCreate,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    step_ids = [
        str(step.step_id or uuid.uuid4())
        for step in payload.steps
    ]
    if len(set(step_ids)) != len(step_ids):
        raise HTTPException(status_code=422, detail="Plan step IDs must be unique")
    known_step_ids = set(step_ids)
    dependencies_by_step = {
        step_id: {str(dependency_id) for dependency_id in step.dependencies}
        for step_id, step in zip(step_ids, payload.steps)
    }
    if any(
        dependency_id not in known_step_ids or dependency_id == step_id
        for step_id, dependencies in dependencies_by_step.items()
        for dependency_id in dependencies
    ):
        raise HTTPException(
            status_code=422,
            detail="Plan dependencies must reference a different step in the same plan",
        )
    remaining = {step_id: set(dependencies) for step_id, dependencies in dependencies_by_step.items()}
    completed_step_ids: set[str] = set()
    while remaining:
        ready_step_ids = {
            step_id for step_id, dependencies in remaining.items()
            if dependencies.issubset(completed_step_ids)
        }
        if not ready_step_ids:
            raise HTTPException(status_code=422, detail="Plan dependencies must not contain a cycle")
        completed_step_ids.update(ready_step_ids)
        for step_id in ready_step_ids:
            del remaining[step_id]

    plan = AgentPlan(
        owner_user_id=current_user.id,
        original_request=payload.original_request,
        status="ready",
    )
    db.add(plan)
    await db.flush()
    for step_id, step_payload in zip(step_ids, payload.steps):
        step = AgentPlanStep(
            id=step_id,
            plan_id=plan.id,
            agent=step_payload.agent,
            action=step_payload.action,
            parameters=json.dumps(step_payload.parameters),
            dependencies=json.dumps(sorted(dependencies_by_step[step_id])),
            status="pending",
        )
        db.add(step)
    await db.flush()
    await audit_tool_execution(db, "orchestrator.plan.create", {"step_count": len(payload.steps)}, "Plan created", "success")
    await db.commit()
    return {"id": plan.id, "status": plan.status}


@router.post("/plans/{plan_id}/execute")
async def execute_plan(
    plan_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    plan_result = await db.execute(
        select(AgentPlan).where(
            AgentPlan.id == plan_id,
            AgentPlan.owner_user_id == current_user.id,
        )
    )
    plan = plan_result.scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")

    step_result = await db.execute(
        select(AgentPlanStep).where(AgentPlanStep.plan_id == plan_id).order_by(AgentPlanStep.created_at)
    )
    steps = list(step_result.scalars().all())
    steps_by_id = {step.id: step for step in steps}
    remaining_steps = list(steps)
    ordered_steps = []
    ordered_step_ids: set[str] = set()
    while remaining_steps:
        ready_steps = [
            step
            for step in remaining_steps
            if set(json.loads(step.dependencies)).issubset(ordered_step_ids)
        ]
        if not ready_steps:
            for step in remaining_steps:
                step.status = "blocked"
                step.error = "Plan dependency cycle detected"
            ordered_steps.extend(remaining_steps)
            break
        ordered_steps.extend(ready_steps)
        ordered_step_ids.update(step.id for step in ready_steps)
        ready_ids = {step.id for step in ready_steps}
        remaining_steps = [step for step in remaining_steps if step.id not in ready_ids]
    executed: list[dict[str, Any]] = []

    for step in ordered_steps:
        if step.status in {"completed", "failed"}:
            continue
        dependency_ids = json.loads(step.dependencies)
        if any(dependency_id not in steps_by_id for dependency_id in dependency_ids):
            step.status = "blocked"
            step.error = "A dependency does not belong to this plan"
            continue
        dependency_statuses = [steps_by_id[item].status for item in dependency_ids]
        if any(status != "completed" for status in dependency_statuses):
            if any(status in {"failed", "blocked"} for status in dependency_statuses):
                step.status = "blocked"
                step.error = "A dependency failed or is blocked"
            elif step.status != "awaiting_approval":
                step.status = "pending"
                step.error = "Waiting for dependencies to complete"
            continue

        tool_info = tool_registry.get_tool_info(step.action)
        parameters = json.loads(step.parameters)
        if not tool_info:
            step.status = "blocked"
            step.error = "No agent tool provider is registered"
            continue
        requires_approval = tool_info["requires_confirmation"]
        approval_summary = f"Plan step '{step.action}' requires approval"
        if requires_approval and step.status != "awaiting_approval":
            approval = ApprovalRequest(
                owner_user_id=current_user.id,
                action_category=3,
                action_name=step.action,
                summary=approval_summary,
                parameters=canonical_parameters(parameters),
                expires_at=_utcnow() + APPROVAL_TTL,
            )
            db.add(approval)
            await db.flush()
            step.status = "awaiting_approval"
            step.approval_id = approval.id
            executed.append({"step_id": step.id, "status": "awaiting_approval", "approval_id": approval.id})
            continue
        if requires_approval:
            approval_result = await db.execute(
                select(ApprovalRequest).where(
                    ApprovalRequest.id == step.approval_id,
                    ApprovalRequest.owner_user_id == current_user.id,
                )
            )
            approval = approval_result.scalar_one_or_none()
            if approval is None:
                step.status = "failed"
                step.error = "The plan step approval could not be found"
                continue
            if approval.status == "pending":
                executed.append({
                    "step_id": step.id,
                    "status": "awaiting_approval",
                    "approval_id": approval.id,
                })
                continue
            if approval.status != "approved":
                step.status = "failed"
                step.error = f"The plan step approval is {approval.status}"
                continue
            try:
                await require_approved_action(
                    db,
                    current_user.id,
                    approval.id,
                    step.action,
                    approval_summary,
                    parameters,
                    action_category=3,
                )
            except HTTPException as exc:
                step.status = "failed"
                step.error = str(exc.detail)
                continue
        elif step.status == "awaiting_approval":
            step.status = "failed"
            step.error = "The tool's approval policy changed; create a new plan"
            continue

        outcome = await tool_registry.execute_tool(
            step.action,
            parameters,
            db=db,
            confirmed=requires_approval,
        )
        if outcome.get("success"):
            step.status = "completed"
            step.result = json.dumps(outcome)
            executed.append({"step_id": step.id, "status": "completed", "result": outcome})
        else:
            step.status = "failed"
            step.error = outcome.get("error") or "Step failed"
            executed.append({"step_id": step.id, "status": "failed", "error": step.error})

    states = {step.status for step in steps}
    if "awaiting_approval" in states:
        plan.status = "awaiting_approval"
    elif "failed" in states or "blocked" in states:
        plan.status = "failed"
    elif "pending" in states:
        plan.status = "ready"
    else:
        plan.status = "completed"
    plan.result = json.dumps({"executed": executed})
    await db.flush()
    await audit_tool_execution(db, "orchestrator.plan.execute", {"plan_id": plan_id}, plan.result or "", plan.status)
    await db.commit()
    return {"id": plan.id, "status": plan.status, "result": json.loads(plan.result)}


@router.post("/workflows/{workflow_id}/cancel")
async def cancel_workflow(
    workflow_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(Workflow).where(Workflow.id == workflow_id))
    workflow = result.scalar_one_or_none()
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")
    workflow.enabled = False
    workflow.cancelled_at = _utcnow()
    run_result = await db.execute(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_id == workflow_id)
        .where(WorkflowRun.owner_user_id == current_user.id)
        .where(WorkflowRun.status.in_(["pending", "running", "awaiting_approval", "recovery_pending", "paused"]))
    )
    for run in run_result.scalars().all():
        run.cancellation_requested = True
        run.pause_requested = False
        run.status = "cancelled"
        run.completed_at = _utcnow()
    await db.flush()
    await db.commit()
    return {"id": workflow.id, "cancelled": True}


@router.get("/dashboard")
async def chief_of_staff_dashboard(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    approval_result = await db.execute(
        select(ApprovalRequest).where(
            ApprovalRequest.owner_user_id == current_user.id,
            ApprovalRequest.status == "pending",
        ).order_by(ApprovalRequest.created_at.desc())
    )
    finance_result = await db.execute(
        select(FinanceItem).where(FinanceItem.status.in_(["pending", "overdue"])).order_by(FinanceItem.due_at)
    )
    refund_result = await db.execute(
        select(RefundItem).where(RefundItem.status != "received").order_by(RefundItem.updated_at.desc())
    )
    plan_result = await db.execute(
        select(AgentPlan)
        .where(AgentPlan.owner_user_id == current_user.id)
        .order_by(AgentPlan.updated_at.desc())
        .limit(10)
    )
    workflow_result = await db.execute(select(Workflow).order_by(Workflow.updated_at.desc()).limit(10))
    booking_result = await db.execute(select(Booking).order_by(Booking.created_at.desc()).limit(10))
    reminder_result = await db.execute(
        select(Reminder)
        .where(
            Reminder.owner_user_id == current_user.id,
            Reminder.status != "completed",
        )
        .order_by(Reminder.remind_at)
        .limit(10)
    )
    briefing_result = await db.execute(select(DailyBriefing).order_by(DailyBriefing.created_at.desc()).limit(1))
    latest_briefing = briefing_result.scalar_one_or_none()
    return {
        "pending_approvals": [
            {"id": item.id, "action_name": item.action_name, "summary": item.summary, "category": item.action_category}
            for item in approval_result.scalars().all()
        ],
        "upcoming_bills": [
            {"id": item.id, "title": item.title, "amount": item.amount, "currency": item.currency, "due_at": item.due_at.isoformat() if item.due_at else None, "status": item.status}
            for item in finance_result.scalars().all()
        ],
        "open_refunds": [
            {"id": item.id, "merchant": item.merchant, "order_id": item.order_id, "amount": item.amount, "status": item.status}
            for item in refund_result.scalars().all()
        ],
        "recent_plans": [
            {"id": item.id, "status": item.status, "request": item.original_request[:300]}
            for item in plan_result.scalars().all()
        ],
        "recent_workflows": [
            {"id": item.id, "name": item.name, "enabled": item.enabled, "trigger_type": item.trigger_type}
            for item in workflow_result.scalars().all()
        ],
        "upcoming_bookings": [
            {
                "id": item.id,
                "provider": item.provider,
                "service": item.service,
                "status": item.status,
                "scheduled_at": item.scheduled_at.isoformat() if item.scheduled_at else None,
            }
            for item in booking_result.scalars().all()
        ],
        "upcoming_reminders": [
            {
                "id": item.id,
                "title": item.title,
                "remind_at": item.remind_at.isoformat(),
                "status": item.status,
            }
            for item in reminder_result.scalars().all()
        ],
        "latest_briefing": (
            {
                "id": latest_briefing.id,
                "briefing_date": latest_briefing.briefing_date,
                "content": latest_briefing.content,
            }
            if latest_briefing
            else None
        ),
    }


@router.post("/bookings", status_code=201)
async def create_booking(payload: BookingCreate, db: AsyncSession = Depends(get_db)):
    item = Booking(
        provider=payload.provider,
        service=payload.service,
        scheduled_at=payload.scheduled_at,
        timezone=payload.timezone,
        status="planned",
    )
    db.add(item)
    await db.flush()
    await audit_tool_execution(db, "booking.plan", payload.model_dump(), "Booking plan created; no provider committed", "pending")
    await db.commit()
    return {
        "id": item.id,
        "status": item.status,
        "committed": False,
        "message": "Availability or commitment requires the provider adapter and explicit approval.",
    }


@router.post("/bookings/{booking_id}/confirm")
async def confirm_booking(
    booking_id: str,
    payload: BookingConfirm,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(Booking).where(Booking.id == booking_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Booking not found")
    approval = ApprovalRequest(
        owner_user_id=current_user.id,
        action_category=3,
        action_name="booking.confirm",
        summary=f"Confirm booking {booking_id} with provider confirmation {payload.confirmation_id}",
        parameters=json.dumps(payload.model_dump()),
    )
    db.add(approval)
    await db.flush()
    item.status = "planned"
    item.confirmation_id = payload.confirmation_id
    item.evidence = payload.evidence
    await db.flush()
    await audit_tool_execution(db, "booking.confirm", payload.model_dump(), "Provider confirmation recorded; approval retained", "pending")
    await db.commit()
    return {"id": item.id, "status": item.status, "approval_id": approval.id}


@router.post("/bookings/{booking_id}/cancel")
async def cancel_booking(
    booking_id: str,
    payload: BookingCancel,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(select(Booking).where(Booking.id == booking_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Booking not found")
    approval = await _require_booking_approval(db, current_user.id, payload.approval_id, booking_id, payload.reason)
    if approval.status == "pending":
        raise HTTPException(status_code=202, detail="Cancellation approval required", headers={"X-Approval-ID": approval.id})
    item.status = "cancelled"
    item.cancellation_reason = payload.reason
    await db.flush()
    await audit_tool_execution(db, "booking.cancel", {"booking_id": booking_id, "reason": payload.reason}, "Booking cancelled in JARVIS; provider cancellation must be confirmed", "pending")
    await db.commit()
    return {"id": item.id, "cancelled": True, "provider_verified": False}


async def _require_booking_approval(
    db: AsyncSession,
    owner_user_id: str,
    approval_id: str | None,
    booking_id: str,
    reason: str,
) -> ApprovalRequest:
    return await require_approved_action(
        db,
        owner_user_id,
        approval_id,
        "booking.cancel",
        f"Cancel booking {booking_id}: {reason}",
        {"booking_id": booking_id, "reason": reason},
    )


@router.get("/bookings")
async def list_bookings(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Booking).order_by(Booking.created_at.desc()))
    return [
        {
            "id": item.id,
            "provider": item.provider,
            "service": item.service,
            "status": item.status,
            "scheduled_at": item.scheduled_at.isoformat() if item.scheduled_at else None,
            "timezone": item.timezone,
            "confirmation_id": item.confirmation_id,
            "evidence": item.evidence,
        }
        for item in result.scalars().all()
    ]


@router.post("/reminders", status_code=201)
async def create_reminder(
    payload: ReminderCreate,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    values = payload.model_dump()
    tz = get_timezone(payload.timezone)
    values["remind_at"] = normalize_local_datetime(payload.remind_at, tz)
    values["ends_at"] = (
        normalize_local_datetime(payload.ends_at, tz) if payload.ends_at is not None else None
    )
    values["weekdays"] = json.dumps(payload.weekdays) if payload.weekdays else None
    values["anchor_day"] = (
        (payload.remind_at.astimezone(tz) if payload.remind_at.tzinfo else payload.remind_at).day
        if payload.recurrence == "monthly"
        else None
    )
    local_start = payload.remind_at.astimezone(tz) if payload.remind_at.tzinfo else payload.remind_at
    values["local_time"] = local_start.timetz().replace(tzinfo=None).isoformat()
    item = Reminder(owner_user_id=current_user.id, **values)
    db.add(item)
    await db.flush()
    await db.commit()
    return {
        "id": item.id,
        "status": item.status,
        "remind_at": item.remind_at.isoformat(),
        "recurrence": item.recurrence,
        "timezone": item.timezone,
    }


@router.get("/reminders")
async def list_reminders(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(Reminder)
        .where(Reminder.owner_user_id == current_user.id)
        .order_by(Reminder.remind_at)
    )
    now = _utcnow()
    def reminder_is_due(item: Reminder) -> bool:
        remind_at = item.remind_at
        if remind_at.tzinfo is None:
            remind_at = remind_at.replace(tzinfo=timezone.utc)
        return item.status == "scheduled" and remind_at <= now
    return [
        {
            "id": item.id,
            "title": item.title,
            "details": item.details,
            "remind_at": item.remind_at.isoformat(),
            "status": "due" if reminder_is_due(item) else item.status,
            "recurrence": item.recurrence,
            "weekdays": json.loads(item.weekdays or "[]"),
            "anchor_day": item.anchor_day,
            "local_time": item.local_time,
            "interval_minutes": item.interval_minutes,
            "timezone": item.timezone,
            "occurrence_count": item.occurrence_count,
            "max_occurrences": item.max_occurrences,
            "ends_at": item.ends_at.isoformat() if item.ends_at else None,
        }
        for item in result.scalars().all()
    ]


@router.post("/reminders/{reminder_id}/complete")
async def complete_reminder(
    reminder_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(Reminder).where(
            Reminder.id == reminder_id,
            Reminder.owner_user_id == current_user.id,
        )
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Reminder not found")
    item.status = "completed"
    await db.execute(
        update(ReminderNotification)
        .where(
            ReminderNotification.reminder_id == reminder_id,
            ReminderNotification.owner_user_id == current_user.id,
            ReminderNotification.status.in_(["unread", "read", "snoozed"]),
        )
        .values(status="completed", completed_at=_utcnow())
    )
    await db.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.notification_id.in_(
                select(ReminderNotification.id).where(
                    ReminderNotification.reminder_id == reminder_id,
                    ReminderNotification.owner_user_id == current_user.id,
                )
            ),
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.status.in_(["pending", "delivering", "awaiting_approval"]),
        )
        .values(status="cancelled", next_attempt_at=None, lease_expires_at=None)
    )
    await db.flush()
    await db.commit()
    return {"id": item.id, "status": item.status}


@router.get("/notifications")
async def list_notifications(
    unread_only: bool = False,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    bounded_limit = max(1, min(limit, 100))
    query = select(ReminderNotification).where(
        ReminderNotification.owner_user_id == current_user.id
    )
    if unread_only:
        query = query.where(ReminderNotification.status == "unread")
    result = await db.execute(
        query.order_by(ReminderNotification.delivered_at.desc()).limit(bounded_limit)
    )
    items = list(result.scalars().all())
    delivery_result = await db.execute(
        select(NotificationDelivery).where(
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.notification_id.in_([item.id for item in items] or [""]),
        )
    )
    deliveries_by_notification: dict[str, list[NotificationDelivery]] = {}
    for delivery in delivery_result.scalars().all():
        deliveries_by_notification.setdefault(delivery.notification_id, []).append(delivery)
    return [
        {
            "id": item.id,
            "reminder_id": item.reminder_id,
            "title": item.title,
            "details": item.details,
            "priority": item.priority,
            "status": item.status,
            "delivered_at": item.delivered_at.isoformat(),
            "read_at": item.read_at.isoformat() if item.read_at else None,
            "occurrence_number": item.occurrence_number,
            "missed_count": item.missed_count,
            "deliveries": [
                {
                    "channel": delivery.channel,
                    "status": delivery.status,
                    "attempt_count": delivery.attempt_count,
                    "last_error": delivery.last_error,
                    "provider_message_id": delivery.provider_message_id,
                    "approval_id": delivery.approval_id,
                    "delivered_at": delivery.delivered_at.isoformat() if delivery.delivered_at else None,
                }
                for delivery in deliveries_by_notification.get(item.id, [])
            ],
        }
        for item in items
    ]


def _preference_response(preferences: NotificationPreference | None) -> dict[str, Any]:
    if preferences is None:
        return {
            "enabled_channels": ["in_app", "desktop"],
            "timezone": "UTC",
            "quiet_hours_start": None,
            "quiet_hours_end": None,
            "priority": "normal",
            "snooze_minutes": 5,
        }
    return {
        "enabled_channels": json.loads(preferences.enabled_channels),
        "timezone": preferences.timezone,
        "quiet_hours_start": preferences.quiet_hours_start,
        "quiet_hours_end": preferences.quiet_hours_end,
        "priority": preferences.priority,
        "snooze_minutes": preferences.snooze_minutes,
    }


@router.get("/notification-preferences")
async def get_notification_preferences(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(NotificationPreference).where(
            NotificationPreference.owner_user_id == current_user.id
        )
    )
    preferences = result.scalar_one_or_none()
    account_result = await db.execute(
        select(ConnectedAccount).where(ConnectedAccount.provider == "google")
    )
    account = account_result.scalar_one_or_none()
    scopes = json.loads(account.scopes or "[]") if account else []
    return {
        **_preference_response(preferences),
        "gmail_available": bool(
            account and account.status == "connected" and "https://www.googleapis.com/auth/gmail.send" in scopes
        ),
    }


@router.put("/notification-preferences")
async def update_notification_preferences(
    payload: NotificationPreferencesUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    if "email" in payload.enabled_channels:
        account_result = await db.execute(
            select(ConnectedAccount).where(ConnectedAccount.provider == "google")
        )
        account = account_result.scalar_one_or_none()
        scopes = json.loads(account.scopes or "[]") if account else []
        if not (
            account
            and account.status == "connected"
            and "https://www.googleapis.com/auth/gmail.send" in scopes
        ):
            raise HTTPException(
                status_code=409,
                detail="Connect Gmail with the send permission before enabling email reminders",
            )
    result = await db.execute(
        select(NotificationPreference).where(
            NotificationPreference.owner_user_id == current_user.id
        )
    )
    preferences = result.scalar_one_or_none()
    values = payload.model_dump()
    values["enabled_channels"] = json.dumps(values["enabled_channels"])
    if preferences is None:
        preferences = NotificationPreference(owner_user_id=current_user.id, **values)
        db.add(preferences)
    else:
        for key, value in values.items():
            setattr(preferences, key, value)
    for channel in ("desktop", "email"):
        if channel not in payload.enabled_channels:
            await db.execute(
                update(NotificationDelivery)
                .where(
                    NotificationDelivery.owner_user_id == current_user.id,
                    NotificationDelivery.channel == channel,
                    NotificationDelivery.status.in_(["pending", "awaiting_approval"]),
                )
                .values(status="disabled", next_attempt_at=None, lease_expires_at=None)
            )
    await db.commit()
    return _preference_response(preferences)


@router.post("/notifications/{notification_id}/read")
async def mark_notification_read(
    notification_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(ReminderNotification).where(
            ReminderNotification.id == notification_id,
            ReminderNotification.owner_user_id == current_user.id,
        )
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Notification not found")
    if item.status == "unread":
        item.status = "read"
        item.read_at = _utcnow()
        await db.commit()
    return {"id": item.id, "status": item.status}


@router.post("/notifications/desktop/claim")
async def claim_desktop_notifications(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    now = _utcnow()
    preference_result = await db.execute(
        select(NotificationPreference).where(
            NotificationPreference.owner_user_id == current_user.id
        )
    )
    preferences = preference_result.scalar_one_or_none()
    if "desktop" not in set(
        json.loads(preferences.enabled_channels) if preferences else ["in_app", "desktop"]
    ):
        await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.owner_user_id == current_user.id,
                NotificationDelivery.channel == "desktop",
                NotificationDelivery.status == "pending",
            )
            .values(status="disabled", next_attempt_at=None)
        )
        await db.commit()
        return []
    result = await db.execute(
        select(NotificationDelivery)
        .where(
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.channel == "desktop",
            NotificationDelivery.status == "pending",
            (NotificationDelivery.next_attempt_at.is_(None))
            | (NotificationDelivery.next_attempt_at <= now),
        )
        .order_by(NotificationDelivery.created_at)
        .limit(20)
    )
    claimed = []
    for delivery in result.scalars().all():
        changed = await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.id == delivery.id,
                NotificationDelivery.status == "pending",
            )
            .values(
                status="delivering",
                attempt_count=NotificationDelivery.attempt_count + 1,
                lease_expires_at=now + timedelta(seconds=45),
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            continue
        notification_result = await db.execute(
            select(ReminderNotification).where(
                ReminderNotification.id == delivery.notification_id,
                ReminderNotification.owner_user_id == current_user.id,
                ReminderNotification.status == "unread",
            )
        )
        notification = notification_result.scalar_one_or_none()
        if notification is None:
            await db.execute(
                update(NotificationDelivery)
                .where(NotificationDelivery.id == delivery.id)
                .values(status="cancelled", lease_expires_at=None)
            )
            continue
        claimed.append({
            "delivery_id": delivery.id,
            "notification_id": notification.id,
            "title": notification.title,
            "priority": notification.priority,
        })
    await db.commit()
    return claimed


@router.post("/notifications/desktop/{delivery_id}/ack")
async def acknowledge_desktop_delivery(
    delivery_id: str,
    payload: DesktopDeliveryAck,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(NotificationDelivery).where(
            NotificationDelivery.id == delivery_id,
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.channel == "desktop",
            NotificationDelivery.status == "delivering",
        )
    )
    delivery = result.scalar_one_or_none()
    if delivery is None:
        raise HTTPException(status_code=404, detail="Desktop delivery is not available")
    now = _utcnow()
    if payload.success:
        delivery.status = "delivered"
        delivery.delivered_at = now
        delivery.last_error = None
        delivery.lease_expires_at = None
        delivery.next_attempt_at = None
    elif delivery.attempt_count < 3:
        delivery.status = "pending"
        delivery.last_error = payload.error or "Desktop notification could not be displayed"
        delivery.next_attempt_at = now + timedelta(seconds=15 * (2 ** (delivery.attempt_count - 1)))
        delivery.lease_expires_at = None
    else:
        delivery.status = "failed"
        delivery.last_error = payload.error or "Desktop notification failed after three attempts"
        delivery.lease_expires_at = None
        delivery.next_attempt_at = None
    await db.commit()
    return {"delivery_id": delivery.id, "status": delivery.status}


@router.post("/notifications/{notification_id}/snooze")
async def snooze_notification(
    notification_id: str,
    payload: ReminderSnooze,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(ReminderNotification).where(
            ReminderNotification.id == notification_id,
            ReminderNotification.owner_user_id == current_user.id,
            ReminderNotification.status.in_(["unread", "read"]),
        )
    )
    notification = result.scalar_one_or_none()
    if notification is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    snoozed_until = _utcnow() + timedelta(minutes=payload.minutes)
    notification.status = "snoozed"
    notification.snoozed_until = snoozed_until
    await db.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.notification_id == notification.id,
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.channel == "desktop",
            NotificationDelivery.status.in_(["delivered", "failed"]),
        )
        .values(
            status="pending",
            attempt_count=0,
            next_attempt_at=snoozed_until,
            lease_expires_at=None,
            last_error=None,
        )
    )
    await db.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.notification_id == notification.id,
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.channel == "desktop",
            NotificationDelivery.status == "pending",
        )
        .values(next_attempt_at=snoozed_until)
    )
    await db.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.notification_id == notification.id,
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.channel == "email",
            NotificationDelivery.status == "pending",
        )
        .values(next_attempt_at=snoozed_until)
    )
    await db.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.notification_id == notification.id,
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.channel == "email",
            NotificationDelivery.status == "awaiting_approval",
        )
        .values(status="cancelled", last_error="Snoozed by user", next_attempt_at=None)
    )
    await db.commit()
    return {"id": notification.id, "status": notification.status, "snoozed_until": snoozed_until.isoformat()}


@router.post("/notifications/{notification_id}/retry-desktop")
async def retry_desktop_delivery(
    notification_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(NotificationDelivery).where(
            NotificationDelivery.notification_id == notification_id,
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.channel == "desktop",
            NotificationDelivery.status == "failed",
        )
    )
    delivery = result.scalar_one_or_none()
    if delivery is None:
        raise HTTPException(status_code=409, detail="No failed desktop delivery can be retried")
    delivery.status = "pending"
    delivery.attempt_count = 0
    delivery.next_attempt_at = _utcnow()
    delivery.last_error = None
    await db.commit()
    return {"delivery_id": delivery.id, "status": delivery.status}


@router.post("/notifications/{notification_id}/retry-email")
async def retry_email_delivery(
    notification_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(NotificationDelivery).where(
            NotificationDelivery.notification_id == notification_id,
            NotificationDelivery.owner_user_id == current_user.id,
            NotificationDelivery.channel == "email",
            NotificationDelivery.status == "failed",
        )
    )
    delivery = result.scalar_one_or_none()
    if delivery is None:
        raise HTTPException(
            status_code=409,
            detail="Only confirmed failed email deliveries can be retried; uncertain sends require manual review",
        )
    delivery.status = "pending"
    delivery.attempt_count = 0
    delivery.approval_id = None
    delivery.next_attempt_at = _utcnow()
    delivery.last_error = None
    await db.commit()
    return {
        "delivery_id": delivery.id,
        "status": delivery.status,
        "approval_required": True,
    }


@router.post("/reminders/{reminder_id}/snooze")
async def snooze_reminder(
    reminder_id: str,
    payload: ReminderSnooze,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    result = await db.execute(
        select(Reminder).where(
            Reminder.id == reminder_id,
            Reminder.owner_user_id == current_user.id,
        )
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Reminder not found")
    if item.status == "completed":
        raise HTTPException(status_code=409, detail="A completed reminder cannot be snoozed")
    if item.recurrence:
        notification_result = await db.execute(
            select(ReminderNotification)
            .where(
                ReminderNotification.reminder_id == reminder_id,
                ReminderNotification.owner_user_id == current_user.id,
                ReminderNotification.status.in_(["unread", "read"]),
            )
            .order_by(ReminderNotification.generation.desc())
            .limit(1)
        )
        notification = notification_result.scalar_one_or_none()
        if notification is None:
            raise HTTPException(status_code=409, detail="No active reminder occurrence can be snoozed")
        notification.status = "snoozed"
        notification.snoozed_until = _utcnow() + timedelta(minutes=payload.minutes)
        await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.notification_id == notification.id,
                NotificationDelivery.owner_user_id == current_user.id,
                NotificationDelivery.channel == "desktop",
                NotificationDelivery.status.in_(["delivered", "failed"]),
            )
            .values(
                status="pending",
                attempt_count=0,
                next_attempt_at=notification.snoozed_until,
                lease_expires_at=None,
                last_error=None,
            )
        )
        await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.notification_id == notification.id,
                NotificationDelivery.owner_user_id == current_user.id,
                NotificationDelivery.channel == "desktop",
                NotificationDelivery.status == "pending",
            )
            .values(next_attempt_at=notification.snoozed_until)
        )
        await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.notification_id == notification.id,
                NotificationDelivery.owner_user_id == current_user.id,
                NotificationDelivery.channel == "email",
                NotificationDelivery.status == "pending",
            )
            .values(next_attempt_at=notification.snoozed_until)
        )
        await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.notification_id == notification.id,
                NotificationDelivery.owner_user_id == current_user.id,
                NotificationDelivery.channel == "email",
                NotificationDelivery.status == "awaiting_approval",
            )
            .values(status="cancelled", last_error="Snoozed by user", next_attempt_at=None)
        )
        await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.notification_id == notification.id,
                NotificationDelivery.owner_user_id == current_user.id,
                NotificationDelivery.channel == "desktop",
                NotificationDelivery.status.in_(["delivered", "failed"]),
            )
            .values(
                status="pending",
                attempt_count=0,
                next_attempt_at=notification.snoozed_until,
                lease_expires_at=None,
                last_error=None,
            )
        )
        await db.commit()
        return {
            "id": item.id,
            "status": item.status,
            "remind_at": notification.snoozed_until.isoformat(),
        }
    item.remind_at = _utcnow() + timedelta(minutes=payload.minutes)
    item.status = "scheduled"
    await db.execute(
        update(ReminderNotification)
        .where(
            ReminderNotification.reminder_id == reminder_id,
            ReminderNotification.owner_user_id == current_user.id,
            ReminderNotification.generation == item.notification_generation,
            ReminderNotification.status.in_(["unread", "read"]),
        )
        .values(status="snoozed", read_at=_utcnow())
    )
    await db.commit()
    return {"id": item.id, "status": item.status, "remind_at": item.remind_at.isoformat()}


@router.post("/briefings/daily")
async def generate_daily_briefing(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_current_user),
):
    today = datetime.now(timezone.utc).date().isoformat()
    finance_result = await db.execute(select(FinanceItem).where(FinanceItem.status.in_(["pending", "overdue"])))
    refund_result = await db.execute(select(RefundItem).where(RefundItem.status != "received"))
    approval_result = await db.execute(select(ApprovalRequest).where(ApprovalRequest.status == "pending"))
    reminder_result = await db.execute(
        select(Reminder).where(
            Reminder.owner_user_id == current_user.id,
            Reminder.status == "scheduled",
        )
    )

    finance = list(finance_result.scalars().all())
    refunds = list(refund_result.scalars().all())
    approvals = list(approval_result.scalars().all())
    reminders = []
    briefing_deadline = datetime.now(timezone.utc) + timedelta(days=2)
    for reminder in reminder_result.scalars().all():
        reminder_time = reminder.remind_at
        if reminder_time.tzinfo is None:
            reminder_time = reminder_time.replace(tzinfo=timezone.utc)
        if reminder_time <= briefing_deadline:
            reminders.append(reminder)
    content = "\n".join([
        f"Daily briefing for {today}",
        f"Pending approvals: {len(approvals)}",
        f"Upcoming or overdue bills: {len(finance)}",
        f"Open refunds: {len(refunds)}",
        f"Reminders due in the next 48 hours: {len(reminders)}",
    ])
    briefing = DailyBriefing(
        briefing_date=today,
        content=content,
        source_counts=json.dumps({
            "approvals": len(approvals),
            "finance": len(finance),
            "refunds": len(refunds),
            "reminders": len(reminders),
        }),
    )
    db.add(briefing)
    await db.flush()
    await db.commit()
    return {
        "id": briefing.id,
        "briefing_date": briefing.briefing_date,
        "content": briefing.content,
        "source_counts": json.loads(briefing.source_counts),
    }
