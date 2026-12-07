import asyncio
import hashlib
import hmac
import json
import time
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.api.google import gmail_send
from app.core.config import settings


def _stripe_signature(payload: bytes, secret: str, timestamp: int | None = None) -> str:
    event_time = int(time.time()) if timestamp is None else timestamp
    signed_payload = str(event_time).encode("ascii") + b"." + payload
    digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"t={event_time},v1={digest}"


@pytest_asyncio.fixture(autouse=True)
async def reset_stripe_spending_state(initialize_test_database):
    from app.core.database import async_session_factory
    from app.memory.models import (
        PaymentRecord,
        PaymentReconciliationEvent,
        PaymentSpendingReservation,
        Setting,
        StripeWebhookEvent,
    )

    async with async_session_factory() as db:
        await db.execute(delete(PaymentReconciliationEvent))
        await db.execute(delete(PaymentRecord))
        await db.execute(delete(StripeWebhookEvent))
        await db.execute(delete(PaymentSpendingReservation))
        await db.execute(delete(Setting).where(
            Setting.key.in_(("finance.daily_limit", "finance.currency")),
        ))
        await db.commit()


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        ("Action timed out", True),
        ("HTTP/1.1 503 Service Unavailable", True),
        ("429 response from provider", True),
        ("invalid workflow parameters", False),
        ("permission denied", False),
    ],
)
def test_workflow_failure_classification_is_transient_only_for_retryable_errors(error, retryable):
    from app.core.workflow_engine import _is_transient

    assert _is_transient(error) is retryable


@pytest.mark.asyncio
async def test_workflow_crud_and_real_get_time_run(client):
    created = await client.post(
        "/api/workflows",
        json={
            "name": "Morning check",
            "description": "Get a real system time",
            "trigger_type": "manual",
            "trigger_config": {},
            "actions": [{"name": "get_time", "parameters": {}}],
        },
    )
    assert created.status_code == 201
    workflow_id = created.json()["id"]

    listed = await client.get("/api/workflows")
    assert listed.status_code == 200
    assert any(item["id"] == workflow_id for item in listed.json())

    run = await client.post(f"/api/workflows/{workflow_id}/run")
    assert run.status_code == 200
    assert run.json()["status"] == "completed"
    assert run.json()["result"]["executed"][0]["status"] == "completed"


@pytest.mark.asyncio
async def test_workflow_consequential_action_requires_approval(client):
    created = await client.post(
        "/api/workflows",
        json={
            "name": "Write document",
            "trigger_type": "manual",
            "actions": [{"name": "write_file", "parameters": {"path": "test.txt", "content": "test"}}],
        },
    )
    workflow_id = created.json()["id"]
    run = await client.post(f"/api/workflows/{workflow_id}/run")
    assert run.status_code == 200
    assert run.json()["status"] == "awaiting_approval"
    assert run.json()["result"]["executed"][0]["status"] == "awaiting_approval"


@pytest.mark.asyncio
async def test_workflow_requires_approval_for_unclassified_actions(client):
    created = await client.post(
        "/api/workflows",
        json={
            "name": "Open a website",
            "actions": [{"name": "open_url", "parameters": {"url": "https://example.com"}}],
        },
    )
    run = await client.post(f"/api/workflows/{created.json()['id']}/run")
    assert run.json()["status"] == "awaiting_approval"
    approvals = await client.get("/api/approvals")
    assert any(item["id"] == run.json()["result"]["executed"][0]["approval_id"] for item in approvals.json())


