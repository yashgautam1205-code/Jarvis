"""Mocked contract tests for the documented Olostep HTTP API."""

import socket

import httpx
import pytest
import json

from app.services.olostep import (
    API_BASE_URL,
    OlostepClient,
    OlostepConfigurationError,
    OlostepError,
)


def test_ordinary_tests_block_external_tcp_and_udp_sockets():
    with socket.socket() as tcp_socket:
        with pytest.raises(AssertionError, match="External network access is disabled"):
            tcp_socket.connect(("203.0.113.10", 443))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp_socket:
        with pytest.raises(AssertionError, match="External network access is disabled"):
            udp_socket.sendto(b"blocked", ("203.0.113.10", 53))


async def _allow_public_url(_url):
    return True, "OK"


@pytest.mark.asyncio
async def test_search_uses_documented_schema_and_preserves_provider_usage(httpx_mock):
    httpx_mock.add_response(
        url=f"{API_BASE_URL}/searches",
        json={
            "id": "search_test123",
            "credits_consumed": 17,
            "result": {"links": [{"url": "https://example.org", "title": "Example"}]},
        },
    )
    client = OlostepClient("secret-test-key", enabled=True)

    result = await client.search(
        "official documentation",
        limit=5,
        include_domains=["example.org"],
        scrape_options={"formats": ["markdown"], "timeout": 12},
    )

    request = httpx_mock.get_request()
    assert request.headers["Authorization"] == "Bearer secret-test-key"
    assert json.loads(request.read()) == {
        "query": "official documentation",
        "limit": 5,
        "include_domains": ["example.org"],
        "scrape_options": {"formats": ["markdown"], "timeout": 12},
    }
    assert result.request_id == "search_test123"
    assert result.credits_consumed == 17


@pytest.mark.asyncio
async def test_scrape_and_answer_use_documented_payloads(httpx_mock, monkeypatch):
    monkeypatch.setattr("app.services.olostep._validate_public_page_url", _allow_public_url)
    httpx_mock.add_response(
        url=f"{API_BASE_URL}/scrapes",
        json={"id": "scrape_123", "result": {"markdown_content": "# Example"}},
    )
    httpx_mock.add_response(
        url=f"{API_BASE_URL}/answers",
        json={
            "id": "answer_123",
            "result": {"json_content": '{"value":"verified"}', "sources": ["https://example.org"]},
        },
    )
    client = OlostepClient("test-key", enabled=True)

    scraped = await client.scrape("https://example.org", formats=["markdown"])
    answered = await client.answer(
        "What is documented?",
        json_format={"value": ""},
    )

    assert scraped.request_id == "scrape_123"
    assert json.loads(httpx_mock.get_requests()[0].read()) == {
        "url_to_scrape": "https://example.org",
        "formats": ["markdown"],
    }
    assert answered.request_id == "answer_123"
    assert json.loads(httpx_mock.get_requests()[1].read()) == {
        "task": "What is documented?",
        "json_format": {"value": ""},
    }


@pytest.mark.asyncio
async def test_map_and_crawl_are_bounded_and_use_documented_schemas(httpx_mock, monkeypatch):
    monkeypatch.setattr("app.services.olostep._validate_public_page_url", _allow_public_url)
    httpx_mock.add_response(
        url=f"{API_BASE_URL}/maps",
        json={"id": "map_123", "urls_count": 1, "urls": ["https://example.org/about"]},
    )
    httpx_mock.add_response(
        url=f"{API_BASE_URL}/crawls",
        json={"id": "crawl_123", "status": "in_progress", "pages_count": 0},
    )
    client = OlostepClient("test-key", enabled=True)

    mapped = await client.map("https://example.org")
    crawled = await client.crawl(
        "https://example.org",
        max_pages=4,
        max_depth=2,
    )

    assert mapped.request_id == "map_123"
    assert json.loads(httpx_mock.get_requests()[0].read()) == {
        "url": "https://example.org",
        "top_n": 100,
    }
    assert crawled.request_id == "crawl_123"
    assert json.loads(httpx_mock.get_requests()[1].read()) == {
        "start_url": "https://example.org",
        "max_pages": 4,
        "include_external": False,
        "follow_robots_txt": True,
        "max_depth": 2,
    }


@pytest.mark.asyncio
async def test_disabled_and_missing_credentials_fail_clearly(monkeypatch, httpx_mock):
    from app.core.config import settings

    monkeypatch.setattr(settings, "olostep_api_key", None)
    monkeypatch.setattr(settings, "olostep_enabled", True)
    with pytest.raises(OlostepConfigurationError, match="disabled"):
        await OlostepClient("test-key", enabled=False).search("query")
    with pytest.raises(OlostepConfigurationError, match="OLOSTEP_API_KEY"):
        await OlostepClient(None, enabled=True).search("query")
    with pytest.raises(OlostepConfigurationError, match="OLOSTEP_API_KEY"):
        await OlostepClient("your-olostep-api-key", enabled=True).search("query")
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_invalid_credentials_and_rate_limit_are_structured(httpx_mock):
    httpx_mock.add_response(
        url=f"{API_BASE_URL}/searches",
        status_code=401,
        json={"error": {"code": "invalid_api_key", "message": "Do not expose"}},
    )
    httpx_mock.add_response(
        url=f"{API_BASE_URL}/searches",
        status_code=429,
        headers={"Retry-After": "3"},
        json={"error": {"code": "rate_limited", "message": "Slow down"}},
    )
    client = OlostepClient("test-key", enabled=True)

    with pytest.raises(OlostepError) as unauthorized:
        await client.search("query")
    with pytest.raises(OlostepError) as limited:
        await client.search("query")

    assert unauthorized.value.status_code == 401
    assert unauthorized.value.code == "invalid_api_key"
    assert "Do not expose" not in str(unauthorized.value)
    assert limited.value.status_code == 429
    assert limited.value.retry_after == "3"
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_timeout_and_malformed_response_are_explicit(httpx_mock):
    httpx_mock.add_exception(httpx.ReadTimeout("upstream timeout"))
    httpx_mock.add_response(
        url=f"{API_BASE_URL}/searches",
        json={"id": "search_bad", "result": {"links": "not-a-list"}},
    )
    client = OlostepClient("test-key", enabled=True, timeout_seconds=1)

    with pytest.raises(OlostepError) as timeout:
        await client.search("query")
    with pytest.raises(OlostepError) as malformed:
        await client.search("query")

    assert timeout.value.code == "timeout"
    assert timeout.value.retryable is False
    assert malformed.value.code == "malformed_response"


@pytest.mark.asyncio
async def test_unsafe_target_url_is_rejected_before_provider_request(monkeypatch):
    async def reject_private_url(_url):
        return False, "The page host is not a verified public address."

    monkeypatch.setattr("app.services.olostep._validate_public_page_url", reject_private_url)
    client = OlostepClient("test-key", enabled=True)

    with pytest.raises(OlostepError) as rejected:
        await client.scrape("https://127.0.0.1/admin")

    assert rejected.value.code == "unsafe_url"
