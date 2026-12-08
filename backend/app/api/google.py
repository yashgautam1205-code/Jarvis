"""Google OAuth 2.0, Gmail and Google Calendar integration endpoints."""

import json
import secrets
import base64
import hashlib
import time
import re
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import getaddresses, formataddr
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.memory.models import ConnectedAccount, ApprovalRequest, LocalUser, OAuthState
from app.security.audit import audit_tool_execution
from app.security.approvals import require_approved_action
from app.security.desktop_access import LOCAL_OWNER_ID, get_desktop_owner

router = APIRouter()
oauth_callback_router = APIRouter()
SCOPES = [
    "openid",
    "email",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
]
OAUTH_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
OAUTH_STATE_TTL = timedelta(minutes=10)


def _oauth_state_hash(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


async def _consume_oauth_state(
    db: AsyncSession,
    state: str,
    owner_user_id: str,
) -> None:
    now = datetime.now(timezone.utc)
    await db.execute(delete(OAuthState).where(OAuthState.expires_at <= now))
    consumed = await db.execute(
        update(OAuthState)
        .where(
            OAuthState.state_hash == _oauth_state_hash(state),
            OAuthState.owner_user_id == owner_user_id,
            OAuthState.expires_at > now,
            OAuthState.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    await db.commit()
    if consumed.rowcount != 1:
        raise HTTPException(status_code=400, detail="Invalid, expired, or reused OAuth state")


class GmailSendRequest(BaseModel):
    to: str = Field(min_length=3, max_length=500)
    subject: str = Field(max_length=998)
    body: str = Field(min_length=1, max_length=100000)
    approval_id: str | None = None

    @field_validator("to", "subject")
    @classmethod
    def reject_header_newlines(cls, value: str) -> str:
        if "\r" in value or "\n" in value:
            raise ValueError("Email headers cannot contain newline characters")
        return value


class CalendarCreateRequest(BaseModel):
    summary: str = Field(min_length=1, max_length=500)
    start: dict[str, str]
    end: dict[str, str]
    description: str | None = Field(default=None, max_length=5000)
    approval_id: str | None = None


class CalendarUpdateRequest(BaseModel):
    summary: str | None = Field(default=None, max_length=500)
    start: dict[str, str] | None = None
    end: dict[str, str] | None = None
    description: str | None = Field(default=None, max_length=5000)
    approval_id: str | None = None


def _encrypt_credentials(payload: dict[str, Any]) -> str:
    if not settings.google_token_encryption_key:
        raise HTTPException(
            status_code=503,
            detail="Set GOOGLE_TOKEN_ENCRYPTION_KEY to securely store Google refresh tokens.",
        )
    try:
        from cryptography.fernet import Fernet
        cipher = Fernet(settings.google_token_encryption_key.encode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Google credential encryption key is invalid: {exc}") from exc
    return cipher.encrypt(json.dumps(payload).encode("utf-8")).decode("utf-8")


def _decrypt_credentials(payload: str) -> dict[str, Any]:
    if not settings.google_token_encryption_key:
        raise HTTPException(status_code=503, detail="GOOGLE_TOKEN_ENCRYPTION_KEY is not configured")
    try:
        from cryptography.fernet import Fernet
        cipher = Fernet(settings.google_token_encryption_key.encode("utf-8"))
        return json.loads(cipher.decrypt(payload.encode("utf-8")).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Stored Google credentials could not be decrypted") from exc


def _configured() -> bool:
    return bool(
        settings.google_client_id
        and settings.google_client_secret
        and settings.google_token_encryption_key
    )


@router.get(
    "/integrations/google/status",
    dependencies=[Depends(get_desktop_owner)],
)
async def google_status(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(ConnectedAccount).where(ConnectedAccount.provider == "google"))
    account = result.scalar_one_or_none()
    return {
        "configured": _configured(),
        "connected": bool(account and account.status == "connected"),
        "status": account.status if account else "disconnected",
        "account_label": account.account_label if account else None,
        "scopes": json.loads(account.scopes) if account and account.scopes else [],
        "missing": [
            name
            for name, present in (
                ("GOOGLE_CLIENT_ID", bool(settings.google_client_id)),
                ("GOOGLE_CLIENT_SECRET", bool(settings.google_client_secret)),
                ("GOOGLE_TOKEN_ENCRYPTION_KEY", bool(settings.google_token_encryption_key)),
            )
            if not present
        ],
    }


@router.get("/integrations/google/authorize")
async def google_authorize(
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_desktop_owner),
):
    if not _configured():
        raise HTTPException(
            status_code=503,
            detail="Google OAuth is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.",
        )
    state = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    await db.execute(delete(OAuthState).where(OAuthState.expires_at <= now))
    db.add(OAuthState(
        state_hash=_oauth_state_hash(state),
        owner_user_id=current_user.id,
        expires_at=now + OAUTH_STATE_TTL,
    ))
    await db.commit()
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return RedirectResponse(f"{OAUTH_AUTHORIZE_URL}?{urlencode(params)}")


@oauth_callback_router.get("/integrations/google/callback")
async def google_callback(
    code: str | None = Query(default=None, max_length=4096),
    state: str = Query(min_length=32, max_length=256),
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    await _consume_oauth_state(db, state, LOCAL_OWNER_ID)
    if error:
        raise HTTPException(status_code=400, detail=f"Google authorization failed: {error}")
    if not code:
        raise HTTPException(status_code=400, detail="Authorization code is missing")

    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            OAUTH_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": settings.google_redirect_uri,
                "grant_type": "authorization_code",
            },
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Google token exchange failed")

    tokens = response.json()
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        result = await db.execute(select(ConnectedAccount).where(ConnectedAccount.provider == "google"))
        existing = result.scalar_one_or_none()
        if existing and existing.encrypted_credentials:
            existing_credentials = _decrypt_credentials(existing.encrypted_credentials)
            refresh_token = existing_credentials.get("refresh_token")
    if not refresh_token:
        raise HTTPException(status_code=502, detail="Google did not return a refresh token")
    granted_scopes = tokens.get("scope")
    stored_scopes = granted_scopes.split() if isinstance(granted_scopes, str) else SCOPES

    credential_payload = _encrypt_credentials({
        "access_token": tokens.get("access_token"),
        "refresh_token": refresh_token,
        "expires_at": int(time.time()) + int(tokens.get("expires_in") or 3600),
        "token_type": tokens.get("token_type"),
    })
    account_label = None
    access_token = tokens.get("access_token")
    if access_token:
        async with httpx.AsyncClient(timeout=20) as client:
            profile = await client.get(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if profile.status_code == 200:
            account_label = profile.json().get("email")
    result = await db.execute(select(ConnectedAccount).where(ConnectedAccount.provider == "google"))
    account = result.scalar_one_or_none()
    if account:
        account.status = "connected"
        account.scopes = json.dumps(stored_scopes)
        account.encrypted_credentials = credential_payload
        account.account_label = account_label or account.account_label
    else:
        account = ConnectedAccount(
            provider="google",
            account_label=account_label,
            status="connected",
            scopes=json.dumps(stored_scopes),
            encrypted_credentials=credential_payload,
        )
        db.add(account)
    await db.flush()
    await audit_tool_execution(db, "google.oauth.connect", {}, "Google account connected", "success")
    await db.commit()
    return RedirectResponse(url="/?google_connected=true", status_code=303)


async def _access_token(db: AsyncSession) -> str:
    result = await db.execute(select(ConnectedAccount).where(ConnectedAccount.provider == "google"))
    account = result.scalar_one_or_none()
    if not account or account.status != "connected" or not account.encrypted_credentials:
        raise HTTPException(status_code=409, detail="Google account is not connected")
    credentials = _decrypt_credentials(account.encrypted_credentials)
    access_token = credentials.get("access_token")
    refresh_token = credentials.get("refresh_token")
    expires_at = int(credentials.get("expires_at") or 0)
    if not refresh_token:
        raise HTTPException(status_code=502, detail="Stored Google credentials are incomplete")
    if access_token and expires_at > int(time.time()) + 30:
        return access_token

    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            OAUTH_TOKEN_URL,
            data={
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
    if response.status_code >= 400:
        try:
            refresh_error = response.json().get("error")
        except (ValueError, AttributeError):
            refresh_error = None
        if refresh_error == "invalid_grant":
            account.status = "reauthorization_required"
            await audit_tool_execution(
                db,
                "google.oauth.refresh",
                {},
                "Google rejected the stored refresh token; reconnect is required",
                "error",
            )
            await db.commit()
            raise HTTPException(
                status_code=409,
                detail="Google refresh token is no longer valid; reconnect the Google account",
            )
        raise HTTPException(status_code=502, detail="Google access-token refresh failed")
    refreshed = response.json()
    access_token = refreshed.get("access_token")
    if not access_token:
        raise HTTPException(status_code=502, detail="Google refresh returned no access token")
    credentials["access_token"] = access_token
    if refreshed.get("refresh_token"):
        credentials["refresh_token"] = refreshed["refresh_token"]
    credentials["expires_at"] = int(time.time()) + int(refreshed.get("expires_in") or 3600)
    account.encrypted_credentials = _encrypt_credentials(credentials)
    await db.flush()
    await db.commit()
    return access_token


async def _require_approved_action(
    db: AsyncSession,
    owner_user_id: str,
    approval_id: str | None,
    action_name: str,
    summary: str,
    parameters: dict[str, Any],
    action_category: int = 3,
) -> ApprovalRequest:
    return await require_approved_action(
        db,
        owner_user_id,
        approval_id,
        action_name,
        summary,
        parameters,
        action_category,
    )


def _encoded_email(to: str, subject: str, body: str) -> str:
    recipients = getaddresses([to])
    address_pattern = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
    if not recipients or any(not address_pattern.fullmatch(address) for _name, address in recipients):
        raise HTTPException(status_code=422, detail="A valid email recipient is required")
    message = EmailMessage()
    message["To"] = ", ".join(formataddr((name, address)) for name, address in recipients)
    message["Subject"] = subject
    message.set_content(body)
    return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")


async def _create_gmail_draft(to: str, subject: str, body: str, db: AsyncSession) -> dict[str, Any]:
    token = await _access_token(db)
    encoded = _encoded_email(to, subject, body)
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            "https://gmail.googleapis.com/gmail/v1/users/me/drafts",
            headers={"Authorization": f"Bearer {token}"},
            json={"message": {"raw": encoded}},
        )
    if response.status_code >= 400:
        await audit_tool_execution(db, "gmail.draft", {"to": to, "subject": subject}, "Gmail draft failed", "error")
        await db.commit()
        raise HTTPException(status_code=502, detail="Gmail draft creation failed")
    draft = response.json()
    if not draft.get("id"):
        raise HTTPException(status_code=502, detail="Gmail did not confirm draft creation")
    await audit_tool_execution(db, "gmail.draft", {"to": to, "subject": subject}, "Gmail draft created", "success")
    await db.commit()
    return {"drafted": True, "draft_id": draft["id"], "message_id": draft.get("message", {}).get("id")}


@router.post("/integrations/gmail/send")
async def gmail_send(
    payload: GmailSendRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_desktop_owner),
):
    encoded = _encoded_email(payload.to, payload.subject, payload.body)
    approval = await _require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "gmail.send",
        f"Send email to {payload.to}: {payload.subject}",
        payload.model_dump(exclude={"approval_id"}),
    )
    if approval and approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Approval required; resend after the user approves the created approval request",
            headers={"X-Approval-ID": approval.id},
        )

    token = await _access_token(db)
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            headers={"Authorization": f"Bearer {token}"},
            json={"raw": encoded},
        )
    if response.status_code >= 400:
        await audit_tool_execution(db, "gmail.send", {"to": payload.to, "subject": payload.subject}, "Gmail send failed", "error")
        await db.commit()
        raise HTTPException(status_code=502, detail="Gmail send failed")
    sent = response.json()
    if not sent.get("id"):
        raise HTTPException(status_code=502, detail="Gmail did not confirm the sent message")
    await audit_tool_execution(db, "gmail.send", {"to": payload.to, "subject": payload.subject}, "Gmail send confirmed", "success")
    await db.commit()
    return {"sent": True, "message_id": sent["id"]}


@router.post("/integrations/calendar/events")
async def calendar_create(
    payload: CalendarCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_desktop_owner),
):
    approval = await _require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "calendar.create",
        f"Create calendar event: {payload.summary}",
        payload.model_dump(exclude={"approval_id"}),
    )
    if approval and approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Approval required; resend after the user approves the created approval request",
            headers={"X-Approval-ID": approval.id},
        )

    token = await _access_token(db)
    body = {"summary": payload.summary, "start": payload.start, "end": payload.end}
    if payload.description:
        body["description"] = payload.description
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            "https://www.googleapis.com/calendar/v3/calendars/primary/events",
            headers={"Authorization": f"Bearer {token}"},
            json=body,
        )
    if response.status_code >= 400:
        await audit_tool_execution(db, "calendar.create", {"summary": payload.summary}, "Calendar create failed", "error")
        await db.commit()
        raise HTTPException(status_code=502, detail="Google Calendar event creation failed")
    event = response.json()
    if not event.get("id"):
        raise HTTPException(status_code=502, detail="Google Calendar did not confirm event creation")
    await audit_tool_execution(db, "calendar.create", {"summary": payload.summary}, "Calendar event created", "success")
    await db.commit()
    return {"created": True, "event_id": event.get("id"), "html_link": event.get("htmlLink")}


