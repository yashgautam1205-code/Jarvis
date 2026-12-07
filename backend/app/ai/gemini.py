"""Google Gemini GenerateContent adapter for JARVIS."""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from google import genai
from google.genai import errors, types

from app.ai.functions import TOOL_DEFINITIONS
from app.core.config import settings


class GeminiProviderError(Exception):
    """A provider failure with a safe user message and retry classification."""

    def __init__(
        self,
        category: str,
        message: str,
        *,
        retryable: bool = False,
        fallback_allowed: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.user_message = message
        self.retryable = retryable
        self.fallback_allowed = fallback_allowed
        self.status_code = status_code


def _read(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _json_value(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True)
    return value


def _google_tools(definitions: list[dict[str, Any]]) -> list[types.Tool]:
    declarations = []
    for definition in definitions:
        function = definition.get("function")
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        parameters = function.get("parameters") or {"type": "object", "properties": {}}
        if not isinstance(name, str) or not isinstance(parameters, dict):
            continue
        declarations.append(
            types.FunctionDeclaration(
                name=name,
                description=str(function.get("description") or ""),
                parameters_json_schema=parameters,
            )
        )
    return [types.Tool(function_declarations=declarations)] if declarations else []


def _gemini_contents(messages: list[dict[str, Any]]) -> tuple[str, list[types.Content]]:
    system_instructions: list[str] = []
    contents: list[types.Content] = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            if isinstance(content, str) and content.strip():
                system_instructions.append(content)
            continue
        if role == "user":
            if isinstance(content, str) and content:
                contents.append(types.Content(role="user", parts=[types.Part(text=content)]))
            continue
        if role == "assistant":
            parts: list[types.Part] = []
            if isinstance(content, str) and content:
                parts.append(types.Part(text=content))
            for call in message.get("tool_calls") or []:
                function = call.get("function") if isinstance(call, dict) else None
                if not isinstance(function, dict) or not isinstance(function.get("name"), str):
                    raise ValueError("Assistant tool-call history is malformed.")
                raw_arguments = function.get("arguments", "{}")
                arguments = json.loads(raw_arguments) if isinstance(raw_arguments, str) else raw_arguments
                if not isinstance(arguments, dict):
                    raise ValueError("Assistant tool-call arguments must be a JSON object.")
                parts.append(types.Part.from_function_call(name=function["name"], args=arguments))
            if parts:
                contents.append(types.Content(role="model", parts=parts))
            continue
        if role == "tool":
            name = message.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("Tool response history is missing its function name.")
            raw_response = content if isinstance(content, str) else "{}"
            try:
                response = json.loads(raw_response)
            except json.JSONDecodeError:
                response = {"result": raw_response}
            if not isinstance(response, dict):
                response = {"result": response}
            contents.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_function_response(name=name, response=response)],
                )
            )
            continue
        raise ValueError("Conversation history contains an unsupported message role.")
    return "\n\n".join(system_instructions), contents


