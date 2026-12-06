"""Read-only Olostep tools exposed through the existing JARVIS registry."""

from datetime import datetime, timezone
from typing import Any

from app.research.source_evaluator import source_metadata
from app.security.validator import validate_url
from app.services.olostep import OlostepClient, OlostepError, OlostepResponse


def _public_result(response: OlostepResponse, sources: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "provider": "olostep",
        "provider_request_id": response.request_id,
        "credits_consumed": response.credits_consumed,
        "data": response.data.get("result", response.data),
        "sources": sources,
        "external_content_is_untrusted": True,
    }


def _validated_sources(urls: list[str], title: str = "Olostep source") -> list[dict[str, str]]:
    sources = []
    seen = set()
    for url in urls:
        if isinstance(url, str) and validate_url(url)[0] and url not in seen:
            sources.append({
                "title": title,
                "url": url,
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
                **source_metadata(url),
            })
            seen.add(url)
    return sources


def _error_result(error: OlostepError) -> dict[str, Any]:
    return {
        "success": False,
        "error": str(error),
        "error_code": error.code,
        **({"provider_request_id": error.request_id} if error.request_id else {}),
        **({"credits_consumed": error.credits_consumed} if error.credits_consumed is not None else {}),
        **({"provider_status_code": error.status_code} if error.status_code is not None else {}),
        **({"retry_after": error.retry_after} if error.retry_after else {}),
    }


async def olostep_search(query: str, limit: int = 8) -> dict[str, Any]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 8:
        return {"success": False, "error": "Olostep tool search limit must be between 1 and 8."}
    try:
        response = await OlostepClient().search(query, limit=limit)
    except OlostepError as exc:
        return _error_result(exc)
    links = response.data.get("result", {}).get("links", [])
    sources = _validated_sources(
        [link["url"] for link in links if isinstance(link, dict) and isinstance(link.get("url"), str)]
    )
    return {"success": True, **_public_result(response, sources)}


async def olostep_scrape(
    url_to_scrape: str,
    formats: list[str] | None = None,
) -> dict[str, Any]:
    try:
        response = await OlostepClient().scrape(url_to_scrape, formats=formats)
    except OlostepError as exc:
        return _error_result(exc)
    metadata = response.data.get("result", {}).get("page_metadata", {})
    title = metadata.get("title") if isinstance(metadata, dict) else None
    sources = _validated_sources([url_to_scrape], title if isinstance(title, str) else url_to_scrape)
    return {"success": True, **_public_result(response, sources)}


async def olostep_answer(task: str, json_format: dict[str, Any] | str | None = None) -> dict[str, Any]:
    try:
        response = await OlostepClient().answer(task, json_format=json_format)
    except OlostepError as exc:
        return _error_result(exc)
    provider_sources = response.data.get("result", {}).get("sources", [])
    sources = _validated_sources(provider_sources) if isinstance(provider_sources, list) else []
    return {"success": True, **_public_result(response, sources)}


async def olostep_map(
    url: str,
    search_query: str | None = None,
    top_n: int = 100,
) -> dict[str, Any]:
    try:
        response = await OlostepClient().map(url, search_query=search_query, top_n=top_n)
    except OlostepError as exc:
        return _error_result(exc)
    urls = response.data.get("urls", [])
    sources = _validated_sources(urls) if isinstance(urls, list) else []
    return {"success": True, **_public_result(response, sources)}


async def olostep_crawl(
    start_url: str,
    max_pages: int = 10,
    max_depth: int | None = 2,
    search_query: str | None = None,
) -> dict[str, Any]:
    try:
        response = await OlostepClient().crawl(
            start_url,
            max_pages=max_pages,
            max_depth=max_depth,
            search_query=search_query,
        )
    except OlostepError as exc:
        return _error_result(exc)
    return {
        "success": True,
        **_public_result(response, _validated_sources([start_url])),
        "crawl_status": response.data["status"],
    }