@pytest.mark.asyncio
async def test_workflow_attempt_history_is_persisted_and_safe_transient_failure_retries(
    client, monkeypatch
):
    from app.tools.registry import tool_registry

    original = tool_registry.execute_tool
    attempts = 0

    async def flaky_execute(name, parameters, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return {"success": False, "error": "connection timed out"}
        return await original(name, parameters, **kwargs)

    monkeypatch.setattr(tool_registry, "execute_tool", flaky_execute)
    created = await client.post(
        "/api/workflows",
        json={
            "name": "Retry safe read",
            "max_retries": 1,
            "actions": [{"name": "get_time", "parameters": {}}],
        },
    )
    workflow_id = created.json()["id"]
    run = await client.post(f"/api/workflows/{workflow_id}/run")
    assert run.json()["status"] == "completed"
    history = await client.get(f"/api/workflows/{workflow_id}/runs")
    assert history.status_code == 200
    assert history.json()[0]["actions"][0]["attempt_count"] == 2
    assert [attempt["outcome"] for attempt in history.json()[0]["actions"][0]["attempts"]] == [
        "retryable_failure",
        "completed",
    ]


@pytest.mark.asyncio
async def test_workflow_pauses_after_active_action_and_resumes_without_repeating_checkpoint(
    client, monkeypatch
):
    from app.core.database import async_session_factory
    from app.core.workflow_engine import execute_workflow_run
    from app.memory.models import Workflow, WorkflowActionExecution, WorkflowRun
    from app.tools.registry import tool_registry

    original = tool_registry.execute_tool
    action_started = asyncio.Event()
    release_action = asyncio.Event()
    calls = []

    async def blocked_execute(name, parameters, **kwargs):
        calls.append(name)
        if len(calls) == 1:
            action_started.set()
            await release_action.wait()
        return await original(name, parameters, **kwargs)

    monkeypatch.setattr(tool_registry, "execute_tool", blocked_execute)
    created = await client.post(
        "/api/workflows",
        json={
            "name": "Pause at action boundary",
            "actions": [
                {"name": "get_time", "parameters": {}},
                {"name": "get_time", "parameters": {}},
            ],
        },
    )
    workflow_id = created.json()["id"]
    run_request = asyncio.create_task(
        client.post(f"/api/workflows/{workflow_id}/run"),
    )
    await asyncio.wait_for(action_started.wait(), timeout=5)

    run_history = await client.get(f"/api/workflows/{workflow_id}/runs")
    run_id = run_history.json()[0]["id"]
    pause = await client.post(f"/api/workflows/{workflow_id}/runs/{run_id}/pause")
    assert pause.status_code == 200
    assert pause.json()["pause_requested"] is True

    release_action.set()
    paused_run = await asyncio.wait_for(run_request, timeout=10)
    assert paused_run.json()["status"] == "paused"
    assert paused_run.json()["progress"] == 50

    history = await client.get(f"/api/workflows/{workflow_id}/runs")
    assert [action["status"] for action in history.json()[0]["actions"]] == ["completed", "pending"]

    resumed = await client.post(f"/api/workflows/{workflow_id}/runs/{run_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "recovery_pending"

    async with async_session_factory() as db:
        workflow = await db.get(Workflow, workflow_id)
        run = await db.get(WorkflowRun, run_id)
        result = await execute_workflow_run(db, workflow, run, is_recovery=True)
        states = list((await db.execute(
            select(WorkflowActionExecution)
            .where(WorkflowActionExecution.workflow_run_id == run_id)
            .order_by(WorkflowActionExecution.action_index)
        )).scalars())

    assert result["status"] == "completed"
    assert calls == ["get_time", "get_time"]
    assert [state.attempt_count for state in states] == [1, 1]


@pytest.mark.asyncio
async def test_paused_workflow_waiting_for_approval_resumes_without_losing_approval(client):
    created = await client.post(
        "/api/workflows",
        json={
            "name": "Approval pause",
            "actions": [{"name": "write_file", "parameters": {"path": "unused.txt", "content": "x"}}],
        },
    )
    workflow_id = created.json()["id"]
    run = await client.post(f"/api/workflows/{workflow_id}/run")
    run_id = run.json()["run_id"]
    approval_id = run.json()["result"]["executed"][0]["approval_id"]

    paused = await client.post(f"/api/workflows/{workflow_id}/runs/{run_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"

    approved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200
    resumed = await client.post(f"/api/workflows/{workflow_id}/runs/{run_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "recovery_pending"
    approvals = await client.get("/api/approvals")
    assert next(item for item in approvals.json() if item["id"] == approval_id)["status"] == "approved"


@pytest.mark.asyncio
async def test_paused_workflow_remains_paused_after_restart_recovery(client):
    from app.core.database import async_session_factory
    from app.core.workflow_engine import recover_interrupted_workflow_runs
    from app.memory.models import Workflow, WorkflowRun

    created = await client.post(
        "/api/workflows",
        json={"name": "Pause through restart", "actions": [{"name": "get_time", "parameters": {}}]},
    )
    async with async_session_factory() as db:
        workflow = await db.get(Workflow, created.json()["id"])
        run = WorkflowRun(
            workflow_id=workflow.id,
            owner_user_id="local-user",
            status="running",
            pause_requested=True,
        )
        db.add(run)
        await db.commit()
        run_id = run.id

        assert await recover_interrupted_workflow_runs(db) == 1
        assert run.status == "paused"

    resumed = await client.post(
        f"/api/workflows/{workflow.id}/runs/{run_id}/resume",
    )
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "recovery_pending"


@pytest.mark.asyncio
async def test_workflow_pause_and_resume_are_bound_to_run_owner(client):
    from app.core.database import async_session_factory
    from app.memory.models import Workflow, WorkflowRun

    created = await client.post(
        "/api/workflows",
        json={"name": "Private run", "actions": [{"name": "get_time", "parameters": {}}]},
    )
    async with async_session_factory() as db:
        workflow = await db.get(Workflow, created.json()["id"])
        run = WorkflowRun(
            workflow_id=workflow.id,
            owner_user_id="another-user",
            status="paused",
            pause_requested=True,
        )
        db.add(run)
        await db.commit()
        run_id = run.id

    paused = await client.post(f"/api/workflows/{workflow.id}/runs/{run_id}/pause")
    resumed = await client.post(f"/api/workflows/{workflow.id}/runs/{run_id}/resume")
    assert paused.status_code == 404
    assert resumed.status_code == 404


@pytest.mark.asyncio
async def test_recovery_quarantines_uncertain_mutation_and_requires_human_resolution(client):
    from app.core.database import async_session_factory
    from app.memory.models import Workflow, WorkflowActionExecution, WorkflowRun
    from app.core.workflow_engine import recover_interrupted_workflow_runs

    created = await client.post(
        "/api/workflows",
        json={
            "name": "Uncertain write",
            "actions": [{"name": "write_file", "parameters": {"path": "unused.txt", "content": "x"}}],
        },
    )
    async with async_session_factory() as db:
        workflow = await db.get(Workflow, created.json()["id"])
        run = WorkflowRun(workflow_id=workflow.id, owner_user_id="local-user", status="running")
        db.add(run)
        await db.flush()
        state = WorkflowActionExecution(
            workflow_run_id=run.id,
            action_index=0,
            action_name="write_file",
            parameters='{"content":"x","path":"unused.txt"}',
            status="running",
            attempt_count=1,
            idempotency_key=f"{run.id}:0",
        )
        db.add(state)
        await db.commit()
        run_id = run.id
        await recover_interrupted_workflow_runs(db)
        assert run.status == "recovery_review_required"

    refused = await client.post(
        f"/api/workflows/{workflow.id}/runs/{run_id}/recover",
        json={"resolution": "retry", "evidence": "Checked the local output", "confirm_not_executed": False},
    )
    assert refused.status_code == 400
    retried = await client.post(
        f"/api/workflows/{workflow.id}/runs/{run_id}/recover",
        json={"resolution": "retry", "evidence": "Verified no file was created", "confirm_not_executed": True},
    )
    assert retried.json()["status"] == "awaiting_approval"
    assert retried.json()["result"]["executed"][0]["status"] == "awaiting_approval"
    history = await client.get(f"/api/workflows/{workflow.id}/runs")
    assert history.json()[0]["recovery_history"][0]["resolution"] == "retry"


@pytest.mark.asyncio
async def test_approval_lifecycle(client):
    created = await client.post(
        "/api/approvals",
        json={
            "action_category": 3,
            "action_name": "gmail.send",
            "summary": "Send a test email",
            "parameters": {"to": "person@example.com"},
        },
    )
    assert created.status_code == 201
    approval_id = created.json()["id"]

    resolved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "approved"


@pytest.mark.asyncio
async def test_finance_and_refund_records_are_persisted(client):
    finance = await client.post(
        "/api/finance",
        json={"item_type": "bill", "title": "Electricity", "amount": 125.50, "currency": "USD"},
    )
    refund = await client.post(
        "/api/refunds",
        json={"merchant": "Example Store", "order_id": "A3-123", "amount": 49.99, "status": "tracking"},
    )
    assert finance.status_code == 201
    assert refund.status_code == 201
    assert len((await client.get("/api/finance")).json()) >= 1
    assert len((await client.get("/api/refunds")).json()) >= 1


@pytest.mark.asyncio
async def test_google_status_reports_missing_configuration(client):
    from app.core.database import async_session_factory
    from app.memory.models import ConnectedAccount

    async with async_session_factory() as db:
        await db.execute(delete(ConnectedAccount).where(ConnectedAccount.provider == "google"))
        await db.commit()

    response = await client.get("/api/integrations/google/status")
    assert response.status_code == 200
    data = response.json()
    assert data["configured"] is False
    assert data["status"] == "disconnected"
    assert "GOOGLE_CLIENT_ID" in data["missing"]


@pytest.mark.asyncio
async def test_gmail_send_requires_approval(client):
    response = await client.post(
        "/api/integrations/gmail/send",
        json={
            "to": "recipient@example.com",
            "subject": "Test",
            "body": "Hello",
        },
    )
    assert response.status_code == 202
    assert response.headers.get("x-approval-id")


@pytest.mark.asyncio
async def test_gmail_approval_is_parameter_bound_and_single_use(client, httpx_mock, monkeypatch):
    async def test_access_token(_db):
        return "test-access-token"

    monkeypatch.setattr("app.api.google._access_token", test_access_token)
    httpx_mock.add_response(
        method="POST",
        url="https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        json={"id": "provider-message-id"},
    )
    payload = {"to": "recipient@example.com", "subject": "Approved", "body": "Hello"}
    pending = await client.post("/api/integrations/gmail/send", json=payload)
    assert pending.status_code == 202
    approval_id = pending.headers["x-approval-id"]
    approved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200

    mismatch = await client.post(
        "/api/integrations/gmail/send",
        json={**payload, "subject": "Changed", "approval_id": approval_id},
    )
    assert mismatch.status_code == 409
    assert "exact action parameters" in mismatch.json()["detail"]

    sent = await client.post(
        "/api/integrations/gmail/send",
        json={**payload, "approval_id": approval_id},
    )
    assert sent.status_code == 200
    assert sent.json() == {"sent": True, "message_id": "provider-message-id"}

    replay = await client.post(
        "/api/integrations/gmail/send",
        json={**payload, "approval_id": approval_id},
    )
    assert replay.status_code == 409
    assert "already consumed" in replay.json()["detail"]


@pytest.mark.asyncio
async def test_gmail_rejects_header_injection_and_requires_draft_approval(client):
    injected = await client.post(
        "/api/integrations/gmail/send",
        json={"to": "recipient@example.com\r\nBcc: other@example.com", "subject": "Test", "body": "Hello"},
    )
    assert injected.status_code == 422

    malformed = await client.post(
        "/api/integrations/gmail/send",
        json={"to": "not-an-email", "subject": "Test", "body": "Hello"},
    )
    assert malformed.status_code == 422

    draft = await client.post(
        "/api/integrations/gmail/drafts",
        json={"to": "recipient@example.com", "subject": "Test", "body": "Hello"},
    )
    assert draft.status_code == 202
    assert draft.headers.get("x-approval-id")


@pytest.mark.asyncio
async def test_approved_gmail_draft_is_created_by_mock_provider_once(client, httpx_mock, monkeypatch):
    async def test_access_token(_db):
        return "test-access-token"

    monkeypatch.setattr("app.api.google._access_token", test_access_token)
    httpx_mock.add_response(
        method="POST",
        url="https://gmail.googleapis.com/gmail/v1/users/me/drafts",
        json={"id": "provider-draft-id", "message": {"id": "provider-message-id"}},
    )
    payload = {"to": "recipient@example.com", "subject": "Draft", "body": "E2E"}
    pending = await client.post("/api/integrations/gmail/drafts", json=payload)
    assert pending.status_code == 202
    approval_id = pending.headers["x-approval-id"]
    approved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200
    drafted = await client.post(
        "/api/integrations/gmail/drafts",
        json={**payload, "approval_id": approval_id},
    )
    assert drafted.status_code == 200
    assert drafted.json()["draft_id"] == "provider-draft-id"
    replay = await client.post(
        "/api/integrations/gmail/drafts",
        json={**payload, "approval_id": approval_id},
    )
    assert replay.status_code == 409


@pytest.mark.asyncio
async def test_approved_calendar_create_and_cancel_use_mock_provider(client, httpx_mock, monkeypatch):
    async def test_access_token(_db):
        return "test-access-token"

    monkeypatch.setattr("app.api.google._access_token", test_access_token)
    event_payload = {
        "summary": "Test appointment",
        "start": {"dateTime": "2026-12-06T10:00:00+05:30"},
        "end": {"dateTime": "2026-12-06T10:30:00+05:30"},
    }
    create_pending = await client.post("/api/integrations/calendar/events", json=event_payload)
    assert create_pending.status_code == 202
    create_approval = create_pending.headers["x-approval-id"]
    assert (await client.post(
        f"/api/approvals/{create_approval}/resolve",
        json={"decision": "approved"},
    )).status_code == 200
    httpx_mock.add_response(
        method="POST",
        url="https://www.googleapis.com/calendar/v3/calendars/primary/events",
        json={"id": "provider-event-id", "htmlLink": "https://calendar.google.com/event"},
    )
    created = await client.post(
        "/api/integrations/calendar/events",
        json={**event_payload, "approval_id": create_approval},
    )
    assert created.status_code == 200
    assert created.json()["event_id"] == "provider-event-id"

    cancel_pending = await client.delete("/api/integrations/calendar/events/provider-event-id")
    assert cancel_pending.status_code == 202
    cancel_approval = cancel_pending.headers["x-approval-id"]
    assert (await client.post(
        f"/api/approvals/{cancel_approval}/resolve",
        json={"decision": "approved"},
    )).status_code == 200
    httpx_mock.add_response(
        method="DELETE",
        url="https://www.googleapis.com/calendar/v3/calendars/primary/events/provider-event-id",
        status_code=204,
    )
    cancelled = await client.delete(
        f"/api/integrations/calendar/events/provider-event-id",
        params={"approval_id": cancel_approval},
    )
    assert cancelled.status_code == 200
    assert cancelled.json() == {"cancelled": True, "event_id": "provider-event-id"}


@pytest.mark.asyncio
async def test_orchestrator_plan_executes_dependency_safe_steps(client):
    prerequisite_id = str(uuid.uuid4())
    dependent_id = str(uuid.uuid4())
    created = await client.post(
        "/api/plans",
        json={
            "original_request": "Check the time twice in dependency order",
            "steps": [
                {
                    "step_id": dependent_id,
                    "agent": "system",
                    "action": "get_time",
                    "parameters": {},
                    "dependencies": [prerequisite_id],
                },
                {
                    "step_id": prerequisite_id,
                    "agent": "system",
                    "action": "get_time",
                    "parameters": {},
                    "dependencies": [],
                },
            ],
        },
    )
    assert created.status_code == 201
    plan_id = created.json()["id"]
    executed = await client.post(f"/api/plans/{plan_id}/execute")
    assert executed.status_code == 200
    assert executed.json()["status"] == "completed"
    assert [step["step_id"] for step in executed.json()["result"]["executed"]] == [
        prerequisite_id,
        dependent_id,
    ]
    assert all(step["status"] == "completed" for step in executed.json()["result"]["executed"])


@pytest.mark.asyncio
async def test_agent_plan_validates_dependency_graph_and_is_owner_scoped(client):
    first_step_id = str(uuid.uuid4())
    second_step_id = str(uuid.uuid4())
    invalid_cycle = await client.post(
        "/api/plans",
        json={
            "original_request": "Cyclic plan",
            "steps": [
                {
                    "step_id": first_step_id,
                    "action": "get_time",
                    "dependencies": [second_step_id],
                },
                {
                    "step_id": second_step_id,
                    "action": "get_time",
                    "dependencies": [first_step_id],
                },
            ],
        },
    )
    assert invalid_cycle.status_code == 422

    from app.core.database import async_session_factory
    from app.memory.models import AgentPlan

    async with async_session_factory() as db:
        foreign_plan = AgentPlan(
            owner_user_id="another-user",
            original_request="Private plan",
            status="ready",
        )
        db.add(foreign_plan)
        await db.commit()
        foreign_plan_id = foreign_plan.id

    plans = await client.get("/api/plans")
    assert plans.status_code == 200
    assert all(plan["original_request"] != "Private plan" for plan in plans.json())
    foreign_execute = await client.post(f"/api/plans/{foreign_plan_id}/execute")
    assert foreign_execute.status_code == 404


@pytest.mark.asyncio
async def test_agent_plan_resumes_exact_approved_step(client, monkeypatch):
    from app.tools.registry import tool_registry

    calls = []

    async def approved_write(path: str, content: str) -> dict:
        calls.append((path, content))
        return {"success": True, "path": path}

    monkeypatch.setattr(tool_registry._tools["write_file"], "handler", approved_write)
    step_id = str(uuid.uuid4())
    created = await client.post(
        "/api/plans",
        json={
            "original_request": "Write an approved test file",
            "steps": [{
                "step_id": step_id,
                "action": "write_file",
                "parameters": {"path": "C:/temporary/plan-test.txt", "content": "approved"},
            }],
        },
    )
    assert created.status_code == 201

    first_execution = await client.post(f"/api/plans/{created.json()['id']}/execute")
    assert first_execution.status_code == 200
    assert first_execution.json()["status"] == "awaiting_approval"
    approval_id = first_execution.json()["result"]["executed"][0]["approval_id"]
    assert calls == []

    approved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200
    resumed = await client.post(f"/api/plans/{created.json()['id']}/execute")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "completed"
    assert calls == [("C:/temporary/plan-test.txt", "approved")]


@pytest.mark.asyncio
async def test_spending_limit_blocks_over_limit_payment(client):
    configured = await client.put(
        "/api/permissions/spending-limit",
        json={"daily_limit": 100.0, "currency": "USD"},
    )
    assert configured.status_code == 200

    blocked = await client.post(
        "/api/finance/payment-request",
        json={"title": "Large purchase", "amount": 150.0, "currency": "USD", "payee": "Example Merchant"},
    )
    assert blocked.status_code == 403

    allowed = await client.post(
        "/api/finance/payment-request",
        json={"title": "Small purchase", "amount": 50.0, "currency": "USD", "payee": "Example Merchant"},
    )
    assert allowed.status_code == 201
    assert allowed.json()["executed"] is False


@pytest.mark.asyncio
async def test_pdf_extraction_persists_document(client, tmp_path, monkeypatch):
    from io import BytesIO
    from pathlib import Path
    from pypdf import PdfWriter
    from app.core.config import settings
    from app.core.database import async_session_factory
    from app.memory.models import DocumentRecord

    monkeypatch.setattr(settings, "database_path", str(tmp_path / "jarvis.db"))
    buffer = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": "Test PDF"})
    writer.write(buffer)

    response = await client.post(
        "/api/documents/extract",
        files={"file": ("..\\..\\test.pdf", buffer.getvalue(), "application/pdf")},
    )
    assert response.status_code == 200
    assert response.json()["filename"] == "test.pdf"
    assert response.json()["page_count"] == 1
    assert response.json()["selectable_text_present"] is False
    assert response.json()["ocr_supported"] is False
    async with async_session_factory() as db:
        record = await db.get(DocumentRecord, response.json()["document_id"])
    assert record.source_path is not None
    assert Path(record.source_path).is_file()


@pytest.mark.asyncio
async def test_pdf_upload_rejects_malformed_and_unsupported_files(client, tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "database_path", str(tmp_path / "jarvis.db"))
    unsupported = await client.post(
        "/api/documents/extract",
        files={"file": ("notes.txt", b"not a PDF", "text/plain")},
    )
    malformed = await client.post(
        "/api/documents/extract",
        files={"file": ("malformed.pdf", b"not a PDF", "application/pdf")},
    )
    assert unsupported.status_code == 415
    assert malformed.status_code == 422
    assert malformed.json()["detail"] == "PDF could not be parsed"
    assert not (tmp_path / "documents").exists()


@pytest.mark.asyncio
async def test_pdf_form_fill_preserves_fields_and_requires_approval(client, tmp_path, monkeypatch):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, TextStringObject
    from io import BytesIO
    from app.core.config import settings

    monkeypatch.setattr(settings, "allowed_directories", str(tmp_path))
    source_path = tmp_path / "intake-form.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    field = DictionaryObject({
        NameObject("/FT"): NameObject("/Tx"),
        NameObject("/T"): TextStringObject("applicant_name"),
        NameObject("/V"): TextStringObject(""),
        NameObject("/Ff"): NumberObject(2),
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/Rect"): ArrayObject([
            NumberObject(10), NumberObject(10), NumberObject(150), NumberObject(30),
        ]),
        NameObject("/F"): NumberObject(4),
        NameObject("/P"): page.indirect_reference,
    })
    field_reference = writer._add_object(field)
    date_field = DictionaryObject({
        NameObject("/FT"): NameObject("/Tx"),
        NameObject("/T"): TextStringObject("birth_date"),
        NameObject("/V"): TextStringObject(""),
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/Rect"): ArrayObject([
            NumberObject(10), NumberObject(40), NumberObject(150), NumberObject(60),
        ]),
        NameObject("/F"): NumberObject(4),
        NameObject("/P"): page.indirect_reference,
    })
    date_field_reference = writer._add_object(date_field)
    page[NameObject("/Annots")] = ArrayObject([field_reference, date_field_reference])
    writer._root_object.update({
        NameObject("/AcroForm"): DictionaryObject({
            NameObject("/Fields"): ArrayObject([field_reference, date_field_reference]),
        }),
    })
    writer.write(source_path)

    document = await client.post(
        "/api/documents",
        json={
            "title": "Intake form",
            "document_type": "form",
            "source_path": str(source_path),
        },
    )
    document_id = document.json()["id"]
    fields = {"applicant_name": "JARVIS Test"}
    missing = await client.post(
        f"/api/documents/{document_id}/fill",
        json={"fields": {}},
    )
    assert missing.status_code == 409
    assert missing.json()["detail"]["missing_fields"] == ["applicant_name"]
    blank_required = await client.post(
        f"/api/documents/{document_id}/fill",
        json={"fields": {"applicant_name": "", "birth_date": "2025-01-02"}},
    )
    assert blank_required.status_code == 409
    assert blank_required.json()["detail"]["missing_fields"] == ["applicant_name"]
    unknown = await client.post(
        f"/api/documents/{document_id}/fill",
        json={"fields": {"unlisted": "JARVIS Test"}},
    )
    assert unknown.status_code == 422
    invalid_date = await client.post(
        f"/api/documents/{document_id}/fill",
        json={"fields": {"applicant_name": "JARVIS Test", "birth_date": "2025-1-2"}},
    )
    assert invalid_date.status_code == 422
    assert "YYYY-MM-DD" in invalid_date.json()["detail"]
    fields["birth_date"] = "2025-01-02"
    pending = await client.post(
        f"/api/documents/{document_id}/fill",
        json={"fields": fields},
    )
    assert pending.status_code == 202
    approval_id = pending.headers["x-approval-id"]
    approved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200

    filled = await client.post(
        f"/api/documents/{document_id}/fill",
        json={"fields": fields, "approval_id": approval_id},
    )
    assert filled.status_code == 200
    assert filled.json()["download_url"] == f"/api/documents/{document_id}/file"
    assert filled.json()["field_sources"] == {
        "applicant_name": "user_confirmed",
        "birth_date": "user_confirmed",
    }
    assert source_path.is_file()
    downloaded = await client.get(filled.json()["download_url"])
    assert downloaded.status_code == 200
    completed = PdfReader(BytesIO(downloaded.content))
    assert completed.get_fields()["applicant_name"]["/V"] == "JARVIS Test"
    assert completed.get_fields()["birth_date"]["/V"] == "2025-01-02"

    submission_pending = await client.post(
        f"/api/documents/{document_id}/submit",
        json={"destination": "Example filing service"},
    )
    assert submission_pending.status_code == 202
    submission_approval = submission_pending.headers["x-approval-id"]
    assert (await client.post(
        f"/api/approvals/{submission_approval}/resolve",
        json={"decision": "approved"},
    )).status_code == 200
    submission = await client.post(
        f"/api/documents/{document_id}/submit",
        json={
            "destination": "Example filing service",
            "approval_id": submission_approval,
        },
    )
    assert submission.status_code == 200
    assert submission.json()["submitted"] is False
    assert submission.json()["external_provider_verified"] is False