def _generation_config(
    system_instruction: str,
    tools: list[dict[str, Any]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    response_schema: dict[str, Any] | None = None,
) -> types.GenerateContentConfig:
    config: dict[str, Any] = {
        "system_instruction": system_instruction or None,
        "tools": _google_tools(tools),
        "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
        "max_output_tokens": max_tokens or 2048,
    }
    if temperature is not None:
        config["temperature"] = temperature
    if response_schema is not None:
        config["response_mime_type"] = "application/json"
        config["response_json_schema"] = response_schema
    return types.GenerateContentConfig(**config)


def _usage(response: Any) -> dict[str, int]:
    metadata = _read(response, "usage_metadata")
    values = {
        "input_tokens": _read(metadata, "prompt_token_count"),
        "output_tokens": _read(metadata, "candidates_token_count"),
        "total_tokens": _read(metadata, "total_token_count"),
    }
    return {
        key: value
        for key, value in values.items()
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
    }


def _provider_error(error: Exception) -> GeminiProviderError:
    if isinstance(error, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException)):
        return GeminiProviderError(
            "timeout",
            "Gemini did not respond before the configured timeout.",
            retryable=True,
            fallback_allowed=True,
        )
    if isinstance(error, (httpx.NetworkError, ConnectionError, OSError)):
        return GeminiProviderError(
            "network",
            "JARVIS could not reach Gemini. Check the network connection and retry.",
            retryable=True,
            fallback_allowed=True,
        )
    if isinstance(error, errors.APIError):
        status_code = error.code if isinstance(error.code, int) else None
        raw_message = _read(error.details, "error", {})
        raw_message = _read(raw_message, "message", "")
        normalized = raw_message.casefold() if isinstance(raw_message, str) else ""
        if status_code in (401, 403):
            return GeminiProviderError(
                "authentication",
                "Gemini authentication failed. Verify the backend GEMINI_API_KEY and API access.",
                status_code=status_code,
            )
        if status_code == 429:
            quota = "quota" in normalized or "billing" in normalized
            return GeminiProviderError(
                "quota" if quota else "rate_limit",
                "Gemini quota is exhausted. Check the Google AI Studio project quota and billing."
                if quota
                else "Gemini is rate limiting requests. Please wait a moment and retry.",
                retryable=not quota,
                fallback_allowed=not quota,
                status_code=status_code,
            )
        if status_code is not None and status_code >= 500:
            return GeminiProviderError(
                "provider_server",
                "Gemini is temporarily unavailable. Please retry shortly.",
                retryable=True,
                fallback_allowed=True,
                status_code=status_code,
            )
        if status_code in (400, 404) and (
            status_code == 404 or "model" in normalized and any(
                term in normalized for term in ("not found", "unsupported", "not supported")
            )
        ):
            return GeminiProviderError(
                "unsupported_model",
                "Gemini rejected the configured model. Check the model ID and API availability.",
                status_code=status_code,
            )
        return GeminiProviderError(
            "invalid_request",
            "Gemini rejected the request. Check the request or model configuration.",
            status_code=status_code,
        )
    return GeminiProviderError(
        "provider_error",
        "Gemini could not complete the request. Please retry.",
    )


