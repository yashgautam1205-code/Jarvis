import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings


@pytest.mark.asyncio
async def test_saucedemo_catalog_is_registered_read_only_and_returns_filtered_products(
    client, monkeypatch
):
    from playwright import async_api

    import app.tools.browser_tools as browser_tools

    class FakeProxy:
        address = "http://127.0.0.1:12345"

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return None

    class FakeLocator:
        def __init__(self, page, selector, index=None):
            self.page = page
            self.selector = selector
            self.index = index

        async def fill(self, value, timeout=None):
            self.page.filled[self.selector] = value

        async def click(self, timeout=None):
            self.page.clicked.append(self.selector)

        async def select_option(self, value, timeout=None):
            self.page.selected_sort = value

        async def count(self):
            return len(self.page.products)

        def nth(self, index):
            return FakeLocator(self.page, self.selector, index)

        def locator(self, selector):
            return FakeLocator(self.page, selector, self.index)

        async def inner_text(self, timeout=None):
            product = self.page.products[self.index]
            if self.selector == '[data-test="inventory-item-name"]':
                return product["name"]
            if self.selector == '[data-test="inventory-item-price"]':
                return product["price"]
            raise AssertionError(f"Unexpected selector: {self.selector}")

    class FakePage:
        def __init__(self):
            self.url = "https://www.saucedemo.com/"
            self.products = [
                {"name": "Sauce Labs Backpack", "price": "$29.99"},
                {"name": "Sauce Labs Fleece Jacket", "price": "$49.99"},
                {"name": "Sauce Labs Onesie", "price": "$7.99"},
            ]
            self.filled = {}
            self.clicked = []
            self.selected_sort = None

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        def locator(self, selector):
            return FakeLocator(self, selector)

        async def wait_for_url(self, *_args, **_kwargs):
            self.url = "https://www.saucedemo.com/inventory.html"

        async def title(self):
            return "Swag Labs"

    class FakeContext:
        def __init__(self):
            self.page = FakePage()
            self.routes = []

        async def route(self, pattern, handler):
            self.routes.append((pattern, handler))

        async def new_page(self):
            return self.page

        async def close(self):
            return None

    class FakeBrowser:
        def __init__(self):
            self.context = FakeContext()

        async def new_context(self, **_kwargs):
            return self.context

        async def close(self):
            return None

    fake_browser = FakeBrowser()

    class FakeChromium:
        async def launch(self, **_kwargs):
            return fake_browser

    class FakePlaywright:
        chromium = FakeChromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return None

    monkeypatch.setattr(browser_tools, "PublicAddressProxy", FakeProxy)
    async def allow_public_url(_url):
        return True, "OK"

    monkeypatch.setattr(browser_tools, "_validate_public_page_url", allow_public_url)
    monkeypatch.setattr(async_api, "async_playwright", lambda: FakePlaywright())
    monkeypatch.setattr(settings, "saucedemo_username", SecretStr("fake-user"))
    monkeypatch.setattr(settings, "saucedemo_password", SecretStr("fake-password"))

    response = await client.post(
        "/api/tools/execute",
        json={
            "tool_name": "saucedemo_catalog",
            "parameters": {"query": " jacket ", "sort_by": "price_desc", "limit": 2},
        },
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["site"] == "SauceDemo"
    assert result["products"] == [{"name": "Sauce Labs Fleece Jacket", "price": "$49.99"}]
    assert result["total_matches"] == 1
    assert result["query"] == "jacket"
    assert result["page_assertion_passed"] is True
    assert result["provider_verified"] is False
    assert result["site_content_is_untrusted"] is True
    assert fake_browser.context.page.filled == {
        '[data-test="username"]': "fake-user",
        '[data-test="password"]': "fake-password",
    }
    assert fake_browser.context.page.selected_sort == "hilo"
    assert "fake-password" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("products", "expected_count"),
    [
        (
            [
                {"name": "Sleeveless Dress", "price": "Rs. 1000"},
                {"name": "Stylish Dress", "price": "Rs. 1500"},
            ],
            2,
        ),
        ([], 0),
    ],
)
async def test_automation_exercise_search_is_read_only_and_handles_no_matches(
    client, monkeypatch, products, expected_count
):
    import app.tools.browser_tools as browser_tools

    records = []
    card_html = "".join(
        '<div class="product-image-wrapper"><div class="single-products">'
        '<div class="productinfo"><h2>{price}</h2><p>{name}</p></div>'
        "</div></div>".format(**product)
        for product in products
    )
    page_html = (
        '<div class="features_items"><h2 class="title text-center">'
        "Searched Products</h2>"
        f"{card_html}</div>"
    )

    async def response_handler(request):
        records.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text=page_html,
        )

    async def allow_public_url(_url):
        return True, "OK"

    monkeypatch.setattr(
        browser_tools,
        "PublicOnlyHTTPTransport",
        lambda: httpx.MockTransport(response_handler),
    )
    monkeypatch.setattr(browser_tools, "_validate_public_page_url", allow_public_url)

    response = await client.post(
        "/api/tools/execute",
        json={
            "tool_name": "automationexercise_search",
            "parameters": {"query": "dress", "limit": 2},
        },
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["site"] == "Automation Exercise"
    assert result["result_count"] == expected_count
    assert len(result["products"]) == expected_count
    assert result["page_assertion_passed"] is True
    assert result["provider_verified"] is False
    assert result["site_content_is_untrusted"] is True
    assert len(records) == 1
    assert records[0].method == "GET"
    assert records[0].url.host == "automationexercise.com"
    assert records[0].url.params["search"] == "dress"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parameters", "response_data", "expected_path"),
    [
        ({}, [{"bookingid": 7}, {"bookingid": 11}], "/booking"),
        (
            {"booking_id": 7},
            {
                "firstname": "Sally",
                "lastname": "Smith",
                "totalprice": 773,
                "depositpaid": True,
                "bookingdates": {"checkin": "2021-09-28", "checkout": "2025-05-21"},
            },
            "/booking/7",
        ),
    ],
)
async def test_restfulbooker_lookup_uses_read_only_synthetic_api(
    client, monkeypatch, parameters, response_data, expected_path
):
    import app.tools.browser_tools as browser_tools

    requests = []

    async def response_handler(request):
        requests.append(request)
        return httpx.Response(200, json=response_data)

    async def allow_public_url(_url):
        return True, "OK"

    monkeypatch.setattr(
        browser_tools,
        "PublicOnlyHTTPTransport",
        lambda: httpx.MockTransport(response_handler),
    )
    monkeypatch.setattr(browser_tools, "_validate_public_page_url", allow_public_url)

    response = await client.post(
        "/api/tools/execute",
        json={"tool_name": "restfulbooker_lookup", "parameters": parameters},
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["site"] == "Restful Booker"
    assert result["page_assertion_passed"] is True
    assert result["provider_verified"] is False
    assert result["site_content_is_untrusted"] is True
    assert requests[0].method == "GET"
    assert requests[0].url.host == "restful-booker.herokuapp.com"
    assert requests[0].url.path == expected_path
    if "booking_id" in parameters:
        assert result["booking"]["firstname"] == "Sally"
        assert result["booking"]["totalprice"] == 773
    else:
        assert result["booking_ids"] == [7, 11]


@pytest.mark.asyncio
async def test_blazedemo_search_posts_only_validated_route_to_read_only_search_form(
    client, monkeypatch
):
    import app.tools.browser_tools as browser_tools

    requests = []
    home_html = """
        <form method="post" action="https://blazedemo.com/reserve.php">
          <select name="fromPort"><option value="Paris">Paris</option></select>
          <select name="toPort"><option value="London">London</option></select>
        </form>
    """
    results_html = """
        <h3>Flights from Paris to London: </h3>
        <table>
          <thead><tr><th>Choose</th><th>Flight #</th><th>Airline</th>
          <th>Departs: Paris</th><th>Arrives: London</th><th>Price</th></tr></thead>
          <tbody><tr><td><input type="submit" value="Choose This Flight"></td>
          <td>43</td><td>Virgin America</td><td>1:43 AM</td>
          <td>9:45 PM</td><td>$472.56</td></tr></tbody>
        </table>
    """

    async def response_handler(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                text=home_html,
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text=results_html,
        )

    async def allow_public_url(_url):
        return True, "OK"

    monkeypatch.setattr(
        browser_tools,
        "PublicOnlyHTTPTransport",
        lambda: httpx.MockTransport(response_handler),
    )
    monkeypatch.setattr(browser_tools, "_validate_public_page_url", allow_public_url)

    response = await client.post(
        "/api/tools/execute",
        json={
            "tool_name": "blazedemo_search",
            "parameters": {"from_port": "paris", "to_port": "london", "limit": 1},
        },
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["site"] == "BlazeDemo"
    assert result["from_port"] == "Paris"
    assert result["to_port"] == "London"
    assert result["flights"] == [{
        "flight_number": "43",
        "airline": "Virgin America",
        "departure_time": "1:43 AM",
        "arrival_time": "9:45 PM",
        "price": "$472.56",
    }]
    assert result["page_assertion_passed"] is True
    assert result["provider_verified"] is False
    assert result["site_content_is_untrusted"] is True
    assert [request.method for request in requests] == ["GET", "POST"]
    assert requests[1].url.path == "/reserve.php"
    assert requests[1].content == b"fromPort=Paris&toPort=London"


@pytest.mark.asyncio
async def test_saucedemo_catalog_fails_clearly_without_backend_credentials(client, monkeypatch):
    monkeypatch.setattr(settings, "saucedemo_username", None)
    monkeypatch.setattr(settings, "saucedemo_password", None)

    response = await client.post(
        "/api/tools/execute",
        json={"tool_name": "saucedemo_catalog", "parameters": {}},
    )

    assert response.status_code == 200
    assert response.json()["success"] is False
    assert "SAUCEDEMO_USERNAME" in response.json()["error"]
    assert "SAUCEDEMO_PASSWORD" in response.json()["error"]