@pytest.mark.asyncio
async def test_retention_purge_requires_approval_and_preserves_owned_and_audit_data(
    client, tmp_path, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    from app.core.config import settings
    from app.core.database import async_session_factory
    from app.memory.models import (
        AuditLog,
        Conversation,
        DocumentRecord,
        Message,
        ResearchOperation,
        ResearchRun,
        ResearchSource,
    )

    monkeypatch.setattr(settings, "database_path", str(tmp_path / "jarvis.db"))
    old = datetime.now(timezone.utc) - timedelta(days=400)
    document_root = tmp_path / "documents"
    document_root.mkdir()
    source_file = document_root / "source.pdf"
    generated_file = document_root / "completed.pdf"
    source_file.write_bytes(b"source")
    generated_file.write_bytes(b"completed")
    async with async_session_factory() as db:
        conversation = Conversation(title="Expired conversation", created_at=old, updated_at=old)
        local_run = ResearchRun(
            owner_user_id="local-user",
            request="Expired research",
            status="completed",
            created_at=old,
        )
        foreign_run = ResearchRun(
            owner_user_id="another-user",
            request="Other user's research",
            status="completed",
            created_at=old,
        )
        document = DocumentRecord(
            title="Expired form",
            document_type="pdf",
            source_path=str(source_file),
            generated_path=str(generated_file),
            created_at=old,
            updated_at=old,
        )
        db.add_all([conversation, local_run, foreign_run, document])
        await db.flush()
        db.add_all([
            Message(conversation_id=conversation.id, role="user", content="Private text"),
            ResearchSource(
                research_run_id=local_run.id,
                owner_user_id="local-user",
                url="https://example.org",
                title="Expired source",
            ),
            ResearchOperation(
                research_run_id=local_run.id,
                owner_user_id="local-user",
                operation="search",
                status="completed",
                credits_consumed=4,
            ),
            AuditLog(action="retention.test", status="success"),
        ])
        local_run_id = local_run.id
        foreign_run_id = foreign_run.id
        document_id = document.id
        await db.commit()

    preview = await client.post("/api/data-retention/preview")
    assert preview.status_code == 200
    assert preview.json()["eligible_records"] == {
        "conversations": 1,
        "research_runs": 1,
        "notifications": 0,
        "documents": 1,
    }
    assert source_file.is_file() and generated_file.is_file()
    pending = await client.post("/api/data-retention/purge", json={})
    assert pending.status_code == 202
    approval_id = pending.headers["x-approval-id"]
    approved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200
    purged = await client.post(
        "/api/data-retention/purge",
        json={"approval_id": approval_id},
    )
    assert purged.status_code == 200
    assert purged.json()["managed_files_deleted"] == 2
    assert not source_file.exists() and not generated_file.exists()

    async with async_session_factory() as db:
        assert await db.get(DocumentRecord, document_id) is None
        assert await db.get(ResearchRun, local_run_id) is None
        assert await db.get(ResearchRun, foreign_run_id) is not None
        operations = (
            await db.execute(select(ResearchOperation).where(
                ResearchOperation.owner_user_id == "local-user"
            ))
        ).scalars().all()
        assert len(operations) == 1
        assert operations[0].research_run_id is None
        assert operations[0].credits_consumed == 4
        audit_rows = (await db.execute(select(AuditLog))).scalars().all()
        assert any(row.action == "retention.test" for row in audit_rows)


@pytest.mark.asyncio
async def test_scheduled_workflow_fields_and_cancel(client):
    created = await client.post(
        "/api/workflows",
        json={
            "name": "Daily briefing",
            "trigger_type": "schedule",
            "schedule_seconds": 3600,
            "max_retries": 2,
            "timeout_seconds": 60,
            "actions": [{"name": "get_time", "parameters": {}}],
        },
    )
    assert created.status_code == 201
    workflow_id = created.json()["id"]
    listed = await client.get("/api/workflows")
    workflow = next(item for item in listed.json() if item["id"] == workflow_id)
    assert workflow["schedule_seconds"] == 3600
    assert workflow["max_retries"] == 2

    cancelled = await client.post(f"/api/workflows/{workflow_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["cancelled"] is True


@pytest.mark.asyncio
async def test_chief_dashboard_returns_real_collections(client):
    await client.post(
        "/api/finance",
        json={"item_type": "bill", "title": "Power", "amount": 80.0, "status": "pending"},
    )
    response = await client.get("/api/dashboard")
    assert response.status_code == 200
    data = response.json()
    assert "pending_approvals" in data
    assert "upcoming_bills" in data
    assert "open_refunds" in data
    assert "recent_plans" in data
    assert "upcoming_bookings" in data
    assert "upcoming_reminders" in data


@pytest.mark.asyncio
async def test_booking_reminder_and_daily_briefing_journey(client):
    booking = await client.post(
        "/api/bookings",
        json={"provider": "example-clinic", "service": "Dentist", "timezone": "America/New_York"},
    )
    assert booking.status_code == 201
    assert booking.json()["committed"] is False

    reminder = await client.post(
        "/api/reminders",
        json={"title": "Pay electricity", "remind_at": "2026-12-06T09:00:00Z"},
    )
    assert reminder.status_code == 201

    reminders = await client.get("/api/reminders")
    assert reminders.status_code == 200
    assert len(reminders.json()) >= 1

    briefing = await client.post("/api/briefings/daily")
    assert briefing.status_code == 200
    assert briefing.json()["source_counts"]["reminders"] >= 1


@pytest.mark.asyncio
async def test_due_reminder_delivers_once_and_snooze_creates_a_new_occurrence(client):
    from datetime import datetime, timedelta, timezone

    from app.core.database import async_session_factory
    from app.core.workflow_scheduler import workflow_scheduler
    from app.memory.models import Reminder

    created = await client.post(
        "/api/reminders",
        json={
            "title": "E2E durable reminder",
            "details": "Persistent reminder delivery test",
            "remind_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        },
    )
    assert created.status_code == 201
    reminder_id = created.json()["id"]

    assert await workflow_scheduler._deliver_due_reminders() >= 1
    assert await workflow_scheduler._deliver_due_reminders() == 0
    notifications = await client.get("/api/notifications", params={"unread_only": True})
    first_occurrence = next(item for item in notifications.json() if item["reminder_id"] == reminder_id)
    assert first_occurrence["title"] == "E2E durable reminder"
    assert first_occurrence["status"] == "unread"
    marked_read = await client.post(f"/api/notifications/{first_occurrence['id']}/read")
    assert marked_read.status_code == 200
    assert marked_read.json()["status"] == "read"

    snoozed = await client.post(
        f"/api/reminders/{reminder_id}/snooze",
        json={"minutes": 5},
    )
    assert snoozed.status_code == 200
    assert snoozed.json()["status"] == "scheduled"
    assert await workflow_scheduler._deliver_due_reminders() == 0

    async with async_session_factory() as db:
        reminder = await db.get(Reminder, reminder_id)
        reminder.remind_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        await db.commit()
    assert await workflow_scheduler._deliver_due_reminders() == 1

    notifications = await client.get("/api/notifications")
    occurrences = [item for item in notifications.json() if item["reminder_id"] == reminder_id]
    assert len(occurrences) == 2
    completed = await client.post(f"/api/reminders/{reminder_id}/complete")
    assert completed.status_code == 200
    notifications = await client.get("/api/notifications")
    occurrences = [item for item in notifications.json() if item["reminder_id"] == reminder_id]
    assert {item["status"] for item in occurrences} == {"completed"}


@pytest.mark.asyncio
async def test_reminder_and_notification_endpoints_enforce_owner_scope(client):
    from datetime import datetime, timezone

    from app.core.database import async_session_factory
    from app.memory.models import NotificationDelivery, Reminder, ReminderNotification

    async with async_session_factory() as db:
        reminder = Reminder(
            owner_user_id="another-owner",
            title="Private reminder",
            remind_at=datetime.now(timezone.utc),
        )
        db.add(reminder)
        await db.flush()
        notification = ReminderNotification(
            reminder_id=reminder.id,
            owner_user_id="another-owner",
            generation=1,
            title="Private notification",
        )
        db.add(notification)
        await db.flush()
        delivery = NotificationDelivery(
            notification_id=notification.id,
            owner_user_id="another-owner",
            channel="desktop",
            status="delivering",
            attempt_count=1,
        )
        db.add(delivery)
        await db.commit()
        reminder_id = reminder.id
        notification_id = notification.id
        delivery_id = delivery.id

    assert (await client.get("/api/reminders")).status_code == 200
    assert all(item["title"] != "Private reminder" for item in (await client.get("/api/reminders")).json())
    assert (await client.post(f"/api/reminders/{reminder_id}/complete")).status_code == 404
    assert (await client.post(f"/api/reminders/{reminder_id}/snooze", json={"minutes": 5})).status_code == 404
    assert (await client.post(f"/api/notifications/{notification_id}/read")).status_code == 404
    assert (await client.post(f"/api/notifications/{notification_id}/retry-desktop")).status_code == 409
    assert (
        await client.post(
            f"/api/notifications/desktop/{delivery_id}/ack",
            json={"success": True},
        )
    ).status_code == 404


@pytest.mark.asyncio
async def test_recurring_reminder_recovery_coalesces_missed_dates_and_is_idempotent(client):
    from datetime import datetime, timedelta, timezone

    from app.core.database import async_session_factory
    from app.core.workflow_scheduler import workflow_scheduler
    from app.memory.models import NotificationDelivery, Reminder, ReminderNotification
    from sqlalchemy import select

    created = await client.post(
        "/api/reminders",
        json={
            "title": "Recurring catch-up",
            "remind_at": (datetime.now(timezone.utc) - timedelta(days=3, minutes=1)).isoformat(),
            "timezone": "America/New_York",
            "recurrence": "daily",
            "max_occurrences": 3,
        },
    )
    assert created.status_code == 201
    reminder_id = created.json()["id"]

    assert await workflow_scheduler._deliver_due_reminders() >= 1
    assert await workflow_scheduler._deliver_due_reminders() == 0
    async with async_session_factory() as db:
        reminder = await db.get(Reminder, reminder_id)
        assert reminder.status == "finished"
        assert reminder.occurrence_count == 3
        assert reminder.remind_at is not None
        notification_result = await db.execute(
            select(ReminderNotification).where(ReminderNotification.reminder_id == reminder_id)
        )
        notification = notification_result.scalar_one()
        assert notification.occurrence_number == 1
        assert notification.missed_count == 2
        delivery_result = await db.execute(
            select(NotificationDelivery).where(
                NotificationDelivery.notification_id == notification.id
            )
        )
        assert {item.channel for item in delivery_result.scalars().all()} == {
            "in_app", "desktop", "email",
        }


@pytest.mark.asyncio
async def test_recurring_reminder_respects_end_date(client):
    from datetime import datetime, timedelta, timezone

    from app.core.database import async_session_factory
    from app.core.workflow_scheduler import workflow_scheduler
    from app.memory.models import Reminder

    now = datetime.now(timezone.utc)
    created = await client.post(
        "/api/reminders",
        json={
            "title": "End-dated recurrence",
            "remind_at": (now - timedelta(days=2)).isoformat(),
            "timezone": "UTC",
            "recurrence": "daily",
            "ends_at": (now - timedelta(days=1, hours=12)).isoformat(),
        },
    )
    assert created.status_code == 201
    reminder_id = created.json()["id"]
    await workflow_scheduler._deliver_due_reminders()
    async with async_session_factory() as db:
        reminder = await db.get(Reminder, reminder_id)
        assert reminder.status == "finished"
        assert reminder.occurrence_count == 1


@pytest.mark.asyncio
async def test_recurring_reminder_validation_and_preferences_are_owner_scoped(client):
    invalid_weekly = await client.post(
        "/api/reminders",
        json={
            "title": "Invalid weekly",
            "remind_at": "2026-12-07T09:00:00",
            "recurrence": "weekly",
            "timezone": "UTC",
            "weekdays": [],
        },
    )
    assert invalid_weekly.status_code == 422
    invalid_zone = await client.post(
        "/api/reminders",
        json={
            "title": "Invalid zone",
            "remind_at": "2026-12-07T09:00:00",
            "timezone": "Mars/Olympus",
        },
    )
    assert invalid_zone.status_code == 422
    from sqlalchemy import delete
    from app.core.database import async_session_factory
    from app.memory.models import ConnectedAccount, NotificationPreference

    async with async_session_factory() as db:
        await db.execute(delete(ConnectedAccount).where(ConnectedAccount.provider == "google"))
        await db.execute(
            delete(NotificationPreference).where(
                NotificationPreference.owner_user_id == "local-user"
            )
        )
        await db.commit()
    unauthorized_email = await client.put(
        "/api/notification-preferences",
        json={
            "enabled_channels": ["in_app", "email"],
            "timezone": "UTC",
        },
    )
    assert unauthorized_email.status_code == 409
    preferences = await client.get("/api/notification-preferences")
    assert preferences.status_code == 200
    assert preferences.json()["enabled_channels"] == ["in_app", "desktop"]


@pytest.mark.asyncio
async def test_booking_cancellation_requires_approval(client):
    booking = await client.post(
        "/api/bookings",
        json={"provider": "example-clinic", "service": "Dentist"},
    )
    booking_id = booking.json()["id"]
    cancelled = await client.post(
        f"/api/bookings/{booking_id}/cancel",
        json={"reason": "Schedule conflict"},
    )
    assert cancelled.status_code == 202
    assert cancelled.headers.get("x-approval-id")


@pytest.mark.asyncio
async def test_gmail_draft_approval_cannot_authorize_refund_follow_up(client):
    refund = await client.post(
        "/api/refunds",
        json={"merchant": "Example Store", "order_id": "ORD-1", "status": "tracking"},
    )
    draft = {"to": "recipient@example.com", "subject": "Refund update", "body": "Please update me."}
    approval = await client.post(
        "/api/approvals",
        json={
            "action_category": 3,
            "action_name": "gmail.draft",
            "summary": "Draft approval",
            "parameters": draft,
        },
    )
    approval_id = approval.json()["id"]
    await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )

    response = await client.post(
        f"/api/refunds/{refund.json()['id']}/follow-up",
        json={"recipient": draft["to"], "subject": draft["subject"], "body": draft["body"], "approval_id": approval_id},
    )
    assert response.status_code == 409
    assert "does not authorize this action" in response.json()["detail"]


@pytest.mark.asyncio
async def test_payment_checkout_requires_provider_and_level_four_approval(client):
    status = await client.get("/api/finance/payment-provider/status")
    assert status.status_code == 200
    assert status.json()["executed"] is False

    blocked = await client.post(
        "/api/finance/payment-provider/checkout",
        json={
            "amount": 25.0,
            "currency": "USD",
            "description": "Test",
            "success_url": "http://127.0.0.1/success",
            "cancel_url": "http://127.0.0.1/cancel",
        },
    )
    assert blocked.status_code in {202, 503}


@pytest.mark.asyncio
async def test_stripe_checkout_rejects_live_keys(client, monkeypatch):
    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord

    monkeypatch.setattr(settings, "stripe_secret_key", "sk_live_never_use")

    status = await client.get("/api/finance/payment-provider/status")
    assert status.json()["configured"] is False
    assert status.json()["test_mode"] is False

    response = await client.post(
        "/api/finance/payment-provider/checkout",
        json={
            "amount": 1.0,
            "currency": "USD",
            "description": "Must remain test-only",
            "success_url": "https://example.test/success",
            "cancel_url": "https://example.test/cancel",
        },
    )
    assert response.status_code == 503
    assert "test-mode credentials" in response.json()["detail"]
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_live_must_not_verify",
        amount=1.0,
        currency="USD",
        description="Live verification guard",
        approval_id="approval-live-key",
    )
    async with async_session_factory() as db:
        db.add(payment)
        await db.commit()
        payment_id = payment.id
    verify = await client.post(f"/api/finance/payments/{payment_id}/verify")
    assert verify.status_code == 503


@pytest.mark.asyncio
async def test_stripe_approval_cannot_be_reused_for_changed_checkout(client, monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    checkout = {
        "amount": 12.5,
        "currency": "USD",
        "description": "Approved purchase",
        "success_url": "https://example.com/success",
        "cancel_url": "https://example.com/cancel",
    }
    created = await client.post(
        "/api/approvals",
        json={
            "action_category": 4,
            "action_name": "finance.stripe.checkout",
            "summary": "Checkout approval",
            "parameters": checkout,
        },
    )
    approval_id = created.json()["id"]
    approved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200

    response = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**checkout, "amount": 99.0, "approval_id": approval_id},
    )
    assert response.status_code == 409
    assert "exact action parameters" in response.json()["detail"]


