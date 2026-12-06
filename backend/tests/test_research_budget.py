import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.database import async_session_factory, init_db
from app.memory.models import ResearchOperation, ResearchRun
from app.research.budget import _warning_for_usage, estimate_credits
from app.tools.registry import tool_registry


def test_credit_estimates_follow_documented_operation_rates():
    assert estimate_credits("olostep_search", {"query": "docs"}) == 15
    assert estimate_credits("search_web", {"query": "docs", "max_pages": 4}) == 19
    assert estimate_credits("olostep_answer", {"task": "docs"}) == 20
    assert estimate_credits("olostep_crawl", {"max_pages": 7}) == 7
    assert estimate_credits("olostep_crawl", {"max_pages": 0}) is None


def test_budget_warnings_use_estimated_usage_not_a_provider_balance():
    from app.core.config import settings

    original_budget = settings.olostep_global_credit_budget
    try:
        settings.olostep_global_credit_budget = 100
        assert _warning_for_usage(49) is None
        assert "50%" in _warning_for_usage(50)
        assert "75%" in _warning_for_usage(75)
        assert "90%" in _warning_for_usage(90)
    finally:
        settings.olostep_global_credit_budget = original_budget


@pytest.mark.asyncio
async def test_global_budget_blocks_before_provider_request(monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "olostep_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", "test-budget-key")
    monkeypatch.setattr(settings, "olostep_global_credit_budget", 14)
    called = False

    async def forbidden_handler(**_parameters):
        nonlocal called
        called = True
        return {"success": True, "provider": "olostep"}

    monkeypatch.setattr(tool_registry._tools["olostep_search"], "handler", forbidden_handler)
    async with async_session_factory() as db:
        await db.execute(delete(ResearchOperation))
        await db.commit()
        result = await tool_registry.execute_tool(
            "olostep_search",
            {"query": "budget test", "limit": 4},
            db=db,
        )

    assert result["success"] is False
    assert "no provider request was sent" in result["error"]
    assert called is False


@pytest.mark.asyncio
async def test_actual_usage_reconciles_estimate_and_cache_avoids_repeat_call(monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "olostep_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", "test-cache-key")
    monkeypatch.setattr(settings, "olostep_global_credit_budget", 1000)
    monkeypatch.setattr(settings, "olostep_cache_ttl_seconds", 900)
    calls = 0

    async def fake_handler(query, limit=8):
        nonlocal calls
        calls += 1
        return {
            "success": True,
            "provider": "olostep",
            "provider_request_id": "cache-test-request",
            "credits_consumed": 23,
            "sources": [{"title": "Source", "url": "https://example.org/cache-test"}],
            "data": {"links": []},
        }

    monkeypatch.setattr(tool_registry._tools["olostep_search"], "handler", fake_handler)
    parameters = {"query": "unique cache test", "limit": 4}
    async with async_session_factory() as db:
        first = await tool_registry.execute_tool("olostep_search", parameters, db=db)
        await db.commit()
        second = await tool_registry.execute_tool("olostep_search", parameters, db=db)
        await db.commit()

    async with async_session_factory() as db:
        operation = (
            await db.execute(
                select(ResearchOperation).where(
                    ResearchOperation.provider_request_id == "cache-test-request"
                )
            )
        ).scalar_one()
        runs = (
            await db.execute(
                select(ResearchRun).where(ResearchRun.request == "unique cache test")
            )
        ).scalars().all()

    assert first["credit_usage"]["actual_credits_reported"] == 23
    assert second["cached"] is True
    assert "provider_request_id" not in second["result"]
    assert calls == 1
    assert len(runs) == 2
    assert operation.credits_consumed == 23
    assert operation.credits_reserved == 0
    assert operation.usage_status == "reported"
