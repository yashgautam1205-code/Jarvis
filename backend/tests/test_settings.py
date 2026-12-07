"""Tests for validated, persistent runtime settings."""

import pytest


def test_legacy_search_settings_fall_back_to_keyless_search():
    from app.core.config import Settings

    assert Settings(search_provider="none").search_provider == "duckduckgo"
    assert Settings(search_provider="serper").search_provider == "duckduckgo"


@pytest.mark.asyncio
async def test_settings_reject_unknown_and_invalid_values(client, monkeypatch):
    from app.core.config import settings

    before = settings.ai_provider
    unknown = await client.put(
        "/api/settings",
        json={"key": "openai_api_key", "value": "must-not-store"},
    )
    invalid_provider = await client.put(
        "/api/settings",
        json={"key": "ai_provider", "value": "invalid"},
    )
    invalid_speed = await client.put(
        "/api/settings",
        json={"key": "voice_speed", "value": "9"},
    )

    assert unknown.status_code == 422
    assert invalid_provider.status_code == 422
    assert invalid_speed.status_code == 422
    assert settings.ai_provider == before


@pytest.mark.asyncio
async def test_settings_update_applies_runtime_value_and_saves(client, monkeypatch):
    from app.api import settings as settings_api
    from app.core.config import settings
    from app.memory.repository import SettingsRepository

    stored = []

    async def record_setting(_db, key, value):
        stored.append((key, value))

    monkeypatch.setattr(SettingsRepository, "set_setting", record_setting)
    monkeypatch.setattr(settings, "voice_speed", 1.0)
    response = await client.put(
        "/api/settings",
        json={"key": "voice_speed", "value": "1.4"},
    )

    assert response.status_code == 200
    assert settings.voice_speed == 1.4
    assert stored == [("voice_speed", "1.4")]
    assert settings_api.SettingsUpdate(key="voice_speed", value="1.4").value == "1.4"


@pytest.mark.asyncio
async def test_settings_reports_local_readiness_and_keyless_search(client, monkeypatch):
    from app.ai.provider import ai_provider
    from app.core.config import settings
    from app.memory.repository import SettingsRepository

    async def no_saved_settings(_db):
        return {}

    async def local_status():
        return {
            "installed": True,
            "available": True,
            "model": "qwen3:8b",
            "model_available": True,
            "models": ["qwen3:8b"],
            "guidance": "",
        }

    async def active_provider():
        return "gemini"

    monkeypatch.setattr(SettingsRepository, "get_all_settings", no_saved_settings)
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", "test-key-not-real")
    monkeypatch.setattr(ai_provider, "get_active_provider", active_provider)
    monkeypatch.setattr(ai_provider, "status", lambda: {
        "provider": "Google Gemini",
        "enabled": True,
        "configured": True,
        "connection_status": "configured_not_tested",
        "primary_model": "gemini-3.5-flash-lite",
        "fallback_model": "gemini-3.8-flash",
        "active_model": None,
        "last_response_ms": None,
        "last_success_at": None,
        "last_fallback_used": False,
        "fallback_count": 0,
        "error_count": 0,
        "last_usage": {},
        "configuration_error": None,
    })
    monkeypatch.setattr(ai_provider, "ollama_status", local_status)

    response = await client.get("/api/settings")

    assert response.status_code == 200
    data = response.json()
    assert data["ai_provider"] == "gemini"
    assert data["active_provider"] == "gemini"
    assert data["gemini_primary_model"] == "gemini-3.5-flash-lite"
    assert data["ollama_model_available"] is True
    assert data["search_available"] is True
    assert "test-key-not-real" not in response.text
    assert "youtube_music_configured" not in data
    assert "spotify_music" not in data


@pytest.mark.asyncio
async def test_gemini_connection_check_requires_authenticated_explicit_request(client, monkeypatch):
    from app.ai.provider import ai_provider

    calls = []

    async def test_connection():
        calls.append(True)
        return {
            "success": True,
            "provider": "Google Gemini",
            "model": "gemini-primary-test",
            "response_time_ms": 12,
        }

    monkeypatch.setattr(ai_provider, "test_connection", test_connection)
    response = await client.post("/api/settings/gemini/test")

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert calls == [True]
    assert "test-key-not-real" not in response.text


@pytest.mark.asyncio
async def test_gemini_connection_check_rejects_anonymous_request(anonymous_client):
    response = await anonymous_client.post("/api/settings/gemini/test")

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_ollama_pull_endpoint_streams_progress(client, monkeypatch):
    from app.ai.provider import ai_provider

    async def pull():
        yield {"status": "pulling manifest"}
        yield {"status": "downloading", "total": 100, "completed": 50}
        yield {"status": "success"}

    monkeypatch.setattr(ai_provider, "pull_ollama_model", pull)

    response = await client.post("/api/settings/ollama/pull")

    assert response.status_code == 200
    assert '"type": "progress"' in response.text
    assert '"completed": 50' in response.text
    assert '"type": "complete"' in response.text


@pytest.mark.asyncio
async def test_tts_setting_disables_piper_endpoint(client, monkeypatch):
    from app.core.config import settings
    from app.voice import tts

    monkeypatch.setattr(settings, "tts_enabled", False)
    monkeypatch.setattr(
        tts,
        "_synthesize_sync",
        lambda _text: (_ for _ in ()).throw(AssertionError("Piper must not run when disabled")),
    )

    response = await client.post("/api/voice/synthesize", json={"text": "hello"})

    assert response.status_code == 503
    assert "disabled in Settings" in response.json()["detail"]
