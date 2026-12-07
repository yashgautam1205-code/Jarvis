"""Central Gemini model router with bounded retries and legacy local setup helpers."""

import asyncio
import json
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator, Optional

import httpx

from app.ai.gemini import GeminiClient, GeminiProviderError
from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("ai.provider")

FAST_RESPONSES: dict[str, str] = {
    "hello": "Hello! I am online and listening. How may I assist you today?",
    "hi": "Hi there! J.A.R.V.I.S. at your service. What can I do for you?",
    "hey": "Hey! All systems are ready. What is on your mind?",
    "hey jarvis": "Yes, I am here. How can I help you?",
    "hello jarvis": "Hello! All diagnostics are green. How may I assist you today?",
    "hi jarvis": "Hello! Standing by for your instructions.",
    "hello there": "General Kenobi! Just kidding. Hello! How can I assist you?",
    "hi there": "Hello! Ready and waiting for your command.",
    "greetings": "Greetings! All systems operational. How can I help?",
    "good morning": "Good morning! I hope you are having a wonderful day. How can I help?",
    "good morning jarvis": "Good morning! All diagnostics are nominal. Ready when you are.",
    "good afternoon": "Good afternoon! Standing by for your instructions.",
    "good afternoon jarvis": "Good afternoon! How may I assist you today?",
    "good evening": "Good evening! Ready whenever you are.",
    "good evening jarvis": "Good evening! Systems are online and at your service.",
    "good night": "Good night! Rest well. I will remain on standby.",
    "good night jarvis": "Good night! Have a great rest.",
    "how are you": "I am operating at peak efficiency, thank you. How are you doing?",
    "how are you doing": "Running smoothly and ready to assist you. What can I do for you?",
    "how are you jarvis": "I am operating optimally, thank you for asking. How are you?",
    "who are you": "I am J.A.R.V.I.S., your personal AI assistant.",
    "what is your name": "My name is J.A.R.V.I.S., Just A Rather Very Intelligent System.",
    "what can you do": "I can converse with you, launch applications, monitor system hardware, manage files, and automate tasks.",
    "are you there": "Yes, I am here and listening.",
    "are you awake": "Always awake and ready to assist you.",
    "wake up": "Systems initialized and standing by for your commands.",
    "can you hear me": "Yes, I can hear you loud and clear.",
    "ping": "Pong! Communication link is active and healthy.",
    "test": "System diagnostics complete. Audio and processing channels are functioning normally.",
    "thank you": "You are very welcome! Let me know if you need anything else.",
    "thank you jarvis": "It is my pleasure. Always here to help.",
    "thanks": "My pleasure! Happy to help.",
    "thanks jarvis": "Always at your service.",
    "bye": "Goodbye! Have a great day.",
    "goodbye": "Goodbye! I will be here when you need me.",
    "see you later": "Until next time! Have a wonderful day.",
}

_ADVANCED_REQUEST = re.compile(
    r"\b("
    r"analy[sz]e|debug|design|architect|compare|evaluate|investigate|"
    r"multi[- ]step|step[- ]by[- ]step|comprehensive|trade[- ]offs?|"
    r"root cause|long[- ]term|reasoning|complex|plan|strategy"
    r")\b",
    re.IGNORECASE,
)


