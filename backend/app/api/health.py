"""Health check endpoint."""

from fastapi import APIRouter, Depends
from app.core.config import settings
from app.security.desktop_access import require_desktop_client

router = APIRouter()


@router.get("/health", dependencies=[Depends(require_desktop_client)])
async def health_check():
    """Return process liveness without waiting on optional local AI services."""
    return {
        "status": "online",
        "app": settings.app_name,
        "version": settings.app_version,
        "access_mode": "trusted-desktop",
    }
