"""Test fixtures for backend tests."""

import os
import socket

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


def _explicit_live_provider_opt_in(request, provider: str | None = None) -> bool:
    marker = request.node.get_closest_marker("live_provider")
    if marker is None:
        return False
    marked_provider = marker.kwargs.get("provider")
    if provider is not None and marked_provider != provider:
        return False
    opt_in_variable = {
        "olostep": "JARVIS_RUN_OLOSTEP_INTEGRATION",
        "stripe": "JARVIS_RUN_STRIPE_INTEGRATION",
    }.get(marked_provider)
    return bool(opt_in_variable and os.environ.get(opt_in_variable) == "1")


@pytest.fixture(autouse=True)
def isolate_olostep_configuration(monkeypatch, request):
    if _explicit_live_provider_opt_in(request, "olostep"):
        return
    from app.core.config import settings
    monkeypatch.setattr(settings, "olostep_enabled", False)
    monkeypatch.setattr(settings, "olostep_api_key", None)


@pytest.fixture(autouse=True)
def block_external_network(monkeypatch, request):
    """Prevent ordinary tests from opening sockets to non-local hosts."""
    if _explicit_live_provider_opt_in(request):
        return
    original_getaddrinfo = socket.getaddrinfo
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_sendto = socket.socket.sendto
    local_hosts = {"localhost", "127.0.0.1", "::1"}

    def guarded_getaddrinfo(host, *args, **kwargs):
        normalized_host = host.decode() if isinstance(host, bytes) else str(host)
        if normalized_host.lower() not in local_hosts:
            raise AssertionError("External network access is disabled during tests")
        return original_getaddrinfo(host, *args, **kwargs)

    def is_local_address(address):
        host = address[0] if isinstance(address, tuple) and address else address
        normalized_host = host.decode() if isinstance(host, bytes) else str(host)
        return normalized_host.lower() in local_hosts

    def guarded_connect(sock, address):
        if not is_local_address(address):
            raise AssertionError("External network access is disabled during tests")
        return original_connect(sock, address)

    def guarded_connect_ex(sock, address):
        if not is_local_address(address):
            raise AssertionError("External network access is disabled during tests")
        return original_connect_ex(sock, address)

    def guarded_sendto(sock, data, *args):
        address = args[-1] if args else None
        if not is_local_address(address):
            raise AssertionError("External network access is disabled during tests")
        return original_sendto(sock, data, *args)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", guarded_sendto)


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

