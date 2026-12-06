"""Bounded tools for explicitly authorized public demo sites."""

from html.parser import HTMLParser
from json import JSONDecodeError
from typing import Literal
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.core.config import settings
from app.security.public_network import PublicAddressProxy, PublicOnlyHTTPTransport
from app.tools.web_tools import (
    MAX_PAGE_BYTES,
    _guard_public_request,
    _validate_public_page_url,
)

SAUCEDEMO_URL = "https://www.saucedemo.com/"
SAUCEDEMO_HOSTS = {"www.saucedemo.com", "saucedemo.com"}
AUTOMATIONEXERCISE_URL = "https://automationexercise.com/products"
AUTOMATIONEXERCISE_HOSTS = {"automationexercise.com", "www.automationexercise.com"}
RESTFULBOOKER_BASE_URL = "https://restful-booker.herokuapp.com"
RESTFULBOOKER_HOST = "restful-booker.herokuapp.com"
BLAZEDEMO_URL = "https://blazedemo.com/"
BLAZEDEMO_HOST = "blazedemo.com"
SORT_OPTIONS = {
    "name_asc": "az",
    "name_desc": "za",
    "price_asc": "lohi",
    "price_desc": "hilo",
}


class SauceDemoCatalogParameters(BaseModel):
    query: str = Field(default="", max_length=100)
    sort_by: Literal["name_asc", "name_desc", "price_asc", "price_desc"] = "name_asc"
    limit: int = Field(default=6, ge=1, le=6, strict=True)

    @field_validator("query")
    @classmethod
    def normalize_query(cls, value: str) -> str:
        return value.strip()


