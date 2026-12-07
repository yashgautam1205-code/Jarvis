import asyncio
from types import SimpleNamespace

import pytest
from pydantic import SecretStr, ValidationError


def _response(text="Gemini answer", *, function_call=None, usage=None):
    parts = []
    if text:
        parts.append(SimpleNamespace(text=text, thought=False, function_call=None))
    if function_call:
        parts.append(SimpleNamespace(text=None, thought=False, function_call=function_call))
    return SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=parts),
                finish_reason="STOP",
            )
        ],
        model_version="gemini-test-version",
        response_id="response-test-id",
        usage_metadata=usage,
    )


@pytest.mark.asyncio
async def test_generate_content_uses_backend_key_system_instruction_tools_and_json_schema(monkeypatch):
    from app.ai.functions import TOOL_DEFINITIONS
    from app.ai.gemini import GeminiClient
    from app.core.config import settings

    captured = {}
    fake_async = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: _async_result(captured, kwargs, _response())
        )
    )

    class FakeClient:
        aio = fake_async

    def create_client(**kwargs):
        captured["client"] = kwargs
        return FakeClient()

    monkeypatch.setattr("app.ai.gemini.genai.Client", create_client)
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "gemini_request_timeout", 9.0)
    client = GeminiClient()

    result = await client.generate(
        [
            {"role": "system", "content": "System rules"},
            {"role": "user", "content": "Question"},
        ],
        model="gemini-test-model",
        tools=TOOL_DEFINITIONS[:1],
        response_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
    )

    assert result["content"] == "Gemini answer"
    assert result["provider"] == "gemini"
    assert result["response_id"] == "response-test-id"
    request = captured["request"]
    assert request["model"] == "gemini-test-model"
    assert request["contents"][0].role == "user"
    assert request["config"].system_instruction == "System rules"
    assert request["config"].tools[0].function_declarations[0].name == "launch_app"
    assert request["config"].response_mime_type == "application/json"
    assert captured["client"]["api_key"] == "test-key-not-real"
    assert captured["client"]["http_options"].timeout == 9000
    assert captured["client"]["http_options"].retry_options.attempts == 1


async def _async_result(captured, kwargs, response):
    captured["request"] = kwargs
    return response


@pytest.mark.asyncio
async def test_missing_gemini_key_fails_before_client_initialization(monkeypatch):
    from app.ai.gemini import GeminiClient, GeminiProviderError
    from app.core.config import settings

    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_api_key", None)
    monkeypatch.setattr(
        "app.ai.gemini.genai.Client",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("client must not initialize")),
    )

    with pytest.raises(GeminiProviderError, match="GEMINI_API_KEY"):
        await GeminiClient().generate(
            [{"role": "user", "content": "hello"}],
            model="gemini-test-model",
        )


@pytest.mark.asyncio
async def test_generate_content_normalizes_function_calls_and_actual_usage(monkeypatch):
    from app.ai.gemini import GeminiClient
    from app.core.config import settings

    function_call = SimpleNamespace(name="get_time", args={"timezone": "UTC"})
    response = _response("", function_call=function_call, usage=SimpleNamespace(
        prompt_token_count=12,
        candidates_token_count=4,
        total_token_count=16,
    ))
    fake_async = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **_kwargs: _async_result({}, _kwargs, response)
        )
    )

    class FakeClient:
        aio = fake_async

    monkeypatch.setattr("app.ai.gemini.genai.Client", lambda **_kwargs: FakeClient())
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "gemini_enabled", True)

    result = await GeminiClient().generate(
        [{"role": "user", "content": "What time is it?"}],
        model="gemini-test-model",
    )

    assert result["tool_calls"][0]["function"] == {
        "name": "get_time",
        "arguments": '{"timezone": "UTC"}',
    }
    assert result["usage"] == {
        "input_tokens": 12,
        "output_tokens": 4,
        "total_tokens": 16,
    }


@pytest.mark.asyncio
async def test_generate_content_stream_emits_text_and_normalized_tool_call(monkeypatch):
    from app.ai.gemini import GeminiClient
    from app.core.config import settings

    async def stream(**_kwargs):
        yield SimpleNamespace(
            response_id="stream-id",
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[
                        SimpleNamespace(text="Partial ", thought=False, function_call=None),
                        SimpleNamespace(
                            text=None,
                            thought=False,
                            function_call=SimpleNamespace(name="get_time", args={"timezone": "UTC"}),
                        ),
                    ]),
                )
            ],
            usage_metadata=SimpleNamespace(
                prompt_token_count=5,
                candidates_token_count=2,
                total_token_count=7,
            ),
        )

    class FakeClient:
        aio = SimpleNamespace(models=SimpleNamespace(generate_content_stream=stream))

    monkeypatch.setattr("app.ai.gemini.genai.Client", lambda **_kwargs: FakeClient())
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "gemini_enabled", True)

    events = [
        event async for event in GeminiClient().generate_stream(
            [{"role": "user", "content": "What time is it?"}],
            model="gemini-test-model",
        )
    ]

    assert events[0] == {"type": "content_delta", "content": "Partial "}
    assert events[-1]["type"] == "done"
    assert events[-1]["tool_calls"][0]["function"]["name"] == "get_time"
    assert events[-1]["usage"]["input_tokens"] == 5


