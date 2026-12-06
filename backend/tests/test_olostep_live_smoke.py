import os

import pytest

from app.core.config import settings
from app.services.olostep import OlostepClient


_RUN_LIVE_SMOKE = (
    os.environ.get("OLOSTEP_REAL_PROVIDER_SMOKE") == "1"
    and settings.has_olostep_key
)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _RUN_LIVE_SMOKE,
    reason="Set OLOSTEP_REAL_PROVIDER_SMOKE=1 and configure OLOSTEP_API_KEY to opt in.",
)
async def test_live_olostep_search_smoke():
    client = OlostepClient(enabled=True)
    response = await client.search("Olostep API documentation", limit=1)

    assert response.request_id
    assert isinstance(response.data["result"], dict)
