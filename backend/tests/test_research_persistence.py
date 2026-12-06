"""Persistence checks for owner-scoped research records."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.database import async_session_factory, init_db
from app.research.repository import get_cached_research, research_cache_key
from app.memory.models import (
    ResearchCacheEntry,
    ResearchOperation,
    ResearchRun,
    ResearchSource,
)
from app.tools.registry import tool_registry


@pytest.mark.asyncio
async def test_research_records_persist_usage_and_are_owner_scoped():
    await init_db()
    async with async_session_factory() as db:
        run = ResearchRun(
            owner_user_id="owner-a",
            request="Research public documentation",
            status="completed",
            plan=json.dumps([{"operation": "search"}]),
            report="A cited summary",
        )
        db.add(run)
        await db.flush()
        db.add_all([
            ResearchSource(
                research_run_id=run.id,
                owner_user_id="owner-a",
                title="Official docs",
                url="https://example.org/docs",
                content_excerpt="Relevant documented detail",
                confidence=0.9,
                freshness="current",
            ),
            ResearchOperation(
                research_run_id=run.id,
                owner_user_id="owner-a",
                operation="search",
                provider_request_id="search_123",
                status="completed",
                credits_consumed=12,
                provider_status_code=200,
            ),
        ])
        db.add_all([
            ResearchRun(owner_user_id="owner-b", request="Separate request"),
        ])
        await db.commit()
        run_id = run.id

    async with async_session_factory() as db:
        owner_runs = (
            await db.execute(select(ResearchRun).where(ResearchRun.owner_user_id == "owner-a"))
        ).scalars().all()
        sources = (
            await db.execute(select(ResearchSource).where(ResearchSource.owner_user_id == "owner-a"))
        ).scalars().all()
        operations = (
            await db.execute(select(ResearchOperation).where(ResearchOperation.owner_user_id == "owner-a"))
        ).scalars().all()
        foreign_sources = (
            await db.execute(select(ResearchSource).where(ResearchSource.owner_user_id == "owner-b"))
        ).scalars().all()

    assert len(owner_runs) == 1
    assert owner_runs[0].id == run_id
    assert sources[0].url == "https://example.org/docs"
    assert operations[0].provider_request_id == "search_123"
    assert operations[0].credits_consumed == 12
    assert foreign_sources == []


@pytest.mark.asyncio
async def test_research_cache_is_owner_isolated_and_expiring():
    await init_db()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=15)
    async with async_session_factory() as db:
        db.add_all([
            ResearchCacheEntry(
                owner_user_id="owner-a",
                cache_key="same-query-hash",
                operation="search",
                response_json='{"sources":[]}',
                expires_at=expires_at,
            ),
            ResearchCacheEntry(
                owner_user_id="owner-b",
                cache_key="same-query-hash",
                operation="search",
                response_json='{"sources":[]}',
                expires_at=expires_at,
            ),
        ])
        await db.commit()

    async with async_session_factory() as db:
        owner_a_entries = (
            await db.execute(
                select(ResearchCacheEntry).where(
                    ResearchCacheEntry.owner_user_id == "owner-a",
                    ResearchCacheEntry.cache_key == "same-query-hash",
                )
            )
        ).scalars().all()
    assert len(owner_a_entries) == 1


@pytest.mark.asyncio
async def test_cached_result_lookup_enforces_owner_and_expiry():
    await init_db()
    parameters = {"query": "cache isolation"}
    cache_key = research_cache_key("olostep_search", parameters)
    now = datetime.now(timezone.utc)
    async with async_session_factory() as db:
        db.add_all([
            ResearchCacheEntry(
                owner_user_id="owner-a",
                cache_key=cache_key,
                operation="search",
                response_json='{"provider":"olostep"}',
                expires_at=now + timedelta(minutes=5),
            ),
            ResearchCacheEntry(
                owner_user_id="owner-b",
                cache_key=cache_key,
                operation="search",
                response_json='{"provider":"other-owner"}',
                expires_at=now + timedelta(minutes=5),
            ),
            ResearchCacheEntry(
                owner_user_id="owner-a",
                cache_key=research_cache_key("olostep_search", {"query": "expired"}),
                operation="search",
                response_json='{"provider":"olostep"}',
                expires_at=now - timedelta(seconds=1),
            ),
        ])
        await db.commit()
        owner_result = await get_cached_research(
            db, "olostep_search", parameters, owner_user_id="owner-a"
        )
        foreign_result = await get_cached_research(
            db, "olostep_search", parameters, owner_user_id="owner-c"
        )
        expired_result = await get_cached_research(
            db,
            "olostep_search",
            {"query": "expired"},
            owner_user_id="owner-a",
        )

    assert owner_result == {"provider": "olostep"}
    assert foreign_result is None
    assert expired_result is None


@pytest.mark.asyncio
async def test_registered_research_tool_records_sources_and_actual_usage(monkeypatch):
    async def fake_search(query, limit=8):
        return {
            "success": True,
            "provider": "olostep",
            "provider_request_id": "search_actual_credits",
            "credits_consumed": 21,
            "sources": [{"title": "Official source", "url": "https://example.org/official"}],
            "data": {"links": []},
        }

    monkeypatch.setattr(tool_registry._tools["olostep_search"], "handler", fake_search)
    async with async_session_factory() as db:
        result = await tool_registry.execute_tool(
            "olostep_search",
            {"query": "public docs", "limit": 4},
            db=db,
        )
        await db.commit()

    assert result["success"] is True
    async with async_session_factory() as db:
        runs = (
            await db.execute(select(ResearchRun).where(ResearchRun.owner_user_id == "local-user"))
        ).scalars().all()
        operations = (
            await db.execute(
                select(ResearchOperation).where(
                    ResearchOperation.provider_request_id == "search_actual_credits"
                )
            )
        ).scalars().all()
        sources = (
            await db.execute(
                select(ResearchSource).where(ResearchSource.research_run_id == runs[-1].id)
            )
        ).scalars().all()

    assert runs[-1].status == "completed"
    assert operations[0].credits_consumed == 21
    assert sources[0].url == "https://example.org/official"


def test_billable_research_tools_do_not_replay_after_uncertain_workflow_outcome(monkeypatch):
    from app.core.config import settings
    from app.core.workflow_engine import NO_APPROVAL_TOOLS, _safe_to_retry_tool

    monkeypatch.setattr(settings, "olostep_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", "test-only-key")

    assert _safe_to_retry_tool("search_web") is False
    assert _safe_to_retry_tool("olostep_search") is False
    assert {"olostep_search", "olostep_scrape"} <= NO_APPROVAL_TOOLS
