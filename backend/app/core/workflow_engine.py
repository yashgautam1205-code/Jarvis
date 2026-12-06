"""Durable, approval-aware workflow action execution."""

import asyncio
import json
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.memory.models import (
    ApprovalRequest,
    Workflow,
    WorkflowActionExecution,
    WorkflowExecutionAttempt,
    WorkflowRun,
)
from app.security.approvals import canonical_parameters, require_approved_action
from app.tools.registry import tool_registry

SAFE_TO_RETRY_TOOLS = frozenset({
    "get_time",
    "get_system_info",
    "read_file",
    "list_directory",
    "get_file_info",
    "search_web",
})
NO_APPROVAL_TOOLS = SAFE_TO_RETRY_TOOLS | frozenset({
    "olostep_search",
    "olostep_scrape",
    "olostep_answer",
    "olostep_map",
    "olostep_crawl",
})
TRANSIENT_ERROR = re.compile(
    r"(timeout|timed out|temporar|connection (?:reset|refused|lost)|"
    r"network unreachable|try again|http(?:/\d(?:\.\d)?)?\s+(?:429|5\d\d)|"
    r"\b(?:429|5\d\d)\b.*(?:response|server|unavailable))",
    re.IGNORECASE,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_transient(error: str | None) -> bool:
    return bool(error and TRANSIENT_ERROR.search(error))


def _safe_to_retry_tool(name: str) -> bool:
    if name == "search_web":
        from app.services.olostep import OlostepClient

        return not OlostepClient().configured
    return name in SAFE_TO_RETRY_TOOLS


async def _honor_run_control(
    db: AsyncSession,
    run: WorkflowRun,
    executed: list[dict[str, Any]],
) -> dict[str, Any] | None:
    await db.refresh(run, attribute_names=["cancellation_requested", "pause_requested"])
    if run.cancellation_requested:
        run.status = "cancelled"
        run.completed_at = _now()
        run.result = json.dumps({"executed": executed})
    elif run.pause_requested:
        run.status = "paused"
        run.completed_at = None
        run.error = "Paused by user at an action boundary"
        run.result = json.dumps({"executed": executed})
    else:
        return None
    await db.commit()
    return {
        "run_id": run.id,
        "status": run.status,
        "progress": run.progress,
        "result": json.loads(run.result) if run.result else None,
    }


async def _load_action(
    db: AsyncSession,
    run: WorkflowRun,
    index: int,
    action: dict[str, Any],
) -> WorkflowActionExecution:
    result = await db.execute(
        select(WorkflowActionExecution).where(
            WorkflowActionExecution.workflow_run_id == run.id,
            WorkflowActionExecution.action_index == index,
        )
    )
    state = result.scalar_one_or_none()
    if state:
        if state.action_name != str(action.get("name") or action.get("type") or ""):
            raise HTTPException(status_code=409, detail="Workflow action definition changed during recovery")
        return state

    name = str(action.get("name") or action.get("type") or "")
    parameters = action.get("parameters") if isinstance(action.get("parameters"), dict) else {}
    state = WorkflowActionExecution(
        workflow_run_id=run.id,
        action_index=index,
        action_name=name,
        parameters=canonical_parameters(parameters),
        status="pending",
        idempotency_key=f"{run.id}:{index}",
    )
    db.add(state)
    await db.flush()
    await db.commit()
    return state


async def _create_approval(
    db: AsyncSession,
    workflow: Workflow,
    run: WorkflowRun,
    state: WorkflowActionExecution,
    parameters: dict[str, Any],
) -> ApprovalRequest:
    approval = ApprovalRequest(
        owner_user_id=run.owner_user_id,
        action_category=3,
        action_name=state.action_name,
        summary=f"Workflow '{workflow.name}' requests execution of {state.action_name}",
        parameters=canonical_parameters(parameters),
    )
    db.add(approval)
    await db.flush()
    state.approval_id = approval.id
    state.status = "awaiting_approval"
    run.status = "awaiting_approval"
    run.result = json.dumps({
        "executed": [{"name": state.action_name, "status": "awaiting_approval", "approval_id": approval.id}]
    })
    await db.commit()
    return approval


async def execute_workflow_run(
    db: AsyncSession,
    workflow: Workflow,
    run: WorkflowRun,
    *,
    is_recovery: bool = False,
) -> dict[str, Any]:
    """Execute from durable action checkpoints and never replay uncertain mutations."""
    actions = json.loads(workflow.actions)
    executed: list[dict[str, Any]] = []
    control_response = await _honor_run_control(db, run, executed)
    if control_response:
        return control_response
    run.status = "running"
    run.completed_at = None
    await db.commit()
    for index, action in enumerate(actions):
        await _load_action(db, run, index, action)

    for index, action in enumerate(actions):
        control_response = await _honor_run_control(db, run, executed)
        if control_response:
            return control_response
        if workflow.cancelled_at:
            run.cancellation_requested = True
            control_response = await _honor_run_control(db, run, executed)
            if control_response:
                return control_response

        name = str(action.get("name") or action.get("type") or "")
        if not name:
            run.status = "failed"
            run.error = "Workflow action has no name"
            run.completed_at = _now()
            await db.commit()
            break
        parameters = action.get("parameters") if isinstance(action.get("parameters"), dict) else {}
        tool = tool_registry.get_tool_info(name)
        if not tool:
            run.status = "blocked"
            run.error = f"No provider is registered for action '{name}'"
            run.completed_at = _now()
            await db.commit()
            break

        state = await _load_action(db, run, index, action)
        if state.status == "completed":
            executed.append({"name": name, "status": "completed", "result": json.loads(state.result or "{}")})
            run.progress = int((index + 1) * 100 / max(1, len(actions)))
            continue
        if state.status == "recovery_review_required":
            run.status = "recovery_review_required"
            run.error = state.error or "Action execution needs manual verification"
            await db.commit()
            return {"run_id": run.id, "status": run.status, "progress": run.progress, "result": None}
        if state.status == "running":
            # A process can die after the external side effect but before its checkpoint.
            if not _safe_to_retry_tool(name):
                state.status = "recovery_review_required"
                state.error = "Execution outcome is uncertain; verify the provider before deciding whether to retry"
                run.status = "recovery_review_required"
                run.error = state.error
                await db.commit()
                return {"run_id": run.id, "status": run.status, "progress": run.progress, "result": None}
            state.status = "pending"
            state.error = "Interrupted safe read-only action will be retried"
            await db.commit()

        requires_approval = tool["requires_confirmation"] or name not in NO_APPROVAL_TOOLS
        if requires_approval:
            approval = None
            if state.approval_id:
                approval_result = await db.execute(
                    select(ApprovalRequest).where(
                        ApprovalRequest.id == state.approval_id,
                        ApprovalRequest.owner_user_id == run.owner_user_id,
                    )
                )
                approval = approval_result.scalar_one_or_none()
            if approval is None:
                await _create_approval(db, workflow, run, state, parameters)
                return {
                    "run_id": run.id,
                    "status": run.status,
                    "progress": run.progress,
                    "result": json.loads(run.result or "{}"),
                }
            if approval.status == "pending":
                run.status = "awaiting_approval"
                await db.commit()
                return {
                    "run_id": run.id,
                    "status": run.status,
                    "progress": run.progress,
                    "result": json.loads(run.result or "{}"),
                }
            if approval.status != "approved":
                state.status = "failed"
                state.error = f"Required approval is {approval.status}"
                run.status = "failed"
                run.error = state.error
                run.completed_at = _now()
                await db.commit()
                return {"run_id": run.id, "status": run.status, "progress": run.progress, "result": None}
            await require_approved_action(
                db,
                run.owner_user_id,
                approval.id,
                name,
                approval.summary,
                parameters,
                3,
            )

        completed = False
        for retry_index in range(workflow.max_retries + 1):
            control_response = await _honor_run_control(db, run, executed)
            if control_response:
                return control_response

            state.status = "running"
            state.attempt_count += 1
            state.error = None
            run.retry_attempt = max(run.retry_attempt, retry_index)
            attempt = WorkflowExecutionAttempt(
                action_execution_id=state.id,
                attempt_number=state.attempt_count,
                outcome="running",
                is_recovery=is_recovery or retry_index > 0,
            )
            db.add(attempt)
            await db.flush()
            await db.commit()
            try:
                outcome = await asyncio.wait_for(
                    tool_registry.execute_tool(
                        name,
                        parameters,
                        db=db,
                        confirmed=requires_approval,
                    ),
                    timeout=workflow.timeout_seconds,
                )
                error = outcome.get("error") if not outcome.get("success") else None
            except asyncio.TimeoutError:
                outcome = {"success": False, "error": "Action timed out"}
                error = outcome["error"]

            attempt.completed_at = _now()
            attempt.error = error
            if outcome.get("success"):
                attempt.outcome = "completed"
                state.status = "completed"
                state.result = json.dumps(outcome)
                executed.append({"name": name, "status": "completed", "result": outcome})
                run.progress = int((index + 1) * 100 / max(1, len(actions)))
                await db.commit()
                completed = True
                break

            attempt.outcome = "retryable_failure" if _is_transient(error) else "permanent_failure"
            state.error = str(error or "Workflow action failed")
            await db.commit()
            control_response = await _honor_run_control(db, run, executed)
            if control_response:
                return control_response
            if requires_approval:
                state.status = "recovery_review_required"
                state.error = "Approved action returned an uncertain outcome; verify externally before any retry"
                run.status = "recovery_review_required"
                run.error = state.error
                await db.commit()
                return {"run_id": run.id, "status": run.status, "progress": run.progress, "result": None}
            if (
                not _is_transient(error)
                or not _safe_to_retry_tool(name)
                or retry_index >= workflow.max_retries
            ):
                state.status = "failed"
                run.status = "failed"
                run.error = state.error
                run.completed_at = _now()
                await db.commit()
                break
            await asyncio.sleep(min(2 ** (retry_index + 1), 30))

        if run.status in {"failed", "recovery_review_required", "cancelled"}:
            break
        if not completed:
            break
        control_response = await _honor_run_control(db, run, executed)
        if control_response:
            return control_response

    if run.status == "running":
        run.status = "completed"
        run.result = json.dumps({"executed": executed})
        run.completed_at = _now()
    await db.commit()
    return {
        "run_id": run.id,
        "status": run.status,
        "progress": run.progress,
        "result": json.loads(run.result) if run.result else None,
    }


async def recover_interrupted_workflow_runs(db: AsyncSession) -> int:
    """Queue interrupted safe actions and quarantine uncertain side effects."""
    result = await db.execute(
        select(WorkflowRun).where(WorkflowRun.status.in_(["running", "pending"]))
    )
    runs = list(result.scalars().all())
    recovered = 0
    for run in runs:
        if run.pause_requested:
            run.status = "paused"
            run.error = "Paused by user before restart recovery"
            recovered += 1
            continue
        states_result = await db.execute(
            select(WorkflowActionExecution).where(WorkflowActionExecution.workflow_run_id == run.id)
        )
        states = list(states_result.scalars().all())
        uncertain = False
        for state in states:
            if state.status != "running":
                continue
            if _safe_to_retry_tool(state.action_name):
                state.status = "pending"
                state.error = "Restart recovery queued a safe read-only retry"
            else:
                state.status = "recovery_review_required"
                state.error = "Interrupted action may have completed externally; verify before retry"
                uncertain = True
        run.status = "recovery_review_required" if uncertain else "recovery_pending"
        run.error = "Manual verification required" if uncertain else "Safe actions queued for automatic recovery"
        recovered += 1
    await db.commit()
    return recovered