def normalize_fast_text(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", text.lower())
    return " ".join(cleaned.split())


def match_fast_response(messages: list[dict[str, Any]]) -> Optional[str]:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        normalized = normalize_fast_text(str(message.get("content", "")).strip())
        if not normalized:
            return None
        if normalized in FAST_RESPONSES:
            return FAST_RESPONSES[normalized]
        if normalized.startswith(("hello ", "hi ", "hey ")):
            if "how are you" in normalized:
                return FAST_RESPONSES["how are you"]
            if "jarvis" in normalized and len(normalized.split()) <= 3:
                return FAST_RESPONSES["hello jarvis"]
        if normalized in {"who made you", "who created you"}:
            return "I was created as an intelligent assistant inspired by J.A.R.V.I.S."
        return None
    return None


def requires_advanced_model(messages: list[dict[str, Any]]) -> bool:
    user_message = next(
        (str(message.get("content", "")) for message in reversed(messages) if message.get("role") == "user"),
        "",
    )
    return len(user_message) >= 1200 or bool(_ADVANCED_REQUEST.search(user_message))


class AIProvider:
    """Routes all hosted chat and streaming requests through configured Gemini models."""

    def __init__(self) -> None:
        self.gemini = GeminiClient()
        self._last_model: str | None = None
        self._last_response_ms: float | None = None
        self._last_success_at: str | None = None
        self._last_error: str | None = None
        self._last_usage: dict[str, int] = {}
        self._fallback_count = 0
        self._error_count = 0

    async def close(self) -> None:
        await self.gemini.close()

    async def get_active_provider(self, *_args, **_kwargs) -> str:
        return "gemini" if self.gemini.configured else "unavailable"

    def status(self) -> dict[str, Any]:
        if not settings.gemini_enabled:
            connection_status = "disabled"
        elif not settings.has_gemini_key:
            connection_status = "missing_api_key"
        elif self._last_success_at:
            connection_status = "connected"
        else:
            connection_status = "configured_not_tested"
        return {
            "provider": "Google Gemini",
            "enabled": settings.gemini_enabled,
            "configured": settings.has_gemini_key,
            "connection_status": connection_status,
            "primary_model": settings.gemini_primary_model,
            "fallback_model": settings.gemini_fallback_model,
            "active_model": self._last_model,
            "last_response_ms": self._last_response_ms,
            "last_success_at": self._last_success_at,
            "last_fallback_used": self._last_model == settings.gemini_fallback_model,
            "fallback_count": self._fallback_count,
            "error_count": self._error_count,
            "last_usage": dict(self._last_usage),
            "configuration_error": self._last_error
            or (
                "Gemini is disabled in backend configuration."
                if not settings.gemini_enabled
                else "Add GEMINI_API_KEY to the backend environment."
                if not settings.has_gemini_key
                else None
            ),
        }

    async def test_connection(self) -> dict[str, Any]:
        """Perform one minimal primary-model request after explicit user action."""
        started = time.perf_counter()
        try:
            result = await self.gemini.generate(
                [{"role": "user", "content": "Reply with OK."}],
                model=settings.gemini_primary_model,
                tools=[],
                temperature=0,
                max_tokens=16,
            )
        except GeminiProviderError as error:
            self._record_error(error)
            return {
                "success": False,
                "provider": "Google Gemini",
                "model": settings.gemini_primary_model,
                "error": error.user_message,
            }
        self._record_success(result, settings.gemini_primary_model)
        return {
            "success": True,
            "provider": "Google Gemini",
            "model": settings.gemini_primary_model,
            "response_time_ms": round((time.perf_counter() - started) * 1000, 2),
        }

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict]] = None,
        stream: bool = False,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> dict[str, Any]:
        fast = match_fast_response(messages)
        if fast:
            return {"role": "assistant", "content": fast, "finish_reason": "stop", "provider": "instant"}
        if not self.gemini.configured:
            return self._unavailable_response()

        advanced = requires_advanced_model(messages)
        models = [settings.gemini_fallback_model] if advanced else [
            settings.gemini_primary_model,
            settings.gemini_fallback_model,
        ]
        last_error: GeminiProviderError | None = None
        for model_index, model in enumerate(models):
            for attempt in range(settings.gemini_max_retries + 1):
                try:
                    result = await self.gemini.generate(
                        messages,
                        model=model,
                        tools=tools,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                    self._record_success(result, model)
                    result["advanced_route"] = advanced
                    result["fallback_used"] = model_index > 0
                    if model_index > 0:
                        self._fallback_count += 1
                    return result
                except GeminiProviderError as error:
                    last_error = error
                    self._record_error(error)
                    if not error.retryable or attempt >= settings.gemini_max_retries:
                        break
                    await asyncio.sleep(min(0.5 * (2**attempt), 4.0))
            if (
                model_index == 0
                and len(models) > 1
                and last_error is not None
                and last_error.fallback_allowed
            ):
                logger.warning("Gemini primary failed (%s); switching to configured fallback.", last_error.category)
                continue
            break
        error = last_error or GeminiProviderError(
            "request_failed",
            "Gemini could not complete the request. Please retry.",
        )
        return self._error_response(error)

    async def chat_completion_stream(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        fast = match_fast_response(messages)
        if fast:
            yield {"type": "content_delta", "content": fast}
            yield {"type": "done", "finish_reason": "stop", "provider": "instant", "tool_calls": []}
            return
        if not self.gemini.configured:
            yield {"type": "error", "error": self._unavailable_response()["content"]}
            return
        if not settings.gemini_streaming_enabled:
            response = await self.chat_completion(
                messages,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            yield {"type": "content_delta", "content": response.get("content", "")}
            if response.get("error"):
                yield {"type": "error", "error": response["content"]}
            else:
                yield {
                    "type": "done",
                    "finish_reason": response.get("finish_reason", "stop"),
                    "provider": response.get("provider", "gemini"),
                    "model": response.get("model"),
                    "tool_calls": response.get("tool_calls", []),
                    "usage": response.get("usage", {}),
                }
            return

        advanced = requires_advanced_model(messages)
        models = [settings.gemini_fallback_model] if advanced else [
            settings.gemini_primary_model,
            settings.gemini_fallback_model,
        ]
        output_started = False
        last_error: GeminiProviderError | None = None
        for model_index, model in enumerate(models):
            for attempt in range(settings.gemini_max_retries + 1):
                attempt_started = time.perf_counter()
                try:
                    final_event = None
                    async for event in self.gemini.generate_stream(
                        messages,
                        model=model,
                        tools=tools,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    ):
                        if event["type"] == "content_delta":
                            output_started = True
                            yield event
                        elif event["type"] == "done":
                            final_event = event
                    if final_event is None:
                        raise GeminiProviderError(
                            "malformed_response",
                            "Gemini ended the stream without a completion event.",
                        )
                    if not final_event.get("tool_calls") and not output_started:
                        raise GeminiProviderError(
                            "empty_response",
                            "Gemini returned an empty response. Please retry.",
                        )
                    final_event["advanced_route"] = advanced
                    final_event["fallback_used"] = model_index > 0
                    self._record_success(final_event, model)
                    if model_index > 0:
                        self._fallback_count += 1
                    yield final_event
                    return
                except GeminiProviderError as error:
                    last_error = error
                    self._record_error(error)
                    if not error.retryable:
                        break
                    if attempt < settings.gemini_max_retries:
                        if output_started:
                            yield {"type": "reset"}
                            output_started = False
                        await asyncio.sleep(min(0.5 * (2**attempt), 4.0))
                        continue
                    break
                except asyncio.CancelledError:
                    raise
                except Exception:
                    error = GeminiProviderError(
                        "provider_error",
                        "Gemini could not complete the request. Please retry.",
                    )
                    last_error = error
                    self._record_error(error)
                    break
                finally:
                    self._last_response_ms = round((time.perf_counter() - attempt_started) * 1000, 2)
            if (
                model_index == 0
                and len(models) > 1
                and last_error is not None
                and last_error.fallback_allowed
            ):
                logger.warning("Gemini primary stream failed (%s); switching to configured fallback.", last_error.category)
                yield {
                    "type": "provider_switch",
                    "provider": "gemini",
                    "from_model": model,
                    "to_model": models[1],
                    "reason": last_error.category,
                    "reset": output_started,
                }
                output_started = False
                continue
            break
        error = last_error or GeminiProviderError(
            "request_failed",
            "Gemini could not complete the request. Please retry.",
        )
        yield {"type": "error", "error": error.user_message, "category": error.category}

    async def ollama_status(self) -> dict[str, Any]:
        """Report legacy local Ollama readiness; it is never used for chat routing."""
        available = await self.is_ollama_available()
        models = await self.get_ollama_models() if available else []
        selected_model = settings.ollama_model
        model_available = any(
            model == selected_model
            or model.removesuffix(":latest") == selected_model.removesuffix(":latest")
            for model in models
        )
        installed = available or self.is_ollama_installed()
        guidance = ""
        if not installed:
            guidance = "Ollama is retained as a local installation but is not used by the active Gemini router."
        elif not available:
            guidance = "Ollama is not active in JARVIS AI routing."
        elif not model_available:
            guidance = f"Configured legacy Ollama model {selected_model} is not downloaded."
        return {
            "installed": installed,
            "available": available,
            "model": selected_model,
            "model_available": model_available,
            "models": models,
            "guidance": guidance,
        }

    async def is_ollama_available(self) -> bool:
        try:
            url = settings.ollama_base_url.replace("/v1", "") + "/api/tags"
            async with httpx.AsyncClient(timeout=1.5) as client:
                response = await client.get(url)
                return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def get_ollama_models(self) -> list[str]:
        try:
            url = settings.ollama_base_url.replace("/v1", "") + "/api/tags"
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get(url)
                if response.status_code == 200:
                    body = response.json()
                    return [
                        model.get("name")
                        for model in body.get("models", [])
                        if isinstance(model, dict) and model.get("name")
                    ]
        except (httpx.HTTPError, ValueError):
            logger.debug("Legacy Ollama model status is unavailable.")
        return []

    @staticmethod
    def is_ollama_installed() -> bool:
        if shutil.which("ollama"):
            return True
        if os.name == "nt":
            local_app_data = os.environ.get("LOCALAPPDATA")
            if local_app_data and (Path(local_app_data) / "Programs" / "Ollama" / "ollama.exe").is_file():
                return True
        return False

    async def pull_ollama_model(self):
        """Retain the explicit legacy local model-download operation."""
        url = settings.ollama_base_url.removesuffix("/v1").rstrip("/") + "/api/pull"
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream(
                "POST",
                url,
                json={"name": settings.ollama_model, "stream": True},
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if line.strip():
                        update = json.loads(line)
                        if update.get("error"):
                            raise RuntimeError("Ollama reported a model-download failure.")
                        yield update

    def _record_success(self, result: dict[str, Any], model: str) -> None:
        self._last_model = model
        self._last_response_ms = result.get("latency_ms") or result.get("response_time_ms")
        self._last_success_at = datetime.now(timezone.utc).isoformat()
        self._last_usage = dict(result.get("usage") or {})
        self._last_error = None
        logger.info("Gemini response completed (model=%s, latency_ms=%s).", model, self._last_response_ms)

    def _record_error(self, error: GeminiProviderError) -> None:
        self._error_count += 1
        self._last_error = error.user_message
        logger.warning(
            "Gemini request failed (category=%s, status=%s).",
            error.category,
            error.status_code,
        )

    @staticmethod
    def _unavailable_response() -> dict[str, Any]:
        if not settings.gemini_enabled:
            message = "Gemini is disabled in backend configuration. Enable GEMINI_ENABLED and restart JARVIS."
        else:
            message = "Gemini is not configured. Add GEMINI_API_KEY to the backend environment and restart JARVIS."
        return {
            "role": "assistant",
            "content": message,
            "finish_reason": "error",
            "provider": "gemini",
            "error": "not_configured",
            "demo_mode": True,
        }

    @staticmethod
    def _error_response(error: GeminiProviderError) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": error.user_message,
            "finish_reason": "error",
            "provider": "gemini",
            "error": error.category,
        }


ai_provider = AIProvider()
