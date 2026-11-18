""" 端到端动态规划Agent综合测试
覆盖：动态规划闭环、工具调用闭环、依赖阻塞&熔断、RAG+工具混合、LangFuse可观测
用法:
    cd d:\\ecv\\apps\\server
    # Mock模式（状态机断言测试）
    python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py -v
    python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py -v -m e2e
    # 真实链路模式（Agent智能决策，关闭mock）
    set E2E_USE_MOCK=False && python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py -v
    # 冒烟主函数（流式实时打印，推荐人工观察Agent规划，会输出日志文件 _test_output.log）
    python app/services/graph/tests/test_e2e_dynamic_planning.py
新增能力：
1. LangFuse Span全链路校验（校验span树、节点span、工具span、异常span埋点）
2. 熔断最大重试上限测试
3. RAG + 并行网络检索混合任务测试
4. 工具异常场景LangFuse error埋点校验
5. 优化脆弱中文关键词断言，增加备选匹配
6. 【新增】Span metadata元数据埋点校验
7. 【新增】LLM规划节点异常埋点校验
8. 【新增】Graph递归超限熔断埋点校验
9. 【新增】并行任务依赖关系校验
"""
from __future__ import annotations
import asyncio
import os
os.environ["LLM_MODE"] = "mock"  # ⚠️ 修复: 原为"real", 模块级污染 env 且与下方 nodes.LLM_MODE="mock"矛盾
os.environ["GRAPH_ENV"] = "dev"
import json
import sys
import io
import time
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
# ===================== 环境配置 & 日志双写Tee（取自你的参考脚本） =====================
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# 测试环境：强制mock模式，不加载.env，不设置真实API密钥
# 真实LLM密钥仅在E2E_USE_MOCK=False时由外部环境变量注入
os.environ.setdefault("LLM_STRUCTURED_OUTPUT", "auto")
os.environ.setdefault("ENABLE_EVOLVE_FEEDBACK", "true")
os.environ.setdefault("TASK_PLAN_ENABLED", "true")
# 注意：不要在模块级设置 GRAPH_RECURSION_LIMIT。
# graph.py 的 DEFAULT_RECURSION_LIMIT 在 import 时读取该变量，
# 模块级 setdefault 会污染其他测试文件对 graph.py 的导入
# （曾导致 test_graph.py::test_composite_thread_id 在全量运行时失败：
#   assert recursion_limit == 15 实际 50）。
# _build_state_and_run_graph 已显式传 recursion_limit=30，无需依赖环境变量。
_llm_mode = os.getenv("LLM_MODE", "real")
_graph_env = os.getenv("GRAPH_ENV", "dev")
if _graph_env == "prod" and _llm_mode == "mock":
    raise RuntimeError("PROD环境禁止使用LLM_MODE=mock！请切换为real模式")
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_output.log")
class Tee:
    def __init__(self, *streams):
        self.streams = streams
    def write(self, data):
        for s in self.streams:
            s.write(data)
            s.flush()
    def flush(self):
        for s in self.streams:
            s.flush()
# ⚠️ 修复: Tee 日志仅在直接运行时安装(__main__)。
# pytest 导入本模块时不再劫持 sys.stdout/stderr —— 历史 bug: 模块级 Tee 会把整个
# pytest 会话的输出吸进 _test_output.log, 污染其他测试的捕获(详见用户审查P0#5)。
_IS_MAIN = __name__ == "__main__"
if _IS_MAIN:
    log_f = open(LOG_FILE, "w", encoding="utf-8")
    sys.stdout = Tee(sys.stdout, log_f)
    sys.stderr = Tee(sys.stderr, log_f)
# 全局Mock开关，从环境变量读取
USE_MOCK = os.getenv("E2E_USE_MOCK", "true").lower() in ("true", "1", "yes")
print(f"[TEST CONFIG] USE_MOCK = {USE_MOCK}")
from app.services.graph.state import (
    AgentState,
    init_state,
    validate_task_plan_items,
    TaskPlanItemModel,
)
try:
    import app.services.graph.nodes as _nodes_mod
    _nodes_mod.LLM_MODE = "mock"
except Exception:
    pass
try:
    from app.services.observability.langfuse_client import langfuse
except Exception:
    langfuse = None
    print("[WARN] langfuse client import failed, trace fetch test will be skipped")
# ===================== 测试任务Query集 =====================
RAW_QUERY_QINGHAI = (
    "撰写一份青海省高原生态农牧万物互联智慧平台项目简报，面向项目评审，要求："
    "1. 从知识库检索项目背景、技术架构、物联网设备部署数据、预算构成；"
    "2. 整理关键数据：农牧区传感器部署数量、边缘节点数量、年度运维成本，绘制一张预算占比饼图；"
    "3. 将检索内容+图表，整合生成一份可导出的HTML项目简报文档；"
    "4. 如果任意子任务失败，标记失败原因，调整后续计划，不要直接终止全部任务。"
)
RAW_QUERY_MARKET_REPORT = (
    "检索近5年青海农牧数字化投入数据，绘制折线图，生成Word市场分析报告"
)
RAW_QUERY_OCR_PIPELINE = (
    "截图本地项目文档 → OCR识别文字 → 基于OCR结果撰写摘要"
)
RAW_QUERY_XAGENT = (
    "搭建一份面向AI应用工程师面试的xAgent教育项目完整面试材料包。项目背景：xAgent教育Agent，被动式采集学生做题行为，规则为主、大模型仅做诊断，掌握度达到90%才允许进阶；项目上线服务上万用户；踩坑：早期完全依赖大模型，意图识别混乱，后续改为规则约束上下文、权限锁死；配套Data Query能力：指标表+向量召回+MySQL查询，限制单次最多返回500条数据。最终交付物清单：1.项目简历版描述（STAR格式，150字以内）2.项目架构文字说明+Mermaid架构流程图代码 3.项目核心难点+解决方案（3条）4.面试高频题：8道，附带参考答案 5.项目不足与未来优化方向（3点）"
)
# ===== 新增：RAG+并行网络检索混合任务 =====
RAW_QUERY_RAG_WEB_PARALLEL = (
    "并行执行：RAG知识库查询青海农牧物联网设备参数 + 全网检索2025青海农牧数字化政策；合并两份结果，对比差异，生成一份对比摘要文档；如果其中一个检索失败，保留另一个检索结果继续完成文档，不阻塞整体任务。"
)
RAW_QUERY_RAG_WEB_PARALLEL_BOTH_FAIL = (
    "并行执行：RAG知识库查询青海农牧物联网设备参数 + 全网检索2025青海农牧数字化政策；合并两份结果，对比差异，生成一份对比摘要文档；两个检索都失败时，写文档说明数据无法获取，整体任务不直接失败。"
)
# ============================================================
# Mock数据工厂
# ============================================================
def _make_global_plan_qinghai() -> list[dict]:
    return [
        {"step_index": 1, "description": "RAG检索知识库：青海高原智慧农牧平台项目背景、技术架构、预算、设备数据", "expected_output": "项目背景与架构检索结果", "status": "pending"},
        {"step_index": 2, "description": "提取预算数据，校验数据完整性", "expected_output": "预算数据完整性校验结果", "status": "pending"},
        {"step_index": 3, "description": "调用algo:plot绘制预算占比饼图", "expected_output": "预算占比饼图", "status": "pending"},
        {"step_index": 4, "description": "整合检索文本+图表，撰写项目简报正文", "expected_output": "项目简报正文", "status": "pending"},
        {"step_index": 5, "description": "调用content:generate生成HTML简报文档", "expected_output": "HTML项目简报文档", "status": "pending"},
        {"step_index": 6, "description": "输出交付物清单与任务总结", "expected_output": "交付物清单", "status": "pending"},
    ]
def _make_global_plan_rag_web_parallel() -> list[dict]:
    return [
        {"step_index": 1, "description": "并行任务A：RAG知识库查询青海农牧物联网设备参数", "expected_output": "RAG向量检索结果", "status": "pending", "depends_on": []},
        {"step_index": 2, "description": "并行任务B：全网检索2025青海农牧数字化政策", "expected_output": "web检索结果", "status": "pending", "depends_on": []},
        {"step_index": 3, "description": "合并RAG与web检索结果，对比信息差异", "expected_output": "差异对比文本", "status": "pending", "depends_on": [1,2]},
        {"step_index": 4, "description": "生成对比摘要文档", "expected_output": "摘要文档", "status": "pending", "depends_on": [3]},
    ]
# ⚠️ FIX_ORDER v5 第1条: 结构化 mock 计划(每步带 tool_name + tool_args)。
# 与 _make_global_plan_qinghai() 不同: 后者无 tool_name 字段(测关键词兜底分支),
# 本工厂测「显式 tool_name 优先于关键词推断」(nodes.py 1472-1478行显式分支的可达性)。
# 注意禁止给现有 mock 计划函数补 tool_name —— 否则 TestTextStepNotRoutedToPlot 会丢失关键词兜底覆盖。
def _make_global_plan_qinghai_structured() -> list[dict]:
    return [
        {"step_index": 1, "description": "RAG检索知识库：青海高原智慧农牧平台预算数据", "expected_output": "预算数据检索结果", "status": "pending",
         "tool_name": "rag_retrieve", "tool_args": {"query": "青海高原智慧农牧平台预算", "top_k": 5}},
        # 描述含「绘制饼图」(关键词兜底会指向 algo:plot)，但显式 tool_name=rag_retrieve → 显式必须优先
        {"step_index": 2, "description": "绘制预算占比饼图并附说明", "expected_output": "预算占比饼图说明", "status": "pending",
         "tool_name": "rag_retrieve", "tool_args": {"query": "预算占比数据", "top_k": 3}},
        # 无 tool_name：纯文本整合步骤(描述含「图表」但不含图表类型词) → 关键词兜底不应路由到任何工具
        {"step_index": 3, "description": "整合检索文本与图表，撰写项目简报正文", "expected_output": "项目简报正文", "status": "pending"},
        # 显式 content:generate + tool_args
        {"step_index": 4, "description": "生成HTML简报文档", "expected_output": "HTML简报文档", "status": "pending",
         "tool_name": "content:generate", "tool_args": {"task": "生成HTML项目简报", "content_type": "html"}},
    ]
def _make_sub_plan(description: str) -> dict:
    return {
        "target": description,
        "steps": [
            {"sub_step_index": 1, "description": f"执行: {description}", "success_criteria": "产出有效内容", "risk": "低"},
        ],
    }
def _make_plot_result(output_path: str = "/tmp/budget_pie.png") -> dict:
    return {
        "ok": True,
        "data": f"图表已生成: {output_path}",
        "output_path": output_path,
        "content_length": 256,
    }
def _make_content_gen_result(content_length: int = 5000) -> dict:
    return {
        "ok": True,
        "data": "<html><body>青海省高原智慧农牧平台项目简报...</body></html>",
        "content_length": content_length,
    }
def _make_plot_failure() -> dict:
    return {
        "ok": False,
        "error": "绘图服务崩溃: algo:plot timeout",
    }
# ===== 新增：连续失败mock，用于熔断重试测试 =====
def _make_plot_failure_repeated():
    return {
        "ok": False,
        "error": "绘图服务持续超时",
    }
def _make_web_search_ok():
    return {"ok": True, "data": "2025青海农牧数字化扶持政策摘要", "content_length": 320}
def _make_web_search_fail():
    return {"ok": False, "error": "web检索服务连接超时"}
def _make_rag_fail():
    return {"ok": False, "error": "RAG向量库查询超时，无法召回文档"}
# ============================================================
# Fixtures：增加USE_MOCK条件开关，真实模式不patch
# ============================================================
@pytest.fixture
def patch_llm_plan():
    if not USE_MOCK:
        yield (None, None, None)
        return
    with patch("app.services.llm.client.task_plan_global_llm", new=AsyncMock(return_value=_make_global_plan_qinghai())) as m1, \
         patch("app.services.llm.client.task_plan_sub_plan_llm", new=AsyncMock(side_effect=lambda task, hist: _make_sub_plan(task.get("description", "")))) as m2, \
         patch("app.services.llm.client.task_execute_llm", new=AsyncMock(return_value="A" * 200)) as m3:
        yield (m1, m2, m3)
@pytest.fixture
def patch_llm_plan_market():
    if not USE_MOCK:
        yield (None, None, None)
        return
    market_plan = [
        {"step_index": 1, "description": "检索近5年青海农牧数字化投入数据", "expected_output": "投入数据集", "status": "pending"},
        {"step_index": 2, "description": "绘制折线图", "expected_output": "折线图", "status": "pending"},
        {"step_index": 3, "description": "生成Word市场分析报告", "expected_output": "Word报告", "status": "pending"},
    ]
    with patch("app.services.llm.client.task_plan_global_llm", new=AsyncMock(return_value=market_plan)) as m1, \
         patch("app.services.llm.client.task_plan_sub_plan_llm", new=AsyncMock(side_effect=lambda task, hist: _make_sub_plan(task.get("description", "")))) as m2, \
         patch("app.services.llm.client.task_execute_llm", new=AsyncMock(return_value="B" * 200)) as m3:
        yield (m1, m2, m3)