@pytest.mark.asyncio
async def test_stripe_checkout_approval_is_single_use_after_session_creation(client, httpx_mock, monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    checkout = {
        "amount": 12.5,
        "currency": "USD",
        "description": "Approved purchase",
        "success_url": "https://example.com/success",
        "cancel_url": "https://example.com/cancel",
    }
    pending = await client.post("/api/finance/payment-provider/checkout", json=checkout)
    approval_id = pending.headers["x-approval-id"]
    await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    httpx_mock.add_response(
        method="POST",
        url="https://api.stripe.com/v1/checkout/sessions",
        json={
            "id": "cs_test_single_use",
            "client_reference_id": approval_id,
            "url": "https://checkout.stripe.com/c/pay/test",
        },
    )
    created = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**checkout, "approval_id": approval_id},
    )
    assert created.status_code == 200
    assert httpx_mock.get_requests()[0].headers["Idempotency-Key"] == f"jarvis-checkout-{approval_id}"

    replay = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**checkout, "approval_id": approval_id},
    )
    assert replay.status_code == 409
    assert "already consumed" in replay.json()["detail"]


@pytest.mark.asyncio
async def test_stripe_checkout_enforces_cumulative_daily_limit(client, httpx_mock, monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    configured = await client.put(
        "/api/permissions/spending-limit",
        json={"daily_limit": 20.0, "currency": "USD"},
    )
    assert configured.status_code == 200
    checkout = {
        "amount": 12.0,
        "currency": "USD",
        "description": "First reserved checkout",
        "success_url": "https://example.test/success",
        "cancel_url": "https://example.test/cancel",
    }

    pending = await client.post("/api/finance/payment-provider/checkout", json=checkout)
    approval_id = pending.headers["x-approval-id"]
    await client.post(f"/api/approvals/{approval_id}/resolve", json={"decision": "approved"})
    httpx_mock.add_response(
        method="POST",
        url="https://api.stripe.com/v1/checkout/sessions",
        json={"id": "cs_test_daily_limit", "url": "https://checkout.stripe.com/c/pay/test"},
    )
    created = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**checkout, "approval_id": approval_id},
    )
    assert created.status_code == 200

    second_checkout = {**checkout, "amount": 9.0, "description": "Would exceed daily limit"}
    second_pending = await client.post("/api/finance/payment-provider/checkout", json=second_checkout)
    second_approval_id = second_pending.headers["x-approval-id"]
    await client.post(
        f"/api/approvals/{second_approval_id}/resolve",
        json={"decision": "approved"},
    )
    blocked = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**second_checkout, "approval_id": second_approval_id},
    )
    assert blocked.status_code == 403
    assert "Cumulative daily spending limit" in blocked.json()["detail"]
    approvals = await client.get("/api/approvals")
    assert next(item for item in approvals.json() if item["id"] == second_approval_id)["status"] == "approved"


