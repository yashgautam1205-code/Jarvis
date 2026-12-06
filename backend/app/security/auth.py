"""Single-user local authentication with revocable server-side sessions."""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.memory.models import AuthSession, LocalUser

router = APIRouter()
SESSION_COOKIE = "jarvis_session"
SESSION_TTL = timedelta(hours=12)
APPROVAL_TTL = timedelta(minutes=15)
LOGIN_FAILURE_LIMIT = 5
LOGIN_LOCKOUT = timedelta(minutes=15)
password_hasher = PasswordHasher(type=Type.ID, time_cost=3, memory_cost=65536, parallelism=2)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=12, max_length=1024)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _allowed_origins() -> set[str]:
    port = settings.port
    origins = set(settings.cors_origin_list)
    origins.update({
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"https://127.0.0.1:{port}",
        f"https://localhost:{port}",
    })
    return origins


async def require_trusted_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin not in _allowed_origins():
        raise HTTPException(status_code=403, detail="Request origin is not allowed")


async def require_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> LocalUser:
    return await get_current_user(request, db)


async def require_websocket_user(
    websocket: WebSocket,
    db: AsyncSession = Depends(get_db),
) -> LocalUser:
    if websocket.headers.get("origin") not in _allowed_origins():
        raise WebSocketException(code=1008, reason="Request origin is not allowed")
    token = websocket.cookies.get(SESSION_COOKIE)
    if not token or len(token) > 256:
        raise WebSocketException(code=1008, reason="Authentication required")
    result = await db.execute(
        select(AuthSession).where(AuthSession.token_hash == _token_digest(token))
    )
    session = result.scalar_one_or_none()
    if (
        not session
        or session.revoked_at is not None
        or _aware(session.expires_at) <= _utcnow()
    ):
        raise WebSocketException(code=1008, reason="Session is invalid or expired")
    result = await db.execute(select(LocalUser).where(LocalUser.id == session.user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise WebSocketException(code=1008, reason="Session identity is no longer available")
    return user


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> LocalUser:
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        await require_trusted_origin(request)

    token = request.cookies.get(SESSION_COOKIE)
    if not token or len(token) > 256:
        raise HTTPException(status_code=401, detail="Authentication required")

    result = await db.execute(
        select(AuthSession).where(AuthSession.token_hash == _token_digest(token))
    )
    session = result.scalar_one_or_none()
    now = _utcnow()
    if (
        not session
        or session.revoked_at is not None
        or _aware(session.expires_at) <= now
    ):
        if session and session.revoked_at is None:
            session.revoked_at = now
            await db.commit()
        raise HTTPException(status_code=401, detail="Session is invalid or expired")

    result = await db.execute(select(LocalUser).where(LocalUser.id == session.user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Session identity is no longer available")
    return user


async def optional_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> LocalUser | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token or len(token) > 256:
        return None
    result = await db.execute(
        select(AuthSession).where(AuthSession.token_hash == _token_digest(token))
    )
    session = result.scalar_one_or_none()
    if (
        not session
        or session.revoked_at is not None
        or _aware(session.expires_at) <= _utcnow()
    ):
        return None
    result = await db.execute(select(LocalUser).where(LocalUser.id == session.user_id))
    return result.scalar_one_or_none()


async def _create_session(
    user: LocalUser,
    response: Response,
    db: AsyncSession,
    request: Request,
) -> None:
    token = secrets.token_urlsafe(48)
    expires_at = _utcnow() + SESSION_TTL
    active_sessions = await db.execute(
        select(AuthSession).where(
            AuthSession.user_id == user.id,
            AuthSession.revoked_at.is_(None),
        )
    )
    for existing in active_sessions.scalars().all():
        existing.revoked_at = _utcnow()
    db.add(AuthSession(
        token_hash=_token_digest(token),
        user_id=user.id,
        expires_at=expires_at,
    ))
    await db.commit()
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=int(SESSION_TTL.total_seconds()),
        expires=expires_at,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/",
    )


@router.get("/auth/status")
async def auth_status(
    db: AsyncSession = Depends(get_db),
    user: LocalUser | None = Depends(optional_current_user),
):
    result = await db.execute(select(LocalUser.id).limit(1))
    return {
        "setup_required": result.scalar_one_or_none() is None,
        "authenticated": user is not None,
        "username": user.username if user else None,
    }


@router.post("/auth/setup", dependencies=[Depends(require_trusted_origin)])
async def setup_local_account(
    payload: Credentials,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    existing = await db.execute(select(LocalUser.id).limit(1))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="Local account setup is already complete")

    username = payload.username.lower()
    user = LocalUser(
        id="local-user",
        username=username,
        password_hash=password_hasher.hash(payload.password),
    )
    db.add(user)
    try:
        await db.flush()
        await _create_session(user, response, db, request)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Local account setup is already complete") from exc
    return {"authenticated": True, "username": username}


@router.post("/auth/login", dependencies=[Depends(require_trusted_origin)])
async def login(
    payload: Credentials,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(LocalUser).where(LocalUser.id == "local-user"))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=409, detail="Initial local account setup is required")

    now = _utcnow()
    if user.locked_until and _aware(user.locked_until) > now:
        raise HTTPException(status_code=429, detail="Sign-in is temporarily locked; try again later")

    try:
        password_valid = password_hasher.verify(
            user.password_hash,
            payload.password,
        )
    except (VerifyMismatchError, InvalidHashError):
        password_valid = False

    if payload.username.lower() != user.username or not password_valid:
        user.failed_login_attempts += 1
        if user.failed_login_attempts >= LOGIN_FAILURE_LIMIT:
            user.failed_login_attempts = 0
            user.locked_until = now + LOGIN_LOCKOUT
        await db.commit()
        raise HTTPException(status_code=401, detail="Invalid username or password")

    user.failed_login_attempts = 0
    user.locked_until = None
    await db.flush()
    await _create_session(user, response, db, request)
    return {"authenticated": True, "username": user.username}


@router.post("/auth/logout")
async def logout(
    request: Request,
    response: Response,
    user: LocalUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        result = await db.execute(
            select(AuthSession).where(AuthSession.token_hash == _token_digest(token))
        )
        session = result.scalar_one_or_none()
        if session and session.user_id == user.id:
            session.revoked_at = _utcnow()
            await db.commit()
    response.delete_cookie(
        key=SESSION_COOKIE,
        path="/",
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
    )
    return {"authenticated": False}