@pytest.mark.asyncio
async def test_request_timeout_is_normalized_and_carries_no_raw_provider_details(monkeypatch):
    from app.ai.gemini import GeminiClient, GeminiProviderError
    from app.core.config import settings

    async def never_returns(**_kwargs):
        await asyncio.sleep(10)

    class FakeClient:
        aio = SimpleNamespace(models=SimpleNamespace(generate_content=never_returns))

    monkeypatch.setattr("app.ai.gemini.genai.Client", lambda **_kwargs: FakeClient())
    monkeypatch.setattr(settings, "gemini_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "gemini_enabled", True)
    monkeypatch.setattr(settings, "gemini_request_timeout", 0.01)

    with pytest.raises(GeminiProviderError) as raised:
        await GeminiClient().generate(
            [{"role": "user", "content": "hello"}],
            model="gemini-test-model",
        )
    assert raised.value.category == "timeout"
    assert raised.value.retryable is True
    assert "test-key-not-real" not in raised.value.user_message


def test_gemini_message_conversion_preserves_tool_history_and_separates_system_instruction():
    from app.ai.gemini import _gemini_contents

    system, contents = _gemini_contents([
        {"role": "system", "content": "Rules"},
        {"role": "user", "content": "What time is it?"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call-1",
                "function": {"name": "get_time", "arguments": '{"timezone":"UTC"}'},
            }],
        },
        {"role": "tool", "name": "get_time", "tool_call_id": "call-1", "content": '{"time":"12:00"}'},
    ])

    assert system == "Rules"
    assert [content.role for content in contents] == ["user", "model", "user"]
    assert contents[1].parts[0].function_call.name == "get_time"
    assert contents[2].parts[0].function_response.response == {"time": "12:00"}


def test_gemini_tool_argument_schema_validation_rejects_bad_values_without_echoing_arguments():
    from app.ai.functions import validate_tool_arguments

    assert validate_tool_arguments("get_time", {"timezone": "UTC"}) is None
    assert validate_tool_arguments(
        "saucedemo_catalog",
        {"query": "coat", "unknown": "private"},
    ) is not None
    assert validate_tool_arguments(
        "saucedemo_catalog",
        {"query": "coat", "limit": 999},
    ) is not None
    assert validate_tool_arguments(
        "write_file",
        {"file_path": "C:\\safe\\x.txt"},
    ) is not None


def test_gemini_settings_validate_models_and_keep_credentials_secret():
    from app.core.config import Settings

    configured = Settings(
        gemini_enabled=True,
        gemini_api_key="test-key-not-real",
        gemini_primary_model="gemini-3.5-flash-lite",
        gemini_fallback_model="gemini-3.8-flash",
        gemini_request_timeout=30,
        gemini_max_retries=1,
        gemini_streaming_enabled=True,
    )
    assert configured.has_gemini_key is True
    assert "test-key-not-real" not in repr(configured.gemini_api_key)
    assert configured.gemini_primary_model != configured.gemini_fallback_model
    with pytest.raises(ValidationError):
        Settings(gemini_primary_model="")
    with pytest.raises(ValidationError):
        Settings(gemini_request_timeout=0)


def test_all_registered_tool_schemas_convert_to_google_declarations():
    from app.ai.functions import TOOL_DEFINITIONS
    from app.ai.gemini import _generation_config

    config = _generation_config("", TOOL_DEFINITIONS)
    declarations = config.tools[0].function_declarations
    assert len(declarations) == len(TOOL_DEFINITIONS)
    assert {declaration.name for declaration in declarations} >= {
        "get_time",
        "write_file",
        "search_web",
    }


def test_malformed_and_empty_google_responses_fail_validation():
    from app.ai.gemini import GeminiProviderError, _normalize_response

    with pytest.raises(GeminiProviderError, match="no candidate"):
        _normalize_response(SimpleNamespace(candidates=[]), "gemini-test", 0.1)
    with pytest.raises(GeminiProviderError, match="empty response"):
        _normalize_response(_response(""), "gemini-test", 0.1)
    malformed_tool = SimpleNamespace(name=None, args=[])
    with pytest.raises(GeminiProviderError, match="invalid tool call"):
        _normalize_response(
            _response("", function_call=malformed_tool),
            "gemini-test",
            0.1,
        )


@pytest.mark.parametrize(
    ("message", "expected_category"),
    [
        ("Resource exhausted: quota exceeded", "quota"),
        ("Too many requests", "rate_limit"),
    ],
)
def test_rate_limit_and_quota_errors_are_distinguished(message, expected_category):
    from google.genai import errors

    from app.ai.gemini import _provider_error

    provider_error = _provider_error(
        errors.APIError(
            code=429,
            response_json={"error": {"message": message}},
        )
    )
    assert provider_error.category == expected_category
    assert provider_error.retryable is (expected_category == "rate_limit")
    assert provider_error.fallback_allowed is (expected_category == "rate_limit")
    assert message not in provider_error.user_message
