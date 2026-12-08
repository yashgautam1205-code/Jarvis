"""Authentication for the trusted, local Electron desktop client."""

import secrets

from fastapi import Depends, HTTPException, Request, WebSocket, WebSocketException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.memory.models import LocalUser

DESKTOP_TOKEN_HEADER = "X-Jarvis-Desktop-Token"
LOCAL_OWNER_ID = "local-user"
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _configured_token() -> str | None:
    if settings.jarvis_desktop_token is None:
        return None
    return settings.jarvis_desktop_token.get_secret_value()


def _token_is_valid(candidate: str | None) -> bool:
    expected = _configured_token()
    return bool(
        expected
        and len(expected) >= 64
        and candidate
        and secrets.compare_digest(candidate, expected)
    )


def _allowed_origins() -> set[str]:
    backend_port = settings.port
    return {
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        f"http://localhost:{backend_port}",
        f"http://127.0.0.1:{backend_port}",
    }


async def require_trusted_origin(request: Request, *, required: bool = False) -> None:
    origin = request.headers.get("origin")
    if origin is None and not required:
        return
    if origin not in _allowed_origins():
        raise HTTPException(status_code=403, detail="Request origin is not allowed")


async def require_desktop_client(request: Request) -> None:
    expected = _configured_token()
    if not expected or len(expected) < 64:
        raise HTTPException(
            status_code=503,
            detail="The Electron desktop access credential is not configured",
        )
    if not _token_is_valid(request.headers.get(DESKTOP_TOKEN_HEADER)):
        raise HTTPException(status_code=401, detail="Trusted JARVIS desktop client required")
    await require_trusted_origin(
        request,
        required=request.method not in _SAFE_METHODS,
    )


async def get_desktop_owner(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> LocalUser:
    await require_desktop_client(request)
    result = await db.execute(
        select(LocalUser).where(LocalUser.id == LOCAL_OWNER_ID)
    )
    owner = result.scalar_one_or_none()
    if owner is None:
        raise HTTPException(status_code=503, detail="The local owner identity is not initialized")
    return owner


async def require_desktop_websocket(
    websocket: WebSocket,
    db: AsyncSession = Depends(get_db),
) -> LocalUser:
    if websocket.headers.get("origin") not in _allowed_origins():
        raise WebSocketException(code=1008, reason="Request origin is not allowed")
    if not _token_is_valid(websocket.headers.get(DESKTOP_TOKEN_HEADER)):
        raise WebSocketException(code=1008, reason="Trusted JARVIS desktop client required")
    result = await db.execute(
        select(LocalUser).where(LocalUser.id == LOCAL_OWNER_ID)
    )
    owner = result.scalar_one_or_none()
    if owner is None:
        raise WebSocketException(code=1011, reason="The local owner identity is not initialized")
    return owner
