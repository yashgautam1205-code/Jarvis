"""
Tool registry — central hub for all JARVIS tools with validation and audit logging.
"""

import json
from typing import Any, Callable, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.security.audit import audit_tool_execution
from app.security.validator import validate_action

logger = get_logger("tools.registry")


class ToolInfo:
    """Metadata about a registered tool."""

    def __init__(
        self,
        name: str,
        description: str,
        category: str,
        handler: Callable,
        requires_confirmation: bool = False,
    ):
        self.name = name
        self.description = description
        self.category = category
        self.handler = handler
        self.requires_confirmation = requires_confirmation


class ToolRegistry:
    """Registry of all available JARVIS tools."""

    def __init__(self):
        self._tools: dict[str, ToolInfo] = {}
        self._register_defaults()

    def register(
        self,
        name: str,
        description: str,
        category: str,
        handler: Callable,
        requires_confirmation: bool = False,
    ):
        """Register a new tool."""
        self._tools[name] = ToolInfo(
            name=name,
            description=description,
            category=category,
            handler=handler,
            requires_confirmation=requires_confirmation,
        )
        logger.info(f"Registered tool: {name} ({category})")

    def get_tool_info(self, name: str) -> Optional[dict]:
        """Get info about a tool."""
        tool = self._tools.get(name)
        if not tool:
            return None
        return {
            "name": tool.name,
            "description": tool.description,
            "category": tool.category,
            "requires_confirmation": tool.requires_confirmation,
        }

    def list_tools(self) -> list[dict]:
        """List all registered tools."""
        return [
            {
                "name": t.name,
                "description": t.description,
                "category": t.category,
                "requires_confirmation": t.requires_confirmation,
            }
            for t in self._tools.values()
        ]

    async def execute_tool(
        self,
        name: str,
        parameters: dict[str, Any],
        db: Optional[AsyncSession] = None,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Execute a tool with validation and audit logging."""
        # Validate action
        is_valid, reason = validate_action(name)
        if not is_valid:
            logger.warning(f"Tool action denied: {name} — {reason}")
            if db:
                await audit_tool_execution(db, name, parameters, reason, "denied")
            return {"success": False, "error": reason}

        tool = self._tools.get(name)
        if not tool:
            return {"success": False, "error": f"Unknown tool: {name}"}

        if tool.requires_confirmation and not confirmed:
            if db:
                await audit_tool_execution(
                    db,
                    name,
                    _audit_parameters(name, parameters),
                    "Explicit user confirmation is required.",
                    "denied",
                )
            return {
                "success": False,
                "requires_confirmation": True,
                "error": f"Action '{name}' requires explicit user confirmation.",
            }

        reservation_id = None
        reservation_warning = None
        cached_result = False
        try:
            from app.research.budget import (
                ResearchBudgetExceeded,
                mark_reservation_uncertain,
                reserve_credits,
                usage_snapshot,
                usage_warning,
            )
            from app.research.repository import (
                cache_research_result,
                get_cached_research,
                record_tool_research,
            )
            from app.services.olostep import OlostepClient

            uses_olostep = OlostepClient().configured and (
                name.startswith("olostep_") or name == "search_web"
            )
            if uses_olostep and db is None:
                raise RuntimeError("Research credit budgets require database-backed execution.")
            if uses_olostep and db is not None:
                cached = await get_cached_research(db, name, parameters)
                if cached is not None:
                    result = dict(cached)
                    result.pop("provider_request_id", None)
                    result.pop("credits_consumed", None)
                    result["cache_hit"] = True
                    cached_result = True
                else:
                    reservation_id, estimate, reservation_warning = await reserve_credits(
                        db, name, parameters
                    )

            if not cached_result:
                result = await tool.handler(**parameters) if _is_async(tool.handler) else tool.handler(**parameters)
            if db and (name == "search_web" or name.startswith("olostep_")):
                await record_tool_research(
                    db,
                    name,
                    parameters,
                    result,
                    reserved_operation_id=reservation_id,
                    cache_hit=cached_result,
                )
                if not cached_result:
                    await cache_research_result(db, name, parameters, result)
            succeeded = not (
                isinstance(result, dict)
                and (result.get("success") is False or "error" in result)
            )
            if succeeded:
                response = {"success": True, "result": result}
            else:
                response = {
                    "success": False,
                    "error": result.get("error") or "Tool execution failed.",
                    "result": result,
                    **({"requires_confirmation": True} if result.get("requires_confirmation") else {}),
                }
            if reservation_id and db is not None and not cached_result:
                _actual, reserved = await usage_snapshot(db)
                actual_credits = result.get("credits_consumed")
                fallback = result.get("fallback")
                if actual_credits is None and isinstance(fallback, dict):
                    actual_credits = fallback.get("credits_consumed")
                response["credit_usage"] = {
                    "actual_credits_reported": (
                        actual_credits
                        if isinstance(actual_credits, int) and not isinstance(actual_credits, bool)
                        else None
                    ),
                    "estimated_credits_for_operation": estimate,
                    "total_estimated_credits_reserved": reserved,
                }
                warning = await usage_warning(db) or reservation_warning
                if warning:
                    response["credit_budget_warning"] = warning
            if cached_result:
                response["cached"] = True
            if db:
                audit_result = (
                    "Research content redacted."
                    if name.startswith("olostep_")
                    else json.dumps(result)[:500]
                )
                await audit_tool_execution(
                    db,
                    name,
                    _audit_parameters(name, parameters),
                    audit_result,
                    "success" if succeeded else "error",
                )
            return response
        except Exception as e:
            if reservation_id and db is not None:
                await mark_reservation_uncertain(db, reservation_id)
                await db.commit()
            if isinstance(e, ResearchBudgetExceeded):
                logger.info("Olostep call blocked by configured budget.")
                if db:
                    await audit_tool_execution(
                        db,
                        name,
                        _audit_parameters(name, parameters),
                        "Configured research credit budget blocked the provider request.",
                        "denied",
                    )
                return {"success": False, "error": str(e)}
            logger.error(f"Tool execution error: {name} — {e}")
            if db:
                await audit_tool_execution(
                    db,
                    name,
                    _audit_parameters(name, parameters),
                    str(e),
                    "error",
                )
            return {"success": False, "error": str(e)}

    def _register_defaults(self):
        """Register all default tools."""
        from app.tools.app_launcher import launch_app
        from app.tools.file_ops import read_file, write_file, list_directory, create_directory, get_file_info
        from app.tools.web_tools import open_url, search_web
        from app.tools.browser_tools import (
            automationexercise_search,
            blazedemo_search,
            restfulbooker_lookup,
            saucedemo_catalog,
        )
        from app.tools.olostep_tools import (
            olostep_answer,
            olostep_crawl,
            olostep_map,
            olostep_scrape,
            olostep_search,
        )
        from app.tools.music import play_music
        from app.tools.media_control import control_media
        from app.tools.system_tools import get_system_info, get_time

        self.register("launch_app", "Launch an allowlisted application", "system", launch_app)
        self.register("open_url", "Open a URL in the default browser", "web", open_url)
        self.register("read_file", "Read file contents", "files", read_file)
        self.register("write_file", "Write content to a file", "files", write_file, requires_confirmation=True)
        self.register("list_directory", "List directory contents", "files", list_directory)
        self.register("create_directory", "Create a directory", "files", create_directory, requires_confirmation=True)
        self.register("get_file_info", "Get file metadata", "files", get_file_info)
        self.register("get_system_info", "Get system metrics", "system", get_system_info)
        self.register("get_time", "Get current time and date", "utility", get_time)
        self.register(
            "search_web",
            "Research current web information using Olostep when enabled, with an explicit keyless search fallback.",
            "web",
            search_web,
        )
        self.register(
            "saucedemo_catalog",
            "Search and compare products in the authorized SauceDemo catalog. Read-only; returns untrusted page data.",
            "web",
            saucedemo_catalog,
        )
        self.register(
            "automationexercise_search",
            "Search products on the authorized Automation Exercise demo site. Read-only; returns untrusted page data.",
            "web",
            automationexercise_search,
        )
        self.register(
            "restfulbooker_lookup",
            "List or retrieve synthetic bookings from the authorized Restful Booker demo. Read-only; returns untrusted data.",
            "web",
            restfulbooker_lookup,
        )
        self.register(
            "blazedemo_search",
            "Search flights in the authorized BlazeDemo simulation. Read-only search; does not reserve or purchase a flight.",
            "web",
            blazedemo_search,
        )
        self.register("olostep_search", "Search the web using the configured Olostep provider.", "web", olostep_search)
        self.register("olostep_scrape", "Extract readable content from a validated public URL using Olostep.", "web", olostep_scrape)
        self.register("olostep_answer", "Answer a web research question using Olostep and return citations.", "web", olostep_answer)
        self.register("olostep_map", "Discover a bounded list of URLs from a validated public website using Olostep.", "web", olostep_map)
        self.register("olostep_crawl", "Start a bounded crawl of a validated public website using Olostep.", "web", olostep_crawl)
        self.register("search_music", "Find an unambiguous song match and start playback on YouTube or Spotify", "media", play_music)
        self.register("control_media", "Control the active Windows media session", "media", control_media)


def _is_async(func: Callable) -> bool:
    """Check if a function is async."""
    import asyncio
    return asyncio.iscoroutinefunction(func)


def _audit_parameters(name: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Avoid retaining potentially personal search text in the audit log."""
    if name in {"saucedemo_catalog", "automationexercise_search"}:
        return {**parameters, "query": "[redacted]"}
    if name == "blazedemo_search":
        return {key: "[redacted]" for key in parameters}
    if name in {"search_web", "search_music"}:
        return {**parameters, "query": "[redacted]"}
    if name in {"olostep_search", "olostep_answer"}:
        return {
            key: "[redacted]" if key in {"query", "task"} else value
            for key, value in parameters.items()
        }
    if name in {"olostep_scrape", "olostep_map", "olostep_crawl"}:
        return {key: "[redacted]" for key in parameters}
    return parameters


# Singleton
tool_registry = ToolRegistry()
