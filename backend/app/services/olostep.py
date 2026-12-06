"""Backend-only client for the documented Olostep HTTP API."""

from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

import httpx

from app.core.config import settings
from app.tools.web_tools import _validate_public_page_url

API_BASE_URL = "https://api.olostep.com/v1"
SEARCH_ENDPOINT = "/searches"
SCRAPE_ENDPOINT = "/scrapes"
ANSWER_ENDPOINT = "/answers"
MAP_ENDPOINT = "/maps"
CRAWL_ENDPOINT = "/crawls"
_SCRAPE_FORMATS = {"html", "markdown", "text", "json", "raw_pdf", "screenshot"}
_SEARCH_SCRAPE_FORMATS = {"html", "markdown"}


class OlostepError(Exception):
    """A safe, structured error returned by or raised while calling Olostep."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int | None = None,
        retry_after: str | None = None,
        retryable: bool = False,
        request_id: str | None = None,
        credits_consumed: int | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retry_after = retry_after
        self.retryable = retryable
        self.request_id = request_id
        self.credits_consumed = credits_consumed


class OlostepConfigurationError(OlostepError):
    """Olostep is disabled or lacks required backend configuration."""


@dataclass(frozen=True)
class OlostepResponse:
    """Validated provider response with its original request ID."""

    operation: str
    request_id: str
    data: dict[str, Any]
    credits_consumed: int | None


class OlostepClient:
    """Small async HTTP client; create requests are deliberately not retried."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        enabled: bool | None = None,
        timeout_seconds: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._api_key = settings.olostep_api_key if api_key is None else api_key
        self._enabled = settings.olostep_enabled if enabled is None else enabled
        self._timeout_seconds = (
            settings.olostep_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        if not 0 < self._timeout_seconds <= 180:
            raise ValueError("Olostep timeout must be greater than 0 and at most 180 seconds.")
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self._enabled and self._usable_api_key(self._api_key))

    def _require_configuration(self) -> str:
        if not self._enabled:
            raise OlostepConfigurationError(
                "Olostep integration is disabled.",
                code="disabled",
            )
        if not self._usable_api_key(self._api_key):
            raise OlostepConfigurationError(
                "Olostep is enabled but OLOSTEP_API_KEY is not configured.",
                code="missing_credentials",
            )
        return self._api_key.strip()

    @staticmethod
    def _usable_api_key(api_key: str | None) -> bool:
        return bool(
            api_key
            and api_key.strip()
            and api_key.strip().lower()
            not in {"your-key", "your-olostep-api-key", "changeme"}
        )

    async def search(
        self,
        query: str,
        *,
        limit: int = 10,
        include_domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        scrape_options: Mapping[str, Any] | None = None,
    ) -> OlostepResponse:
        query = self._required_text(query, "query", max_length=4000)
        if not 1 <= limit <= 25:
            raise ValueError("Search limit must be between 1 and 25.")
        payload: dict[str, Any] = {"query": query, "limit": limit}
        if include_domains is not None:
            payload["include_domains"] = include_domains
        if exclude_domains is not None:
            payload["exclude_domains"] = exclude_domains
        if scrape_options is not None:
            options = dict(scrape_options)
            formats = options.get("formats", ["markdown"])
            if (
                not isinstance(formats, list)
                or not formats
                or any(item not in _SEARCH_SCRAPE_FORMATS for item in formats)
            ):
                raise ValueError("Search scrape formats must contain only html or markdown.")
            if "timeout" in options and (
                not isinstance(options["timeout"], int)
                or isinstance(options["timeout"], bool)
                or not 1 <= options["timeout"] <= 60
            ):
                raise ValueError("Search scrape timeout must be between 1 and 60 seconds.")
            payload["scrape_options"] = options
        return await self._post(SEARCH_ENDPOINT, "search", payload)

    async def scrape(
        self,
        url_to_scrape: str,
        *,
        formats: list[str] | None = None,
        country: str | None = None,
    ) -> OlostepResponse:
        await self._require_public_url(url_to_scrape)
        selected_formats = formats or ["markdown"]
        if not selected_formats or any(item not in _SCRAPE_FORMATS for item in selected_formats):
            raise ValueError("Scrape formats must use documented Olostep formats.")
        payload: dict[str, Any] = {
            "url_to_scrape": url_to_scrape,
            "formats": selected_formats,
        }
        if country is not None:
            country = self._required_text(country, "country", max_length=20)
            payload["country"] = country
        return await self._post(SCRAPE_ENDPOINT, "scrape", payload)

    async def answer(
        self,
        task: str,
        *,
        json_format: dict[str, Any] | str | None = None,
    ) -> OlostepResponse:
        payload: dict[str, Any] = {"task": self._required_text(task, "task", max_length=20_000)}
        if json_format is not None:
            if not isinstance(json_format, (dict, str)):
                raise ValueError("json_format must be an object or string.")
            payload["json_format"] = json_format
        return await self._post(ANSWER_ENDPOINT, "answer", payload)

    async def map(
        self,
        url: str,
        *,
        search_query: str | None = None,
        top_n: int | None = 100,
        include_subdomain: bool | None = None,
        include_urls: list[str] | None = None,
        exclude_urls: list[str] | None = None,
        cursor: str | None = None,
    ) -> OlostepResponse:
        await self._require_public_url(url)
        payload: dict[str, Any] = {"url": url}
        if search_query is not None:
            payload["search_query"] = self._required_text(search_query, "search_query", max_length=4000)
        if top_n is not None:
            if isinstance(top_n, bool) or not isinstance(top_n, int) or not 1 <= top_n <= 100:
                raise ValueError("Map top_n must be between 1 and 100.")
            payload["top_n"] = top_n
        if include_subdomain is not None:
            payload["include_subdomain"] = include_subdomain
        if include_urls is not None:
            payload["include_urls"] = include_urls
        if exclude_urls is not None:
            payload["exclude_urls"] = exclude_urls
        if cursor is not None:
            payload["cursor"] = self._required_text(cursor, "cursor", max_length=2000)
        return await self._post(MAP_ENDPOINT, "map", payload)

    async def crawl(
        self,
        start_url: str,
        *,
        max_pages: int,
        max_depth: int | None = None,
        include_urls: list[str] | None = None,
        exclude_urls: list[str] | None = None,
        include_external: bool = False,
        search_query: str | None = None,
        top_n: int | None = None,
        follow_robots_txt: bool = True,
    ) -> OlostepResponse:
        await self._require_public_url(start_url)
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= 100:
            raise ValueError("Crawl max_pages must be between 1 and 100.")
        payload: dict[str, Any] = {
            "start_url": start_url,
            "max_pages": max_pages,
            "include_external": include_external,
            "follow_robots_txt": follow_robots_txt,
        }
        if max_depth is not None:
            if isinstance(max_depth, bool) or not isinstance(max_depth, int) or not 0 <= max_depth <= 10:
                raise ValueError("Crawl max_depth must be between 0 and 10.")
            payload["max_depth"] = max_depth
        if include_urls is not None:
            payload["include_urls"] = include_urls
        if exclude_urls is not None:
            payload["exclude_urls"] = exclude_urls
        if search_query is not None:
            payload["search_query"] = self._required_text(search_query, "search_query", max_length=4000)
        if top_n is not None:
            if isinstance(top_n, bool) or not isinstance(top_n, int) or not 1 <= top_n <= max_pages:
                raise ValueError("Crawl top_n must be between 1 and max_pages.")
            payload["top_n"] = top_n
        return await self._post(CRAWL_ENDPOINT, "crawl", payload)

    async def _require_public_url(self, url: str) -> None:
        url = self._required_text(url, "url", max_length=4000)
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("A valid public HTTP or HTTPS URL is required.")
        valid, reason = await _validate_public_page_url(url)
        if not valid:
            raise OlostepError(
                f"Olostep URL rejected: {reason}",
                code="unsafe_url",
            )

    async def _post(
        self,
        endpoint: str,
        operation: str,
        payload: dict[str, Any],
    ) -> OlostepResponse:
        api_key = self._require_configuration()
        timeout = httpx.Timeout(
            self._timeout_seconds,
            connect=min(self._timeout_seconds, 10.0),
        )
        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
            ) as client:
                response = await client.post(
                    f"{API_BASE_URL}{endpoint}",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    json=payload,
                )
        except httpx.TimeoutException as exc:
            raise OlostepError(
                "Olostep request timed out; the provider operation may have completed.",
                code="timeout",
                retryable=False,
            ) from exc
        except httpx.HTTPError as exc:
            raise OlostepError(
                "Olostep could not be reached; the provider operation may have completed.",
                code="transport_error",
                retryable=False,
            ) from exc

        if response.status_code < 200 or response.status_code >= 300:
            self._raise_provider_error(response)
        try:
            data = response.json()
        except (ValueError, TypeError) as exc:
            raise OlostepError(
                "Olostep returned malformed JSON.",
                code="malformed_response",
                status_code=response.status_code,
            ) from exc
        if not isinstance(data, dict):
            raise OlostepError(
                "Olostep returned an unexpected response shape.",
                code="malformed_response",
                status_code=response.status_code,
            )
        return self._validate_response(operation, data, response.status_code)

    @staticmethod
    def _raise_provider_error(response: httpx.Response) -> None:
        status = response.status_code
        try:
            body = response.json()
        except (ValueError, TypeError):
            body = {}
        error = body.get("error") if isinstance(body, dict) else None
        provider_code = error.get("code") if isinstance(error, dict) else None
        if not isinstance(provider_code, str):
            provider_code = body.get("code") if isinstance(body, dict) else None
        code = provider_code if isinstance(provider_code, str) else {
            401: "invalid_credentials",
            402: "provider_payment_or_credits",
            429: "rate_limited",
        }.get(status, "provider_error")
        if status == 429:
            message = "Olostep rate limit reached."
        elif status in {401, 402}:
            message = "Olostep rejected the API credentials or account usage."
        elif status >= 500:
            message = "Olostep service returned an error."
        else:
            message = "Olostep rejected the request."
        retry_after = response.headers.get("Retry-After")
        request_id = body.get("id") if isinstance(body, dict) else None
        credits = body.get("credits_consumed") if isinstance(body, dict) else None
        raise OlostepError(
            message,
            code=code,
            status_code=status,
            retry_after=retry_after,
            retryable=False,
            request_id=request_id if isinstance(request_id, str) else None,
            credits_consumed=(
                credits
                if isinstance(credits, int) and not isinstance(credits, bool) and credits >= 0
                else None
            ),
        )

    @classmethod
    def _validate_response(
        cls,
        operation: str,
        data: dict[str, Any],
        status_code: int,
    ) -> OlostepResponse:
        request_id = data.get("id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise OlostepError(
                "Olostep response did not contain a valid request ID.",
                code="malformed_response",
                status_code=status_code,
            )

        result = data.get("result")
        if operation in {"search", "scrape", "answer"} and not isinstance(result, dict):
            raise OlostepError(
                "Olostep response did not contain the expected result object.",
                code="malformed_response",
                status_code=status_code,
            )
        if operation == "search":
            links = result.get("links")
            inline_json = result.get("json_content")
            if links is not None and (
                not isinstance(links, list)
                or any(
                    not isinstance(link, dict)
                    or not isinstance(link.get("url"), str)
                    for link in links
                )
            ):
                raise OlostepError(
                    "Olostep search returned malformed links.",
                    code="malformed_response",
                    status_code=status_code,
                )
            if links is None and not isinstance(inline_json, str):
                raise OlostepError(
                    "Olostep search response contained neither links nor inline JSON.",
                    code="malformed_response",
                    status_code=status_code,
                )
        elif operation == "scrape":
            for key in ("html_content", "markdown_content", "text_content", "json_content"):
                if key in result and result[key] is not None and not isinstance(result[key], str):
                    raise OlostepError(
                        "Olostep scrape returned malformed content.",
                        code="malformed_response",
                        status_code=status_code,
                    )
        elif operation == "answer":
            if "sources" in result and (
                not isinstance(result["sources"], list)
                or any(not isinstance(source, str) for source in result["sources"])
            ):
                raise OlostepError(
                    "Olostep answer returned malformed sources.",
                    code="malformed_response",
                    status_code=status_code,
                )
            for key in ("json_content", "result"):
                if key in result and result[key] is not None and not isinstance(result[key], str):
                    raise OlostepError(
                        "Olostep answer returned malformed content.",
                        code="malformed_response",
                        status_code=status_code,
                    )
        elif operation == "map":
            urls = data.get("urls")
            urls_count = data.get("urls_count")
            if (
                not isinstance(urls, list)
                or any(not isinstance(url, str) for url in urls)
                or not isinstance(urls_count, int)
                or isinstance(urls_count, bool)
            ):
                raise OlostepError(
                    "Olostep map returned malformed URL results.",
                    code="malformed_response",
                    status_code=status_code,
                )
        elif operation == "crawl":
            if data.get("status") not in {"in_progress", "completed", "failed"}:
                raise OlostepError(
                    "Olostep crawl returned an invalid status.",
                    code="malformed_response",
                    status_code=status_code,
                )

        credits = data.get("credits_consumed")
        if credits is None and isinstance(result, dict):
            credits = result.get("credits_consumed")
        if credits is not None and (
            not isinstance(credits, int) or isinstance(credits, bool) or credits < 0
        ):
            raise OlostepError(
                "Olostep returned malformed credit usage.",
                code="malformed_response",
                status_code=status_code,
            )
        return OlostepResponse(
            operation=operation,
            request_id=request_id,
            data=data,
            credits_consumed=credits,
        )

    @staticmethod
    def _required_text(value: str, field: str, *, max_length: int) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} cannot be empty.")
        cleaned = value.strip()
        if len(cleaned) > max_length:
            raise ValueError(f"{field} cannot exceed {max_length} characters.")
        return cleaned
