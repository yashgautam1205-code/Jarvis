"""Test fixtures for backend tests."""

import os

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.core.database import init_db
from app.core.database import async_session_factory
from app.memory.models import LocalUser
from sqlalchemy import select

TEST_USERNAME = "test-user"
TEST_PASSWORD = "JARVIS-test-password-2026!"
TEST_ORIGIN = "http://localhost:3000"


@pytest_asyncio.fixture(autouse=True)
async def initialize_test_database():
    """Initialize SQLite schema for every test, including direct ASGI requests."""
    await init_db()
    yield


@pytest_asyncio.fixture
async def client():
    """Create test client."""
    await init_db()
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://localhost",
        headers={"Origin": TEST_ORIGIN},
    ) as ac:
        status = await ac.get("/api/auth/status")
        if status.json()["setup_required"]:
            authenticated = await ac.post(
                "/api/auth/setup",
                json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
            )
        else:
            authenticated = await ac.post(
                "/api/auth/login",
                json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
            )
        if authenticated.status_code not in {200}:
            async with async_session_factory() as db:
                result = await db.execute(select(LocalUser).where(LocalUser.id == "local-user"))
                user = result.scalar_one_or_none()
                if user:
                    user.username = TEST_USERNAME
                    from app.security.auth import password_hasher
                    user.password_hash = password_hasher.hash(TEST_PASSWORD)
                    user.failed_login_attempts = 0
                    user.locked_until = None
                    await db.commit()
            authenticated = await ac.post(
                "/api/auth/login",
                json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
            )
        assert authenticated.status_code == 200
        yield ac


@pytest_asyncio.fixture
async def anonymous_client():
    await init_db()
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://localhost",
        headers={"Origin": TEST_ORIGIN},
    ) as ac:
        yield ac

