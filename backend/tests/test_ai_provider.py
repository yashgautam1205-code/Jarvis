from pydantic import SecretStr
import pytest


@pytest.mark.asyncio
async def test_chat_uses_gemini_primary_model(monkeypatch):
    from app.ai.provider import AIProvider
    from app.core.config import settings

    provider = AIProvider()
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "gemini_primary_model", "gemini-primary-test")
    monkeypatch.setattr(settings, "gemini_fallback_model", "gemini-fallback-test")
    monkeypatch.setattr(settings, "gemini_max_retries", 0)
    calls = []

    async def generate(messages, **kwargs):
        calls.append((messages, kwargs["model"]))
        return {
            "role": "assistant",
            "content": "Ready.",
            "provider": "gemini",
            "model": kwargs["model"],
            "latency_ms": 12,
            "usage": {"input_tokens": 7, "output_tokens": 2},
        }

    monkeypatch.setattr(provider.gemini, "generate", generate)

    result = await provider.chat_completion([{"role": "user", "content": "Say ready."}])

    assert result["content"] == "Ready."
    assert result["model"] == "gemini-primary-test"
    assert calls[0][1] == "gemini-primary-test"
    assert provider.status()["last_usage"] == {"input_tokens": 7, "output_tokens": 2}


@pytest.mark.asyncio
async def test_complex_request_routes_directly_to_configured_fallback(monkeypatch):
    from app.ai.provider import AIProvider
    from app.core.config import settings

    provider = AIProvider()
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "gemini_primary_model", "primary")
    monkeypatch.setattr(settings, "gemini_fallback_model", "fallback")
    monkeypatch.setattr(settings, "gemini_max_retries", 0)
    selected = []

    async def generate(_messages, **kwargs):
        selected.append(kwargs["model"])
        return {
            "role": "assistant",
            "content": "Plan.",
            "provider": "gemini",
            "model": kwargs["model"],
            "latency_ms": 5,
            "usage": {},
        }

    monkeypatch.setattr(provider.gemini, "generate", generate)

    result = await provider.chat_completion([
        {"role": "user", "content": "Design a multi-step plan for the migration."},
    ])

    assert selected == ["fallback"]
    assert result["advanced_route"] is True
    assert result["model"] == "fallback"


@pytest.mark.asyncio
async def test_recoverable_primary_failure_retries_then_uses_fallback(monkeypatch):
    from app.ai.gemini import GeminiProviderError
    from app.ai.provider import AIProvider
    from app.core.config import settings

    provider = AIProvider()
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "gemini_primary_model", "primary")
    monkeypatch.setattr(settings, "gemini_fallback_model", "fallback")
    monkeypatch.setattr(settings, "gemini_max_retries", 1)
    monkeypatch.setattr("app.ai.provider.asyncio.sleep", _no_sleep)
    calls = []

    async def generate(_messages, **kwargs):
        model = kwargs["model"]
        calls.append(model)
        if model == "primary":
            raise GeminiProviderError(
                "timeout",
                "timed out",
                retryable=True,
                fallback_allowed=True,
            )
        return {
            "role": "assistant",
            "content": "Fallback answer.",
            "provider": "gemini",
            "model": model,
            "latency_ms": 20,
            "usage": {},
        }

    monkeypatch.setattr(provider.gemini, "generate", generate)
    result = await provider.chat_completion([{"role": "user", "content": "ordinary question"}])

    assert calls == ["primary", "primary", "fallback"]
    assert result["content"] == "Fallback answer."
    assert result["fallback_used"] is True
    assert provider.status()["fallback_count"] == 1


@pytest.mark.asyncio
async def test_authentication_failure_is_not_retried_or_routed_to_fallback(monkeypatch):
    from app.ai.gemini import GeminiProviderError
    from app.ai.provider import AIProvider
    from app.core.config import settings

    provider = AIProvider()
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "gemini_primary_model", "primary")
    monkeypatch.setattr(settings, "gemini_fallback_model", "fallback")
    monkeypatch.setattr(settings, "gemini_max_retries", 2)
    calls = []

    async def generate(_messages, **kwargs):
        calls.append(kwargs["model"])
        raise GeminiProviderError("authentication", "Check credentials.")

    monkeypatch.setattr(provider.gemini, "generate", generate)
    result = await provider.chat_completion([{"role": "user", "content": "ordinary question"}])

    assert calls == ["primary"]
    assert result["error"] == "authentication"
    assert result["content"] == "Check credentials."


@pytest.mark.asyncio
async def test_missing_key_returns_clear_error_without_trying_a_provider(monkeypatch):
    from app.ai.provider import AIProvider
    from app.core.config import settings

    provider = AIProvider()
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", None)
    monkeypatch.setattr(
        provider.gemini,
        "generate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("not configured")),
    )

    result = await provider.chat_completion([
        {"role": "user", "content": "Explain a topic."},
    ])

    assert result["error"] == "not_configured"
    assert "GEMINI_API_KEY" in result["content"]
    assert await provider.get_active_provider() == "unavailable"


@pytest.mark.asyncio
async def test_stream_fallback_resets_partial_answer_before_emitting_fallback(monkeypatch):
    from app.ai.gemini import GeminiProviderError
    from app.ai.provider import AIProvider
    from app.core.config import settings

    provider = AIProvider()
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "gemini_primary_model", "primary")
    monkeypatch.setattr(settings, "gemini_fallback_model", "fallback")
    monkeypatch.setattr(settings, "gemini_max_retries", 0)

    async def stream(_messages, *, model, **_kwargs):
        if model == "primary":
            yield {"type": "content_delta", "content": "partial primary"}
            raise GeminiProviderError(
                "network",
                "Network failed.",
                retryable=True,
                fallback_allowed=True,
            )
        yield {"type": "content_delta", "content": "fallback answer"}
        yield {
            "type": "done",
            "provider": "gemini",
            "model": model,
            "usage": {"input_tokens": 3},
            "latency_ms": 18,
            "tool_calls": [],
        }

    monkeypatch.setattr(provider.gemini, "generate_stream", stream)
    events = [
        event async for event in provider.chat_completion_stream([
            {"role": "user", "content": "ordinary question"},
        ])
    ]

    assert events[0]["content"] == "partial primary"
    switch = next(event for event in events if event["type"] == "provider_switch")
    assert switch["reset"] is True
    assert switch["to_model"] == "fallback"
    assert events[-2]["content"] == "fallback answer"
    assert events[-1]["model"] == "fallback"


@pytest.mark.asyncio
async def test_active_provider_never_probes_or_uses_ollama(monkeypatch):
    from app.ai.provider import AIProvider
    from app.core.config import settings

    provider = AIProvider()
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(
        provider,
        "is_ollama_available",
        lambda: (_ for _ in ()).throw(AssertionError("Ollama must not be probed for routing")),
    )

    assert await provider.get_active_provider() == "gemini"


def _no_sleep(_delay):
    async def completed():
        return None

    return completed()


def test_fast_response_does_not_repeat_a_greeting_from_older_history():
    from app.ai.provider import match_fast_response

    assert match_fast_response([
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "Hello! How can I help?"},
        {"role": "user", "content": "play Him & I song from youtube"},
    ]) is None


def test_legacy_demo_prompt_no_longer_recommends_ollama():
    from app.ai.provider import AIProvider

    result = AIProvider._unavailable_response()
    assert "Ollama" not in result["content"]