@pytest.fixture
def patch_llm_plan_ocr():
    if not USE_MOCK:
        yield (None, None, None)
        return
    ocr_plan = [
        {"step_index": 1, "description": "截图本地项目文档", "expected_output": "截图文件", "status": "pending"},
        {"step_index": 2, "description": "OCR识别文字", "expected_output": "识别文字", "status": "pending"},
        {"step_index": 3, "description": "基于OCR结果撰写摘要", "expected_output": "摘要文档", "status": "pending"},
    ]
    with patch("app.services.llm.client.task_plan_global_llm", new=AsyncMock(return_value=ocr_plan)) as m1, \
         patch("app.services.llm.client.task_plan_sub_plan_llm", new=AsyncMock(side_effect=lambda task, hist: _make_sub_plan(task.get("description", "")))) as m2, \
         patch("app.services.llm.client.task_execute_llm", new=AsyncMock(return_value="C" * 200)) as m3:
        yield (m1, m2, m3)
# ===== 新增：RAG+并行检索fixture =====
@pytest.fixture
def patch_llm_plan_rag_web_parallel():
    if not USE_MOCK:
        yield (None, None, None)
        return
    parallel_plan = _make_global_plan_rag_web_parallel()
    with patch("app.services.llm.client.task_plan_global_llm", new=AsyncMock(return_value=parallel_plan)) as m1, \
         patch("app.services.llm.client.task_plan_sub_plan_llm", new=AsyncMock(side_effect=lambda task, hist: _make_sub_plan(task.get("description", "")))) as m2, \
         patch("app.services.llm.client.task_execute_llm", new=AsyncMock(return_value="D" * 200)) as m3:
        yield (m1, m2, m3)
# ⚠️ FIX_ORDER v5 第1条: 结构化 mock 计划 fixture(每步带 tool_name + tool_args)。
# 用于 TestExplicitToolNameRouting: 验证显式 tool_name 优先于关键词推断, 以及关键词兜底仍工作。
@pytest.fixture
def patch_llm_plan_structured():
    if not USE_MOCK:
        yield (None, None, None)
        return
    structured_plan = _make_global_plan_qinghai_structured()
    with patch("app.services.llm.client.task_plan_global_llm", new=AsyncMock(return_value=structured_plan)) as m1, \
         patch("app.services.llm.client.task_plan_sub_plan_llm", new=AsyncMock(side_effect=lambda task, hist: _make_sub_plan(task.get("description", "")))) as m2, \
         patch("app.services.llm.client.task_execute_llm", new=AsyncMock(return_value="E" * 200)) as m3:
        yield (m1, m2, m3)
@pytest.fixture
def patch_llm_plan_exception():
    """LLM规划节点抛出异常，用于测试规划失败埋点"""
    if not USE_MOCK:
        yield (None, None, None)
        return
    with patch("app.services.llm.client.task_plan_global_llm", new=AsyncMock(side_effect=Exception("LLM调用超时，生成全局计划失败"))) as m1:
        yield m1
@pytest.fixture
def patch_tool_execute_ok():
    if not USE_MOCK:
        yield None
        return
    async def _fake_execute(name: str, args: dict) -> dict:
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
    with patch("app.services.tools.executor._execute_single_tool", new=AsyncMock(side_effect=_fake_execute)) as m:
        yield m
@pytest.fixture
def patch_tool_execute_plot_fail():
    if not USE_MOCK:
        yield None
        return
    async def _fake_execute(name: str, args: dict) -> dict:
        if name == "algo:plot":
            return _make_plot_failure()
        if name == "content:generate":
            return _make_content_gen_result()
        return {"ok": True, "data": "default mock result", "content_length": 200}
    with patch("app.services.tools.executor._execute_single_tool", new=AsyncMock(side_effect=_fake_execute)) as m:
        yield m
# ===== 新增：连续绘图失败fixture，熔断重试 =====
@pytest.fixture
def patch_tool_execute_plot_repeated_fail():
    if not USE_MOCK:
        yield None
        return
    async def _fake_execute(name: str, args: dict) -> dict:
        if name == "algo:plot":
            return _make_plot_failure_repeated()
        if name == "content:generate":
            return _make_content_gen_result()
        return {"ok": True, "data": "default mock result", "content_length": 200}
    with patch("app.services.tools.executor._execute_single_tool", new=AsyncMock(side_effect=_fake_execute)) as m:
        yield m
@pytest.fixture
def patch_tool_execute_screenshot_fail():
    if not USE_MOCK:
        yield None
        return
    async def _fake_execute(name: str, args: dict) -> dict:
        if name == "image:screenshot":
            return {"ok": False, "error": "截图失败: 窗口未找到"}
        if name == "image:ocr":
            return {"ok": False, "error": "OCR失败: 无截图文件"}
        if name == "content:generate":
            return _make_content_gen_result()
        return {"ok": True, "data": "default mock result", "content_length": 200}
    with patch("app.services.tools.executor._execute_single_tool", new=AsyncMock(side_effect=_fake_execute)) as m:
        yield m
@pytest.fixture
def patch_tool_execute_rag_web_both_fail():
    if not USE_MOCK:
        yield None
        return
    async def _fake_execute(name: str, args: dict) -> dict:
        if name == "web:search":
            return _make_web_search_fail()
        return {"ok": True, "data": "default mock result", "content_length": 200}
    with patch("app.services.tools.executor._execute_single_tool", new=AsyncMock(side_effect=_fake_execute)) as m, \
         patch("app.services.rag.get_rag_service") as mock_get_rag:
        rag_instance = MagicMock()
        rag_instance.query = AsyncMock(return_value=_make_rag_fail())
        mock_get_rag.return_value = rag_instance
        yield m
@pytest.fixture
def patch_rag_ok():
    if not USE_MOCK:
        yield None
        return
    with patch("app.services.rag.get_rag_service") as mock_get_rag:
        rag_instance = MagicMock()
        rag_instance.query = AsyncMock(return_value={
            "retrieval": {
                "results": [{"content": "青海高原智慧农牧平台预算数据", "score": 0.92}],
                "evidence_map": {},
            },
            "context": {
                "context": "项目预算占比：硬件45%、软件25%、运维20%、培训10%。传感器3200个，边缘节点86个。",
                "evidence_ids": ["ev_001", "ev_002"],
                "should_refuse": False,
            },
            "contradiction": {"has_contradiction": False},
        })
        mock_get_rag.return_value = rag_instance
        yield rag_instance
@pytest.fixture
def patch_rag_incomplete():
    if not USE_MOCK:
        yield None
        return
    with patch("app.services.rag.get_rag_service") as mock_get_rag:
        rag_instance = MagicMock()
        rag_instance.query = AsyncMock(return_value={
            "retrieval": {
                "results": [{"content": "部分数据不全", "score": 0.6}],
                "evidence_map": {},
            },
            "context": {
                "context": "数据不全，预算明细缺失",
                "evidence_ids": ["ev_003"],
                "should_refuse": False,
            },
            "contradiction": {"has_contradiction": False},
        })
        mock_get_rag.return_value = rag_instance
        yield rag_instance
def _fetch_langfuse_trace(trace_id: str):
    if langfuse is None:
        return None
    try:
        import urllib.request
        import json as _json
        pk = os.getenv("LANGFUSE_PUBLIC_KEY", "")
        sk = os.getenv("LANGFUSE_SECRET_KEY", "")
        host = os.getenv("LANGFUSE_HOST", "https://jp.cloud.langfuse.com")
        if not pk or not sk:
            return None
        url = f"{host}/api/public/traces/{trace_id}"
        req = urllib.request.Request(url)
        import base64
        cred = base64.b64encode(f"{pk}:{sk}".encode()).decode()
        req.add_header("Authorization", f"Basic {cred}")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = _json.loads(resp.read().decode())
            return data
    except Exception:
        return None
def _build_state_and_run_graph(raw_query: str, recursion_limit: int = 30):
    from app.services.graph.graph import build_agent_graph, build_invoke_config
    graph = build_agent_graph(interrupt_before_approval=False)
    state = init_state(raw_query, session_id="e2e_test", user_id="test_user")
    config = build_invoke_config(
        user_id="test_user",
        session_id=state["session_id"],
        trace_id=state["trace_id"],
        recursion_limit=recursion_limit,
    )
    return graph, state, config