@pytest.mark.asyncio
async def test_open_checkout_from_prior_day_reserves_current_daily_budget(client, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.core.database import async_session_factory
    from app.memory.models import PaymentSpendingReservation

    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    await client.put(
        "/api/permissions/spending-limit",
        json={"daily_limit": 10.0, "currency": "USD"},
    )
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    async with async_session_factory() as db:
        db.add(PaymentSpendingReservation(
            approval_id="approval-prior-day-open",
            spending_date=yesterday,
            currency="USD",
            amount_minor=800,
            status="reserved",
        ))
        await db.commit()

    checkout = {
        "amount": 3.0,
        "currency": "USD",
        "description": "Budget must include yesterday's open session",
        "success_url": "https://example.test/success",
        "cancel_url": "https://example.test/cancel",
    }
    pending = await client.post("/api/finance/payment-provider/checkout", json=checkout)
    approval_id = pending.headers["x-approval-id"]
    await client.post(f"/api/approvals/{approval_id}/resolve", json={"decision": "approved"})
    blocked = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**checkout, "approval_id": approval_id},
    )
    assert blocked.status_code == 403
    assert "Cumulative daily spending limit" in blocked.json()["detail"]


@pytest.mark.asyncio
async def test_daily_spending_reservations_are_atomic_across_connections(tmp_path):
    from sqlalchemy.engine import URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.database import Base
    from app.memory.models import PaymentSpendingReservation
    from app.security.spending import reserve_daily_spending
    from fastapi import HTTPException

    engine = create_async_engine(
        URL.create("sqlite+aiosqlite", database=str(tmp_path / "spending.db")),
        connect_args={"timeout": 5},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def reserve(approval_id: str) -> str | int:
        async with session_factory() as db:
            try:
                await reserve_daily_spending(db, approval_id, 700, "USD", 1000)
                await db.commit()
                return "reserved"
            except HTTPException as exc:
                await db.rollback()
                return exc.status_code

    try:
        results = await asyncio.gather(reserve("approval-a"), reserve("approval-b"))
        assert sorted(results, key=str) == [403, "reserved"]
        async with session_factory() as db:
            reservations = (await db.execute(select(PaymentSpendingReservation))).scalars().all()
            assert len(reservations) == 1
            assert reservations[0].amount_minor == 700
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stripe_webhook_signature_expiry_and_replay_handling(client, monkeypatch):
    from datetime import datetime, timezone

    from app.core.database import async_session_factory
    from app.memory.models import (
        PaymentRecord,
        PaymentSpendingReservation,
        StripeWebhookEvent,
    )

    secret = "whsec_test_secret"
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_webhook_expired",
        amount=5.0,
        currency="USD",
        description="Webhook expiration",
        status="checkout_created",
        approval_id="approval-webhook-expired",
    )
    spending_date = datetime.now(timezone.utc).date().isoformat()
    async with async_session_factory() as db:
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id="approval-webhook-expired",
            spending_date=spending_date,
            currency="USD",
            amount_minor=500,
        ))
        await db.commit()
        payment_id = payment.id

    event = {
        "id": "evt_test_expired_once",
        "type": "checkout.session.expired",
        "livemode": False,
        "data": {
            "object": {
                "id": "cs_test_webhook_expired",
                "client_reference_id": "approval-webhook-expired",
                "metadata": {"jarvis_approval_id": "approval-webhook-expired"},
                "currency": "usd",
                "amount_total": 500,
                "status": "expired",
                "payment_status": "unpaid",
            },
        },
    }
    payload = json.dumps(event, separators=(",", ":")).encode()
    signature = _stripe_signature(payload, secret)
    invalid = await client.post(
        "/api/finance/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": "t=1,v1=invalid"},
    )
    assert invalid.status_code == 400
    live_event = {**event, "id": "evt_live_rejected", "livemode": True}
    live_payload = json.dumps(live_event, separators=(",", ":")).encode()
    live_mode = await client.post(
        "/api/finance/webhooks/stripe",
        content=live_payload,
        headers={"Stripe-Signature": _stripe_signature(live_payload, secret)},
    )
    assert live_mode.status_code == 400
    stale_signature = _stripe_signature(payload, secret, int(time.time()) - 301)
    stale = await client.post(
        "/api/finance/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": stale_signature},
    )
    assert stale.status_code == 400
    expired = await client.post(
        "/api/finance/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": signature},
    )
    assert expired.status_code == 200
    assert expired.json() == {"received": True, "duplicate": False, "processed": True}
    replay = await client.post(
        "/api/finance/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": signature},
    )
    assert replay.status_code == 200
    assert replay.json()["duplicate"] is True

    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, "approval-webhook-expired")
        stored_event = await db.get(StripeWebhookEvent, "evt_test_expired_once")
        assert payment.status == "expired"
        assert reservation.status == "released"
        assert stored_event is not None


