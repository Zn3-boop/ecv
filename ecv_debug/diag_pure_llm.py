"""诊断脚本：复现 test_pure_llm_steps_reach_completed 的完整图执行，输出各步骤终态。
不修改任何库代码/测试代码。仅供证据采集。"""
import asyncio
import os
import sys

os.environ["LLM_MODE"] = "mock"
os.environ["GRAPH_ENV"] = "dev"
os.environ["TASK_PLAN_ENABLED"] = "true"

sys.path.insert(0, r"D:\ecv\apps\server")
sys.path.insert(0, r"D:\ecv\apps\server\app\services\graph\tests")

from unittest.mock import AsyncMock, MagicMock, patch

# 复用测试文件里的 mock 工厂，避免复制字符串漂移
from test_e2e_dynamic_planning import (
    RAW_QUERY_QINGHAI,
    _make_global_plan_qinghai,
    _make_sub_plan,
    _make_plot_result,
    _make_content_gen_result,
    _make_web_search_ok,
)
from app.services.graph.graph import build_agent_graph, build_invoke_config
from app.services.graph.state import init_state


async def main():
    with patch("app.services.llm.client.task_plan_global_llm",
               new=AsyncMock(return_value=_make_global_plan_qinghai())), \
         patch("app.services.llm.client.task_plan_sub_plan_llm",
               new=AsyncMock(side_effect=lambda task, hist: _make_sub_plan(task.get("description", "")))), \
         patch("app.services.llm.client.task_execute_llm",
               new=AsyncMock(return_value="A" * 200)), \
         patch("app.services.tools.executor._execute_single_tool",
               new=AsyncMock(side_effect=_fake_execute)), \
         patch("app.services.rag.get_rag_service") as mock_get_rag:
        rag_instance = MagicMock()
        rag_instance.query = AsyncMock(return_value={
            "retrieval": {"results": [{"content": "青海高原智慧农牧平台预算数据", "score": 0.92}], "evidence_map": {}},
            "context": {"context": "项目预算占比：硬件45%、软件25%、运维20%、培训10%。传感器3200个，边缘节点86个。",
                        "evidence_ids": ["ev_001", "ev_002"], "should_refuse": False},
            "contradiction": {"has_contradiction": False},
        })
        mock_get_rag.return_value = rag_instance

        graph = build_agent_graph(interrupt_before_approval=False)
        state = init_state(RAW_QUERY_QINGHAI, session_id="diag_pure_llm", user_id="test_user")
        config = build_invoke_config(
            user_id="test_user",
            session_id=state["session_id"],
            trace_id=state["trace_id"],
            recursion_limit=100,
        )
        result = await graph.ainvoke(state, config=config)

    items = result.get("task_plan_items", [])
    print("=== task_plan_status:", result.get("task_plan_status", ""))
    print("=== memory_summary len:", len(result.get("memory_summary", "")))
    print("=== last_error:", result.get("last_error"))
    print("=== history_log tail:")
    for h in result.get("history_log", [])[-12:]:
        print("   |", h)
    print("=== items snapshot:")
    for it in items:
        print(f"   step={it.get('step_index')} status={it.get('status')!r} "
              f"tool_name={it.get('tool_name', '')!r} is_dynamic={bool(it.get('is_dynamic', False))} "
              f"retry={it.get('retry_count', 0)} desc={it.get('description', '')[:30]!r}")
    pending = [it for it in items if it.get("status") == "pending"]
    print("=== len(items):", len(items), " pending:", len(pending))


def _fake_execute(name: str, args: dict) -> dict:
    if name == "algo:plot":
        return _make_plot_result()
    if name == "content:generate":
        return _make_content_gen_result()
    if name == "image:screenshot":
        return {"ok": True, "data": "screenshot saved", "output_path": "/tmp/screenshot.png", "content_length": 100}
    if name == "image:ocr":
        return {"ok": True, "data": "OCR识别结果：项目概述...", "content_length": 300}
    if name == "web:search":
        return _make_web_search_ok()
    return {"ok": True, "data": "default mock result", "content_length": 200}


if __name__ == "__main__":
    asyncio.run(main())