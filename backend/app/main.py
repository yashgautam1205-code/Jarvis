"""
JARVIS AI Desktop Assistant — FastAPI Application Entry Point.
"""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Depends
from pathlib import Path
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from app.core.config import settings
from app.ai.provider import ai_provider
from app.core.database import async_session_factory, init_db, close_db
from app.core.logging import logger

from app.api.health import router as health_router
from app.api.chat import router as chat_router
from app.api.system import router as system_router
from app.api.settings import router as settings_router
from app.api.memory import router as memory_router
from app.api.tools import router as tools_router
from app.api.voice import router as voice_router
from app.api.chief_of_staff import (
    router as chief_of_staff_router,
    stripe_webhook_router,
)
from app.api.google import oauth_callback_router, router as google_router
from app.core.workflow_scheduler import workflow_scheduler
from app.core.payment_reconciliation_worker import stripe_reconciliation_worker
from app.api.browser import router as browser_router
from app.security.desktop_access import get_desktop_owner, require_desktop_client
from app.voice.wake_word import wake_word_service
from app.api.settings import SettingsUpdate, apply_runtime_setting
from app.memory.repository import SettingsRepository
from pydantic import ValidationError


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown."""
    desktop_token = settings.jarvis_desktop_token
    if desktop_token is None or len(desktop_token.get_secret_value()) < 64:
        raise RuntimeError("Electron must provide a 256-bit JARVIS_DESKTOP_TOKEN")
    logger.info(f"Starting {settings.app_name} v{settings.app_version}")
    await init_db()
    logger.info("Database initialized")
    async with async_session_factory() as db:
        stored_settings = await SettingsRepository.get_all_settings(db)
    for key, value in stored_settings.items():
        try:
            validated = SettingsUpdate(key=key, value=value)
        except ValidationError:
            logger.warning("Ignoring invalid persisted setting: %s", key)
            continue
        apply_runtime_setting(validated.key, validated.value)
    wake_word_service.start()
    workflow_scheduler.start()
    stripe_reconciliation_worker.start()
    yield
    logger.info("Shutting down...")
    await workflow_scheduler.stop()
    await stripe_reconciliation_worker.stop()
    wake_word_service.stop()
    await ai_provider.close()
    await close_db()


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Approval-ID"],
)

# Include routers
app.include_router(
    health_router,
    prefix="/api",
    tags=["Health"],
    dependencies=[Depends(require_desktop_client)],
)
protected = [Depends(get_desktop_owner)]
app.include_router(chat_router, prefix="/api", tags=["Chat"], dependencies=protected)
app.include_router(system_router, prefix="/api", tags=["System"], dependencies=protected)
app.include_router(settings_router, prefix="/api", tags=["Settings"], dependencies=protected)
app.include_router(memory_router, prefix="/api", tags=["Memory"], dependencies=protected)
app.include_router(tools_router, prefix="/api", tags=["Tools"], dependencies=protected)
app.include_router(voice_router, prefix="/api", tags=["Voice"])
app.include_router(chief_of_staff_router, prefix="/api", tags=["Chief of Staff"], dependencies=protected)
app.include_router(stripe_webhook_router, prefix="/api", tags=["Stripe webhooks"])
app.include_router(google_router, prefix="/api", tags=["Google Integrations"], dependencies=protected)
app.include_router(oauth_callback_router, prefix="/api", tags=["Google OAuth callback"])
app.include_router(browser_router, prefix="/api", tags=["Browser Automation"], dependencies=protected)


class SPAStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404 or scope.get("path", "").startswith("/api/"):
                raise
            return await super().get_response("index.html", scope)


frontend_dist = (
    Path(os.environ["JARVIS_FRONTEND_DIST"])
    if os.environ.get("JARVIS_FRONTEND_DIST")
    else Path(__file__).resolve().parents[2] / "frontend" / "dist"
)
if frontend_dist.is_dir():
    app.mount("/", SPAStaticFiles(directory=str(frontend_dist), html=True), name="frontend")