@pytest.mark.asyncio
async def test_stripe_webhook_is_public_but_requires_signature_and_cannot_apply_unsigned_payment(
    anonymous_client, monkeypatch
):
    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord

    secret = "whsec_test_secret"
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_unsigned_webhook",
        amount=7.25,
        currency="USD",
        description="Unsigned webhook",
        status="checkout_created",
        approval_id="approval-unsigned-webhook",
    )
    async with async_session_factory() as db:
        db.add(payment)
        await db.commit()
        payment_id = payment.id

    event = {
        "id": "evt_test_unsigned_webhook",
        "type": "checkout.session.completed",
        "livemode": False,
        "data": {
            "object": {
                "id": "cs_test_unsigned_webhook",
                "client_reference_id": "approval-unsigned-webhook",
                "metadata": {"jarvis_approval_id": "approval-unsigned-webhook"},
                "currency": "usd",
                "amount_total": 725,
                "status": "complete",
                "payment_status": "paid",
            },
        },
    }
    payload = json.dumps(event, separators=(",", ":")).encode()
    unsigned = await anonymous_client.post(
        "/api/finance/webhooks/stripe",
        content=payload,
    )
    assert unsigned.status_code == 400
    async with async_session_factory() as db:
        unchanged = await db.get(PaymentRecord, payment_id)
        assert unchanged.status == "checkout_created"

    malformed_payload = b"{not-json"
    malformed = await anonymous_client.post(
        "/api/finance/webhooks/stripe",
        content=malformed_payload,
        headers={"Stripe-Signature": _stripe_signature(malformed_payload, secret)},
    )
    assert malformed.status_code == 400

    signed = await anonymous_client.post(
        "/api/finance/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": _stripe_signature(payload, secret)},
    )
    assert signed.status_code == 200
    async with async_session_factory() as db:
        updated = await db.get(PaymentRecord, payment_id)
        assert updated.status == "paid"


@pytest.mark.asyncio
async def test_stripe_webhook_marks_paid_only_for_exact_signed_session(client, monkeypatch):
    from datetime import datetime, timezone

    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord, PaymentSpendingReservation

    secret = "whsec_test_secret"
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    spending_date = datetime.now(timezone.utc).date().isoformat()
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_webhook_paid",
        amount=7.25,
        currency="USD",
        description="Webhook paid",
        status="checkout_created",
        approval_id="approval-webhook-paid",
    )
    async with async_session_factory() as db:
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id="approval-webhook-paid",
            spending_date=spending_date,
            currency="USD",
            amount_minor=725,
        ))
        await db.commit()
        payment_id = payment.id

    event = {
        "id": "evt_test_paid_once",
        "type": "checkout.session.completed",
        "livemode": False,
        "data": {
            "object": {
                "id": "cs_test_webhook_paid",
                "client_reference_id": "approval-webhook-paid",
                "metadata": {"jarvis_approval_id": "approval-webhook-paid"},
                "currency": "usd",
                "amount_total": 725,
                "status": "complete",
                "payment_status": "paid",
            },
        },
    }
    payload = json.dumps(event, separators=(",", ":")).encode()
    response = await client.post(
        "/api/finance/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": _stripe_signature(payload, secret)},
    )
    assert response.status_code == 200
    assert response.json()["processed"] is True
    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, "approval-webhook-paid")
        assert payment.status == "paid"
        assert reservation.status == "retained"


@pytest.mark.asyncio
async def test_stripe_webhook_rejects_mismatched_payment_details(client, monkeypatch):
    from datetime import datetime, timezone

    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord, PaymentSpendingReservation

    secret = "whsec_test_secret"
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    spending_date = datetime.now(timezone.utc).date().isoformat()
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_webhook_mismatch",
        amount=7.25,
        currency="USD",
        description="Webhook mismatch",
        status="checkout_created",
        approval_id="approval-webhook-mismatch",
    )
    async with async_session_factory() as db:
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id="approval-webhook-mismatch",
            spending_date=spending_date,
            currency="USD",
            amount_minor=725,
        ))
        await db.commit()
        payment_id = payment.id

    event = {
        "id": "evt_test_amount_mismatch",
        "type": "checkout.session.completed",
        "livemode": False,
        "data": {
            "object": {
                "id": "cs_test_webhook_mismatch",
                "client_reference_id": "approval-webhook-mismatch",
                "metadata": {"jarvis_approval_id": "approval-webhook-mismatch"},
                "currency": "usd",
                "amount_total": 999,
                "status": "complete",
                "payment_status": "paid",
            },
        },
    }
    payload = json.dumps(event, separators=(",", ":")).encode()
    response = await client.post(
        "/api/finance/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": _stripe_signature(payload, secret)},
    )
    assert response.status_code == 200
    assert response.json()["processed"] is False
    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, "approval-webhook-mismatch")
        assert payment.status == "verification_failed"
        assert reservation.status == "reserved"


@pytest.mark.asyncio
async def test_stripe_verification_rejects_mismatched_session_details(client, httpx_mock, monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    checkout = {
        "amount": 12.5,
        "currency": "USD",
        "description": "Approved purchase",
        "success_url": "https://example.com/success",
        "cancel_url": "https://example.com/cancel",
    }
    pending = await client.post("/api/finance/payment-provider/checkout", json=checkout)
    assert pending.status_code == 202
    approval_id = pending.headers["x-approval-id"]
    await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )

    httpx_mock.add_response(
        method="POST",
        url="https://api.stripe.com/v1/checkout/sessions",
        json={"id": "cs_test_session", "url": "https://checkout.stripe.com/c/pay/test"},
    )
    created = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**checkout, "approval_id": approval_id},
    )
    assert created.status_code == 200
    assert created.json()["payment_executed"] is False

    httpx_mock.add_response(
        method="GET",
        url="https://api.stripe.com/v1/checkout/sessions/cs_test_session",
        json={
            "id": "cs_test_session",
            "client_reference_id": approval_id,
            "metadata": {"jarvis_approval_id": approval_id},
            "currency": "usd",
            "amount_total": 9999,
            "status": "complete",
            "payment_status": "paid",
        },
    )
    verified = await client.post(
        f"/api/finance/payments/{created.json()['payment_record_id']}/verify"
    )
    assert verified.status_code == 502
    payments = await client.get("/api/finance/payments")
    assert payments.json()[0]["status"] == "verification_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("currency", "client_reference_id"),
    [
        ("eur", "approval-correct"),
        ("usd", "approval-other"),
    ],
)
async def test_stripe_verification_rejects_currency_or_approval_mismatch(
    client,
    httpx_mock,
    monkeypatch,
    currency,
    client_reference_id,
):
    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord

    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_binding",
        amount=8.25,
        currency="USD",
        description="Binding test",
        status="checkout_created",
        approval_id="approval-correct",
    )
    async with async_session_factory() as db:
        db.add(payment)
        await db.commit()
        payment_id = payment.id
    httpx_mock.add_response(
        method="GET",
        url="https://api.stripe.com/v1/checkout/sessions/cs_test_binding",
        json={
            "id": "cs_test_binding",
            "client_reference_id": client_reference_id,
            "metadata": {"jarvis_approval_id": "approval-correct"},
            "currency": currency,
            "amount_total": 825,
            "status": "complete",
            "payment_status": "paid",
        },
    )

    response = await client.post(f"/api/finance/payments/{payment_id}/verify")
    assert response.status_code == 502
    assert "did not match" in response.json()["detail"]


@pytest.mark.asyncio
async def test_stripe_expired_session_is_not_marked_paid(client, httpx_mock, monkeypatch):
    from datetime import datetime, timezone

    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord, PaymentSpendingReservation

    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_expired",
        amount=8.25,
        currency="USD",
        description="Expired test",
        status="checkout_created",
        approval_id="approval-expired-session",
    )
    async with async_session_factory() as db:
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id="approval-expired-session",
            spending_date=datetime.now(timezone.utc).date().isoformat(),
            currency="USD",
            amount_minor=825,
        ))
        await db.commit()
        payment_id = payment.id

    httpx_mock.add_response(
        method="GET",
        url="https://api.stripe.com/v1/checkout/sessions/cs_test_expired",
        json={
            "id": "cs_test_expired",
            "client_reference_id": "approval-expired-session",
            "metadata": {"jarvis_approval_id": "approval-expired-session"},
            "currency": "usd",
            "amount_total": 825,
            "status": "expired",
            "payment_status": "unpaid",
        },
    )
    response = await client.post(f"/api/finance/payments/{payment_id}/verify")
    assert response.status_code == 200
    assert response.json()["status"] == "expired"
    assert response.json()["payment_executed"] is False
    async with async_session_factory() as db:
        reservation = await db.get(PaymentSpendingReservation, "approval-expired-session")
        assert reservation.status == "released"


