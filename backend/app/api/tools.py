"""Tools API endpoints."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Any
from fastapi import HTTPException

from app.core.database import get_db
from app.tools.registry import tool_registry

router = APIRouter()


class ToolExecuteRequest(BaseModel):
    tool_name: str
    parameters: dict[str, Any] = {}

    model_config = {"extra": "forbid"}

    @field_validator("tool_name")
    @classmethod
    def require_tool_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Tool name cannot be empty")
        return value


DIRECTLY_EXECUTABLE_TOOLS = {
    "get_time",
    "get_system_info",
    "search_web",
    "saucedemo_catalog",
    "automationexercise_search",
    "restfulbooker_lookup",
    "blazedemo_search",
}


@router.get("/tools")
async def list_tools():
    """List available tools."""
    return tool_registry.list_tools()


@router.post("/tools/execute")
async def execute_tool(request: ToolExecuteRequest, db: AsyncSession = Depends(get_db)):
    """Execute only explicitly safe, read-only tools through this direct API."""
    tool_info = tool_registry.get_tool_info(request.tool_name)
    if not tool_info:
        raise HTTPException(status_code=404, detail=f"Unknown tool: {request.tool_name}")
    if request.tool_name not in DIRECTLY_EXECUTABLE_TOOLS:
        raise HTTPException(
            status_code=403,
            detail="This tool cannot execute through the direct API; use the JARVIS approval workflow.",
        )

    result = await tool_registry.execute_tool(
        request.tool_name,
        request.parameters,
        db=db,
        confirmed=False,
    )
    return result