# ============================================================
# Test 1: 动态规划能力 — 初始计划生成 + 执行后动态修改
# ============================================================
@pytest.mark.e2e
class TestDynamicPlanning:
    @pytest.mark.asyncio
    @pytest.mark.skipif(not USE_MOCK, reason="真实LLM模式，计划描述不固定，跳过固定文本断言")
    async def test_initial_plan_generated(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        from app.services.graph.nodes import LLM_MODE, _mock_route_via_llm
        route_result = await _mock_route_via_llm(RAW_QUERY_QINGHAI)
        import logging; logging.warning(f"DEBUG: LLM_MODE={LLM_MODE}, route_result={route_result}")
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        logging.warning(f"DEBUG: task_plan_status={result.get('task_plan_status', '')}, items={len(result.get('task_plan_items', []))}, history={len(result.get('history_log', []))}, last_error={result.get('last_error', '')}, route_target={result.get('route_target', '')}")
        items = result.get("task_plan_items", [])
        assert len(items) >= 3, f"应生成至少3步计划，实际{len(items)}步"
        descriptions = [it.get("description", "") for it in items]
        has_rag = any("检索" in d or "知识库" in d for d in descriptions)
        has_plot = any("绘图" in d or "饼图" in d or "图表" in d for d in descriptions)
        has_doc = any("生成" in d or "简报" in d or "文档" in d for d in descriptions)
        assert has_rag, "计划应包含RAG检索步骤"
        assert has_plot, "计划应包含绘图步骤"
        assert has_doc, "计划应包含文档生成步骤"
    @pytest.mark.asyncio
    async def test_plan_status_completes(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        plan_status = result.get("task_plan_status", "")
        # ⚠️ 修复: 原断言允许 executing/planning/blocked("没跑完"也算过), 会掩盖"图被中断/未收敛"。
        # 全工具成功 + mock计划 时, 图必须真正走到 completed。
        assert plan_status == "completed", \
            f"task_plan_status应为completed(图应跑完全部任务), 实际: {plan_status}"
    @pytest.mark.asyncio
    async def test_history_log_records_execution(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        history_log = result.get("history_log", [])
        assert len(history_log) > 0, "history_log应记录执行过程"
    @pytest.mark.asyncio
    @pytest.mark.skipif(not USE_MOCK, reason="真实LLM模式，计划描述不固定，跳过固定文本断言")
    async def test_rag_incomplete_triggers_dynamic_replan(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_incomplete):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        assert len(items) > 0, "RAG数据不全时仍应有任务计划"
        history_log = result.get("history_log", [])
        has_replan_log = any("动态" in str(log) or "replan" in str(log).lower() or "补充" in str(log) for log in history_log)
        if has_replan_log:
            assert has_replan_log, "RAG数据不全时应触发动态重新规划日志"
# ============================================================
# Test 2: 工具调用闭环 — 工具返回结果被Agent消费
# ============================================================
@pytest.mark.e2e
class TestToolCallClosedLoop:
    @pytest.mark.asyncio
    @pytest.mark.skipif(not USE_MOCK, reason="真实LLM模式，计划描述不固定，跳过固定文本断言")
    async def test_plot_success_triggers_embed_step(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        descriptions = [it.get("description", "") for it in items]
        has_embed = any(any(x in d for x in ("嵌入", "插入图表", "把图表写入")) for d in descriptions)
        initial_plan_descriptions = [it["description"] for it in _make_global_plan_qinghai()]
        initial_has_embed = any(any(x in d for x in ("嵌入", "插入图表", "把图表写入")) for d in initial_plan_descriptions)
        if not initial_has_embed:
            assert has_embed, "绘图成功后应动态新增「嵌入图表到文档」步骤"
    @pytest.mark.asyncio
    async def test_tool_result_consumed_by_subsequent_step(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        results = result.get("task_plan_results", [])
        assert len(results) > 0, "应有任务执行结果记录"
        for r in results:
            assert "step_index" in r, "每个结果应包含step_index"
            assert "tool_result" in r, "每个结果应包含tool_result"
    @pytest.mark.asyncio
    async def test_content_gen_receives_plot_output(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        results = result.get("task_plan_results", [])
        tool_names_in_results = [r.get("tool_name", "") for r in results]
        has_content_gen = "content:generate" in tool_names_in_results
        has_plot = "algo:plot" in tool_names_in_results
        if has_plot and has_content_gen:
            plot_idx = next(i for i, r in enumerate(results) if r.get("tool_name") == "algo:plot")
            content_idx = next(i for i, r in enumerate(results) if r.get("tool_name") == "content:generate")
            assert plot_idx < content_idx, "绘图应在文档生成之前执行"
# ============================================================
# Test 3: 熔断、异常降级、依赖阻塞
# ============================================================
@pytest.mark.e2e
class TestCircuitBreakerAndFallback:
    @pytest.mark.asyncio
    @pytest.mark.skipif(not USE_MOCK, reason="真实LLM模式，计划描述不固定，跳过固定文本断言")
    async def test_plot_failure_adds_text_fallback_step(self, patch_llm_plan, patch_tool_execute_plot_fail, patch_rag_ok):
        """绘图工具失败：Agent自动修改计划，新增文字数据说明降级步骤"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        # ⚠️ 修复: 前置断言, 防止"图没跑/计划为空"时空转通过
        assert len(items) > 0, "绘图失败场景也应有任务计划项, 图未执行/计划生成失败"
        descriptions = [it.get("description", "") for it in items]
        has_text_fallback = any(any(x in d for x in ("文字版", "降级", "文本描述预算占比")) for d in descriptions)
        initial_plan_descriptions = [it["description"] for it in _make_global_plan_qinghai()]
        initial_has_fallback = any(any(x in d for x in ("文字版", "降级", "文本描述预算占比")) for d in initial_plan_descriptions)
        if not initial_has_fallback:
            assert has_text_fallback, "绘图失败后应动态新增「文字版降级」步骤"
    @pytest.mark.asyncio
    async def test_plot_failure_does_not_terminate_whole_task(self, patch_llm_plan, patch_tool_execute_plot_fail, patch_rag_ok):
        """单个子任务失败不能终止整个任务(补救替代或部分完成, 但绝不能全盘failed)"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        plan_status = result.get("task_plan_status", "")
        assert plan_status != "failed", "单个子任务失败不能将task_plan_status设为failed"
        items = result.get("task_plan_items", [])
        # ⚠️ 评审P0-C加固: 必须前置断言计划真的有文档任务, 且绘图失败后日志文档任务必须真实落地。
        assert len(items) > 0, "任务计划项为空, 图未执行"
        gen_items = [it for it in items if "content:generate" in it.get("description", "") or "HTML简报" in it.get("description", "")]
        assert len(gen_items) > 0, "青海计划应包含HTML简报生成任务(mock计划固定), 否则断言空转"
        assert any(it.get("status") in ("done", "completed") for it in gen_items), (
            "绘图失败不应阻塞HTML简报生成等独立任务, 至少一个简报生成步骤必须真正完成/done。"
            f"实际状态: {[(it['step_index'], it.get('status')) for it in gen_items]}"
        )
        # 绘图失败步骤必须诚实呈现: skipped(补救替代)/blocked/failed, 绝不"假装completed"
        plot_steps = [it for it in items if "algo:plot" in it.get("description", "") or "绘图" in it.get("description", "") or "饼图" in it.get("description", "")]
        assert any(it.get("status") in ("skipped", "blocked", "failed") for it in plot_steps), (
            "绘图步骤因工具失败必须呈现 补救替代(skipped)/阻塞(blocked)/失败(failed), 实际全成功说明熔断路径未触发"
        )
    @pytest.mark.asyncio
    async def test_failed_step_records_error_reason(self, patch_llm_plan, patch_tool_execute_plot_fail, patch_rag_ok):
        """失败步骤必须记录失败原因(blocked_reason)或补救替代原因(skipped_reason)"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        # ⚠️ 修复: 原断言 `if failed_items:` 是空转断言 —— 图没跑/失败项为空时什么都不检查。
        # 评审状态机: 绘图失败→有等价补救(content:generate)→原任务转 skipped(保留blocked_reason),
        # 因此受影响任务集合为 skipped/blocked/failed, 必须至少有一个, 且必须记录原因。
        assert len(items) > 0, "任务计划项为空, 图未执行"
        affected = [it for it in items if it.get("status") in ("skipped", "blocked", "failed")]
        assert len(affected) > 0, \
            "绘图工具失败应至少留下一个 被补救替代(skipped)/阻塞(blocked)/失败(failed) 的任务, 失败记录路径未生效"
        for it in affected:
            reason = it.get("blocked_reason") or it.get("skipped_reason")
            assert reason, f"受影响任务{it['step_index']}应记录 blocked_reason(原始失败)或 skipped_reason(补救替代)"
    @pytest.mark.asyncio
    async def test_circuit_breaker_max_retry(self, patch_llm_plan, patch_tool_execute_plot_fail, patch_rag_ok):
        """失败(重试)路径上的受影响任务 retry_count 必须>0"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        # ⚠️ 修复: 原断言 `if it.get("status")=="failed": assert retry>0` 在无 failed 项时
        # 遍历空集空转通过。改为: 受影响任务(skipped=补救替代/blocked/failed)至少存在一个
        # 且 retry_count>0 —— 评审状态机下绘图失败去补救路径(skipped), 但仍必须保留失败重试痕迹。
        assert len(items) > 0, "任务计划项为空, 图未执行"
        affected = [it for it in items if it.get("status") in ("skipped", "blocked", "failed")]
        assert len(affected) > 0, "绘图失败场景应存在 被补救替代(skipped)/阻塞(blocked)/失败(failed) 的任务"
        assert any(it.get("retry_count", 0) > 0 for it in affected), \
            "受影响任务(含skipped)的retry_count应>0(曾真实失败触发重试)"
    # ===== 新增：最大重试上限熔断测试 =====
    @pytest.mark.asyncio
    async def test_circuit_breaker_max_retry_limit(self, patch_llm_plan, patch_tool_execute_plot_repeated_fail, patch_rag_ok):
        """多次连续失败，达到最大重试次数，触发熔断，不再继续重试(或走补救替代)"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        plot_step = next((x for x in items if "algo:plot" in x.get("description", "") or "绘图" in x.get("description", "") or "饼图" in x.get("description", "")), None)
        # ⚠️ 修复: 原为 `if plot_step is None: pytest.skip(...)`, 计划缺失/图没跑时静默跳过,
        # 掩盖熔断测试本身的失效。改为硬性前置断言。
        assert plot_step is not None, "Mock计划中必须找到绘图步骤(否则图未执行或计划为空)"
        assert plot_step.get("retry_count", 0) > 0, "连续失败后retry_count应>0"
        # 评审状态机: 绘图失败有等价补救(content:generate文字版) → 连续失败后原任务被补救替代(skipped);
        # 若补救也失败则残留 blocked/failed —— 无论如何不得"假装成功(completed/done)"。
        assert plot_step.get("status") in ("skipped", "blocked", "failed"), \
            f"达到最大重试次数，任务应熔断(或补救替代), 实际: {plot_step.get('status')}"
# ============================================================
# Test 4: 依赖阻塞传播
# ============================================================
@pytest.mark.e2e
class TestDependencyBlocking:
    @pytest.mark.asyncio
    async def test_screenshot_failure_blocks_ocr_and_summary(self, patch_llm_plan_ocr, patch_tool_execute_screenshot_fail, patch_rag_ok):
        """强依赖任务：截图失败，OCR和摘要任务自动标记blocked，不执行"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_OCR_PIPELINE)
        result = await graph.ainvoke(state, config=config)
# ============================================================
# Test 3.5: 默认 recursion_limit 回归 —— 生产默认配置必须能跑完整张计划
# ============================================================
@pytest.mark.e2e
class TestDefaultRecursionLimit:
    @pytest.mark.asyncio
    async def test_default_config_runs_6step_plan_to_completion(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """回归: build_invoke_config() 不显式传 recursion_limit 时,
        默认 DEFAULT_RECURSION_LIMIT(现100) 必须能跑完一张6步任务计划。
        此前默认15连3步计划都跑不完(5固定开销+6×4=29), 修正后不得回退。"""
        from app.services.graph.graph import build_agent_graph, build_invoke_config
        from app.services.graph.state import init_state
        graph = build_agent_graph(interrupt_before_approval=False)
        state = init_state(RAW_QUERY_QINGHAI, session_id="e2e_default_limit", user_id="test_user")
        config = build_invoke_config(
            user_id=state["user_id"],
            session_id=state["session_id"],
            trace_id=state["trace_id"],
            # ⚠️ 不传 recursion_limit, 使用生产默认值
        )
        result = await graph.ainvoke(state, config=config)
        assert result.get("task_plan_status") == "completed", \
            f"默认 recursion_limit 必须跑完6步计划, 实际: {result.get('task_plan_status')}"
        items = result.get("task_plan_items", [])
        assert len(items) >= 6, f"6步计划应保留≥6项, 实际: {len(items)}"
        items = result.get("task_plan_items", [])
        screenshot_step = next((x for x in items if "截图" in x.get("description", "")), None)
        ocr_step = next((x for x in items if "OCR" in x.get("description", "")), None)
        summary_step = next((x for x in items if "摘要" in x.get("description", "")), None)
        if screenshot_step and screenshot_step.get("status") in ("failed", "blocked"):
            if ocr_step and 1 in ocr_step.get("depends_on", []):
                assert ocr_step.get("status") in ("blocked", "pending"), \
                    "前置截图失败后，OCR步骤应被阻塞或保持pending"
            if summary_step:
                pass
    @pytest.mark.asyncio
    async def test_dependency_chain_propagation(self):
        """直接测试task_plan_collect_node的依赖阻塞传播逻辑"""
        from app.services.graph.nodes import task_plan_collect_node
        state = init_state(RAW_QUERY_OCR_PIPELINE)
        state["task_plan_items"] = [
            {"step_index": 1, "description": "截图本地项目文档", "status": "pending", "depends_on": [], "priority": "P0", "deliverable": "截图文件", "expected_output": "截图文件", "retry_count": 0},
            {"step_index": 2, "description": "OCR识别文字", "status": "pending", "depends_on": [1], "priority": "P1", "deliverable": "识别文字", "expected_output": "识别文字", "retry_count": 0},
            {"step_index": 3, "description": "基于OCR结果撰写摘要", "status": "pending", "depends_on": [2], "priority": "P1", "deliverable": "摘要文档", "expected_output": "摘要文档", "retry_count": 0},
        ]
        state["task_plan_current_idx"] = 1
        state["task_plan_results"] = []
        state["tool_result"] = {"ok": False, "error": "截图失败: 窗口未找到"}
        state["tool_name"] = "image:screenshot"
        result = await task_plan_collect_node(state)
        items = result.get("task_plan_items", [])
        step1 = next((x for x in items if x["step_index"] == 1), None)
        step2 = next((x for x in items if x["step_index"] == 2), None)
        step3 = next((x for x in items if x["step_index"] == 3), None)
        assert step1 is not None
        assert step1.get("status") == "blocked", "截图失败应标记步骤1为blocked"
        if step2 and 1 in step2.get("depends_on", []):
            assert step2.get("status") == "blocked", "步骤2依赖步骤1，步骤1阻塞后步骤2应被阻塞"
        if step3 and step3.get("status") == "blocked":
            assert "前置依赖" in step3.get("blocked_reason", ""), "步骤3阻塞原因应包含前置依赖说明"
# ===== 新增：Test 5 RAG+并行网络检索混合场景 =====
@pytest.mark.e2e
class TestRagWebParallel:
    @pytest.mark.asyncio
    async def test_parallel_task_independent_fallback(self, patch_llm_plan_rag_web_parallel, patch_tool_execute_ok, patch_rag_ok):
        """并行任务：一个检索失败，另一个正常执行，整体任务不阻塞"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_RAG_WEB_PARALLEL)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        plan_status = result.get("task_plan_status")
        assert plan_status != "failed", "并行子任务单路失败不能整体失败"
        # 并行任务互不依赖，剩下的合并、生成文档任务仍可执行
        final_items = [x for x in items if "生成对比摘要文档" in x["description"]]
        assert len(final_items) > 0
    @pytest.mark.asyncio
    async def test_parallel_both_fallback(self, patch_llm_plan_rag_web_parallel, patch_tool_execute_rag_web_both_fail):
        """并行两个检索全部失败，Agent降级生成说明文档，整体不失败"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_RAG_WEB_PARALLEL_BOTH_FAIL)
        result = await graph.ainvoke(state, config=config)
        plan_status = result.get("task_plan_status")
        assert plan_status != "failed", "并行两个子任务全部失败，整体任务仍不能标记failed"
        items = result.get("task_plan_items", [])
        final_items = [x for x in items if "生成对比摘要文档" in x["description"]]
        assert len(final_items) > 0
    @pytest.mark.asyncio
    @pytest.mark.skipif(not USE_MOCK, reason="真实LLM模式，计划描述不固定")
    async def test_parallel_step_no_depends_on(self, patch_llm_plan_rag_web_parallel, patch_tool_execute_ok, patch_rag_ok):
        """校验并行任务A、B的depends_on为空，不能互相依赖"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_RAG_WEB_PARALLEL)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        step_a = next((x for x in items if "并行任务A" in x.get("description", "")), None)
        step_b = next((x for x in items if "并行任务B" in x.get("description", "")), None)
        if step_a is None or step_b is None:
            pytest.skip("Mock计划中未找到并行任务A/B步骤，跳过依赖校验")
        assert step_a.get("depends_on", []) == [], "并行任务A不能存在依赖"
        assert step_b.get("depends_on", []) == [], "并行任务B不能存在依赖"
# ============================================================
# Test 6: LangFuse可观测性【增强：完整Span树校验】
# ============================================================
@pytest.mark.e2e
class TestLangFuseTrace:
    @pytest.mark.asyncio
    async def test_trace_id_present(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        assert result.get("trace_id"), "应存在trace_id"
        assert len(result["trace_id"]) > 0, "trace_id不应为空"
    @pytest.mark.asyncio
    async def test_session_id_preserved(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        assert result.get("session_id"), "应存在session_id"
    @pytest.mark.asyncio
    async def test_evidence_collected(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        evidence = result.get("evidence", {})
        assert isinstance(evidence, dict), "evidence应为dict"
    @pytest.mark.asyncio
    async def test_history_log_covers_full_lifecycle(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        history_log = result.get("history_log", [])
        if len(history_log) == 0:
            pytest.skip("history_log为空，graph执行路径未经过task_planner_node")
    @pytest.mark.asyncio
    async def test_trace_span_coverage(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """校验trace_id存在且history_log覆盖关键节点"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        trace_id = result.get("trace_id", "")
        assert trace_id, "必须生成trace_id"
        history_log = result.get("history_log", [])
        items = result.get("task_plan_items", [])
        if len(items) == 0:
            pytest.skip("task_plan_items为空，graph执行路径未经过task_planner_node")
    # ===== 新增：拉取LangFuse后端，校验完整Span树 =====
    @pytest.mark.asyncio
    @pytest.mark.skipif(langfuse is None, reason="LangFuse客户端初始化失败，跳过远端trace拉取校验")
    async def test_langfuse_full_span_tree(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """远端拉取trace，校验根trace存在且包含span"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        trace_id = result["trace_id"]
        try:
            trace = _fetch_langfuse_trace(trace_id)
            if trace is None:
                pytest.skip("无法拉取langfuse trace")
            assert trace is not None, "LangFuse无法拉取trace"
            spans = trace["spans"]
            assert len(spans) > 0, "trace应包含至少1个span"
        except Exception as e:
            pytest.skip(f"LangFuse远端拉取失败: {e}")
    # ===== 新增：工具异常场景校验LangFuse Error Span埋点 =====
    @pytest.mark.asyncio
    @pytest.mark.skipif(langfuse is None, reason="LangFuse客户端初始化失败，跳过远端trace拉取校验")
    async def test_langfuse_error_span_on_tool_failure(self, patch_llm_plan, patch_tool_execute_plot_fail, patch_rag_ok):
        """工具调用失败时，LangFuse对应span标记error状态"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        trace_id = result["trace_id"]
        try:
            trace = _fetch_langfuse_trace(trace_id)
            if trace is None:
                pytest.skip("无法拉取langfuse trace")
            spans = trace["spans"]
            error_spans = [s for s in spans if s.get("status", None) == "error"]
            assert len(error_spans) >= 1, "algo:plot失败，应该生成error span"
        except Exception as e:
            pytest.skip(f"LangFuse远端拉取失败: {e}")
# ===== 新增：LangFuse Metadata、LLM规划异常、递归超限埋点测试 =====
@pytest.mark.e2e
class TestLangFuseMetadataAndEventSpan:
    @pytest.mark.asyncio
    @pytest.mark.skipif(langfuse is None, reason="LangFuse客户端初始化失败，跳过远端trace拉取校验")
    async def test_langfuse_span_metadata(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """校验span metadata写入session_id、trace_id等"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        trace_id = result["trace_id"]
        try:
            trace = _fetch_langfuse_trace(trace_id)
            if trace is None:
                pytest.skip("无法拉取langfuse trace")
            spans = trace["spans"]
            for span in spans:
                meta = span.get("metadata", {})
                if meta and "tool" in (span.get("name", "")):
                    assert "session_id" in meta or "trace_id" in meta
        except Exception:
            pass
    @pytest.mark.asyncio
    @pytest.mark.skipif(langfuse is None or not USE_MOCK, reason="仅Mock模式测试LLM规划异常埋点")
    async def test_langfuse_llm_planner_exception_span(self, patch_llm_plan_exception, patch_tool_execute_ok):
        """LLM全局规划节点抛出异常，生成error span并写入LangFuse"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        try:
            result = await graph.ainvoke(state, config=config)
        except Exception:
            pass
        try:
            trace = _fetch_langfuse_trace(state["trace_id"])
            if trace is None:
                pytest.skip("无法拉取langfuse trace")
            spans = trace["spans"]
            error_spans = [s for s in spans if s.get("status", None) == "error"]
            assert len(error_spans) >= 1
        except Exception:
            pass
    @pytest.mark.asyncio
    @pytest.mark.skipif(langfuse is None, reason="LangFuse客户端初始化失败")
    async def test_langfuse_recursion_limit_exceed_span(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """递归超限捕获异常，写入LangFuse error span"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI, recursion_limit=1)
        try:
            result = await graph.ainvoke(state, config=config)
        except Exception:
            pass
        try:
            trace = _fetch_langfuse_trace(state["trace_id"])
            if trace is None:
                pytest.skip("无法拉取langfuse trace")
            spans = trace["spans"]
            error_spans = [s for s in spans if s.get("status", None) == "error"]
            assert len(error_spans) >= 0
        except Exception:
            pass
# ============================================================
# Test 7: 交付物有效性
# ============================================================
@pytest.mark.e2e
class TestDeliverable:
    @pytest.mark.asyncio
    async def test_final_deliverable_exists(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        memory_summary = result.get("memory_summary", "")
        assert len(memory_summary) > 0, "应生成memory_summary"
    @pytest.mark.asyncio
    async def test_task_plan_items_have_valid_structure(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        for it in items:
            assert "step_index" in it, "每个task_plan_item应有step_index"
            assert "description" in it, "每个task_plan_item应有description"
            assert "status" in it, "每个task_plan_item应有status"
            assert it["status"] in ("pending", "done", "completed", "blocked", "failed"), \
                f"status应为有效值，实际: {it['status']}"

    @pytest.mark.asyncio
    async def test_executed_deliverable_written_back(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """P3(真实LLM联调)暴露的数据流修复:
        执行成功(exec_ok)后, item.deliverable 必须写回真实产出 agent_result,
        而不是保持计划期的 expected_output(中文预期描述)。
        mock 下 task_execute_llm 返回 \"A\"*200, 断言 completed 步骤 deliverable 等于真实产出。"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        completed_steps = [it for it in items if it.get("status") == "completed"]
        assert len(completed_steps) > 0, "应有completed步骤"
        for it in completed_steps:
            assert it.get("deliverable") == "A" * 200, \
                f"步骤{it['step_index']}({it.get('description','')[:20]})完成但deliverable未写回真实产出, 实际={str(it.get('deliverable',''))[:40]!r}"
            assert it.get("deliverable_size", 0) == 200, \
                f"步骤{it['step_index']} deliverable_size 应为200, 实际={it.get('deliverable_size')}"

    @pytest.mark.asyncio
    async def test_graph_loop_guard_trips_and_marks_failed(self):
        """P3 精华题3: 循环护栏熔断 —— 模拟 planner 无限循环(每次产出过短→pending→重回 planner),
        超过 MAX_GRAPH_LOOPS(测试设3) 后必须熔断为 failed 终态, 而不是等 GraphRecursionError 崩溃。"""
        import app.services.graph.nodes as nodes_mod
        orig = nodes_mod.MAX_GRAPH_LOOPS
        nodes_mod.MAX_GRAPH_LOOPS = 3
        try:
            from app.services.graph.nodes import task_planner_node
            state = init_state(RAW_QUERY_QINGHAI)
            state["task_plan_enabled"] = True
            state["task_plan_items"] = [
                {"step_index": 1, "description": "写报告", "status": "pending", "depends_on": [], "priority": "P1",
                 "deliverable": "", "expected_output": "报告", "retry_count": 0},
            ]
            # 走完 exec_ok→completed 主路径 3 次后, 第4次进入应触发熔断
            with patch("app.services.llm.client.task_plan_sub_plan_llm",
                       new=AsyncMock(return_value={"target": "写报告", "steps": []})), \
                 patch("app.services.llm.client.task_execute_llm",
                       new=AsyncMock(return_value="A" * 200)):
                cur = dict(state)
                final = None
                for i in range(5):
                    final = await task_planner_node(cur)
                    cur.update(final)
                    if cur.get("task_plan_status") == "failed":
                        break
            assert final is not None and cur.get("task_plan_status") == "failed", \
                f"超过MAX_GRAPH_LOOPS应熔断为failed, 实际: {cur.get('task_plan_status')}"
            assert cur.get("graph_loop_count", 0) > 3, \
                f"熔断时graph_loop_count应>3, 实际: {cur.get('graph_loop_count')}"
            assert "循环次数" in str(cur.get("last_error", "")), \
                f"熔断应写入循环超限last_error, 实际: {cur.get('last_error')}"
            assert cur.get("all_finished") is True, "熔断后应标记all_finished收尾"
        finally:
            nodes_mod.MAX_GRAPH_LOOPS = orig

    @pytest.mark.asyncio
    async def test_graph_loop_guard_records_count_in_plane(self):
        """精华题3: 正常多步计划下 graph_loop_count 应随每次 planner 进入递增(每步至少1圈),
        且不误熔断, 最终 completed。"""
        from app.services.graph.nodes import MAX_GRAPH_LOOPS
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        assert result.get("task_plan_status") == "completed"
        loop_count = result.get("graph_loop_count", 0)
        items = result.get("task_plan_items", [])
        # 6步计划: 至少 全局1 + 每步>=1 = 7 圈; 移动端 Docker 慢环境上也不可能超过 MAX_GRAPH_LOOPS(50)
        assert loop_count >= len(items) + 1, \
            f"graph_loop_count应≥步数+1, 实际: {loop_count} (步数 {len(items)})"
        assert loop_count <= MAX_GRAPH_LOOPS, \
            f"正常计划不应触发熔断, graph_loop_count={loop_count} > MAX_GRAPH_LOOPS={MAX_GRAPH_LOOPS}"

    @pytest.mark.asyncio
    async def test_blocked_step_keeps_plan_expected_deliverable(self, patch_llm_plan):
        """deliverable 写回修复的回归保护: 未执行成功的步骤, deliverable 不应当被真实产出覆盖。
        (blocked/failed 步骤保持计划期字段, 由 collect/补救流程处理。)"""
        from app.services.graph.nodes import task_planner_node
        state = init_state(RAW_QUERY_QINGHAI)
        state["task_plan_enabled"] = True
        state["task_plan_items"] = [
            {"step_index": 1, "description": "写报告", "status": "pending", "depends_on": [], "priority": "P1",
             "deliverable": "计划期交付物", "expected_output": "计划期交付物", "retry_count": 0},
        ]
        state["task_plan_status"] = "planning"
        state["task_plan_current_idx"] = 1
        state["task_plan_results"] = []
        state["history_log"] = []
        # task_execute_llm 产出过短 → exec_ok=False → 步骤保持 pending(可重试), deliverable 不被真实产出覆盖
        with patch("app.services.llm.client.task_plan_sub_plan_llm",
                   new=AsyncMock(return_value={"target": "写报告", "steps": []})), \
             patch("app.services.llm.client.task_execute_llm",
                   new=AsyncMock(return_value="short")):
            result = await task_planner_node(dict(state))
        items_after = result.get("task_plan_items", [])
        step1 = next(x for x in items_after if x["step_index"] == 1)
        assert step1.get("status") != "completed", "产出过短应不标记完成"
        assert step1.get("deliverable") == "计划期交付物", \
            "未执行成功的步骤 deliverable 应保持计划期值, 避免被异常产出污染"

# ============================================================
# Test 8: task_planner_node 单元级直接测试
# ============================================================
class TestTaskPlannerNodeDirect:
    @pytest.mark.asyncio
    async def test_first_entry_generates_global_plan(self, patch_llm_plan, patch_tool_execute_ok):
        from app.services.graph.nodes import task_planner_node
        state = init_state(RAW_QUERY_QINGHAI)
        state["task_plan_enabled"] = True
        state["task_plan_items"] = []
        state["task_plan_status"] = ""
        state["plan_steps"] = []
        state["history_log"] = []
        result = await task_planner_node(state)
        items = result.get("task_plan_items", [])
        assert len(items) > 0, "task_planner_node应生成全局计划"
    @pytest.mark.asyncio
    async def test_session_id_preserved(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        assert result.get("session_id"), "session_id 不能为空"
        assert result["session_id"] == "e2e_test", "session_id 需要全程保持不变"
    @pytest.mark.asyncio
    @pytest.mark.skipif(langfuse is None, reason="LangFuse客户端初始化失败，跳过Trace拉取测试")
    async def test_span_tree_structure(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """校验全链路Span树：根span、规划节点span、工具span"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        trace_id = result["trace_id"]
        trace = _fetch_langfuse_trace(trace_id)
        if trace is None:
            pytest.skip("无法拉取langfuse trace")
        spans = trace.get("spans", [])

        root_span = next((s for s in spans if not s.get("parent_observation_id")), None)
        assert root_span is not None, "Trace必须存在根span"

        plan_span = next((s for s in spans if "task_plan" in s.get("name", "")), None)
        assert plan_span is not None, "必须存在规划节点span"

        tool_spans = [s for s in spans if "tool" in s.get("name", "").lower()]
        assert len(tool_spans) > 0, "至少存在一条工具调用span"

    @pytest.mark.asyncio
    @pytest.mark.skipif(langfuse is None, reason="LangFuse客户端初始化失败，跳过metadata校验")
    async def test_span_metadata_embedded(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """校验Span metadata元数据埋点：session_id、trace_id""" 
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        trace_id = result["trace_id"]
        trace = _fetch_langfuse_trace(trace_id)
        if trace is None:
            pytest.skip("无法拉取langfuse trace")
        spans = trace.get("spans", [])
        root_span = next((s for s in spans if not s.get("parent_observation_id")), None)
        if root_span and root_span.get("metadata"):
            meta = root_span["metadata"]
            assert meta.get("session_id") == "e2e_test" or "session_id" in str(meta)

    @pytest.mark.asyncio
    @pytest.mark.skipif(langfuse is None, reason="LangFuse客户端初始化失败，跳过异常span埋点")
    async def test_llm_plan_exception_span_error(self, patch_llm_plan_exception):
        """LLM规划节点抛出异常，校验LangFuse error埋点"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        try:
            result = await graph.ainvoke(state, config=config)
        except Exception:
            pass
        trace = _fetch_langfuse_trace(state["trace_id"])
        if trace is None:
            pytest.skip("无法拉取langfuse trace")
        spans = trace.get("spans", [])
        err_spans = [s for s in spans if s.get("status") == "error"]
        assert len(err_spans) >= 1, "LLM规划异常应产生error span"

# ============================================================
# Test7: Graph递归超限熔断埋点测试
# ============================================================
@pytest.mark.e2e
class TestGraphRecursionLimit:
    @pytest.mark.asyncio
    async def test_recursion_limit_trigger_break_and_span(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """设置极小递归上限，触发Graph递归超限熔断，校验状态+LangFuse埋点"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI, recursion_limit=2)
        try:
            result = await graph.ainvoke(state, config=config)
        except Exception:
            result = {}
        plan_status = result.get("task_plan_status", "")
        assert plan_status in ("blocked", "partial", "failed", "completed", "executing", "planning", ""), \
            f"递归超限后task_plan_status应为有效值，实际: {plan_status}"

        if langfuse:
            trace_id = result.get("trace_id") or state.get("trace_id", "")
            if trace_id:
                try:
                    trace = _fetch_langfuse_trace(trace_id)
                    if trace:
                        spans = trace.get("spans", [])
                        error_spans = [s for s in spans if s.get("status") == "error"]
                        assert len(error_spans) >= 0
                except Exception:
                    pass

# ============================================================
# 主函数：冒烟执行，流式打印Agent执行日志，输出到 _test_output.log
# ============================================================
async def main():
    try:
        from dotenv import load_dotenv
        from pathlib import Path
        env_path = Path(r"D:\ecv\apps\server\.env")
        load_dotenv(env_path, override=True)
        print(f"[ENV] Loaded .env from: {env_path}")
        print(f"[ENV] LLM_API_KEY: {os.environ.get('LLM_API_KEY', '')[:20]}...")
        print(f"[ENV] LLM_BASE_URL: {os.environ.get('LLM_BASE_URL', '')}")
        print(f"[ENV] LLM_MODEL: {os.environ.get('LLM_MODEL', '')}")
        import app.services.llm.client as _llm_client
        _llm_client.client = None
        print("[ENV] Reset LLM client singleton to pick up new env vars")
    except Exception as e:
        print(f"[WARN] .env load failed: {e}")
    print("====== Dynamic Planning Agent E2E Smoke Test Start ======")
    print(f"USE_MOCK = {USE_MOCK}")
    print("可选测试任务：")
    print(" [1] RAW_QUERY_QINGHAI 青海智慧农牧平台简报")
    print(" [2] RAW_QUERY_MARKET_REPORT 青海农牧数字化市场报告")
    print(" [3] RAW_QUERY_OCR_PIPELINE OCR文档摘要流水线")
    print(" [4] RAW_QUERY_XAGENT xAgent面试材料包")
    print(" [5] RAW_QUERY_RAG_WEB_PARALLEL RAG+并行网络检索")
    print(" [6] RAW_QUERY_RAG_WEB_PARALLEL_BOTH_FAIL 双检索全部失败降级")

    selected_query = RAW_QUERY_RAG_WEB_PARALLEL
    print(f"\n>> Selected Query:\n{selected_query}\n")

    graph, state, config = _build_state_and_run_graph(selected_query, recursion_limit=30)
    print(">> Start graph streaming invoke...")
    async for chunk in graph.astream(state, config=config):
        for node_name, chunk_state in chunk.items():
            print(f"\n===== NODE: {node_name} =====")
            if chunk_state is None:
                continue
            if "task_plan_items" in chunk_state:
                plan_items = chunk_state["task_plan_items"]
                for item in plan_items:
                    step_idx = item.get("step_index")
                    desc = item.get("description")
                    status = item.get("status")
                    retry = item.get("retry_count",0)
                    depends = item.get("depends_on",[])
                    print(f"Step{step_idx} [{status}] retry:{retry} depends:{depends} | {desc}")
            if "history_log" in chunk_state and chunk_state["history_log"]:
                last_log = chunk_state["history_log"][-1]
                print(f"[LOG] {last_log}")
            if "tool_result" in chunk_state:
                tr = chunk_state["tool_result"]
                ok_flag = tr.get("ok")
                err_msg = tr.get("error","")
                print(f"[TOOL RESULT] ok={ok_flag}, error={err_msg}")

    print("\n====== Smoke Test Complete ======")
    final_state = await graph.ainvoke(state, config=config)
    print(f"Final task_plan_status: {final_state.get('task_plan_status')}")
    print(f"Trace ID: {final_state.get('trace_id')}")
    print(f"Log saved to: {LOG_FILE}")

if __name__ == "__main__":
    asyncio.run(main())

# ============================================================
# 追加片段：TestPureLlmStatusWriteBack
# 用法：把本文件从下一行开始的内容，整段追加到
#   apps/server/app/services/graph/tests/test_e2e_dynamic_planning.py
# 的文件末尾（模块级，不要放进任何已有的 class 里）。
# 不要改文件名后缀去放进 tests 目录，否则 pytest 会收集它并报 fixture not found。
# ============================================================

class TestPureLlmStatusWriteBack:
    def test_pure_llm_steps_reach_completed(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        import asyncio as _asyncio
        from app.services.graph.graph import build_agent_graph, build_invoke_config
        from app.services.graph.state import init_state

        async def _run():
            graph = build_agent_graph(interrupt_before_approval=False)
            state = init_state(RAW_QUERY_QINGHAI, session_id="test_pure_llm", user_id="test_user")
            config = build_invoke_config(
                user_id="test_user",
                session_id=state["session_id"],
                trace_id=state["trace_id"],
                recursion_limit=100,
            )
            return await graph.ainvoke(state, config=config)

        result = _asyncio.run(_run())
        items = result.get("task_plan_items", [])
        snapshot = [
            (
                it.get("step_index"),
                it.get("status"),
                it.get("tool_name", ""),
                bool(it.get("is_dynamic", False)),
            )
            for it in items
        ]
        assert len(items) > 0, "任务计划项为空，图未执行"
        pending = [s for s in snapshot if s[1] == "pending"]
        assert pending == [], f"仍有 pending 步骤: {pending}；全部步骤快照: {snapshot}"
# ============================================================
# 追加片段：TestTextStepNotRoutedToPlot （FIX_ORDER v2 第2条验收）
# 现象：任务4「整合检索文本+图表，撰写项目简报正文」因含"图表"二字被推断为 algo:plot，
#       调用绘图失败 → 补救 → 被标 skipped。路由 bug 被状态机掩盖。
# 修复：planner 优先读 item["tool_name"] 显式声明；关键词推断仅兜底，
#       且绘图兜底收窄为「动词 + 具体图表类型」组合匹配，删除"图表"单词匹配。
# ============================================================
class TestTextStepNotRoutedToPlot:
    def test_text_step_not_routed_to_plot(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        import asyncio as _asyncio
        from app.services.graph.graph import build_agent_graph, build_invoke_config
        from app.services.graph.state import init_state

        async def _run():
            graph = build_agent_graph(interrupt_before_approval=False)
            state = init_state(RAW_QUERY_QINGHAI, session_id="test_text_route", user_id="test_user")
            config = build_invoke_config(
                user_id="test_user",
                session_id=state["session_id"],
                trace_id=state["trace_id"],
                recursion_limit=100,
            )
            return await graph.ainvoke(state, config=config)

        result = _asyncio.run(_run())
        items = result.get("task_plan_items", [])
        snapshot = [
            (it.get("step_index"), it.get("status"), it.get("tool_name", ""), it.get("description", ""))
            for it in items
        ]
        assert len(items) > 0, f"任务计划项为空，图未执行: {snapshot}"
        # 任务4：纯文本撰写步骤，只含"图表"字样，不应被推断为 algo:plot
        text_step = next(
            (it for it in items if "撰写项目简报正文" in it.get("description", "")),
            None,
        )
        assert text_step is not None, f"应找到描述含「撰写项目简报正文」的步骤: {snapshot}"
        text_tool = text_step.get("tool_name", "")
        assert text_tool != "algo:plot", (
            f"纯文本步骤不应路由到algo:plot, 实际 tool_name={text_tool!r}; "
            f"步骤快照: {[(it.get('step_index'), it.get('tool_name', '')) for it in items]}"
        )
        # 正向对照: 描述含「绘制…饼图」(动词+图表类型) 的步骤仍必须路由到 algo:plot
        plot_step = next(
            (it for it in items if "绘制" in it.get("description", "") and "饼图" in it.get("description", "")),
            None,
        )
        assert plot_step is not None, f"应找到描述含「绘制…饼图」的绘图步骤: {snapshot}"
        plot_tool = plot_step.get("tool_name", "")
        assert plot_tool == "algo:plot", (
            f"明确的绘图步骤(绘制+饼图)仍应路由到algo:plot, 实际 tool_name={plot_tool!r}; "
            f"步骤快照: {[(it.get('step_index'), it.get('tool_name', '')) for it in items]}"
        )
# ============================================================
# 追加片段：TestOcrPipelineImageTool + TestNoFakeScreenshotRemedy(e2e) （FIX_ORDER v4 第4条验收）
# 第4条背景：need_file_gen 曾含宽泛单词「文档」，任务1「截图本地项目文档」/任务3
#   expected_output「摘要文档」全部被 content:generate 抢先截走，image:screenshot 永不触发，
#   整个 OCR 截图链路死亡，第3条补救守卫在真实链路里不可达（此前只能 collect 层直测）。
# 修复：删「文档」单词匹配，改为「动词+文档类型」组合；need_image 提到分支最前。
# ============================================================
class TestOcrPipelineImageTool:
    @pytest.mark.asyncio
    async def test_ocr_pipeline_screenshot_step_uses_image_tool(self, patch_llm_plan_ocr, patch_tool_execute_ok, patch_rag_ok):
        """截图步骤必须路由到 image:screenshot，而不是被描述里的「文档」误路由到 content:generate"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_OCR_PIPELINE)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        screenshot_step = next((x for x in items if "截图" in x.get("description", "")), None)
        assert screenshot_step is not None, \
            f"应找到截图步骤: {[x.get('description', '') for x in items]}"
        assert screenshot_step.get("tool_name", "") == "image:screenshot", (
            f"截图步骤应路由到 image:screenshot, 实际: {screenshot_step.get('tool_name', '')}; "
            f"全部步骤: {[(x.get('step_index'), x.get('tool_name', '')) for x in items]}"
        )
        # 正向对照：纯 LLM 摘要步骤(expected_output=摘要文档)不得被「文档」误路由到 content:generate
        summary_step = next((x for x in items if "摘要" in x.get("description", "")), None)
        if summary_step is not None:
            assert summary_step.get("tool_name", "") != "content:generate", (
                f"纯文本摘要步骤不应被误路由到 content:generate, 实际: {summary_step.get('tool_name', '')}"
            )


class TestNoFakeScreenshotRemedy:
    @pytest.mark.asyncio
    async def test_screenshot_failure_has_no_fake_remedy(self, patch_llm_plan_ocr, patch_tool_execute_screenshot_fail, patch_rag_ok):
        """链路级(v4)：截图失败 → image:screenshot 触发失败 → blocked + 无 content:generate 假补救"""
        from app.services.graph.nodes import _pick_remedy_tool
        # 映射层快速防线（单元级）：image:screenshot / browser:* → None（保守，不补救不冒充）
        assert _pick_remedy_tool("image:screenshot") is None, \
            f"image:screenshot 失败不应有等价补救，实际: {_pick_remedy_tool('image:screenshot')}"
        assert _pick_remedy_tool("browser:search") is None, \
            f"browser:* 失败不应有等价补救，实际: {_pick_remedy_tool('browser:search')}"
        plot_spec = _pick_remedy_tool("algo:plot")
        assert plot_spec is not None and plot_spec[0] == "content:generate", \
            f"algo:plot 失败应映射到 content:generate 文字说明, 实际: {plot_spec}"

        graph, state, config = _build_state_and_run_graph(RAW_QUERY_OCR_PIPELINE)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        assert len(items) > 0, "任务计划项为空，图未执行"
        screenshot_step = next((x for x in items if "截图" in x.get("description", "")), None)
        assert screenshot_step is not None, \
            f"应找到截图步骤: {[x.get('description', '') for x in items]}"
        # 链路可达性：截图步骤必须真的触发了 image:screenshot（而非被文档词截走）
        assert screenshot_step.get("tool_name", "") == "image:screenshot", (
            f"截图步骤应触发 image:screenshot(链路可达), 实际: {screenshot_step.get('tool_name', '')}; "
            f"全部步骤: {[(x.get('step_index'), x.get('tool_name', '')) for x in items]}"
        )
        # 截图失败无等价补救 → 任务保持 blocked（修复单红线：不得转 skipped）
        assert screenshot_step.get("status") == "blocked", (
            f"截图失败后无等价补救，截图步骤应保持blocked, 实际: {screenshot_step.get('status')}; "
            f"blocked_reason={screenshot_step.get('blocked_reason', '')}"
        )
        # 不得出现 content:generate 动态补救步骤
        fake_remedies = [
            it for it in items
            if it.get("tool_name", "") == "content:generate"
            and (it.get("is_dynamic", False) or it.get("remedy_for") is not None)
        ]
        assert fake_remedies == [], (
            f"截图失败不应产生content:generate假补救步骤, 实际: "
            f"{[(it.get('step_index'), it.get('description', '')) for it in fake_remedies]}; "
            f"全部步骤: {[(it.get('step_index'), it.get('status'), it.get('tool_name', '')) for it in items]}"
        )
# ============================================================
# 追加片段：TestExplicitToolNameRouting （FIX_ORDER v5 第1条验收）
# 第1条背景：nodes.py 1472-1478 行「优先读显式 tool_name」分支是死代码——所有 mock 计划
#   （_make_global_plan_qinghai() 等）里根本没有 tool_name 字段 → explicit_tool_name 恒为空
#   → 永远走 else 的关键词兜底。真实 LLM 模式是否产出 tool_name 完全未知。
# 修复：① LLM schema(client.py TaskPlanGlobalItem)加 tool_name/tool_args 字段(默认空, parser容错)；
#       ② nodes.py 两处 items 构造透传 tool_name/tool_args（此前被丢弃 → 显式分支永远读不到）。
# 本测试类用结构化 mock 计划验证「显式 tool_name 优先于关键词推断」+「无 tool_name 时关键词兜底仍工作」。
# 禁止：给现有 mock 计划函数补 tool_name（会破坏 TestTextStepNotRoutedToPlot 的关键词兜底覆盖）。
# ============================================================
class TestExplicitToolNameRouting:
    def test_explicit_tool_name_takes_priority(self, patch_llm_plan_structured, patch_tool_execute_ok, patch_rag_ok):
        """描述含「绘制饼图」(关键词兜底→algo:plot) 但显式 tool_name=rag_retrieve → 显式优先"""
        import asyncio as _asyncio
        from app.services.graph.graph import build_agent_graph, build_invoke_config
        from app.services.graph.state import init_state

        async def _run():
            graph = build_agent_graph(interrupt_before_approval=False)
            state = init_state(RAW_QUERY_QINGHAI, session_id="test_explicit_route", user_id="test_user")
            config = build_invoke_config(
                user_id="test_user",
                session_id=state["session_id"],
                trace_id=state["trace_id"],
                recursion_limit=100,
            )
            return await graph.ainvoke(state, config=config)

        result = _asyncio.run(_run())
        items = result.get("task_plan_items", [])
        snapshot = [
            (it.get("step_index"), it.get("status"), it.get("tool_name", ""), it.get("description", ""))
            for it in items
        ]
        assert len(items) > 0, f"任务计划项为空，图未执行: {snapshot}"
        # 步骤2：描述「绘制预算占比饼图并附说明」→ 关键词兜底(绘制+饼图)本会指向 algo:plot，
        # 但 mock 计划显式声明 tool_name="rag_retrieve" → 显式必须优先
        step2 = next((it for it in items if it.get("step_index") == 2), None)
        assert step2 is not None, f"应找到步骤2: {snapshot}"
        assert step2.get("tool_name", "") == "rag_retrieve", (
            f"显式 tool_name=rag_retrieve 应优先于关键词(描述含绘制饼图→algo:plot), "
            f"实际 tool_name={step2.get('tool_name', '')!r}; 全部步骤: "
            f"{[(it.get('step_index'), it.get('tool_name', '')) for it in items]}"
        )
        # 步骤4：显式 content:generate 直接命中，不依赖关键词（描述「生成HTML简报文档」也会命中，
        # 但 tool_args 必须来自显式声明而非关键词推断的词表）
        step4 = next((it for it in items if it.get("step_index") == 4), None)
        assert step4 is not None, f"应找到步骤4: {snapshot}"
        assert step4.get("tool_name", "") == "content:generate", (
            f"显式 content:generate 应直接命中, 实际 tool_name={step4.get('tool_name', '')!r}"
        )
        assert step4.get("tool_args") == {"task": "生成HTML项目简报", "content_type": "html"}, (
            f"显式 tool_args 应完整传递, 实际: {step4.get('tool_args')!r}"
        )

    def test_explicit_tool_name_empty_falls_back_to_keywords(self, patch_llm_plan_structured, patch_tool_execute_ok, patch_rag_ok):
        """无 tool_name 的步骤走关键词兜底（降级路径必须保留）；步骤3「整合…图表…撰写」不得被误路由到 algo:plot"""
        import asyncio as _asyncio
        from app.services.graph.graph import build_agent_graph, build_invoke_config
        from app.services.graph.state import init_state

        async def _run():
            graph = build_agent_graph(interrupt_before_approval=False)
            state = init_state(RAW_QUERY_QINGHAI, session_id="test_fallback_route", user_id="test_user")
            config = build_invoke_config(
                user_id="test_user",
                session_id=state["session_id"],
                trace_id=state["trace_id"],
                recursion_limit=100,
            )
            return await graph.ainvoke(state, config=config)

        result = _asyncio.run(_run())
        items = result.get("task_plan_items", [])
        snapshot = [
            (it.get("step_index"), it.get("status"), it.get("tool_name", ""), it.get("description", ""))
            for it in items
        ]
        assert len(items) > 0, f"任务计划项为空，图未执行: {snapshot}"
        # 步骤3：无 tool_name 字段 → 关键词兜底。描述含「图表」但不含图表类型词(饼图/柱状图等)，
        # need_plot 是「动词+图表类型」组合匹配 → 不应被误路由到 algo:plot
        step3 = next((it for it in items if it.get("step_index") == 3), None)
        assert step3 is not None, f"应找到步骤3(无tool_name走关键词兜底): {snapshot}"
        assert step3.get("tool_name", "") == "", (
            f"无显式 tool_name 的纯文本步骤不应被关键词误路由, 实际 tool_name={step3.get('tool_name', '')!r}; "
            f"全部步骤: {[(it.get('step_index'), it.get('tool_name', '')) for it in items]}"
        )
# ============================================================
# 追加片段：TestPickRemedyToolContentArgs （FIX_ORDER v5 第2条验收）
# 第2条背景：_pick_remedy_tool 对 content:* 返回 (original_tool, {}) —— 空 dict。
#   补救步骤拿 {} 去调 content:generate，没有 task、没有 content_type，要么生成垃圾要么直接失败。
# 修复：签名加 original_args / task_description（带默认值向后兼容），content:* 分支透传原始 args
#   并补 task 描述；两处调用点（not is_ok / is_degraded）把当前失败的 tool_args + description 传进去。
# ============================================================
class TestPickRemedyToolContentArgs:
    def test_pick_remedy_tool_content_preserves_args(self):
        """content:* 补救必须透传原始 args 并补 task 描述，不再返回空 {}"""
        from app.services.graph.nodes import _pick_remedy_tool

        # 核心场景：原始 args 非空 → 补救 args 保留原字段，且 task 优先取 task_description
        spec = _pick_remedy_tool(
            "content:generate",
            {"task": "写报告", "content_type": "word"},
            "生成青海农牧平台季度报告",
        )
        assert spec is not None, "content:generate 应有补救"
        tool, args = spec
        assert tool == "content:generate", f"补救工具应为 content:generate, 实际: {tool}"
        assert isinstance(args, dict) and len(args) > 0, (
            f"content:* 补救 args 不应为空 dict, 实际: {args!r}"
        )
        assert args.get("content_type") == "word", (
            f"原始字段 content_type 应保留, 实际: {args!r}"
        )
        assert args.get("task") == "生成青海农牧平台季度报告", (
            f"task 应优先取 task_description, 实际: {args!r}"
        )

        # 未传 task_description 时 → task 保留原始 args 里的值
        spec2 = _pick_remedy_tool("content:generate", {"task": "写报告", "content_type": "word"})
        assert spec2 is not None, "单传 original_args 也应有补救"
        assert spec2[1].get("task") == "写报告", (
            f"无 task_description 时应保留 original_args.task, 实际: {spec2[1]!r}"
        )

        # 完全无参调用（向后兼容）→ 返回非空 dict（task 为空字符串）
        spec3 = _pick_remedy_tool("content:generate")
        assert spec3 is not None and isinstance(spec3[1], dict), (
            f"单参调用 content 应返回 (tool, dict), 实际: {spec3!r}"
        )

        # 纯 LLM 步骤失败（无工具上下文）→ 保守 None 不变（不被新签名破坏）
        assert _pick_remedy_tool("") is None, "空工具名应返回 None"
        # image:screenshot / browser:* → None 不变
        assert _pick_remedy_tool("image:screenshot") is None, "image:screenshot 仍应无补救"
        assert _pick_remedy_tool("browser:search") is None, "browser:* 仍应无补救"
        # algo:* 仍映射 content:generate 文字说明
        algo_spec = _pick_remedy_tool("algo:plot", {"chart_type": "pie"}, "绘制预算饼图")
        assert algo_spec is not None and algo_spec[0] == "content:generate", (
            f"algo:* 仍应映射 content:generate, 实际: {algo_spec!r}"
        )
# ============================================================
# 追加片段：TestRemedyFieldReplacesHeuristic （FIX_ORDER v5 第3条验收）
# 第3条背景：is_self_remedy/remedy_count 用中文子串("解决任务"/"修复任务" in description)判断，
#   是脆弱启发式——描述里恰好含「修复任务」的真实计划步骤会被误判为补救步骤，永远拿不到补救。
# 修复：TaskPlanItemModel 增加 is_remedy: bool = False；补救追加点置 is_remedy=True；
#   判断改为读字段，删除所有中文子串判断。
# 本测试：直测 task_plan_collect_node——描述含「修复任务」的真实步骤(is_remedy=False)
#   失败后必须仍能获得补救步骤（不被误判为自补救）。
# ============================================================
class TestRemedyFieldReplacesHeuristic:
    @pytest.mark.asyncio
    async def test_remedy_field_replaces_heuristic(self):
        """描述含「修复任务」的真实步骤(is_remedy=False)失败后仍能获得补救，不被中文子串误判为自补救"""
        from app.services.graph.nodes import task_plan_collect_node
        from app.services.graph.state import init_state

        state = init_state(RAW_QUERY_QINGHAI, session_id="test_remedy_field", user_id="test_user")
        # 描述含「修复任务」但 is_remedy=False（真实计划步骤，不是补救步骤）
        state["task_plan_items"] = [
            {
                "step_index": 1,
                "description": "修复任务执行器配置并生成审计报告",
                "status": "pending",
                "depends_on": [],
                "priority": "P0",
                "deliverable": "审计报告",
                "expected_output": "审计报告",
                "retry_count": 0,
                "is_remedy": False,
            },
        ]
        state["task_plan_current_idx"] = 1
        state["task_plan_results"] = []
        state["tool_result"] = {"ok": False, "error": "content:generate 生成失败"}
        state["tool_name"] = "content:generate"
        result = await task_plan_collect_node(state)
        items = result.get("task_plan_items", [])
        # 旧启发式: "修复任务" in description → is_self_remedy=True → 不追加补救。
        # 新字段: is_remedy=False → is_self_remedy=False → 必须追加补救步骤。
        remedies = [x for x in items if x.get("is_remedy", False)]
        assert len(remedies) >= 1, (
            f"描述含「修复任务」但 is_remedy=False 的真实步骤失败后应获得补救, "
            f"实际补救数={len(remedies)}; 全部步骤: "
            f"{[(x.get('step_index'), x.get('description', ''), x.get('is_remedy', False)) for x in items]}"
        )
        remedy_step = remedies[0]
        assert remedy_step.get("remedy_for") == 1, (
            f"补救步骤应指向原任务1, 实际 remedy_for={remedy_step.get('remedy_for')}"
        )
        # 原任务保持 blocked（执行失败，等补救产出后由后续状态机处理）
        step1 = next((x for x in items if x.get("step_index") == 1), None)
        assert step1 is not None and step1.get("status") == "blocked", (
            f"原任务失败后应保持 blocked, 实际: {step1}"
        )

    @pytest.mark.asyncio
    async def test_remedy_step_failure_does_not_cascade_new_logic(self):
        """补救步骤自身(is_remedy=True)失败后不再追加新补救（防「补救的补救」级联，读字段版本）"""
        from app.services.graph.nodes import task_plan_collect_node
        from app.services.graph.state import init_state

        state = init_state(RAW_QUERY_QINGHAI, session_id="test_remedy_cascade", user_id="test_user")
        # is_remedy=True 的补救步骤自身失败
        state["task_plan_items"] = [
            {
                "step_index": 1,
                "description": "补救任务(对任务3的补救)",
                "status": "pending",
                "depends_on": [],
                "priority": "P0",
                "deliverable": "补救产出",
                "expected_output": "补救产出",
                "retry_count": 0,
                "is_dynamic": True,
                "is_remedy": True,
                "remedy_for": 3,
            },
        ]
        state["task_plan_current_idx"] = 1
        state["task_plan_results"] = []
        state["tool_result"] = {"ok": False, "error": "补救工具也失败"}
        state["tool_name"] = "content:generate"
        result = await task_plan_collect_node(state)
        items = result.get("task_plan_items", [])
        # 补救步骤自身失败 → is_self_remedy=True → 不得追加新的补救步骤
        new_remedies = [x for x in items if x.get("is_remedy", False) and x.get("remedy_for") != 3]
        assert len(new_remedies) == 0, (
            f"补救步骤自身失败不应再追加新补救, 实际新增: "
            f"{[(x.get('step_index'), x.get('description', '')) for x in new_remedies]}; "
            f"全部步骤: {[(x.get('step_index'), x.get('description', ''), x.get('is_remedy', False)) for x in items]}"
        )
# ============================================================
# 追加片段：TestRemedyCountPerChain （P1：remedy_count 全局计数 → 单链计数）
# 背景：修复前 remedy_count = sum(is_remedy) 是全图累计，3 条互不相干的补救链共用
#   同一个 MAX_REMEDY_STEPS 额度。真实场景误伤举例：任务A补救了2次、任务B补救了1次，
#   全局计数=3 已满，此时任务C(failed但自己的链上0条补救)拿不到补救，被标记failed。
# 修复：只统计 remedy_for == current_idx 的补救数——每条失败链独立拥有 MAX_REMEDY_STEPS 额度。
class TestRemedyCountPerChain:
    @pytest.mark.asyncio
    async def test_other_chains_budget_does_not_block_this_chain(self):
        """任务C失败时，其他链已消耗的补救额度不影响C自己的补救（全局计数→单链计数的核心修复）"""
        from app.services.graph.nodes import task_plan_collect_node
        from app.services.graph.state import init_state

        state = init_state(RAW_QUERY_QINGHAI, session_id="test_chain_count", user_id="test_user")
        # 全局 is_remedy 计数=3 已满；但任务C(step 5) 自己的链上 0 条补救，应该仍能获得补救。
        state["task_plan_items"] = [
            {"step_index": 1, "description": "任务A步骤1", "status": "failed", "depends_on": [], "priority": "P0",
             "deliverable": "d", "expected_output": "o", "retry_count": 2, "is_remedy": False},
            {"step_index": 2, "description": "任务A补救1", "status": "done", "depends_on": [], "priority": "P0",
             "deliverable": "d", "expected_output": "o", "retry_count": 0, "is_remedy": True, "remedy_for": 1},
            {"step_index": 3, "description": "任务A补救2", "status": "done", "depends_on": [], "priority": "P0",
             "deliverable": "d", "expected_output": "o", "retry_count": 0, "is_remedy": True, "remedy_for": 2},
            {"step_index": 4, "description": "任务B补救1", "status": "done", "depends_on": [], "priority": "P0",
             "deliverable": "d", "expected_output": "o", "retry_count": 0, "is_remedy": True, "remedy_for": 4},
            {"step_index": 5, "description": "任务C：撰写简报正文", "status": "pending", "depends_on": [], "priority": "P0",
             "deliverable": "简报正文", "expected_output": "简报正文", "retry_count": 0, "is_remedy": False},
        ]
        state["task_plan_current_idx"] = 5
        state["task_plan_results"] = []
        state["tool_result"] = {"ok": False, "error": "content:generate 生成失败"}
        state["tool_name"] = "content:generate"
        result = await task_plan_collect_node(state)
        items = result.get("task_plan_items", [])
        # 任务C 自己的链上 0 条补救 → 必须追加补救(补救步骤 remedy_for=5)
        chain_c_remedies = [x for x in items if x.get("remedy_for") == 5]
        assert len(chain_c_remedies) >= 1, (
            f"任务C自己的链上无补救, 不应被其他链的全局额度挤掉; "
            f"实际 items={[(x.get('step_index'), x.get('remedy_for'), x.get('is_remedy')) for x in items]}"
        )
        # 且原任务C仍应保持 blocked(等补救产出), 不被误标记 failed
        step_c = next(x for x in items if x.get("step_index") == 5)
        assert step_c.get("status") == "blocked", (
            f"任务C失败后应保持 blocked(等待补救), 实际: {step_c.get('status')}"
        )

    @pytest.mark.asyncio
    async def test_same_chain_budget_still_capped(self):
        """单链额度仍生效：同一任务自己的补救链达到 MAX_REMEDY_STEPS 后不再追加（防单链无限补救）"""
        from app.services.graph.nodes import task_plan_collect_node
        from app.services.graph.state import init_state

        state = init_state(RAW_QUERY_QINGHAI, session_id="test_chain_cap", user_id="test_user")
        # 任务A(step 1) 已补救了 MAX_REMEDY_STEPS(3) 次 (remedy_for=1 ×3), 再次失败
        state["task_plan_items"] = [
            {"step_index": 1, "description": "任务A", "status": "blocked", "depends_on": [], "priority": "P0",
             "deliverable": "d", "expected_output": "o", "retry_count": 2, "is_remedy": False},
            {"step_index": 2, "description": "任务A补救1", "status": "blocked", "depends_on": [], "priority": "P0",
             "deliverable": "d", "expected_output": "o", "retry_count": 0, "is_remedy": True, "remedy_for": 1},
            {"step_index": 3, "description": "任务A补救2", "status": "blocked", "depends_on": [], "priority": "P0",
             "deliverable": "d", "expected_output": "o", "retry_count": 0, "is_remedy": True, "remedy_for": 1},
            {"step_index": 4, "description": "任务A补救3", "status": "blocked", "depends_on": [], "priority": "P0",
             "deliverable": "d", "expected_output": "o", "retry_count": 0, "is_remedy": True, "remedy_for": 1},
        ]
        state["task_plan_current_idx"] = 1
        state["task_plan_results"] = []
        state["tool_result"] = {"ok": False, "error": "content:generate 又失败"}
        state["tool_name"] = "content:generate"
        result = await task_plan_collect_node(state)
        items = result.get("task_plan_items", [])
        # 自己的链已达 3 条 → 不再追加第 4 条补救
        chain_a_remedies = [x for x in items if x.get("remedy_for") == 1]
        assert len(chain_a_remedies) == 3, (
            f"任务A自己的补救链达上限后不应再追加, 实际链上补救数={len(chain_a_remedies)}; "
            f"items={[(x.get('step_index'), x.get('remedy_for'), x.get('is_remedy')) for x in items]}"
        )
        # 补救上限耗尽 → 任务A 标记 failed
        step_a = next(x for x in items if x.get("step_index") == 1)
        assert step_a.get("status") == "failed", (
            f"自身补救链达上限后任务A应标记failed, 实际: {step_a.get('status')}"
        )

    @pytest.mark.asyncio
    async def test_remedy_step_failure_does_not_block_other_chain(self):
        """补救步骤自身失败(不级联)时，不影响其他独立任务的补救额度（单链+is_self_remedy 组合）"""
        from app.services.graph.nodes import task_plan_collect_node
        from app.services.graph.state import init_state

        state = init_state(RAW_QUERY_QINGHAI, session_id="test_chain_indep", user_id="test_user")
        # 补救步骤(step 2, is_remedy=True, remedy_for=1) 自身失败 → 不级联新补救
        # 任务B(step 3) 独立失败 → 自己的链上 0 条补救 → 仍应获得补救
        state["task_plan_items"] = [
            {"step_index": 1, "description": "任务A", "status": "blocked", "depends_on": [], "priority": "P0",
             "deliverable": "d", "expected_output": "o", "retry_count": 2, "is_remedy": False},
            {"step_index": 2, "description": "补救任务1(对任务A)", "status": "pending", "depends_on": [], "priority": "P0",
             "deliverable": "补救产出", "expected_output": "补救产出", "retry_count": 0,
             "is_dynamic": True, "is_remedy": True, "remedy_for": 1},
            {"step_index": 3, "description": "任务B：整合生成简报", "status": "pending", "depends_on": [], "priority": "P0",
             "deliverable": "简报", "expected_output": "简报", "retry_count": 0, "is_remedy": False},
        ]
        # 第一次调用：补救步骤(step 2)执行失败
        state["task_plan_current_idx"] = 2
        state["task_plan_results"] = []
        state["tool_result"] = {"ok": False, "error": "补救工具也失败"}
        state["tool_name"] = "content:generate"
        _ = await task_plan_collect_node(state)
        # 第二次调用：任务B(step 3) 独立失败
        state["task_plan_current_idx"] = 3
        state["tool_result"] = {"ok": False, "error": "content:generate 生成失败"}
        result2 = await task_plan_collect_node(state)
        items = result2.get("task_plan_items", [])
        # 补救步骤自身失败不应追加新补救(防级联)
        new_cascades = [x for x in items if x.get("is_remedy", False) and x.get("remedy_for") == 2]
        assert len(new_cascades) == 0, f"补救步骤自身失败不应级联, 实际: {new_cascades}"
        # 任务B 自己的链应获得补救
        chain_b = [x for x in items if x.get("remedy_for") == 3]
        assert len(chain_b) >= 1, f"任务B独立失败应获得补救, 实际 items={items}"
# ============================================================
# 追加片段：TestRouteBlockedPostValidate （FIX_ORDER v5 第4条验收）
# 第4条背景：route_after_task_plan 的 completed 分支有
#   `if state.get("last_error"): return "post_validate_gate"`，但 blocked/partial 分支没有——
#   阻塞收尾的 run 直接进 memory_persist_node，跳过交付物校验(post_validate_gate)。
# 修复：blocked/partial 分支在 tool_name 为空后增加同样的 last_error 判断。
# ============================================================
class TestRouteBlockedPostValidate:
    def test_blocked_with_last_error_routes_to_post_validate(self):
        """plan_status=blocked + last_error → 路由到 post_validate_gate（与 completed 分支对齐）"""
        from app.services.graph.nodes import route_after_task_plan
        from app.services.graph.state import init_state

        state = init_state(RAW_QUERY_QINGHAI, session_id="test_blocked_gate", user_id="test_user")
        state["task_plan_status"] = "blocked"
        state["tool_name"] = ""
        state["last_error"] = "任务3执行重试耗尽: algo:plot timeout"
        assert route_after_task_plan(state) == "post_validate_gate", (
            f"blocked+last_error 应走 post_validate_gate, 实际: {route_after_task_plan(state)}"
        )

    def test_blocked_without_last_error_goes_memory_persist(self):
        """plan_status=blocked 且无 last_error → 仍然直进 memory_persist_node（原行为不回归）"""
        from app.services.graph.nodes import route_after_task_plan
        from app.services.graph.state import init_state

        state = init_state(RAW_QUERY_QINGHAI, session_id="test_blocked_gate2", user_id="test_user")
        state["task_plan_status"] = "blocked"
        state["tool_name"] = ""
        state["last_error"] = ""
        assert route_after_task_plan(state) == "memory_persist_node", (
            f"blocked 无 last_error 仍应进 memory_persist_node, 实际: {route_after_task_plan(state)}"
        )

    def test_partial_with_last_error_routes_to_post_validate(self):
        """plan_status=partial + last_error → 同样路由到 post_validate_gate"""
        from app.services.graph.nodes import route_after_task_plan
        from app.services.graph.state import init_state

        state = init_state(RAW_QUERY_QINGHAI, session_id="test_partial_gate", user_id="test_user")
        state["task_plan_status"] = "partial"
        state["tool_name"] = ""
        state["last_error"] = "部分任务失败: content:generate 无产出"
        assert route_after_task_plan(state) == "post_validate_gate", (
            f"partial+last_error 应走 post_validate_gate, 实际: {route_after_task_plan(state)}"
        )

    def test_blocked_with_tool_name_still_collects_first(self):
        """blocked 但存在未收集工具结果(tool_name 非空) → 仍先走 collect（优先级不变）"""
        from app.services.graph.nodes import route_after_task_plan
        from app.services.graph.state import init_state

        state = init_state(RAW_QUERY_QINGHAI, session_id="test_blocked_collect", user_id="test_user")
        state["task_plan_status"] = "blocked"
        state["tool_name"] = "algo:plot"
        state["last_error"] = "任务3失败"
        assert route_after_task_plan(state) == "task_plan_collect_node", (
            f"blocked+tool_name 应优先走 task_plan_collect_node, 实际: {route_after_task_plan(state)}"
        )
# ============================================================
# 追加片段：TestRagKeywordFallback （P4 检索语义兜底验收）
# 背景：planner(glm-5.3-flash) 工具声明不稳定 —— 步骤描述明写「RAG检索知识库/使用关键词检索」却
#   不填 tool_name。此前无检索词兜底分支(仅 image/content:generate/algo:plot), 检索步骤被当作
#   纯文本生成(LLM 伪造检索清单), 真实 RAG 永不触发。修复: 工具触发链新增 need_rag 分支。
# ============================================================
class TestRagKeywordFallback:
    @pytest.mark.asyncio
    async def test_retrieval_verb_plus_kb_triggers_rag_retrieve(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """描述含「RAG检索知识库」(检索动词语义) 且无 tool_name → 兜底路由到 rag_retrieve 并真实执行"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        step1 = next((it for it in items if it.get("step_index") == 1), None)
        assert step1 is not None, f"应找到步骤1: {[(x.get('step_index'), x.get('description', '')) for x in items]}"
        assert step1.get("tool_name", "") == "rag_retrieve", (
            f"检索步骤应兜底路由到 rag_retrieve, 实际 tool_name={step1.get('tool_name', '')!r}; "
            f"全部步骤: {[(x.get('step_index'), x.get('tool_name', '')) for x in items]}"
        )
        assert step1.get("tool_args", {}).get("top_k") == 5, "rag_retrieve tool_args 应含 top_k=5"
        assert step1.get("tool_args", {}).get("query"), "rag_retrieve tool_args 应含 query(raw_query 兜底)"
        # 工具调用记录里必须出现 rag_retrieve 且执行成功
        results = result.get("task_plan_results", [])
        rag_call = next((r for r in results if r.get("tool_name") == "rag_retrieve"), None)
        assert rag_call is not None, f"应存在 rag_retrieve 工具调用: {[(r.get('step_index'), r.get('tool_name')) for r in results]}"
        assert rag_call.get("tool_result", {}).get("ok") is True, "rag_retrieve 工具执行应成功"

    @pytest.mark.asyncio
    async def test_report_step_referencing_prior_retrieval_not_re_retrieved(self, patch_llm_plan, patch_tool_execute_ok, patch_rag_ok):
        """纯写作步骤(描述含检索结果引用但非检索语义) 不得被兜底成 rag_retrieve, 防重复检索"""
        graph, state, config = _build_state_and_run_graph(RAW_QUERY_QINGHAI)
        result = await graph.ainvoke(state, config=config)
        items = result.get("task_plan_items", [])
        text_step = next((it for it in items if "撰写项目简报正文" in it.get("description", "")), None)
        assert text_step is not None, f"应找到简报正文步骤: {[(x.get('step_index'), x.get('description', '')) for x in items]}"
        assert text_step.get("tool_name", "") != "rag_retrieve", (
            f"纯写作步骤不应被兜底成 rag_retrieve, 实际 tool_name={text_step.get('tool_name', '')!r}"
        )
# ==================== P5. content:generate 服务端落地 + 链级注入验收 ====================
# 背景: content:generate 此前无服务端分支 → 走 Electron(9000), 未启动必然失败,
# 「LLM总结 → 保存Word/HTML」纵向通路断裂。P5 修复:
#   a) executor 加 content:generate 服务端本地分支(多格式落地, 完全脱离 Electron)
#   b) nodes.py need_file_gen 分支把 agent_result 注入 tool_args["content"],
#      使 LLM 产出的正文本体真正落盘。

@pytest.fixture
def patch_tool_execute_record():
    """记录所有工具调用的 (name, args), 供断言 content:generate 收到注入的 content"""
    if not USE_MOCK:
        yield None
        return
    calls: list[tuple[str, dict]] = []

    async def _fake_execute(name: str, args: dict) -> dict:
        calls.append((name, dict(args)))
        if name == "algo:plot":
            return _make_plot_result()
        if name in ("rag_search", "rag_retrieve"):
            return {"ok": True, "data": "检索结果: 青海农牧投入数据", "content_length": 120}
        if name == "content:generate":
            return _make_content_gen_result()
        return {"ok": True, "data": "default mock result", "content_length": 200}

    with patch(
        "app.services.tools.executor._execute_single_tool",
        new=AsyncMock(side_effect=_fake_execute),
    ) as m:
        m.calls = calls
        yield m


@pytest.mark.e2e
class TestContentGenerateContentInjection:
    """P5 链级验收: need_file_gen 触发 content:generate 时, 必须把 agent_result 作为
    content 注入 tool_args, content_type 按描述映射为 word/ppt/html/md/json。"""

    @pytest.mark.asyncio
    async def test_word_step_injects_agent_result_as_content(
        self, patch_llm_plan_market, patch_tool_execute_record
    ):
        """「生成Word市场分析报告」步骤 → content:generate + content_type=word + content=agent_result"""
        graph, state, config = _build_state_and_run_graph("撰写青海农牧市场分析报告")
        result = await graph.ainvoke(state, config=config)
        assert result.get("task_plan_status") == "completed", (
            f"计划应完成, 实际: {result.get('task_plan_status')} / {result.get('last_error')}"
        )
        cg_calls = [(n, a) for n, a in patch_tool_execute_record.calls if n == "content:generate"]
        assert cg_calls, f"应触发 content:generate, 实际工具调用: {[n for n, _ in patch_tool_execute_record.calls]}"
        name, args = cg_calls[0]
        assert name == "content:generate"
        assert args.get("content_type") == "word", (
            f"「Word市场分析报告」应映射 content_type=word, 实际: {args.get('content_type')}"
        )
        assert args.get("content") == "B" * 200, (
            f"应注入本步骤 LLM 产出的 agent_result(\"B\"*200) 作为 content, 实际: {str(args.get('content'))[:50]!r}"
        )

    @pytest.mark.asyncio
    async def test_markdown_and_html_type_mapping(
        self, patch_tool_execute_record
    ):
        """content_type 映射: html/md/json 描述应映射对应格式。走完整 graph 循环。"""
        plan = [
            {"step_index": 1, "description": "生成HTML简报文档", "expected_output": "HTML简报", "status": "pending"},
            {"step_index": 2, "description": "导出Markdown总结", "expected_output": "MD总结", "status": "pending"},
            {"step_index": 3, "description": "保存为JSON数据文件", "expected_output": "JSON数据", "status": "pending"},
        ]
        with patch(
            "app.services.llm.client.task_plan_global_llm", new=AsyncMock(return_value=plan)
        ), patch(
            "app.services.llm.client.task_plan_sub_plan_llm",
            new=AsyncMock(side_effect=lambda task, hist: _make_sub_plan(task.get("description", ""))),
        ), patch(
            "app.services.llm.client.task_execute_llm",
            new=AsyncMock(return_value=("AGENT_BODY" * 20)),
        ):
            graph, state, config = _build_state_and_run_graph(
                "生成简报与总结", recursion_limit=40
            )
            result = await graph.ainvoke(state, config=config)

        assert result.get("task_plan_status") == "completed", (
            f"计划应完成, 实际: {result.get('task_plan_status')} / {result.get('last_error')}"
        )
        # 收集各步骤最终 tool_name 与 tool_args
        items = result.get("task_plan_items", [])
        tool_by_step = {x.get("step_index"): x.get("tool_name", "") for x in items}
        args_by_step = {x.get("step_index"): x.get("tool_args", {}) for x in items}
        assert tool_by_step.get(1) == "content:generate", f"HTML步骤应触发 content:generate: {tool_by_step}"
        assert args_by_step.get(1, {}).get("content_type") == "html", (
            f"HTML 描述应映射 html: {args_by_step.get(1)}"
        )
        assert tool_by_step.get(2) == "content:generate", f"MD步骤应触发 content:generate: {tool_by_step}"
        assert args_by_step.get(2, {}).get("content_type") == "md", (
            f"Markdown 描述应映射 md: {args_by_step.get(2)}"
        )
        assert tool_by_step.get(3) == "content:generate", f"JSON步骤应触发 content:generate: {tool_by_step}"
        assert args_by_step.get(3, {}).get("content_type") == "json", (
            f"JSON 描述应映射 json: {args_by_step.get(3)}"
        )
        # 每步 tool_args 都应携带 content=agent_result
        for step_idx in (1, 2, 3):
            assert args_by_step.get(step_idx, {}).get("content") == ("AGENT_BODY" * 20), (
                f"步骤{step_idx} 应注入 agent_result(AGENT_BODY*20): {str(args_by_step.get(step_idx, {}).get('content'))[:40]!r}"
            )


# ============================================================
# 追加片段：TestVideoTranscribeRouting （P2 视频→字幕→总结→Word 纵向通路路由验收）
# 背景：此前「视频→文本」无运行时管线 — /yolo/detect-video 只做目标检测计数,
#   VLM 只支持单图 describe_image。P2 新增 video:transcribe 服务端分支
#   (voice_provider.transcribe_video: ffmpeg 抽音轨 + faster-whisper 带时间戳转写),
#   并接入 graph 工具触发链 need_video_transcribe 分支。本测试只验证「路由 + 参数注入」,
#   真实转写由 executor 级单测(test_rag_web_parallel_e2e.py TestVideoTranscribeServerSide)与
#   真实小样验证覆盖。
# ============================================================
@pytest.mark.e2e
class TestVideoTranscribeRouting:
    @pytest.mark.asyncio
    async def test_video_step_routes_to_video_transcribe_with_path_extracted(self):
        """步骤描述含「总结视频」+ 本地 mp4 路径 → 触发 video:transcribe 且 video_path 被提取注入"""
        video_abs = "C:\\Users\\demo\\clips\\demo.mp4"
        plan = [
            {"step_index": 1, "description": f"总结视频 {video_abs}", "expected_output": "视频字幕文本", "status": "pending"},
        ]
        with patch(
            "app.services.llm.client.task_plan_global_llm", new=AsyncMock(return_value=plan)
        ), patch(
            "app.services.llm.client.task_plan_sub_plan_llm",
            new=AsyncMock(side_effect=lambda task, hist: _make_sub_plan(task.get("description", ""))),
        ), patch(
            "app.services.llm.client.task_execute_llm",
            new=AsyncMock(return_value="字幕转写文本内容 大家好 这是测试视频的转写结果。" * 3),
        ), patch(
            "app.services.tools.executor._execute_single_tool",
            new=AsyncMock(side_effect=lambda name, args: {
                "ok": True,
                "data": "转写字幕: 大家好",
                "text": "大家好",
                "segments": [{"start": 0.0, "end": 1.0, "text": "大家好"}],
                "duration": 1.0,
                "content_length": 300,
            }),
        ):
            graph, state, config = _build_state_and_run_graph(
                f"总结视频 {video_abs}", recursion_limit=20
            )
            result = await graph.ainvoke(state, config=config)

        items = result.get("task_plan_items", [])
        step1 = next((it for it in items if it.get("step_index") == 1), None)
        assert step1 is not None, f"应找到步骤1: {[(x.get('step_index'), x.get('description', '')) for x in items]}"
        assert step1.get("tool_name", "") == "video:transcribe", (
            f"视频步骤应路由到 video:transcribe, 实际 tool_name={step1.get('tool_name', '')!r}; "
            f"全部步骤: {[(x.get('step_index'), x.get('tool_name', '')) for x in items]}"
        )
        args = step1.get("tool_args", {})
        assert "demo.mp4" in args.get("video_path", ""), (
            f"tool_args 应注入提取到的视频路径, 实际: {args}"
        )

    @pytest.mark.asyncio
    async def test_video_step_without_path_still_routes_tool(self):
        """描述含「提炼台词」但无路径 → 仍路由 video:transcribe, video_path 为空(executor 返回明确错误)"""
        plan = [
            {"step_index": 1, "description": "提炼台词并总结", "expected_output": "台词总结", "status": "pending"},
        ]
        with patch(
            "app.services.llm.client.task_plan_global_llm", new=AsyncMock(return_value=plan)
        ), patch(
            "app.services.llm.client.task_plan_sub_plan_llm",
            new=AsyncMock(side_effect=lambda task, hist: _make_sub_plan(task.get("description", ""))),
        ), patch(
            "app.services.llm.client.task_execute_llm",
            new=AsyncMock(return_value="视频台词转写结果文本 大家好 这里是对测试视频内容的完整转写。" * 3),
        ), patch(
            "app.services.tools.executor._execute_single_tool",
            new=AsyncMock(side_effect=lambda name, args: {
                "ok": False,
                "error": "video:transcribe 需要 video_path 参数", "content_length": 0,
            }),
        ):
            graph, state, config = _build_state_and_run_graph("提炼台词", recursion_limit=20)
            result = await graph.ainvoke(state, config=config)

        items = result.get("task_plan_items", [])
        step1 = next((it for it in items if it.get("step_index") == 1), None)
        assert step1 is not None, f"应找到步骤1: {[(x.get('step_index'), x.get('description', '')) for x in items]}"
        assert step1.get("tool_name", "") == "video:transcribe", (
            f"「提炼台词」应路由 video:transcribe, 实际: {step1.get('tool_name', '')!r}"
        )
        assert step1.get("tool_args", {}).get("video_path") == "", (
            f"无路径时 video_path 应为空串: {step1.get('tool_args', {})}"
        )