@pytest.mark.asyncio
async def test_browser_rejects_loopback_target_before_launch(client):
    response = await client.post(
        "/api/browser/navigate",
        json={"url": "http://127.0.0.1:8000/"},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_browser_interaction_requires_action_bound_approval(client, monkeypatch):
    async def allow_public_url(_url):
        return True, "OK"

    monkeypatch.setattr("app.api.browser._validate_public_page_url", allow_public_url)
    response = await client.post(
        "/api/browser/workflow",
        json={
            "url": "https://the-internet.herokuapp.com/dropdown",
            "actions": [{"action": "click", "selector": "button[type=submit]"}],
        },
    )
    assert response.status_code == 202
    assert response.headers.get("x-approval-id")


@pytest.mark.asyncio
async def test_browser_routes_reject_domains_outside_the_authorized_demo_allowlist(
    client, monkeypatch
):
    async def allow_public_url(_url):
        return True, "OK"

    monkeypatch.setattr("app.api.browser._validate_public_page_url", allow_public_url)
    workflow = await client.post(
        "/api/browser/workflow",
        json={"url": "https://example.com", "actions": []},
    )
    navigation = await client.post(
        "/api/browser/navigate",
        json={"url": "https://example.com"},
    )

    assert workflow.status_code == 403
    assert navigation.status_code == 403


@pytest.mark.asyncio
async def test_browser_workflow_can_verify_selected_dropdown_value(client, monkeypatch):
    from playwright import async_api

    class FakeLocator:
        def __init__(self, selector):
            self.selector = selector

        async def evaluate(self, _expression):
            return "SELECT"

        async def input_value(self, timeout=None):
            return "2"

        async def select_option(self, _value, timeout=None):
            return ["2"]

        async def inner_text(self, timeout=None):
            return "Dropdown List Option 2"

    class FakePage:
        url = "https://the-internet.herokuapp.com/dropdown"

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def title(self):
            return "The Internet"

        def locator(self, selector):
            return FakeLocator(selector)

    class FakeContext:
        async def route(self, *_args):
            return None

        async def new_page(self):
            return FakePage()

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return FakeContext()

        async def close(self):
            return None

    class FakeChromium:
        async def launch(self, **_kwargs):
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return None

    class FakeProxy:
        address = "http://127.0.0.1:12345"

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return None

    async def allow_public_url(_url):
        return True, "OK"

    monkeypatch.setattr("app.api.browser.PublicAddressProxy", FakeProxy)
    monkeypatch.setattr("app.api.browser._validate_public_page_url", allow_public_url)
    monkeypatch.setattr(async_api, "async_playwright", lambda: FakePlaywright())

    payload = {
        "url": "https://the-internet.herokuapp.com/dropdown",
        "actions": [
            {"action": "select", "selector": "#dropdown", "value": "2"},
            {"action": "expect_selected", "selector": "#dropdown", "value": "2"},
        ],
    }
    pending = await client.post("/api/browser/workflow", json=payload)
    assert pending.status_code == 202
    approval_id = pending.headers["x-approval-id"]
    approved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200

    result = await client.post(
        "/api/browser/workflow",
        json={**payload, "approval_id": approval_id},
    )

    assert result.status_code == 200
    assert result.json()["verified"] is True
    assert result.json()["provider_verified"] is False
    assert result.json()["verification_evidence"] == [{
        "index": 2,
        "action": "expect_selected",
        "selector": "#dropdown",
        "status": "passed",
        "selected_value_matches": True,
    }]


@pytest.mark.asyncio
async def test_browser_status_is_honest(client):
    response = await client.get("/api/browser/status")
    assert response.status_code == 200
    assert "configured" in response.json()
    assert "browser_available" in response.json()


def test_browser_verification_requires_explicit_page_assertion():
    from app.api.browser import _workflow_verification

    assert _workflow_verification([{"action": "click", "status": "completed"}]) == {
        "verified": False,
        "provider_verified": False,
    }
    assert _workflow_verification([{"action": "expect_text", "status": "passed"}]) == {
        "verified": True,
        "provider_verified": False,
    }
    assert _workflow_verification([{"action": "expect_selected", "status": "passed"}]) == {
        "verified": True,
        "provider_verified": False,
    }


@pytest.mark.asyncio
async def test_google_freebusy_contract(client, monkeypatch):
    from app.api.google import _access_token

    async def fake_access_token(_db):
        return "test-access-token"

    monkeypatch.setattr("app.api.google._access_token", fake_access_token)

    class FakeResponse:
        status_code = 200
        def json(self):
            return {
                "calendars": {
                    "primary": {
                        "busy": [
                            {"start": "2026-12-06T10:00:00Z", "end": "2026-12-06T11:00:00Z"}
                        ]
                    }
                }
            }

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return None
        async def post(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("app.api.google.httpx.AsyncClient", FakeAsyncClient)
    response = await client.post(
        "/api/integrations/calendar/freebusy",
        json={
            "time_min": "2026-12-06T09:00:00Z",
            "time_max": "2026-12-06T12:00:00Z",
            "calendars": ["primary"],
        },
    )
    assert response.status_code == 200
    assert response.json()["busy"][0]["calendar"] == "primary"


@pytest.mark.asyncio
async def test_gmail_detail_contract(client, monkeypatch):
    async def fake_access_token(_db):
        return "test-access-token"

    monkeypatch.setattr("app.api.google._access_token", fake_access_token)

    class FakeResponse:
        status_code = 200
        def json(self):
            return {
                "id": "message-123",
                "threadId": "thread-123",
                "snippet": "Test snippet",
                "labelIds": ["INBOX"],
                "payload": {
                    "headers": [
                        {"name": "Subject", "value": "Test subject"},
                        {"name": "From", "value": "sender@example.com"},
                        {"name": "To", "value": "recipient@example.com"},
                        {"name": "Date", "value": "Sat, 5 Dec 2026 10:00:00 +0000"},
                    ]
                },
            }

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return None
        async def get(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("app.api.google.httpx.AsyncClient", FakeAsyncClient)
    response = await client.get("/api/integrations/gmail/messages/message-123")
    assert response.status_code == 200
    assert response.json()["subject"] == "Test subject"
    assert response.json()["threadId"] == "thread-123"


@pytest.mark.asyncio
async def test_stripe_checkout_requires_config_and_records_no_execution(client):
    status = await client.get("/api/finance/payment-provider/status")
    assert status.status_code == 200
    assert status.json()["executed"] is False

    payments = await client.get("/api/finance/payments")
    assert payments.status_code == 200


@pytest.mark.asyncio
async def test_checkout_timeout_is_durable_and_reconciles_with_original_idempotency_key(
    client,
    httpx_mock,
    monkeypatch,
):
    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord, PaymentReconciliationEvent, PaymentSpendingReservation

    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    checkout = {
        "amount": 6.25,
        "currency": "USD",
        "description": "Uncertain checkout",
        "success_url": "https://example.test/success",
        "cancel_url": "https://example.test/cancel",
    }
    approval_request = await client.post("/api/finance/payment-provider/checkout", json=checkout)
    approval_id = approval_request.headers["x-approval-id"]
    await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    httpx_mock.add_exception(
        httpx.ReadTimeout("response timed out"),
        method="POST",
        url="https://api.stripe.com/v1/checkout/sessions",
    )
    uncertain = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**checkout, "approval_id": approval_id},
    )
    assert uncertain.status_code == 202
    assert uncertain.json()["status"] == "outcome_unknown"
    payment_id = uncertain.json()["payment_record_id"]

    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, approval_id)
        assert payment is not None
        assert payment.provider_session_id is None
        assert payment.idempotency_key == f"jarvis-checkout-{approval_id}"
        assert payment.success_url == checkout["success_url"]
        assert payment.cancel_url == checkout["cancel_url"]
        assert payment.status == "outcome_unknown"
        assert reservation.status == "reserved"

    httpx_mock.add_response(
        method="POST",
        url="https://api.stripe.com/v1/checkout/sessions",
        json={
            "id": "cs_test_reconciled",
            "url": "https://checkout.stripe.com/c/pay/reconciled",
        },
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.stripe.com/v1/checkout/sessions/cs_test_reconciled",
        json={
            "id": "cs_test_reconciled",
            "client_reference_id": approval_id,
            "metadata": {"jarvis_approval_id": approval_id},
            "currency": "usd",
            "amount_total": 625,
            "status": "open",
            "payment_status": "unpaid",
            "url": "https://checkout.stripe.com/c/pay/reconciled",
        },
    )
    reconciled = await client.post(f"/api/finance/payments/{payment_id}/reconcile")
    assert reconciled.status_code == 200
    assert reconciled.json()["status"] == "checkout_open"
    assert reconciled.json()["payment_executed"] is False
    requests = httpx_mock.get_requests()
    retry = next(request for request in requests if request.method == "POST")
    assert retry.headers["Idempotency-Key"] == f"jarvis-checkout-{approval_id}"
    from urllib.parse import parse_qs
    assert parse_qs(retry.content.decode())["line_items[0][price_data][unit_amount]"] == ["625"]

    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, approval_id)
        events = (
            await db.execute(
                select(PaymentReconciliationEvent)
                .where(PaymentReconciliationEvent.payment_record_id == payment_id)
                .order_by(PaymentReconciliationEvent.created_at)
            )
        ).scalars().all()
        assert payment.status == "checkout_open"
        assert payment.provider_session_id == "cs_test_reconciled"
        assert payment.checkout_url == "https://checkout.stripe.com/c/pay/reconciled"
        assert payment.reconciliation_count == 1
        assert payment.last_reconciled_at is not None
        assert reservation.status == "reserved"
        assert [event.outcome for event in events] == [
            "request_recorded",
            "provider_response_uncertain",
            "started",
            "checkout_open",
        ]

    listed = await client.get("/api/finance/payments")
    assert listed.status_code == 200
    assert listed.json()[0]["reservation_status"] == "reserved"
    assert listed.json()[0]["reconciliation_history"]


