import asyncio
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from app.core.database import async_session_factory
from app.main import app
from app.memory.models import ApprovalRequest, AuthSession, LocalUser
from app.security.auth import SESSION_COOKIE, password_hasher
from app.security.approvals import require_approved_action

TEST_ORIGIN = "http://localhost:3000"
TEST_USERNAME = "test-user"
TEST_PASSWORD = "JARVIS-test-password-2026!"


@pytest.mark.asyncio
async def test_initial_setup_hashes_password_and_only_allows_one_account(anonymous_client):
    async with async_session_factory() as db:
        await db.execute(delete(AuthSession))
        await db.execute(delete(LocalUser))
        await db.commit()

    response = await anonymous_client.post(
        "/api/auth/setup",
        json={"username": "first-user", "password": "Long-local-password-123!"},
    )
    assert response.status_code == 200
    assert response.cookies.get(SESSION_COOKIE)
    assert response.headers["set-cookie"].lower().find("httponly") >= 0
    assert "samesite=lax" in response.headers["set-cookie"].lower()

    async with async_session_factory() as db:
        user = (await db.execute(select(LocalUser))).scalar_one()
        assert user.password_hash != "Long-local-password-123!"
        assert password_hasher.verify(user.password_hash, "Long-local-password-123!")
        assert "$argon2id$" in user.password_hash

    second = await anonymous_client.post(
        "/api/auth/setup",
        json={"username": "second-user", "password": "Another-local-password-123!"},
    )
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_protected_api_rejects_anonymous_and_invalid_sessions(anonymous_client):
    approvals = await anonymous_client.get("/api/approvals")
    assert approvals.status_code == 401

    mutation = await anonymous_client.post(
        "/api/tools/execute",
        json={"tool_name": "get_time", "parameters": {}},
    )
    assert mutation.status_code == 401

    anonymous_client.cookies.set(SESSION_COOKIE, secrets.token_urlsafe(48))
    forged = await anonymous_client.get("/api/approvals")
    assert forged.status_code == 401


@pytest.mark.asyncio
async def test_authentication_rejects_untrusted_origins(anonymous_client):
    response = await anonymous_client.post(
        "/api/auth/login",
        headers={"Origin": "https://attacker.example"},
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_login_rejects_invalid_credentials(anonymous_client):
    status = await anonymous_client.get("/api/auth/status")
    if status.json()["setup_required"]:
        setup = await anonymous_client.post(
            "/api/auth/setup",
            json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        )
        assert setup.status_code == 200
    response = await anonymous_client.post(
        "/api/auth/login",
        json={"username": TEST_USERNAME, "password": "Wrong-password-123!"},
    )
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid username or password"


@pytest.mark.asyncio
async def test_expired_session_is_rejected(client):
    token = client.cookies.get(SESSION_COOKIE)
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    async with async_session_factory() as db:
        session = await db.get(AuthSession, token_hash)
        assert session is not None
        session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()

    response = await client.get("/api/approvals")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_logout_revokes_session_and_replay_is_rejected(client):
    token = client.cookies.get(SESSION_COOKIE)
    logout = await client.post("/api/auth/logout")
    assert logout.status_code == 200

    replay_client = AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Origin": TEST_ORIGIN},
        cookies={SESSION_COOKIE: token},
    )
    async with replay_client:
        response = await replay_client.get("/api/approvals")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_login_rotates_and_revokes_previous_session(client):
    old_token = client.cookies.get(SESSION_COOKIE)
    response = await client.post(
        "/api/auth/login",
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
    )
    assert response.status_code == 200
    replay_client = AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Origin": TEST_ORIGIN},
        cookies={SESSION_COOKIE: old_token},
    )
    async with replay_client:
        rejected = await replay_client.get("/api/approvals")
    assert rejected.status_code == 401


@pytest.mark.asyncio
async def test_approval_is_bound_to_owner_and_expires(client):
    approval_response = await client.post(
        "/api/approvals",
        json={
            "action_category": 3,
            "action_name": "gmail.send",
            "summary": "Owner-only email",
            "parameters": {"to": "owner@example.com"},
        },
    )
    approval_id = approval_response.json()["id"]
    await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )

    async with async_session_factory() as db:
        db.add(LocalUser(
            id="simulated-other-user",
            username="other-user",
            password_hash=password_hasher.hash("Different-user-password-123!"),
        ))
        other_token = secrets.token_urlsafe(48)
        db.add(AuthSession(
            token_hash=hashlib.sha256(other_token.encode("ascii")).hexdigest(),
            user_id="simulated-other-user",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ))
        await db.commit()

    other_client = AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Origin": TEST_ORIGIN},
        cookies={SESSION_COOKIE: other_token},
    )
    async with other_client:
        visible = await other_client.get("/api/approvals")
        denied = await other_client.post(
            f"/api/approvals/{approval_id}/resolve",
            json={"decision": "approved"},
        )
    assert visible.status_code == 200
    assert all(item["id"] != approval_id for item in visible.json())
    assert denied.status_code == 404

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
