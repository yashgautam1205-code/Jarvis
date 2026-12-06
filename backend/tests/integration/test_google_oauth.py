"""Google OAuth callback/token lifecycle checks with mocked Google endpoints."""

import json
import time
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select

from fastapi import HTTPException

from app.api.google import SCOPES, _access_token, _decrypt_credentials, _encrypt_credentials
from app.core.config import settings
from app.core.database import async_session_factory
from app.memory.models import ConnectedAccount


@pytest.mark.asyncio
async def test_oauth_callback_stores_encrypted_credentials_and_consumes_state(
    client, httpx_mock, monkeypatch
):
    monkeypatch.setattr(settings, "google_client_id", "development-client-id")
    monkeypatch.setattr(settings, "google_client_secret", "development-client-secret")
    monkeypatch.setattr(settings, "google_token_encryption_key", Fernet.generate_key().decode())

    authorization = await client.get(
        "/api/integrations/google/authorize",
        follow_redirects=False,
    )
    assert authorization.status_code == 307
    authorization_params = parse_qs(urlparse(authorization.headers["location"]).query)
    callback_state = authorization_params["state"][0]
    assert authorization_params["scope"][0].split(" ") == SCOPES
    assert authorization_params["access_type"] == ["offline"]
    assert authorization_params["prompt"] == ["consent"]
    httpx_mock.add_response(
        method="POST",
        url="https://oauth2.googleapis.com/token",
        json={
            "access_token": "mock-access-token",
            "refresh_token": "mock-refresh-token",
            "expires_in": 3600,
            "token_type": "Bearer",
            "scope": "openid email https://www.googleapis.com/auth/gmail.readonly",
        },
    )
    httpx_mock.add_response(
        method="GET",
        url="https://openidconnect.googleapis.com/v1/userinfo",
        json={"email": "development@example.com"},
    )
    callback = await client.get(
        "/api/integrations/google/callback",
        params={"code": "mock-authorization-code", "state": callback_state},
        follow_redirects=False,
    )
    assert callback.status_code == 303
    async with async_session_factory() as db:
        result = await db.execute(
            select(ConnectedAccount).where(ConnectedAccount.provider == "google")
        )
        account = result.scalar_one()
        assert account.status == "connected"
        assert account.account_label == "development@example.com"
        assert json.loads(account.scopes) == [
            "openid",
            "email",
            "https://www.googleapis.com/auth/gmail.readonly",
        ]
        assert "mock-refresh-token" not in account.encrypted_credentials
        assert _decrypt_credentials(account.encrypted_credentials)["refresh_token"] == "mock-refresh-token"

    replay = await client.get(
        "/api/integrations/google/callback",
        params={"code": "mock-authorization-code", "state": callback_state},
        follow_redirects=False,
    )
    assert replay.status_code == 400


@pytest.mark.asyncio
async def test_expired_google_access_token_is_refreshed_and_expiry_persisted(
    httpx_mock, monkeypatch
):
    monkeypatch.setattr(settings, "google_client_id", "development-client-id")
    monkeypatch.setattr(settings, "google_client_secret", "development-client-secret")
    monkeypatch.setattr(settings, "google_token_encryption_key", Fernet.generate_key().decode())
    async with async_session_factory() as db:
        result = await db.execute(
            select(ConnectedAccount).where(ConnectedAccount.provider == "google")
        )
        account = result.scalar_one_or_none()
        encrypted_credentials = _encrypt_credentials({
            "access_token": "expired-access-token",
            "refresh_token": "development-refresh-token",
            "expires_at": int(time.time()) - 60,
        })
        if account:
            account.status = "connected"
            account.encrypted_credentials = encrypted_credentials
        else:
            account = ConnectedAccount(
                provider="google",
                status="connected",
                encrypted_credentials=encrypted_credentials,
            )
            db.add(account)
        await db.commit()
        httpx_mock.add_response(
            method="POST",
            url="https://oauth2.googleapis.com/token",
            json={
                "access_token": "refreshed-access-token",
                "refresh_token": "rotated-refresh-token",
                "expires_in": 1800,
            },
        )

        assert await _access_token(db) == "refreshed-access-token"
        refreshed = _decrypt_credentials(account.encrypted_credentials)
        assert refreshed["access_token"] == "refreshed-access-token"
        assert refreshed["refresh_token"] == "rotated-refresh-token"
        assert refreshed["expires_at"] > int(time.time())


@pytest.mark.asyncio
async def test_revoked_google_refresh_token_requires_reauthorization(httpx_mock, monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "development-client-id")
    monkeypatch.setattr(settings, "google_client_secret", "development-client-secret")
    monkeypatch.setattr(settings, "google_token_encryption_key", Fernet.generate_key().decode())
    async with async_session_factory() as db:
        await db.execute(delete(ConnectedAccount).where(ConnectedAccount.provider == "google"))
        account = ConnectedAccount(
            provider="google",
            status="connected",
            encrypted_credentials=_encrypt_credentials({
                "access_token": "expired-access-token",
                "refresh_token": "revoked-refresh-token",
                "expires_at": int(time.time()) - 60,
            }),
        )
        db.add(account)
        await db.commit()
        httpx_mock.add_response(
            method="POST",
            url="https://oauth2.googleapis.com/token",
            status_code=400,
            json={"error": "invalid_grant"},
        )

        with pytest.raises(HTTPException) as error:
            await _access_token(db)
        assert error.value.status_code == 409
        await db.refresh(account)
        assert account.status == "reauthorization_required"


@pytest.mark.asyncio
async def test_google_disconnect_retries_provider_revocation(client, httpx_mock, monkeypatch):
    monkeypatch.setattr(settings, "google_token_encryption_key", Fernet.generate_key().decode())
    async with async_session_factory() as db:
        await db.execute(delete(ConnectedAccount).where(ConnectedAccount.provider == "google"))
        account = ConnectedAccount(
            provider="google",
            status="connected",
            encrypted_credentials=_encrypt_credentials({
                "access_token": "development-access-token",
                "refresh_token": "development-refresh-token",
                "expires_at": int(time.time()) + 3600,
            }),
        )
        db.add(account)
        await db.commit()

    revoke_url = "https://oauth2.googleapis.com/revoke"
    httpx_mock.add_response(method="POST", url=revoke_url, status_code=503)
    failed = await client.delete("/api/integrations/google")
    assert failed.status_code == 502
    state = await client.get("/api/integrations/google/status")
    assert state.json()["connected"] is False
    assert state.json()["status"] == "revocation_pending"

    httpx_mock.add_response(method="POST", url=revoke_url, status_code=200)
    retried = await client.delete("/api/integrations/google")
    assert retried.status_code == 200
    assert retried.json()["disconnected"] is True
    state = await client.get("/api/integrations/google/status")
    assert state.json()["status"] == "disconnected"