class SauceDemoProduct(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    price: str = Field(pattern=r"^\$\d+\.\d{2}$")


class AutomationExerciseSearchParameters(BaseModel):
    query: str = Field(min_length=1, max_length=100)
    limit: int = Field(default=8, ge=1, le=8, strict=True)

    @field_validator("query")
    @classmethod
    def normalize_query(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Search query cannot be blank.")
        return normalized


class AutomationExerciseProduct(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    price: str = Field(pattern=r"^Rs\.\s+\d+$")


class RestfulBookerLookupParameters(BaseModel):
    booking_id: int | None = Field(default=None, ge=1, strict=True)
    limit: int = Field(default=20, ge=1, le=50, strict=True)


class RestfulBookerBookingId(BaseModel):
    bookingid: int = Field(ge=1, strict=True)


class RestfulBookerBookingDates(BaseModel):
    checkin: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    checkout: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class RestfulBookerBooking(BaseModel):
    firstname: str = Field(min_length=1, max_length=100)
    lastname: str = Field(min_length=1, max_length=100)
    totalprice: int = Field(ge=0, strict=True)
    depositpaid: bool = Field(strict=True)
    bookingdates: RestfulBookerBookingDates
    additionalneeds: str | None = Field(default=None, max_length=500)


class BlazeDemoSearchParameters(BaseModel):
    from_port: str = Field(min_length=1, max_length=100)
    to_port: str = Field(min_length=1, max_length=100)
    limit: int = Field(default=5, ge=1, le=5, strict=True)

    @field_validator("from_port", "to_port")
    @classmethod
    def normalize_city(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("City cannot be blank.")
        return normalized


class BlazeDemoFlight(BaseModel):
    flight_number: str = Field(min_length=1, max_length=20)
    airline: str = Field(min_length=1, max_length=100)
    departure_time: str = Field(min_length=1, max_length=30)
    arrival_time: str = Field(min_length=1, max_length=30)
    price: str = Field(pattern=r"^\$\d+\.\d{2}$")


class _AutomationExerciseProductsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.products: list[dict[str, str]] = []
        self.heading_parts: list[str] = []
        self._card: dict[str, str] | None = None
        self._div_stack: list[bool] = []
        self._productinfo_depth = 0
        self._capture: str | None = None
        self._capture_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        if tag == "div" and self._card is None and "product-image-wrapper" in classes:
            self._card = {"name": "", "price": ""}
            self._div_stack = [False]
            return
        if tag == "div" and self._card is not None:
            is_productinfo = "productinfo" in classes
            self._div_stack.append(is_productinfo)
            self._productinfo_depth += int(is_productinfo)
            return
        if self._card is not None and self._productinfo_depth:
            if tag == "p":
                self._capture = "name"
                self._capture_parts = []
            elif tag == "h2":
                self._capture = "price"
                self._capture_parts = []
        elif tag == "h2" and {"title", "text-center"}.issubset(classes):
            self._capture = "heading"
            self._capture_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._card is not None:
            is_productinfo = self._div_stack.pop()
            self._productinfo_depth -= int(is_productinfo)
            if not self._div_stack:
                self.products.append(self._card)
                self._card = None
                self._productinfo_depth = 0
        if self._capture == "name" and tag == "p":
            self._card["name"] = " ".join("".join(self._capture_parts).split())
            self._capture = None
        elif self._capture == "price" and tag == "h2":
            self._card["price"] = " ".join("".join(self._capture_parts).split())
            self._capture = None
        elif self._capture == "heading" and tag == "h2":
            self.heading_parts.append(" ".join("".join(self._capture_parts).split()))
            self._capture = None

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._capture_parts.append(data)


class _BlazeDemoFormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.form_method: str | None = None
        self.form_action: str | None = None
        self.options: dict[str, list[str]] = {}
        self._in_search_form = False
        self._select_name: str | None = None
        self._option_value: str | None = None
        self._option_open = False
        self._option_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        attributes = dict(attrs)
        if tag == "form":
            action = attributes.get("action", "")
            if action.endswith("/reserve.php") or action == "reserve.php":
                self._in_search_form = True
                self.form_method = (attributes.get("method") or "get").lower()
                self.form_action = action
        elif self._in_search_form and tag == "select":
            self._select_name = attributes.get("name")
            if self._select_name:
                self.options.setdefault(self._select_name, [])
        elif self._select_name and tag == "option":
            self._option_value = attributes.get("value")
            self._option_open = True
            self._option_parts = []

    def handle_endtag(self, tag: str) -> None:
        if self._option_open and tag == "option" and self._select_name:
            value = self._option_value or " ".join("".join(self._option_parts).split())
            self.options[self._select_name].append(value)
            self._option_value = None
            self._option_open = False
            self._option_parts = []
        elif tag == "select":
            self._select_name = None
        elif tag == "form":
            self._in_search_form = False

    def handle_data(self, data: str) -> None:
        if self._option_open:
            self._option_parts.append(data)


class _BlazeDemoResultsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.heading_parts: list[str] = []
        self.rows: list[list[str]] = []
        self._in_heading = False
        self._current_row: list[str] | None = None
        self._current_cell: list[str] | None = None
        self._is_header_row = False

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "h3":
            self._in_heading = True
        elif tag == "tr":
            self._current_row = []
            self._is_header_row = False
        elif tag == "th" and self._current_row is not None:
            self._is_header_row = True
            self._current_cell = []
        elif tag == "td" and self._current_row is not None:
            self._current_cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"th", "td"} and self._current_cell is not None:
            self._current_row.append(" ".join("".join(self._current_cell).split()))
            self._current_cell = None
        elif tag == "tr" and self._current_row is not None:
            if not self._is_header_row and self._current_row:
                self.rows.append(self._current_row)
            self._current_row = None
        elif tag == "h3":
            self._in_heading = False

    def handle_data(self, data: str) -> None:
        if self._in_heading:
            self.heading_parts.append(data)
        if self._current_cell is not None:
            self._current_cell.append(data)


async def _read_bounded_html_response(response: httpx.Response) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_PAGE_BYTES:
                raise RuntimeError("Demo site response exceeded the size limit.")
        except ValueError as exc:
            raise RuntimeError("Demo site returned an invalid content length.") from exc
    content = bytearray()
    async for chunk in response.aiter_bytes():
        if len(content) + len(chunk) > MAX_PAGE_BYTES:
            raise RuntimeError("Demo site response exceeded the size limit.")
        content.extend(chunk)
    return bytes(content)


async def _request_public_demo_html(
    client: httpx.AsyncClient,
    method: Literal["GET", "POST"],
    url: str,
    allowed_hosts: set[str],
    data: dict[str, str] | None = None,
) -> tuple[str, bytes, str]:
    is_public, reason = await _validate_public_page_url(url)
    if not is_public:
        raise RuntimeError(f"Demo site host validation failed: {reason}")
    if urlsplit(url).hostname not in allowed_hosts:
        raise RuntimeError("Demo site request is outside its authorized domain.")

    try:
        async with client.stream(
            method,
            url,
            data=data,
            headers={"Accept": "text/html"},
        ) as response:
            if response.status_code == 429:
                raise RuntimeError("Demo site rate-limited the request.")
            if response.status_code >= 400:
                raise RuntimeError(f"Demo site returned HTTP {response.status_code}.")
            if response.is_redirect:
                raise RuntimeError("Demo site returned an unexpected redirect.")
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type != "text/html":
                raise RuntimeError("Demo site returned an unsupported page type.")
            final_url = str(response.url)
            if urlsplit(final_url).hostname not in allowed_hosts:
                raise RuntimeError("Demo site response came from an unauthorized host.")
            content = await _read_bounded_html_response(response)
            return final_url, content, response.encoding or "utf-8"
    except httpx.TimeoutException:
        raise RuntimeError("Demo site request timed out.") from None
    except httpx.RequestError as exc:
        raise RuntimeError(f"Demo site request failed ({type(exc).__name__}).") from None


async def saucedemo_catalog(
    query: str = "",
    sort_by: str = "name_asc",
    limit: int = 6,
) -> dict:
    """Search and sort the authorized SauceDemo catalog without changing cart state."""
    try:
        params = SauceDemoCatalogParameters.model_validate(
            {"query": query, "sort_by": sort_by, "limit": limit}
        )
    except ValidationError as exc:
        raise ValueError("Invalid SauceDemo catalog search parameters.") from exc

    username = settings.saucedemo_username
    password = settings.saucedemo_password
    if (
        not username
        or not password
        or not username.get_secret_value().strip()
        or not password.get_secret_value().strip()
    ):
        raise RuntimeError(
            "SauceDemo credentials are missing. Configure SAUCEDEMO_USERNAME and "
            "SAUCEDEMO_PASSWORD in the backend environment."
        )

    is_public, reason = await _validate_public_page_url(SAUCEDEMO_URL)
    if not is_public:
        raise RuntimeError(f"SauceDemo host validation failed: {reason}")

    try:
        from playwright.async_api import Error as PlaywrightError, async_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is not installed.") from exc

    async with PublicAddressProxy() as public_proxy:
        if not public_proxy.address:
            raise RuntimeError("The restricted browser proxy did not start.")
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=True,
                args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
            )
            context = None
            try:
                context = await browser.new_context(
                    proxy={"server": public_proxy.address, "bypass": "<-loopback>"},
                    service_workers="block",
                )
                await context.route("**/*", _guard_public_request)
                page = await context.new_page()
                response = await page.goto(
                    SAUCEDEMO_URL,
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
                if response is None or response.status >= 400:
                    status = response.status if response else "no response"
                    raise RuntimeError(f"SauceDemo returned an unsuccessful login page ({status}).")
                try:
                    await page.locator('[data-test="username"]').fill(
                        username.get_secret_value(),
                        timeout=5000,
                    )
                    await page.locator('[data-test="password"]').fill(
                        password.get_secret_value(),
                        timeout=5000,
                    )
                    await page.locator('[data-test="login-button"]').click(timeout=5000)
                    await page.wait_for_url("**/inventory.html", timeout=15000)
                except PlaywrightError as exc:
                    raise RuntimeError(
                        f"SauceDemo login failed or timed out ({type(exc).__name__}); "
                        "check the backend demo credentials."
                    ) from None

                final_url = urlsplit(page.url)
                if (
                    final_url.scheme != "https"
                    or final_url.hostname not in SAUCEDEMO_HOSTS
                    or final_url.path != "/inventory.html"
                ):
                    raise RuntimeError("SauceDemo did not reach its expected inventory page.")

                await page.locator('[data-test="product-sort-container"]').select_option(
                    SORT_OPTIONS[params.sort_by],
                    timeout=5000,
                )
                cards = page.locator(".inventory_item")
                products = []
                card_count = min(await cards.count(), 6)
                if card_count == 0:
                    raise RuntimeError("SauceDemo inventory page returned no product records.")
                for index in range(card_count):
                    card = cards.nth(index)
                    name = (
                        await card.locator('[data-test="inventory-item-name"]').inner_text(
                            timeout=5000,
                        )
                    ).strip()
                    if params.query.casefold() not in name.casefold():
                        continue
                    price = (
                        await card.locator('[data-test="inventory-item-price"]').inner_text(
                            timeout=5000,
                        )
                    ).strip()
                    try:
                        product = SauceDemoProduct(name=name, price=price)
                    except ValidationError as exc:
                        raise RuntimeError("SauceDemo returned an invalid product record.") from exc
                    products.append(product.model_dump())
                title = await page.title()
            finally:
                try:
                    if context is not None:
                        await context.close()
                finally:
                    await browser.close()

    return {
        "site": "SauceDemo",
        "source_url": SAUCEDEMO_URL,
        "query": params.query,
        "sort_by": params.sort_by,
        "products": products[:params.limit],
        "result_count": min(len(products), params.limit),
        "total_matches": len(products),
        "page_assertion_passed": bool(title and final_url.path == "/inventory.html" and card_count > 0),
        "provider_verified": False,
        "site_content_is_untrusted": True,
    }


async def automationexercise_search(query: str, limit: int = 8) -> dict:
    """Search the public Automation Exercise catalog without changing remote state."""
    try:
        params = AutomationExerciseSearchParameters.model_validate(
            {"query": query, "limit": limit}
        )
    except ValidationError as exc:
        raise ValueError("Invalid Automation Exercise search parameters.") from exc

    is_public, reason = await _validate_public_page_url(AUTOMATIONEXERCISE_URL)
    if not is_public:
        raise RuntimeError(f"Automation Exercise host validation failed: {reason}")

    search_url = f"{AUTOMATIONEXERCISE_URL}?{urlencode({'search': params.query})}"
    current_url = search_url
    html_content = bytearray()
    final_url = ""
    async with httpx.AsyncClient(
        transport=PublicOnlyHTTPTransport(),
        timeout=httpx.Timeout(20.0),
        follow_redirects=False,
    ) as client:
        for redirect_index in range(4):
            is_public, reason = await _validate_public_page_url(current_url)
            if not is_public:
                raise RuntimeError(f"Automation Exercise redirect was blocked: {reason}")
            parsed_url = urlsplit(current_url)
            if parsed_url.hostname not in AUTOMATIONEXERCISE_HOSTS:
                raise RuntimeError("Automation Exercise redirected outside its authorized domain.")
            try:
                async with client.stream(
                    "GET",
                    current_url,
                    headers={"Accept": "text/html"},
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location or redirect_index >= 3:
                            raise RuntimeError("Automation Exercise exceeded the redirect limit.")
                        current_url = urljoin(current_url, location)
                        continue
                    if response.status_code == 429:
                        raise RuntimeError("Automation Exercise rate-limited the search request.")
                    if response.status_code >= 400:
                        raise RuntimeError(
                            f"Automation Exercise returned HTTP {response.status_code}."
                        )
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if content_type != "text/html":
                        raise RuntimeError("Automation Exercise returned an unsupported page type.")
                    html_content = await _read_bounded_html_response(response)
                    final_url = str(response.url)
                    response_encoding = response.encoding or "utf-8"
                    break
            except httpx.TimeoutException:
                raise RuntimeError("Automation Exercise search timed out.") from None
            except httpx.RequestError as exc:
                raise RuntimeError(
                    f"Automation Exercise request failed ({type(exc).__name__})."
                ) from None
        else:
            raise RuntimeError("Automation Exercise redirect limit was exceeded.")

    parsed_final_url = urlsplit(final_url)
    if (
        not html_content
        or parsed_final_url.scheme != "https"
        or parsed_final_url.hostname not in AUTOMATIONEXERCISE_HOSTS
        or parsed_final_url.path != "/products"
        or parse_qs(parsed_final_url.query).get("search") != [params.query]
    ):
        raise RuntimeError("Automation Exercise did not return the expected search-results page.")

    parser = _AutomationExerciseProductsParser()
    parser.feed(html_content.decode(response_encoding, errors="replace"))
    if " ".join(parser.heading_parts).casefold() != "searched products":
        raise RuntimeError("Automation Exercise search page assertion failed.")

    products = []
    for product_data in parser.products:
        try:
            products.append(AutomationExerciseProduct.model_validate(product_data).model_dump())
        except ValidationError as exc:
            raise RuntimeError(
                "Automation Exercise returned an invalid product record."
            ) from exc

    return {
        "site": "Automation Exercise",
        "source_url": AUTOMATIONEXERCISE_URL,
        "query": params.query,
        "products": products[:params.limit],
        "result_count": min(len(products), params.limit),
        "total_matches": len(products),
        "page_assertion_passed": True,
        "provider_verified": False,
        "site_content_is_untrusted": True,
    }


async def restfulbooker_lookup(
    booking_id: int | None = None,
    limit: int = 20,
) -> dict:
    """Read synthetic booking IDs or a booking record from the Restful Booker demo."""
    try:
        params = RestfulBookerLookupParameters.model_validate(
            {"booking_id": booking_id, "limit": limit}
        )
    except ValidationError as exc:
        raise ValueError("Invalid Restful Booker lookup parameters.") from exc

    path = "/booking" if params.booking_id is None else f"/booking/{params.booking_id}"
    url = f"{RESTFULBOOKER_BASE_URL}{path}"
    is_public, reason = await _validate_public_page_url(url)
    if not is_public:
        raise RuntimeError(f"Restful Booker host validation failed: {reason}")

    try:
        async with httpx.AsyncClient(
            transport=PublicOnlyHTTPTransport(),
            timeout=httpx.Timeout(20.0),
            follow_redirects=False,
        ) as client:
            response = await client.get(url, headers={"Accept": "application/json"})
    except httpx.TimeoutException:
        raise RuntimeError("Restful Booker lookup timed out.") from None
    except httpx.RequestError as exc:
        raise RuntimeError(f"Restful Booker request failed ({type(exc).__name__}).") from None

    if response.status_code == 429:
        raise RuntimeError("Restful Booker rate-limited the lookup request.")
    if response.status_code == 404:
        raise RuntimeError("Restful Booker did not find that synthetic booking.")
    if response.status_code >= 400:
        raise RuntimeError(f"Restful Booker returned HTTP {response.status_code}.")
    if len(response.content) > MAX_PAGE_BYTES:
        raise RuntimeError("Restful Booker response exceeded the size limit.")
    if urlsplit(str(response.url)).hostname != RESTFULBOOKER_HOST:
        raise RuntimeError("Restful Booker response came from an unauthorized host.")

    try:
        response_data = response.json()
    except JSONDecodeError as exc:
        raise RuntimeError("Restful Booker returned malformed JSON.") from exc

    if params.booking_id is None:
        if not isinstance(response_data, list):
            raise RuntimeError("Restful Booker returned an invalid booking list.")
        try:
            booking_ids = [
                RestfulBookerBookingId.model_validate(item).bookingid
                for item in response_data
            ]
        except ValidationError as exc:
            raise RuntimeError("Restful Booker returned an invalid booking identifier.") from exc
        booking_ids = booking_ids[:params.limit]
        result = {
            "booking_ids": booking_ids,
            "result_count": len(booking_ids),
        }
    else:
        try:
            booking = RestfulBookerBooking.model_validate(response_data)
        except ValidationError as exc:
            raise RuntimeError("Restful Booker returned an invalid booking record.") from exc
        result = {"booking": booking.model_dump()}

    return {
        "site": "Restful Booker",
        "source_url": url,
        **result,
        "page_assertion_passed": True,
        "provider_verified": False,
        "site_content_is_untrusted": True,
    }


async def blazedemo_search(
    from_port: str,
    to_port: str,
    limit: int = 5,
) -> dict:
    """Search BlazeDemo's public flight list without selecting or booking a flight."""
    try:
        params = BlazeDemoSearchParameters.model_validate(
            {"from_port": from_port, "to_port": to_port, "limit": limit}
        )
    except ValidationError as exc:
        raise ValueError("Invalid BlazeDemo flight-search parameters.") from exc

    async with httpx.AsyncClient(
        transport=PublicOnlyHTTPTransport(),
        timeout=httpx.Timeout(20.0),
        follow_redirects=False,
    ) as client:
        home_url, home_html, home_encoding = await _request_public_demo_html(
            client,
            "GET",
            BLAZEDEMO_URL,
            {BLAZEDEMO_HOST},
        )
        form_parser = _BlazeDemoFormParser()
        form_parser.feed(home_html.decode(home_encoding, errors="replace"))
        if (
            form_parser.form_method != "post"
            or not form_parser.form_action
            or not form_parser.options.get("fromPort")
            or not form_parser.options.get("toPort")
        ):
            raise RuntimeError("BlazeDemo did not expose its expected flight-search form.")

        origin_options = {
            value.casefold(): value for value in form_parser.options["fromPort"]
        }
        destination_options = {
            value.casefold(): value for value in form_parser.options["toPort"]
        }
        origin = origin_options.get(params.from_port.casefold())
        destination = destination_options.get(params.to_port.casefold())
        if not origin or not destination:
            raise ValueError(
                "Unsupported BlazeDemo origin or destination. Use a city offered by the site."
            )

        action_url = urljoin(home_url, form_parser.form_action)
        action = urlsplit(action_url)
        if action.scheme != "https" or action.hostname != BLAZEDEMO_HOST or action.path != "/reserve.php":
            raise RuntimeError("BlazeDemo search form targeted an unexpected destination.")
        results_url, results_html, results_encoding = await _request_public_demo_html(
            client,
            "POST",
            action_url,
            {BLAZEDEMO_HOST},
            data={"fromPort": origin, "toPort": destination},
        )

    results_parser = _BlazeDemoResultsParser()
    results_parser.feed(results_html.decode(results_encoding, errors="replace"))
    heading = " ".join("".join(results_parser.heading_parts).split())
    if heading != f"Flights from {origin} to {destination}:":
        raise RuntimeError("BlazeDemo flight-search page assertion failed.")

    flights = []
    for row in results_parser.rows:
        if len(row) != 6:
            raise RuntimeError("BlazeDemo returned a malformed flight record.")
        try:
            flight = BlazeDemoFlight(
                flight_number=row[1],
                airline=row[2],
                departure_time=row[3],
                arrival_time=row[4],
                price=row[5],
            )
        except ValidationError as exc:
            raise RuntimeError("BlazeDemo returned an invalid flight record.") from exc
        flights.append(flight.model_dump())

    return {
        "site": "BlazeDemo",
        "source_url": results_url,
        "from_port": origin,
        "to_port": destination,
        "flights": flights[:params.limit],
        "result_count": min(len(flights), params.limit),
        "total_matches": len(flights),
        "page_assertion_passed": True,
        "provider_verified": False,
        "site_content_is_untrusted": True,
    }
