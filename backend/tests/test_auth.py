import asyncio
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete

from app.core.database import async_session_factory
from app.main import app
from app.memory.models import ApprovalRequest, AuthSession
from app.security.approvals import require_approved_action


@pytest.mark.asyncio
async def test_desktop_api_rejects_missing_or_invalid_credentials(anonymous_client):
    missing = await anonymous_client.get("/api/approvals")
    assert missing.status_code == 401

    invalid = await anonymous_client.get(
        "/api/approvals",
        headers={"X-Jarvis-Desktop-Token": "invalid"},
    )
    assert invalid.status_code == 401

    health = await anonymous_client.get(
        "/api/health",
        headers={"X-Jarvis-Desktop-Token": "invalid"},
    )
    assert health.status_code == 401


@pytest.mark.asyncio
async def test_missing_or_expired_login_sessions_do_not_gate_desktop(client):
    async with async_session_factory() as db:
        await db.execute(delete(AuthSession))
        await db.commit()

    without_session = await client.get("/api/approvals")
    assert without_session.status_code == 200

    async with async_session_factory() as db:
        db.add(AuthSession(
            token_hash=hashlib.sha256(secrets.token_bytes(32)).hexdigest(),
            user_id="local-user",
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        ))
        await db.commit()

    with_expired_session = await client.get("/api/approvals")
    assert with_expired_session.status_code == 200


@pytest.mark.asyncio
async def test_external_origins_cannot_use_desktop_credential(client):
    read = await client.get(
        "/api/approvals",
        headers={"Origin": "https://attacker.example"},
    )
    assert read.status_code == 403

    mutation = await client.post(
        "/api/approvals",
        headers={"Origin": "https://attacker.example"},
        json={
            "action_category": 3,
            "action_name": "origin.protection",
            "summary": "Must remain protected",
            "parameters": {},
        },
    )
    assert mutation.status_code == 403


@pytest.mark.asyncio
async def test_google_endpoints_remain_desktop_protected(anonymous_client):
    for path in (
        "/api/integrations/google/status",
        "/api/integrations/gmail/messages",
        "/api/integrations/calendar/events",
    ):
        response = await anonymous_client.get(
            path,
        )
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_approval_is_bound_to_local_owner_and_expires(client):
    approval_response = await client.post(
        "/api/approvals",
        json={
            "action_category": 3,
            "action_name": "gmail.send",
            "summary": "Owner-only email",
            "parameters": {"to": "owner@example.com"},
        },
    )
    assert approval_response.status_code == 201
    approval_id = approval_response.json()["id"]
    await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )

    async with async_session_factory() as db:
        approval = await db.get(ApprovalRequest, approval_id)
        assert approval.owner_user_id == "local-user"
        approval.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()

    expired = await client.post(
        "/api/integrations/gmail/send",
        json={
            "to": "owner@example.com",
            "subject": "Owner-only email",
            "body": "Hello",
            "approval_id": approval_id,
        },
    )
    assert expired.status_code == 409
    assert "expired" in expired.json()["detail"].lower()


@pytest.mark.asyncio
async def test_expired_pending_approval_cannot_be_approved(client):
    created = await client.post(
        "/api/approvals",
        json={
            "action_category": 3,
            "action_name": "gmail.send",
            "summary": "Expired request",
            "parameters": {"to": "owner@example.com"},
        },
    )
    approval_id = created.json()["id"]

    async with async_session_factory() as db:
        approval = await db.get(ApprovalRequest, approval_id)
        approval.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()

    resolved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert resolved.status_code == 409
    async with async_session_factory() as db:
        assert (await db.get(ApprovalRequest, approval_id)).status == "expired"


@pytest.mark.asyncio
async def test_client_cannot_assign_approval_to_another_user(client):
    response = await client.post(
        "/api/approvals",
        json={
            "action_category": 3,
            "action_name": "gmail.send",
            "summary": "Server-owned identity",
            "parameters": {"to": "owner@example.com"},
            "owner_user_id": "simulated-other-user",
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_approval_consumption_is_atomic_under_concurrent_replay(client):
    async with async_session_factory() as db:
        result = await require_approved_action(
            db,
            "local-user",
            None,
            "concurrent.test",
            "Test a concurrent approval",
            {"value": "same"},
        )
        approval_id = result.id
        result.status = "approved"
        await db.commit()

    async def consume():
        from app.core.database import async_session_factory as session_factory
        from fastapi import HTTPException

        try:
            async with session_factory() as db:
                await require_approved_action(
                    db,
                    "local-user",
                    approval_id,
                    "concurrent.test",
                    "Test a concurrent approval",
                    {"value": "same"},
                )
            return "consumed"
        except HTTPException as exc:
            return exc.status_code

    results = await asyncio.gather(consume(), consume())
    assert sorted(results, key=str) == [409, "consumed"]