@router.post("/integrations/gmail/drafts")
async def gmail_create_draft(
    payload: GmailSendRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_desktop_owner),
):
    _encoded_email(payload.to, payload.subject, payload.body)
    approval = await _require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "gmail.draft",
        f"Create Gmail draft for {payload.to}: {payload.subject}",
        payload.model_dump(exclude={"approval_id"}),
    )
    if approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Approval required before creating a Gmail draft",
            headers={"X-Approval-ID": approval.id},
        )
    return await _create_gmail_draft(payload.to, payload.subject, payload.body, db)


@router.patch("/integrations/calendar/events/{event_id}")
async def calendar_reschedule(
    event_id: str,
    payload: CalendarUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_desktop_owner),
):
    approval = await _require_approved_action(
        db,
        current_user.id,
        payload.approval_id,
        "calendar.update",
        f"Reschedule or update calendar event {event_id}",
        payload.model_dump(exclude={"approval_id"}),
    )
    if approval and approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Approval required; resend after approval",
            headers={"X-Approval-ID": approval.id},
        )
    token = await _access_token(db)
    body = {
        key: value
        for key, value in payload.model_dump(exclude={"approval_id"}).items()
        if value is not None
    }
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.patch(
            f"https://www.googleapis.com/calendar/v3/calendars/primary/events/{event_id}",
            headers={"Authorization": f"Bearer {token}"},
            json=body,
        )
    if response.status_code >= 400:
        await audit_tool_execution(db, "calendar.update", {"event_id": event_id}, "Calendar update failed", "error")
        await db.commit()
        raise HTTPException(status_code=502, detail="Google Calendar event update failed")
    event = response.json()
    if not event.get("id"):
        raise HTTPException(status_code=502, detail="Google Calendar did not confirm event update")
    await audit_tool_execution(db, "calendar.update", {"event_id": event_id}, "Calendar event updated", "success")
    await db.commit()
    return {"updated": True, "event_id": event.get("id"), "html_link": event.get("htmlLink")}


