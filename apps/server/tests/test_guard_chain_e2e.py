"""
Q2 Fail-Open 漏洞修复 —— 真实链路端到端回归测试。

覆盖完整调用链（而非单测某个函数）：
    POST /tools/execute (API 层)
      -> execute_tool_calls (executor)
        -> _execute_single_tool
          -> _guard_dispatch_tool_call (护栏 hook，放行)
          -> _validate_tool_params (放行)
          -> _guard_pre_check (路径穿越 -> 拦截)
          -> _make_guard_blocked_result (按 schema 统一构造拒绝对象，Q2 修复点)
          -> _wrap_raw_result (包装)
        -> json.dumps 进 content
      -> _tool_result_ok(content_raw) 判 success

修复前：guard 拦了，但缺 ok 字段 + raw.get("ok", True) Fail-Open，
        拦截被包装成 status=success，API 层误报 success=True。
修复后：拦截出口统一构造 ok=False/blocked=True/status="blocked"，
        消费者侧 data.blocked 优先兜底，全链路正确上报 success=False。
"""

from __future__ import annotations

import json
import os
import sys

os.environ.setdefault("GRAPH_ENV", "dev")
os.environ.setdefault("LLM_MODE", "mock")

import pytest
from httpx import ASGITransport, AsyncClient


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _make_tools_app():
    from fastapi import FastAPI
    from app.api.tools import router

    app = FastAPI()
    app.include_router(router)
    return app


class TestGuardChainEndToEnd:
    """走真实 /tools/execute HTTP 链路，验证拦截不被包装层吞掉。"""

    @pytest.mark.anyio
    async def test_path_traversal_reported_as_failure(self):
        """路径穿越拦截：API 层必须上报 success=False，不能被 Fail-Open 包装成成功。"""
        app = _make_tools_app()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            payload = {
                "commands": [
                    {
                        "toolName": "content:generate",
                        "params": {
                            "task": "越界写入测试",
                            "content_type": "md",
                            "content": "hello",
                            "output_path": "..\\..\\evil.txt",
                        },
                    }
                ]
            }
            resp = await ac.post("/tools/execute", json=payload)
        assert resp.status_code == 200
        body = resp.json()
        item = body["results"][0]
        assert item["success"] is False, (
            f"路径穿越拦截被误报为成功，拦截信号被包装层吞掉。实际返回: {item}"
        )
        raw = item["result"]
        parsed = raw if isinstance(raw, dict) else json.loads(raw)
        data = parsed.get("data") or {}
        assert data.get("blocked") is True or parsed.get("blocked") is True
        assert data.get("ok") is False or parsed.get("ok") is False

    @pytest.mark.anyio
    async def test_ssrf_blocked_reported_as_failure(self):
        """SSRF 拦截同样走真实链路，终判 success=False。"""
        app = _make_tools_app()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            payload = {
                "commands": [
                    {
                        "toolName": "app:launch",
                        "params": {
                            "path": "msedge.exe",
                            "url": "http://169.254.169.254/latest/meta-data/",
                        },
                    }
                ]
            }
            resp = await ac.post("/tools/execute", json=payload)
        assert resp.status_code == 200
        item = resp.json()["results"][0]
        assert item["success"] is False, (
            f"SSRF 拦截被误报为成功。实际返回: {item}"
        )