@pytest.mark.asyncio
async def test_checkout_response_cannot_downgrade_payment_confirmed_by_early_webhook(
    client,
    monkeypatch,
):
    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord, PaymentSpendingReservation

    secret = "whsec_test_secret"
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    checkout = {
        "amount": 4.5,
        "currency": "USD",
        "description": "Webhook race",
        "success_url": "https://example.test/success",
        "cancel_url": "https://example.test/cancel",
    }
    approval_request = await client.post("/api/finance/payment-provider/checkout", json=checkout)
    approval_id = approval_request.headers["x-approval-id"]
    await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )

    event = {
        "id": "evt_test_early_checkout_webhook",
        "type": "checkout.session.completed",
        "livemode": False,
        "data": {
            "object": {
                "id": "cs_test_early_webhook",
                "client_reference_id": approval_id,
                "metadata": {"jarvis_approval_id": approval_id},
                "currency": "usd",
                "amount_total": 450,
                "status": "complete",
                "payment_status": "paid",
            },
        },
    }
    raw_payload = json.dumps(event, separators=(",", ":")).encode()

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "id": "cs_test_early_webhook",
                "url": "https://checkout.stripe.com/c/pay/early-webhook",
            }

    class WebhookBeforeResponseClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            webhook = await client.post(
                "/api/finance/webhooks/stripe",
                content=raw_payload,
                headers={"Stripe-Signature": _stripe_signature(raw_payload, secret)},
            )
            assert webhook.status_code == 200 and webhook.json()["processed"]
            return FakeResponse()

    monkeypatch.setattr("httpx.AsyncClient", WebhookBeforeResponseClient)
    checkout_response = await client.post(
        "/api/finance/payment-provider/checkout",
        json={**checkout, "approval_id": approval_id},
    )
    assert checkout_response.status_code == 200
    assert checkout_response.json()["status"] == "paid"
    assert checkout_response.json()["payment_executed"] is True
    async with async_session_factory() as db:
        payment = (
            await db.execute(
                select(PaymentRecord).where(PaymentRecord.approval_id == approval_id)
            )
        ).scalar_one()
        reservation = await db.get(PaymentSpendingReservation, approval_id)
        assert payment.status == "paid"
        assert payment.provider_session_id == "cs_test_early_webhook"
        assert reservation.status == "retained"


@pytest.mark.asyncio
async def test_reconciliation_does_not_repeat_unknown_checkout_after_idempotency_window(
    client,
    httpx_mock,
    monkeypatch,
):
    from datetime import timedelta

    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord, PaymentSpendingReservation, utcnow

    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    payment = PaymentRecord(
        provider="stripe",
        amount=9.0,
        currency="USD",
        description="Old uncertain checkout",
        status="outcome_unknown",
        approval_id="approval-old-unknown",
        idempotency_key="jarvis-checkout-approval-old-unknown",
        success_url="https://example.test/success",
        cancel_url="https://example.test/cancel",
        created_at=utcnow() - timedelta(hours=24),
    )
    async with async_session_factory() as db:
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id="approval-old-unknown",
            spending_date=utcnow().date().isoformat(),
            currency="USD",
            amount_minor=900,
        ))
        await db.commit()
        payment_id = payment.id

    response = await client.post(f"/api/finance/payments/{payment_id}/reconcile")
    assert response.status_code == 200
    assert response.json()["status"] == "outcome_unknown"
    assert "idempotency window has elapsed" in response.json()["evidence"]
    assert httpx_mock.get_requests() == []
    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, "approval-old-unknown")
        assert payment.provider_session_id is None
        assert reservation.status == "reserved"


@pytest.mark.asyncio
async def test_concurrent_reconciliation_uses_one_provider_request(client, monkeypatch):
    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord

    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_concurrent",
        amount=4.0,
        currency="USD",
        description="Concurrent status check",
        status="checkout_created",
        approval_id="approval-concurrent-reconcile",
    )
    async with async_session_factory() as db:
        db.add(payment)
        await db.commit()
        payment_id = payment.id

    provider_started = asyncio.Event()
    provider_release = asyncio.Event()
    request_count = 0

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "id": "cs_test_concurrent",
                "client_reference_id": "approval-concurrent-reconcile",
                "metadata": {"jarvis_approval_id": "approval-concurrent-reconcile"},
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
    first_request = asyncio.create_task(
        client.post(f"/api/finance/payments/{payment_id}/reconcile")
    )
    await asyncio.wait_for(provider_started.wait(), timeout=5)
    concurrent = await client.post(f"/api/finance/payments/{payment_id}/reconcile")
    assert concurrent.status_code == 202
    assert concurrent.json()["reconciliation_in_progress"] is True
    assert request_count == 1
    provider_release.set()
    completed = await first_request
    assert completed.status_code == 200
    assert completed.json()["status"] == "checkout_open"
    assert request_count == 1


@pytest.mark.asyncio
async def test_reconciliation_confirms_paid_and_retains_reservation(client, httpx_mock, monkeypatch):
    from datetime import datetime, timezone

    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord, PaymentSpendingReservation

    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_placeholder")
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id="cs_test_reconcile_paid",
        amount=5.0,
        currency="USD",
        description="Paid reconciliation",
        status="outcome_unknown",
        approval_id="approval-reconcile-paid",
    )
    async with async_session_factory() as db:
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id="approval-reconcile-paid",
            spending_date=datetime.now(timezone.utc).date().isoformat(),
            currency="USD",
            amount_minor=500,
        ))
        await db.commit()
        payment_id = payment.id
    httpx_mock.add_response(
        method="GET",
        url="https://api.stripe.com/v1/checkout/sessions/cs_test_reconcile_paid",
        json={
            "id": "cs_test_reconcile_paid",
            "client_reference_id": "approval-reconcile-paid",
            "metadata": {"jarvis_approval_id": "approval-reconcile-paid"},
            "currency": "usd",
            "amount_total": 500,
            "status": "complete",
            "payment_status": "paid",
        },
    )

    response = await client.post(f"/api/finance/payments/{payment_id}/reconcile")
    assert response.status_code == 200
    assert response.json()["status"] == "paid"
    assert response.json()["payment_executed"] is True
    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, "approval-reconcile-paid")
        assert payment.status == "paid"
        assert reservation.status == "retained"


@pytest.mark.asyncio
async def test_delayed_webhook_resolves_record_without_known_session_id(client, monkeypatch):
    from datetime import datetime, timezone

    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord, PaymentSpendingReservation

    secret = "whsec_test_secret"
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    payment = PaymentRecord(
        provider="stripe",
        amount=3.0,
        currency="USD",
        description="Webhook arrived before Checkout response",
        status="outcome_unknown",
        approval_id="approval-webhook-before-response",
    )
    async with async_session_factory() as db:
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id="approval-webhook-before-response",
            spending_date=datetime.now(timezone.utc).date().isoformat(),
            currency="USD",
            amount_minor=300,
        ))
        await db.commit()
        payment_id = payment.id

    event = {
        "id": "evt_test_webhook_before_response",
        "type": "checkout.session.completed",
        "livemode": False,
        "data": {
            "object": {
                "id": "cs_test_webhook_before_response",
                "client_reference_id": "approval-webhook-before-response",
                "metadata": {"jarvis_approval_id": "approval-webhook-before-response"},
                "currency": "usd",
                "amount_total": 300,
                "status": "complete",
                "payment_status": "paid",
            },
        },
    }
    raw_payload = json.dumps(event, separators=(",", ":")).encode()
    response = await client.post(
        "/api/finance/webhooks/stripe",
        content=raw_payload,
        headers={"Stripe-Signature": _stripe_signature(raw_payload, secret)},
    )
    assert response.status_code == 200
    assert response.json()["processed"] is True
    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(
            PaymentSpendingReservation,
            "approval-webhook-before-response",
        )
        assert payment.provider_session_id == "cs_test_webhook_before_response"
        assert payment.status == "paid"
        assert reservation.status == "retained"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_status", "reservation_status", "expected_status", "expected_reservation"),
    [
        ("checkout_created", "reserved", "failed", "released"),
        ("paid", "retained", "paid", "retained"),
        ("checkout_created", "reserved", "verification_failed", "reserved"),
    ],
)
async def test_async_failure_webhook_releases_only_unpaid_checkout(
    client,
    monkeypatch,
    initial_status,
    reservation_status,
    expected_status,
    expected_reservation,
):
    from datetime import datetime, timezone

    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord, PaymentSpendingReservation

    secret = "whsec_test_secret"
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    approval_id = f"approval-async-failure-{initial_status}"
    session_id = f"cs_test_async_failure_{initial_status}"
    payment = PaymentRecord(
        provider="stripe",
        provider_session_id=session_id,
        amount=2.75,
        currency="USD",
        description="Asynchronous payment failure",
        status=initial_status,
        approval_id=approval_id,
    )
    async with async_session_factory() as db:
        db.add(payment)
        db.add(PaymentSpendingReservation(
            approval_id=approval_id,
            spending_date=datetime.now(timezone.utc).date().isoformat(),
            currency="USD",
            amount_minor=275,
            status=reservation_status,
        ))
        await db.commit()
        payment_id = payment.id

    event = {
        "id": f"evt_test_async_failure_{initial_status}",
        "type": "checkout.session.async_payment_failed",
        "livemode": False,
        "data": {
            "object": {
                "id": session_id,
                "client_reference_id": approval_id,
                "metadata": {"jarvis_approval_id": approval_id},
                "currency": "usd",
                "amount_total": 275,
                "status": "complete",
                "payment_status": "paid" if expected_status == "verification_failed" else "unpaid",
            },
        },
    }
    raw_payload = json.dumps(event, separators=(",", ":")).encode()
    response = await client.post(
        "/api/finance/webhooks/stripe",
        content=raw_payload,
        headers={"Stripe-Signature": _stripe_signature(raw_payload, secret)},
    )
    assert response.status_code == 200
    async with async_session_factory() as db:
        payment = await db.get(PaymentRecord, payment_id)
        reservation = await db.get(PaymentSpendingReservation, approval_id)
        assert payment.status == expected_status
        assert reservation.status == expected_reservation
        if expected_status == "verification_failed":
            assert payment.reconciliation_job_status == "manual_review"


@pytest.mark.asyncio
async def test_payment_records_and_reconciliation_are_owner_scoped(client):
    from app.core.database import async_session_factory
    from app.memory.models import PaymentRecord

    payment = PaymentRecord(
        provider="stripe",
        amount=2.0,
        currency="USD",
        description="Other user's payment",
        status="outcome_unknown",
        approval_id="approval-other-user",
        owner_user_id="another-user",
    )
    async with async_session_factory() as db:
        db.add(payment)
        await db.commit()
        payment_id = payment.id

    listed = await client.get("/api/finance/payments")
    assert listed.status_code == 200
    assert all(item["id"] != payment_id for item in listed.json())
    jobs = await client.get("/api/finance/reconciliation/jobs")
    assert jobs.status_code == 200
    assert all(job["payment_id"] != payment_id for job in jobs.json()["jobs"])
    response = await client.post(f"/api/finance/payments/{payment_id}/reconcile")
    assert response.status_code == 404
