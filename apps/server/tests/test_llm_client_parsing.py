"""
LLM client parsing tolerance tests (v5 integration findings, 2026-11).

Regression guards discovered during goaichat relay integration tests:
1. JSON null tolerance for TaskPlanGlobalItem.
   pydantic v2 rejects explicit null for plain str/dict fields, which would
   fail the whole items payload and drop the entire plan.
2. max_tokens propagation in llm_parse_with_retry.
   Reasoning models spend tokens on reasoning_content; without a big enough
   max_tokens the content part is empty (finish_reason=length) and JSON
   parsing necessarily fails.
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

SERVER_ROOT = Path(__file__).resolve().parent.parent
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from app.services.llm.client import (
    TASK_PLAN_MAX_TOKENS,
    TaskPlanGlobalOutput,
    llm_parse_with_retry,
)


class TestTaskPlanNullTolerance:
    """Regression: LLM relays may return JSON null for tool_name / tool_args."""

    def test_null_tool_name_and_args_are_normalized(self):
        raw = '{"items": [{"tool_name": null, "tool_args": null}]}'
        out = TaskPlanGlobalOutput.model_validate_json(raw)
        item = out.items[0]
        assert item.tool_name == ""
        assert item.tool_args == {}

    def test_missing_step_index_and_deliverables_get_defaults(self):
        raw = '{"items": [{"description": "step A"}]}'
        out = TaskPlanGlobalOutput.model_validate_json(raw)
        item = out.items[0]
        assert item.step_index == 0
        assert item.description == "step A"
        assert item.expected_output == ""
        assert item.status == "pending"

    def test_null_status_falls_back_to_pending(self):
        raw = '{"items": [{"status": null}]}'
        out = TaskPlanGlobalOutput.model_validate_json(raw)
        assert out.items[0].status == "pending"

    def test_valid_values_passthrough(self):
        raw = (
            '{"items": [{"step_index": 2, "description": "d", '
            '"expected_output": "e", "tool_name": "web:search", '
            '"tool_args": {"query": "x"}}]}'
        )
        out = TaskPlanGlobalOutput.model_validate_json(raw)
        item = out.items[0]
        assert item.step_index == 2
        assert item.tool_name == "web:search"
        assert item.tool_args == {"query": "x"}
        dumped = item.model_dump()
        assert dumped["tool_name"] == "web:search"
        assert dumped["tool_args"] == {"query": "x"}


class TestMaxTokensPlannerBudget:
    """Regression: reasoning models need enough room to survive reasoning_content."""

    def test_planner_budget_is_above_floor(self):
        # Integration recommendation: planner max_tokens >= 1200
        assert TASK_PLAN_MAX_TOKENS >= 1200

    def _make_relay_client(self):
        msg = MagicMock()
        msg.content = '{"items": []}'
        choice = MagicMock()
        choice.message = msg
        resp = MagicMock()
        resp.choices = [choice]

        client = MagicMock()
        client.chat.completions.create = AsyncMock(return_value=resp)
        # Relay does not support strict json_schema -> auto fallback to create+json
        client.beta.chat.completions.parse.side_effect = Exception(
            "strict json_schema not supported by relay"
        )
        return client

    def test_max_tokens_reaches_create_call(self):
        client = self._make_relay_client()
        with patch("app.services.llm.client.get_llm_client", return_value=client), \
             patch.dict("app.services.llm.client.os.environ", {
                 "LLM_STRUCTURED_OUTPUT": "auto",
                 "LLM_MODEL": "qwen3.7-plus",
             }):
            parsed, _ = asyncio.run(llm_parse_with_retry(
                "test", TaskPlanGlobalOutput, max_tokens=2000,
            ))
        assert parsed is not None
        kwargs = client.chat.completions.create.call_args.kwargs
        assert kwargs["max_tokens"] == 2000