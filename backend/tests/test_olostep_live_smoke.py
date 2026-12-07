import os

import pytest

from app.core.config import settings
from app.services.olostep import OlostepClient


_RUN_LIVE_SMOKE = (
    os.environ.get("JARVIS_RUN_OLOSTEP_INTEGRATION") == "1"
)


@pytest.mark.asyncio
@pytest.mark.live_provider(provider="olostep")
@pytest.mark.skipif(
    not _RUN_LIVE_SMOKE,
    reason="Set JARVIS_RUN_OLOSTEP_INTEGRATION=1 to explicitly opt in.",
)
async def test_live_olostep_search_smoke():
    if not settings.has_olostep_key:
        pytest.fail("Live Olostep integration was requested, but OLOSTEP_API_KEY is missing.")
    if not settings.olostep_enabled:
        pytest.fail("Live Olostep integration was requested, but Olostep is disabled.")
    client = OlostepClient(enabled=True)
    response = await client.search("Olostep API documentation", limit=1)

    assert response.request_id
    assert isinstance(response.data["result"], dict)
