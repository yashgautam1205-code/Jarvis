"""Persistence helpers for web research performed through registered tools."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.memory.models import ResearchCacheEntry, ResearchOperation, ResearchRun, ResearchSource
from app.research.contradictions import analyze_source_claims, normalize_source_url
from app.research.source_evaluator import source_metadata
from app.security.validator import validate_url

_TOOL_OPERATIONS = {
    "olostep_search": "search",
    "olostep_scrape": "scrape",
    "olostep_answer": "answer",
    "olostep_map": "map",
    "olostep_crawl": "crawl",
    "search_web": "search",
}


def research_cache_key(tool_name: str, parameters: dict[str, Any]) -> str:
    canonical = json.dumps(
        [tool_name, parameters],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def get_cached_research(
    db: AsyncSession,
    tool_name: str,
    parameters: dict[str, Any],
    *,
    owner_user_id: str = "local-user",
) -> dict[str, Any] | None:
    if settings.olostep_cache_ttl_seconds <= 0 or tool_name == "olostep_crawl":
        return None
    now = datetime.now(timezone.utc)
    await db.execute(
        delete(ResearchCacheEntry).where(ResearchCacheEntry.expires_at <= now)
    )
    entry = (
        await db.execute(
            select(ResearchCacheEntry).where(
                ResearchCacheEntry.owner_user_id == owner_user_id,
                ResearchCacheEntry.cache_key == research_cache_key(tool_name, parameters),
                ResearchCacheEntry.expires_at > now,
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        return None
    try:
        response = json.loads(entry.response_json)
    except (TypeError, json.JSONDecodeError):
        return None
    return response if isinstance(response, dict) else None


async def cache_research_result(
    db: AsyncSession,
    tool_name: str,
    parameters: dict[str, Any],
    result: dict[str, Any],
    *,
    owner_user_id: str = "local-user",
) -> None:
    if (
        settings.olostep_cache_ttl_seconds <= 0
        or tool_name == "olostep_crawl"
        or result.get("success") is not True
        or result.get("provider") != "olostep"
    ):
        return
    response_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(response_json) > 512_000:
        return
    key = research_cache_key(tool_name, parameters)
    await db.execute(
        delete(ResearchCacheEntry).where(
            ResearchCacheEntry.owner_user_id == owner_user_id,
            ResearchCacheEntry.cache_key == key,
        )
    )
    db.add(ResearchCacheEntry(
        owner_user_id=owner_user_id,
        cache_key=key,
        operation=_TOOL_OPERATIONS.get(tool_name, "search"),
        response_json=response_json,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=settings.olostep_cache_ttl_seconds),
    ))


async def record_tool_research(
    db: AsyncSession,
    tool_name: str,
    parameters: dict[str, Any],
    result: dict[str, Any],
    *,
    owner_user_id: str = "local-user",
    reserved_operation_id: str | None = None,
    cache_hit: bool = False,
) -> None:
    """Persist attributed sources and provider usage without retaining raw pages."""
    provider = result.get("provider")
    fallback = result.get("fallback")
    is_olostep_call = (
        tool_name.startswith("olostep_")
        or provider == "olostep"
        or reserved_operation_id is not None
    )
    if tool_name != "search_web" and not tool_name.startswith("olostep_"):
        return

    succeeded = result.get("success") is not False and "error" not in result
    crawl_status = result.get("crawl_status") if tool_name == "olostep_crawl" else None
    crawl_pending = crawl_status == "in_progress"
    crawl_failed = crawl_status == "failed"
    request_text = (
        parameters.get("query")
        or parameters.get("task")
        or parameters.get("url_to_scrape")
        or parameters.get("url")
        or parameters.get("start_url")
        or ""
    )
    run = ResearchRun(
        owner_user_id=owner_user_id,
        request=str(request_text)[:20_000],
        status="running" if crawl_pending else "failed" if not succeeded or crawl_failed else "completed",
        plan=json.dumps([{
            "tool": tool_name,
            "provider": provider or ("olostep" if is_olostep_call else "keyless-html"),
            "cache_hit": cache_hit,
        }]),
        failure_code=(
            result.get("error_code")
            if not succeeded
            else "provider_crawl_failed" if crawl_failed
            else None
        ),
        failure_message=(
            "The research operation did not complete successfully."
            if not succeeded or crawl_failed
            else None
        ),
        completed_at=None if crawl_pending else datetime.now(timezone.utc),
    )
    db.add(run)
    await db.flush()

    source_rows = result.get("sources")
    analysis_sources = []
    persisted_sources = []
    if isinstance(source_rows, list):
        excerpts_by_url = _excerpts_by_url(result)
        seen_urls: set[str] = set()
        for source in source_rows:
            if not isinstance(source, dict):
                continue
            url = source.get("url")
            if (
                not isinstance(url, str)
                or len(url) > 4000
                or not validate_url(url)[0]
                or normalize_source_url(url) in seen_urls
            ):
                continue
            seen_urls.add(normalize_source_url(url))
            title = source.get("title")
            published = source.get("date")
            metadata = source_metadata(url, published if isinstance(published, str) else None)
            excerpt = excerpts_by_url.get(url)
            source_record = ResearchSource(
                research_run_id=run.id,
                owner_user_id=owner_user_id,
                title=title[:1000] if isinstance(title, str) else None,
                url=url,
                source_type=source.get("source_type") or metadata["source_type"],
                content_excerpt=excerpt,
                publication_date=published[:100] if isinstance(published, str) else None,
                retrieved_at=datetime.now(timezone.utc),
                freshness=source.get("freshness") or metadata["freshness"],
                is_conflicting=source.get("is_conflicting") is True,
            )
            db.add(source_record)
            persisted_sources.append(source_record)
            analysis_sources.append({
                "url": url,
                "content_excerpt": excerpt,
                "publication_date": source_record.publication_date,
                "retrieved_at": source_record.retrieved_at.isoformat(),
            })

    contradiction_analysis = analyze_source_claims(analysis_sources)
    run.report = json.dumps(contradiction_analysis, ensure_ascii=False, separators=(",", ":"))
    result["contradiction_analysis"] = contradiction_analysis
    contradictory_urls = {
        url
        for claim in contradiction_analysis["contradictions"]
        for value in claim["values"]
        for url in value["source_urls"]
    }
    for source_record in persisted_sources:
        if source_record.url in contradictory_urls:
            source_record.is_conflicting = True

    if is_olostep_call and not cache_hit:
        operation = _TOOL_OPERATIONS.get(tool_name, "search")
        request_id = result.get("provider_request_id")
        credits = result.get("credits_consumed")
        if isinstance(fallback, dict) and provider == "keyless-html":
            request_id = fallback.get("provider_request_id")
            credits = fallback.get("credits_consumed")
        error_code = result.get("error_code")
        status_code = result.get("provider_status_code")
        if isinstance(fallback, dict) and provider == "keyless-html":
            error_code = fallback.get("olostep_reason_code")
            status_code = fallback.get("provider_status_code")
        operation_record = (
            await db.get(ResearchOperation, reserved_operation_id)
            if reserved_operation_id
            else None
        )
        actual_credits = credits if isinstance(credits, int) and not isinstance(credits, bool) else None
        if operation_record is None:
            operation_record = ResearchOperation(
                research_run_id=run.id,
                owner_user_id=owner_user_id,
                operation=operation,
            )
            db.add(operation_record)
        operation_record.research_run_id = run.id
        operation_record.owner_user_id = owner_user_id
        operation_record.operation = operation
        operation_record.provider_request_id = request_id if isinstance(request_id, str) else None
        if provider == "olostep" and succeeded:
            operation_record.status = (
                "in_progress" if crawl_pending else "failed" if crawl_failed else "completed"
            )
        else:
            operation_record.status = "uncertain" if reserved_operation_id else "failed"
        operation_record.credits_consumed = actual_credits
        if actual_credits is not None and not crawl_pending:
            operation_record.credits_reserved = 0
            operation_record.usage_status = "reported"
        elif actual_credits is not None and crawl_pending:
            operation_record.usage_status = "reported_pending_crawl"
        elif reserved_operation_id:
            operation_record.usage_status = "unknown"
        operation_record.provider_status_code = (
            status_code
            if isinstance(status_code, int) and not isinstance(status_code, bool)
            else None
        )
        operation_record.error_code = error_code if isinstance(error_code, str) else None
        operation_record.completed_at = datetime.now(timezone.utc)


def _excerpts_by_url(result: dict[str, Any]) -> dict[str, str]:
    excerpts: dict[str, str] = {}
    items = result.get("results")
    if isinstance(items, list):
        for item in items:
            if (
                isinstance(item, dict)
                and isinstance(item.get("url"), str)
                and isinstance(item.get("content"), str)
            ):
                excerpts[item["url"]] = item["content"][:2000]
    data = result.get("data")
    if isinstance(data, dict):
        content = data.get("markdown_content") or data.get("text_content")
        sources = result.get("sources")
        if isinstance(content, str) and isinstance(sources, list) and len(sources) == 1:
            url = sources[0].get("url") if isinstance(sources[0], dict) else None
            if isinstance(url, str):
                excerpts[url] = content[:2000]
    return excerpts