@router.delete("/integrations/calendar/events/{event_id}")
async def calendar_cancel(
    event_id: str,
    approval_id: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: LocalUser = Depends(get_desktop_owner),
):
    approval = await _require_approved_action(
        db,
        current_user.id,
        approval_id,
        "calendar.cancel",
        f"Cancel calendar event {event_id}",
        {"event_id": event_id},
    )
    if approval and approval.status == "pending":
        raise HTTPException(
            status_code=202,
            detail="Approval required; resend after approval",
            headers={"X-Approval-ID": approval.id},
        )
    token = await _access_token(db)
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.delete(
            f"https://www.googleapis.com/calendar/v3/calendars/primary/events/{event_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
    if response.status_code not in {200, 204}:
        await audit_tool_execution(db, "calendar.cancel", {"event_id": event_id}, "Calendar cancel failed", "error")
        await db.commit()
        raise HTTPException(status_code=502, detail="Google Calendar event cancellation failed")
    await audit_tool_execution(db, "calendar.cancel", {"event_id": event_id}, "Calendar event cancelled", "success")
    await db.commit()
    return {"cancelled": True, "event_id": event_id}


@router.delete("/integrations/google")
async def google_disconnect(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(ConnectedAccount).where(ConnectedAccount.provider == "google"))
    account = result.scalar_one_or_none()
    if not account:
        return {"disconnected": True}
    credentials = (
        _decrypt_credentials(account.encrypted_credentials)
        if account.encrypted_credentials
        else {}
    )
    token = credentials.get("refresh_token")
    if token:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                "https://oauth2.googleapis.com/revoke",
                data={"token": token},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        if response.status_code >= 400:
            account.status = "revocation_pending"
            await db.flush()
            await audit_tool_execution(db, "google.oauth.revoke", {}, "Google revocation pending; local access disabled", "error")
            await db.commit()
            raise HTTPException(
                status_code=502,
                detail="Google revocation could not be confirmed; local access is disabled and revocation can be retried",
            )
    account.status = "disconnected"
    account.encrypted_credentials = None
    await db.flush()
    await audit_tool_execution(db, "google.oauth.disconnect", {}, "Google account disconnected", "success")
    await db.commit()
    return {"disconnected": True}


@router.get("/integrations/gmail/messages")
async def gmail_messages(
    q: str = Query(default="", max_length=500),
    max_results: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    token = await _access_token(db)
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages",
            headers={"Authorization": f"Bearer {token}"},
            params={"q": q, "maxResults": max_results},
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Gmail API request failed")
    listing = response.json()
    messages = []
    for item in listing.get("messages", [])[:max_results]:
        async with httpx.AsyncClient(timeout=20) as client:
            detail = await client.get(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{item['id']}",
                headers={"Authorization": f"Bearer {token}"},
                params={"format": "metadata", "metadataHeaders": "Subject,From,Date"},
            )
        if detail.status_code >= 400:
            continue
        payload = detail.json()
        headers = {
            header["name"].lower(): header["value"]
            for header in payload.get("payload", {}).get("headers", [])
        }
        messages.append({
            "id": item["id"],
            "threadId": payload.get("threadId"),
            "subject": headers.get("subject", "(no subject)"),
            "from": headers.get("from"),
            "date": headers.get("date"),
            "snippet": payload.get("snippet", ""),
        })
    return {"messages": messages}


@router.get("/integrations/gmail/messages/{message_id}")
async def gmail_message_detail(message_id: str, db: AsyncSession = Depends(get_db)):
    token = await _access_token(db)
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}",
            headers={"Authorization": f"Bearer {token}"},
            params={"format": "full"},
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Gmail message detail request failed")
    payload = response.json()
    headers = {
        header["name"].lower(): header["value"]
        for header in payload.get("payload", {}).get("headers", [])
    }
    return {
        "id": payload.get("id"),
        "threadId": payload.get("threadId"),
        "subject": headers.get("subject", "(no subject)"),
        "from": headers.get("from"),
        "to": headers.get("to"),
        "date": headers.get("date"),
        "snippet": payload.get("snippet", ""),
        "labelIds": payload.get("labelIds", []),
    }


@router.get("/integrations/calendar/events")
async def calendar_events(
    time_min: str | None = None,
    time_max: str | None = None,
    max_results: int = Query(default=50, ge=1, le=250),
    db: AsyncSession = Depends(get_db),
):
    token = await _access_token(db)
    params: dict[str, Any] = {"maxResults": max_results, "singleEvents": "true", "orderBy": "startTime"}
    if time_min:
        params["timeMin"] = time_min
    if time_max:
        params["timeMax"] = time_max
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(
            "https://www.googleapis.com/calendar/v3/calendars/primary/events",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Google Calendar API request failed")
    data = response.json()
    return {
        "events": [
            {
                "id": event["id"],
                "summary": event.get("summary", "(no title)"),
                "start": event.get("start"),
                "end": event.get("end"),
                "status": event.get("status"),
                "html_link": event.get("htmlLink"),
            }
            for event in data.get("items", [])
        ]
    }


class CalendarFreeBusyRequest(BaseModel):
    time_min: str = Field(min_length=20)
    time_max: str = Field(min_length=20)
    calendars: list[str] = Field(default_factory=lambda: ["primary"])


@router.post("/integrations/calendar/freebusy")
async def calendar_freebusy(payload: CalendarFreeBusyRequest, db: AsyncSession = Depends(get_db)):
    token = await _access_token(db)
    body = {
        "timeMin": payload.time_min,
        "timeMax": payload.time_max,
        "items": [{"id": calendar_id} for calendar_id in payload.calendars],
    }
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            "https://www.googleapis.com/calendar/v3/freeBusy",
            headers={"Authorization": f"Bearer {token}"},
            json=body,
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Google Calendar availability request failed")
    data = response.json()
    calendars = data.get("calendars", {})
    busy = []
    for calendar_id, calendar_data in calendars.items():
        busy.extend(
            {
                "calendar": calendar_id,
                "start": period.get("start"),
                "end": period.get("end"),
            }
            for period in calendar_data.get("busy", [])
        )
    return {"busy": busy}
