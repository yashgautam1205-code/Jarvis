"""Web tools — URL opening, live search, and bounded public-page extraction."""

import asyncio
import webbrowser
from html.parser import HTMLParser
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlsplit

import httpx

from app.core.config import settings
from app.core.logging import get_logger
from app.research.source_evaluator import source_metadata
from app.security.public_network import (
    PublicOnlyHTTPTransport,
    resolve_public_addresses_async,
)
from app.security.validator import validate_url

logger = get_logger("tools.web")
MAX_PAGE_BYTES = 1_000_000
MAX_PAGE_TEXT = 5_000
MAX_PAGE_REDIRECTS = 4
MAX_PAGES_PER_SEARCH = 4


class _SearchResultHTML(HTMLParser):
    """Collect result links from server-rendered search pages."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._anchor: dict[str, str] | None = None
        self._anchor_text: list[str] = []
        self._in_heading = False

    def handle_starttag(self, tag: str, attrs):
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        if tag == "h3":
            self._in_heading = True
        if tag == "a" and ({"result__a", "result-link"} & classes or self._in_heading):
            href = attributes.get("href", "")
            if href:
                self._anchor = {"url": href}
                self._anchor_text = []

    def handle_endtag(self, tag: str):
        if tag == "a" and self._anchor:
            title = " ".join(" ".join(self._anchor_text).split())
            if title:
                self.results.append({**self._anchor, "title": title[:500]})
            self._anchor = None
            self._anchor_text = []
        if tag == "h3":
            self._in_heading = False

    def handle_data(self, data: str):
        if self._anchor:
            self._anchor_text.append(data)


class _ReadableHTML(HTMLParser):
    """Extract visible text and a page title without executing page content."""

    _SKIPPED_TAGS = {"script", "style", "noscript", "svg", "nav", "header", "footer", "aside", "form"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, _attrs):
        if tag in self._SKIPPED_TAGS:
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag in {"p", "br", "div", "li", "h1", "h2", "h3", "tr"}:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str):
        if tag in self._SKIPPED_TAGS and self._skip_depth:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in {"p", "div", "li", "h1", "h2", "h3", "tr"}:
            self.text_parts.append("\n")

    def handle_data(self, data: str):
        if self._in_title:
            self.title_parts.append(data)
        if not self._skip_depth:
            self.text_parts.append(data)

    def extract(self) -> tuple[str, str]:
        title = " ".join(" ".join(self.title_parts).split())[:500]
        content = " ".join(" ".join(self.text_parts).split())[:MAX_PAGE_TEXT]
        return title, content


async def _validate_public_page_url(url: str) -> tuple[bool, str]:
    is_valid, reason = validate_url(url)
    if not is_valid:
        return False, reason
    parsed = urlsplit(url)
    if parsed.port not in (None, 80, 443):
        return False, "Only standard HTTP and HTTPS ports are allowed."
    try:
        public_addresses = await resolve_public_addresses_async(
            parsed.hostname or "",
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )
    except TimeoutError:
        return False, "Public host validation timed out."
    if not public_addresses:
        return False, "The page host is not a verified public address."
    return True, "OK"


async def _guard_public_request(route) -> None:
    valid, _reason = await _validate_public_page_url(route.request.url)
    if valid:
        await route.continue_()
    else:
        await route.abort("blockedbyclient")


def _public_http_transport() -> httpx.AsyncBaseTransport:
    return PublicOnlyHTTPTransport()


async def _fetch_readable_page(client: httpx.AsyncClient, url: str) -> dict[str, Any]:
    current_url = url
    for redirect_index in range(MAX_PAGE_REDIRECTS + 1):
        is_public, reason = await _validate_public_page_url(current_url)
        if not is_public:
            return {"fetch_error": reason}
        try:
            async with client.stream("GET", current_url, headers={"Accept": "text/html, application/xhtml+xml, text/plain"}) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        return {"fetch_error": "The page returned a redirect without a destination."}
                    if redirect_index >= MAX_PAGE_REDIRECTS:
                        return {"fetch_error": "The page exceeded the redirect limit."}
                    current_url = urljoin(current_url, location)
                    continue
                if response.status_code == 429:
                    return {"fetch_error": "The page rate-limited this request (HTTP 429)."}
                if response.status_code >= 400:
                    return {"fetch_error": f"The page returned HTTP {response.status_code}."}
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type not in {"text/html", "application/xhtml+xml", "text/plain"}:
                    return {"fetch_error": f"Unsupported page content type: {content_type or 'unknown'}."}
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_PAGE_BYTES:
                        return {"fetch_error": "The page exceeded the 1 MB extraction limit."}
        except httpx.TimeoutException:
            return {"fetch_error": "The page request timed out."}
        except httpx.HTTPError:
            logger.info("A public search result page could not be fetched.")
            return {"fetch_error": "The page could not be reached."}

        encoding = response.encoding or "utf-8"
        text = bytes(body).decode(encoding, errors="replace")
        if content_type == "text/plain":
            return {"content": " ".join(text.split())[:MAX_PAGE_TEXT], "fetched_url": current_url}
        parser = _ReadableHTML()
        try:
            parser.feed(text)
        except Exception:
            logger.info("A fetched HTML page could not be parsed.")
            return {"fetch_error": "The page content could not be extracted."}
        title, content = parser.extract()
        if not content:
            return {"fetch_error": "The page contained no readable text."}
        return {
            "content": content,
            "fetched_url": current_url,
            **({"page_title": title} if title else {}),
        }
    return {"fetch_error": "The page exceeded the redirect limit."}


def open_url(url: str) -> dict:
    """Open a URL in the default browser."""
    is_valid, reason = validate_url(url)
    if not is_valid:
        return {"error": reason}

    try:
        opened = webbrowser.open(url)
        if not opened:
            return {"error": "The default browser did not confirm opening the URL."}
        logger.info("Opened a validated URL in the default browser.")
        return {"opened": True, "url": url}
    except Exception as e:
        return {"error": str(e)}


async def search_web(query: str, max_pages: int = MAX_PAGES_PER_SEARCH) -> dict[str, Any]:
    """Prefer configured Olostep research, retaining keyless search as fallback."""
    cleaned_query = query.strip() if isinstance(query, str) else ""
    if not cleaned_query:
        return {"success": False, "error": "Search query cannot be empty."}
    if len(cleaned_query) > 500:
        return {"success": False, "error": "Search query cannot exceed 500 characters."}
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= MAX_PAGES_PER_SEARCH:
        return {
            "success": False,
            "error": f"Search page limit must be between 1 and {MAX_PAGES_PER_SEARCH}.",
        }

    from app.services.olostep import OlostepClient, OlostepError

    client = OlostepClient()
    fallback_reason = None
    fallback_details: dict[str, Any] = {}
    if client.configured:
        try:
            response = await client.search(
                cleaned_query,
                limit=max_pages,
                scrape_options={"formats": ["markdown"], "timeout": 25},
            )
            result = _olostep_search_result(response, cleaned_query)
            if result["success"]:
                return result
            fallback_reason = "no_results"
            fallback_details = {
                "provider_request_id": response.request_id,
                "credits_consumed": response.credits_consumed,
            }
        except OlostepError as exc:
            fallback_reason = exc.code
            fallback_details = {
                **({"provider_request_id": exc.request_id} if exc.request_id else {}),
                **({"credits_consumed": exc.credits_consumed} if exc.credits_consumed is not None else {}),
                **({"provider_status_code": exc.status_code} if exc.status_code is not None else {}),
                **({"retry_after": exc.retry_after} if exc.retry_after else {}),
            }
            logger.warning("Olostep search failed; using keyless fallback (code=%s).", exc.code)
    elif settings.olostep_enabled:
        fallback_reason = "missing_credentials"
    else:
        fallback_reason = "disabled"

    result = await _search_web_keyless(cleaned_query, max_pages=max_pages)
    result["fallback"] = {
        "provider": "keyless-html",
        "reason": "The configured primary search was not used or did not return results.",
        "olostep_reason_code": fallback_reason,
        **fallback_details,
    }
    return result


def _olostep_search_result(response, query: str) -> dict[str, Any]:
    """Convert provider links to the existing search_web response shape."""
    provider_result = response.data["result"]
    links = provider_result.get("links")
    if not isinstance(links, list):
        return {
            "success": False,
            "provider": "olostep",
            "provider_request_id": response.request_id,
            "credits_consumed": response.credits_consumed,
            "query": query,
            "results": [],
            "sources": [],
            "page_extraction_count": 0,
        }

    results: list[dict[str, Any]] = []
    sources: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for link in links:
        url = link.get("url")
        if not isinstance(url, str) or not validate_url(url)[0] or url in seen_urls:
            continue
        title = link.get("title") if isinstance(link.get("title"), str) else ""
        description = link.get("description") if isinstance(link.get("description"), str) else ""
        content = link.get("markdown_content")
        item = {
            "title": title[:500] or url,
            "url": url,
            "snippet": description[:1000],
        }
        if isinstance(content, str) and content.strip():
            item["content"] = content.strip()[:MAX_PAGE_TEXT]
        results.append(item)
        sources.append({
            "title": item["title"],
            "url": url,
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            **source_metadata(url),
        })
        seen_urls.add(url)

    return {
        "success": bool(results),
        "provider": "olostep",
        "provider_request_id": response.request_id,
        "credits_consumed": response.credits_consumed,
        "query": query,
        "results": results,
        "sources": sources,
        "page_extraction_count": len(results),
        "page_extraction_count": len(results),
        "external_content_is_untrusted": True,
        **({} if results else {"error": "Olostep returned no valid web results."}),
    }


async def _search_web_keyless(
    query: str,
    *,
    max_pages: int = MAX_PAGES_PER_SEARCH,
) -> dict[str, Any]:
    """Fetch a keyless HTML search page and extract bounded, verifiable results."""
    cleaned_query = query.strip()
    if not cleaned_query:
        return {"success": False, "error": "Search query cannot be empty."}
    if len(cleaned_query) > 500:
        return {"success": False, "error": "Search query cannot exceed 500 characters."}

    configured_url = settings.search_engine_url.strip()
    search_url = (
        configured_url.replace("{query}", quote_plus(cleaned_query))
        if "{query}" in configured_url
        else f"{configured_url}{'&' if '?' in configured_url else '?'}q={quote_plus(cleaned_query)}"
    )
    is_valid, reason = validate_url(search_url)
    if not is_valid:
        logger.warning("Configured search-engine URL was rejected: %s", reason)
        return {"success": False, "error": "The configured search-engine URL is invalid."}

    try:
        timeout = httpx.Timeout(settings.search_timeout_seconds, connect=min(settings.search_timeout_seconds, 4.0))
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=_public_http_transport(),
        ) as client:
            public_search_url, validation_error = await _validate_public_page_url(search_url)
            if not public_search_url:
                return {"success": False, "error": f"Search engine is unavailable: {validation_error}"}
            async with client.stream(
                "GET",
                search_url,
                headers={"Accept": "text/html, application/xhtml+xml"},
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    return {"success": False, "error": "The search engine redirected the request; open it in a browser instead."}
                if response.status_code >= 400:
                    return {"success": False, "error": f"The search engine returned HTTP {response.status_code}."}
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type not in {"text/html", "application/xhtml+xml"}:
                    return {"success": False, "error": "The search engine did not return an HTML results page."}
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_PAGE_BYTES:
                        return {"success": False, "error": "The search results exceeded the 1 MB extraction limit."}
                page_encoding = response.encoding or "utf-8"
                html = bytes(body).decode(page_encoding, errors="replace")
    except httpx.TimeoutException:
        logger.warning("Configured keyless search engine timed out.")
        return {"success": False, "error": "The search engine timed out. Please try again."}
    except httpx.HTTPError as exc:
        logger.info("Configured keyless search could not be reached: %s", type(exc).__name__)
        return {"success": False, "error": "The search engine could not be reached. Open the search URL in a browser or try again."}

    parser = _SearchResultHTML()
    try:
        parser.feed(html)
    except Exception as exc:
        logger.info("Search-result HTML extraction failed: %s", type(exc).__name__)
        return {"success": False, "error": "The search results could not be extracted; the search site may have changed."}

    engine_host = (urlsplit(search_url).hostname or "").lower()
    results: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for item in parser.results:
        url = urljoin(search_url, item["url"])
        parsed = urlsplit(url)
        if parsed.hostname and parsed.hostname.lower().endswith("duckduckgo.com"):
            redirect_target = parse_qs(parsed.query).get("uddg", [])
            if redirect_target:
                url = unquote(redirect_target[0])
                parsed = urlsplit(url)
        if (
            not validate_url(url)[0]
            or not parsed.hostname
            or parsed.hostname.lower() == engine_host
            or url in seen_urls
        ):
            continue
        results.append({"title": item["title"][:500], "url": url, "snippet": ""})
        seen_urls.add(url)

    # Fetch a small set of results from distinct hosts; failures are attached
    # to their result rather than treated as extracted page content.
    selected_results = []
    selected_hosts = set()
    for result in results:
        host = (urlsplit(result["url"]).hostname or "").lower()
        if host in selected_hosts:
            continue
        selected_hosts.add(host)
        selected_results.append(result)
        if len(selected_results) >= max_pages:
            break

    try:
        timeout = httpx.Timeout(settings.search_timeout_seconds, connect=min(settings.search_timeout_seconds, 4.0))
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=_public_http_transport(),
        ) as client:
            page_results = await asyncio.gather(
                *(_fetch_readable_page(client, result["url"]) for result in selected_results),
                return_exceptions=True,
            )
        for result, page in zip(selected_results, page_results):
            if isinstance(page, Exception):
                logger.info("A search-result page extraction failed: %s", type(page).__name__)
                result["fetch_error"] = "The page could not be fetched."
            else:
                result.update(page)
    except httpx.HTTPError:
        logger.exception("Could not create a client for extracting search-result pages.")

    return {
        "success": bool(results),
        "provider": "keyless-html",
        "query": cleaned_query,
        "search_url": search_url,
        "results": results,
        "page_extraction_count": len(selected_results),
        "sources": [{
            "title": item.get("page_title") or item["title"],
            "url": item.get("fetched_url") or item["url"],
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            **source_metadata(
                item.get("fetched_url") or item["url"],
                item.get("date") if isinstance(item.get("date"), str) else None,
            ),
            **({"date": item["date"]} if "date" in item else {}),
        } for item in results],
        **({} if results else {
            "error": "No extractable results were found. Open the search page in a browser; this engine may block automated extraction."
        }),
    }
