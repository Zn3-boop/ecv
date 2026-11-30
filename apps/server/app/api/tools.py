
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.automation import Command, parse_user_command
from app.services.tool_registry import ToolCategory, tool_registry
from app.services.tools.executor import execute_tool_calls

router = APIRouter(prefix="/tools", tags=["tools"])


def _tool_result_ok(content_raw: Any) -> bool:
    """从工具返回体里解析真实成功标记。

    执行器返回的是 JSON 字符串，结构有两种：
    - 结构化包装：``{"status": "success", "summary": ..., "data": {"ok": true}}``
    - 兼容旧格式：``{"ok": false, "error": ...}``
    此前该端点直接把 ``success`` 写死为 True，导致被安全预检拦下的调用
    也显示成功，前端与调用方无法区分「执行成功」与「被拦截」。
    """
    try:
        parsed = json.loads(content_raw) if isinstance(content_raw, str) else content_raw
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    data = parsed.get("data")
    if isinstance(data, dict):
        # 安全预检拦截优先判定：即使外层被包装成 status=success，blocked/error 仍代表失败
        if data.get("blocked") is True:
            return False
        if isinstance(data.get("ok"), bool):
            return bool(data["ok"])
    if isinstance(parsed.get("ok"), bool):
        return bool(parsed["ok"])
    if parsed.get("status") == "success":
        return True
    return not parsed.get("error")


class ToolDescriptor(BaseModel):
    name: str
    description: str
    category: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    requires_confirmation: bool = False
    command_type: str = "read"
    risk: str = "low"
    recommended: bool = False
    examples: list[str] = Field(default_factory=list)


class ToolListResponse(BaseModel):
    items: list[ToolDescriptor] = Field(default_factory=list)


class ToolSuggestRequest(BaseModel):
    text: str = Field(..., min_length=1, description="User natural language request")


class ToolSuggestResponse(BaseModel):
    analysis: str
    reply_text: str
    matched_tools: list[ToolDescriptor] = Field(default_factory=list)
    commands: list[Command] = Field(default_factory=list)


def _serialize_tool(tool) -> ToolDescriptor:
    return ToolDescriptor(
        name=tool.name,
        description=tool.description,
        category=tool.category.value if isinstance(tool.category, ToolCategory) else str(tool.category),
        parameters=tool.parameters,
        requires_confirmation=tool.requires_confirmation,
        command_type=tool.command_type,
        risk=tool.risk,
        recommended=tool.recommended,
        examples=tool.examples,
    )


@router.get("", response_model=ToolListResponse)
async def list_tools(category: str | None = Query(default=None)):
    resolved_category = None
    if category:
        try:
            resolved_category = ToolCategory(category)
        except ValueError:
            resolved_category = None

    items = [_serialize_tool(tool) for tool in tool_registry.list_tools(resolved_category)]
    return ToolListResponse(items=items)


@router.post("/suggest", response_model=ToolSuggestResponse)
async def suggest_tools(payload: ToolSuggestRequest):
    analysis, commands, reply_text = parse_user_command(payload.text)
    matched_tools = [_serialize_tool(tool) for tool in tool_registry.match_tools(payload.text)]
    return ToolSuggestResponse(
        analysis=analysis,
        reply_text=reply_text,
        matched_tools=matched_tools,
        commands=commands,
    )


class ToolExecuteRequest(BaseModel):
    commands: list[dict[str, Any]] = Field(default_factory=list, description="要执行的命令列表")


class ToolExecuteResponse(BaseModel):
    success: bool = True
    results: list[dict[str, Any]] = Field(default_factory=list)
    message: str = ""


@router.post("/execute", response_model=ToolExecuteResponse)
async def execute_tools(payload: ToolExecuteRequest):
    """执行命令列表，返回执行结果"""
    if not payload.commands:
        return ToolExecuteResponse(success=False, message="没有要执行的命令")
    
    results = []
    for i, cmd in enumerate(payload.commands):
        tool_name = cmd.get("toolName") or cmd.get("tool") or cmd.get("name", "")
        params = cmd.get("params") or cmd.get("arguments") or {}
        
        # 调用 executor 执行工具
        try:
            tool_calls = [{
                "id": f"call_{i}",
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps(params) if isinstance(params, dict) else str(params),
                }
            }]
            result = await execute_tool_calls(tool_calls)
            if result:
                content_raw = result[0].get("content", "")
                results.append({
                    "tool": tool_name,
                    "success": _tool_result_ok(content_raw),
                    "result": content_raw,
                })
            else:
                results.append({
                    "tool": tool_name,
                    "success": False,
                    "error": "执行返回为空",
                })
        except Exception as e:
            results.append({
                "tool": tool_name,
                "success": False,
                "error": str(e),
            })
    
    return ToolExecuteResponse(
        success=all(r.get("success", False) for r in results),
        results=results,
        message=f"执行了 {len(results)} 个命令",
    )