class GeminiClient:
    """Lazy async client for Gemini GenerateContent requests."""

    def __init__(self) -> None:
        self._client: genai.Client | None = None

    @property
    def configured(self) -> bool:
        return settings.gemini_enabled and settings.has_gemini_key

    def _get_client(self) -> genai.Client:
        if not self.configured:
            raise GeminiProviderError(
                "not_configured",
                "Gemini is not configured. Add GEMINI_API_KEY to the backend environment and restart JARVIS.",
            )
        if self._client is None:
            key = settings.gemini_api_key
            if key is None:
                raise GeminiProviderError(
                    "not_configured",
                    "Gemini is not configured. Add GEMINI_API_KEY to the backend environment and restart JARVIS.",
                )
            self._client = genai.Client(
                api_key=key.get_secret_value(),
                http_options=types.HttpOptions(
                    timeout=int(settings.gemini_request_timeout * 1000),
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aio.aclose()
            self._client.close()
            self._client = None

    async def generate(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        system_instruction, contents = _gemini_contents(messages)
        config = _generation_config(
            system_instruction,
            TOOL_DEFINITIONS if tools is None else tools,
            temperature=temperature,
            max_tokens=max_tokens,
            response_schema=response_schema,
        )
        try:
            response = await asyncio.wait_for(
                self._get_client().aio.models.generate_content(
                    model=model,
                    contents=contents,
                    config=config,
                ),
                timeout=settings.gemini_request_timeout,
            )
        except GeminiProviderError:
            raise
        except Exception as error:
            raise _provider_error(error) from None
        return _normalize_response(response, model, time.perf_counter() - started)

    async def generate_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        started = time.perf_counter()
        system_instruction, contents = _gemini_contents(messages)
        config = _generation_config(
            system_instruction,
            TOOL_DEFINITIONS if tools is None else tools,
            temperature=temperature,
            max_tokens=max_tokens,
            response_schema=response_schema,
        )
        tool_calls: dict[tuple[int, int], dict[str, Any]] = {}
        usage: dict[str, int] = {}
        response_id = None
        stream = None
        try:
            stream = self._get_client().aio.models.generate_content_stream(
                model=model,
                contents=contents,
                config=config,
            )
            loop = asyncio.get_running_loop()
            deadline = loop.time() + settings.gemini_request_timeout
            async for chunk in _iterate_with_deadline(stream, deadline):
                response_id = _read(chunk, "response_id", response_id)
                usage.update(_usage(chunk))
                candidates = _read(chunk, "candidates") or []
                for candidate_index, candidate in enumerate(candidates):
                    candidate_content = _read(candidate, "content")
                    parts = _read(candidate_content, "parts") or []
                    for part_index, part in enumerate(parts):
                        if _read(part, "thought", False):
                            continue
                        text = _read(part, "text")
                        if isinstance(text, str) and text:
                            yield {"type": "content_delta", "content": text}
                        function_call = _read(part, "function_call")
                        if function_call is not None:
                            name = _read(function_call, "name")
                            arguments = _json_value(_read(function_call, "args", {}))
                            if isinstance(name, str) and isinstance(arguments, dict):
                                index = (candidate_index, part_index)
                                current = tool_calls.setdefault(
                                    index,
                                    {"name": name, "arguments": {}},
                                )
                                current["name"] = name
                                current["arguments"].update(arguments)
            normalized_calls = [
                {
                    "id": f"gemini-{candidate_index}-{part_index}",
                    "type": "function",
                    "function": {
                        "name": item["name"],
                        "arguments": json.dumps(item["arguments"], ensure_ascii=False),
                    },
                }
                for (candidate_index, part_index), item in sorted(tool_calls.items())
            ]
            yield {
                "type": "done",
                "finish_reason": "tool_calls" if normalized_calls else "stop",
                "provider": "gemini",
                "model": model,
                "response_id": response_id,
                "usage": usage,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "tool_calls": normalized_calls,
            }
        except GeminiProviderError:
            raise
        except Exception as error:
            raise _provider_error(error) from None
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()


async def _iterate_with_deadline(
    stream: AsyncIterator[Any],
    deadline: float,
) -> AsyncIterator[Any]:
    iterator = stream.__aiter__()
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        try:
            yield await asyncio.wait_for(iterator.__anext__(), timeout=remaining)
        except StopAsyncIteration:
            return


def _normalize_response(response: Any, model: str, latency_seconds: float) -> dict[str, Any]:
    candidates = _read(response, "candidates") or []
    if not candidates:
        raise GeminiProviderError(
            "malformed_response",
            "Gemini returned no candidate response. Try rephrasing the request.",
        )
    candidate = candidates[0]
    content = _read(candidate, "content")
    text_parts = []
    tool_calls = []
    for part_index, part in enumerate(_read(content, "parts") or []):
        if _read(part, "thought", False):
            continue
        text = _read(part, "text")
        if isinstance(text, str):
            text_parts.append(text)
        function_call = _read(part, "function_call")
        if function_call is not None:
            name = _read(function_call, "name")
            arguments = _json_value(_read(function_call, "args", {}))
            if not isinstance(name, str) or not isinstance(arguments, dict):
                raise GeminiProviderError(
                    "malformed_tool_call",
                    "Gemini returned an invalid tool call. No tool was executed.",
                )
            tool_calls.append({
                "id": f"gemini-0-{part_index}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments, ensure_ascii=False),
                },
            })
    finish_reason = _read(candidate, "finish_reason")
    if not text_parts and not tool_calls:
        raise GeminiProviderError(
            "empty_response",
            "Gemini returned an empty response. Please retry.",
        )
    result: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(text_parts),
        "finish_reason": str(finish_reason or "STOP").lower(),
        "provider": "gemini",
        "model": _read(response, "model_version", model) or model,
        "response_id": _read(response, "response_id"),
        "latency_ms": round(latency_seconds * 1000, 2),
        "usage": _usage(response),
    }
    if tool_calls:
        result["tool_calls"] = tool_calls
    return result
