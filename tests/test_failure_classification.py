"""15.13 运行链路测试：固定模型回复，不访问 LLM 或向量库。"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from agent_core.executor import ToolExecutor
from agent_core.loop import run_agent_loop
from coordinator import dispatcher
from coordinator.planner import TaskSpec
from core.config import settings
from core.metrics import merge_metrics
from providers.types import ProviderResponse, TextBlock, ToolDefinition, ToolUseBlock, Usage
from sub_agents.knowledge_agent import KnowledgeAgent
from sub_agents.test_writer import TestWriterAgent as Writer
from tools.builtin.prior_output import GetPriorOutputTool
from tools.registry import ToolRegistry


def provider(*turns):
    replies = [
        ProviderResponse(
            content=[TextBlock(text=turn)] if isinstance(turn, str) else turn,
            stop_reason="end_turn" if isinstance(turn, str) else "tool_use",
            usage=Usage(input_tokens=10),
        )
        for turn in turns
    ]
    return SimpleNamespace(model_name="_local", chat=AsyncMock(side_effect=replies))


async def test_missing_context_reaches_request_metrics_and_log(monkeypatch):
    llm = provider("[MISSING_CONTEXT] 未提供待测试的函数")
    monkeypatch.setattr("sub_agents.base.get_provider", lambda: llm)
    monkeypatch.setattr(dispatcher, "_get_agent", lambda _: Writer())
    with capture_logs() as logs:
        results, usage, parts = await dispatcher.dispatch([TaskSpec("t1", "test_writer", "写测试")], "s1")
    assert "[MISSING_CONTEXT]" in llm.chat.await_args.kwargs["system"]
    assert results["t1"].startswith("[MISSING_CONTEXT]")
    assert usage.input_tokens == 10
    assert parts[0].turns[0].failure_category == "spec_flaw"
    assert merge_metrics("s1", "写测试", parts).failure_counts == {"spec_flaw": 1}
    assert [(e["session_id"], e["failure_category"]) for e in logs if e.get("failure_category")] == [
        ("s1", "spec_flaw")
    ]


@pytest.mark.parametrize("error, expected", [
    (RuntimeError("上游任务失败"), {"spec_flaw": 1}),
    (TimeoutError("服务超时"), {}),
])
async def test_skipped_task_does_not_invent_turns_or_tools(monkeypatch, error, expected):
    run = AsyncMock(side_effect=error)
    monkeypatch.setattr(dispatcher, "_get_agent", lambda _: SimpleNamespace(run=run))
    tasks = [TaskSpec("t1", "a", "查规范"), TaskSpec("t2", "b", "写代码", ["t1"])]
    _, _, parts = await dispatcher.dispatch(tasks)
    metrics = merge_metrics("s", "q", parts)
    run.assert_awaited_once()
    assert metrics.failure_counts == expected
    assert not metrics.turns and not metrics.tool_records


async def test_nonexistent_dependency_is_not_silently_lost():
    _, _, parts = await dispatcher.dispatch([TaskSpec("t2", "b", "写代码", ["missing"])])
    assert merge_metrics("s", "q", parts).failure_counts == {"spec_flaw": 1}


@pytest.mark.parametrize("parallel", [False, True])
async def test_only_a_recovered_call_in_the_next_turn_counts(parallel):
    tool = GetPriorOutputTool({"t1": "前置任务原文"})
    bad = ToolUseBlock(id="bad", name=tool.name, input={"task_id": "t1", "offset": "错"})
    good = ToolUseBlock(id="good", name=tool.name, input={"task_id": "t1", "offset": 0})
    turns = [[bad, good]] if parallel else [[bad], [good]]
    llm = provider(*turns, '示例：`"[MISSING_CONTEXT]"`')
    result = await run_agent_loop(
        "查看原文", llm, tools=[tool.definition], executor=ToolExecutor(ToolRegistry().register(tool)),
    )
    assert llm.chat.await_count == len(turns) + 1
    failed, recovered = result.metrics.tool_records
    assert not failed.success and recovered.success
    assert failed.failure_category == (None if parallel else "misalignment")
    assert recovered.failure_category is None
    assert result.metrics.failure_counts == ({} if parallel else {"misalignment": 1})


async def test_different_file_is_not_a_retry():
    tool = SimpleNamespace(name="read_file", execute=AsyncMock(side_effect=[FileNotFoundError(), "ok"]))
    llm = provider(
        [ToolUseBlock(id="a", name=tool.name, input={"path": "a"})],
        [ToolUseBlock(id="b", name=tool.name, input={"path": "b"})],
        "完成",
    )
    result = await run_agent_loop("读文件", llm, executor=ToolExecutor(ToolRegistry().register(tool)))
    assert result.metrics.failure_counts == {}


class LocalKnowledgeAgent(KnowledgeAgent):
    def __init__(self, scores):
        replies = [
            json.dumps({"found": False} if score is None else {
                "found": True,
                "results": [{"source": "api.md", "title_path": "HTTP", "content": "使用 Client",
                             "rerank_score": score, "rrf_score": 0.001}],
            })
            for score in scores
        ]
        name = "search_knowledge_base"
        self._kb_tool = SimpleNamespace(
            name=name, definition=ToolDefinition(name=name, description="检索", input_schema={}),
            execute=AsyncMock(side_effect=replies),
        )


CITED = "使用 Client（来自 api.md 的《HTTP》）"


@pytest.mark.parametrize("scores, answer, expected", [
    ([0.1], CITED, {"verification_failure": 1}),
    ([0.1], "使用 Client（来自 `api.md` 的 `HTTP`）", {"verification_failure": 1}),
    ([0.1], "未找到相关规范", {}),
    ([0.1], "使用其他接口（来自 api.md 的《RPC》）", {}),
    ([None], "未找到相关规范", {}),
    ([0.3], CITED, {}),
    ([0.1, 0.9], CITED, {}),
])
async def test_only_adopted_low_relevance_is_counted(monkeypatch, scores, answer, expected):
    monkeypatch.setattr(settings, "rerank_min_score", 0.3)
    turns = [[ToolUseBlock(id=str(i), name="search_knowledge_base", input={"query": str(i)})]
             for i in range(len(scores))]
    llm = provider(*turns, answer)
    monkeypatch.setattr("sub_agents.base.get_provider", lambda: llm)
    with capture_logs() as logs:
        text, _, metrics = await LocalKnowledgeAgent(scores).run("HTTP 规范")
    assert text == answer
    assert metrics.failure_counts == expected
    assert [e["failure_category"] for e in logs if e.get("failure_category")] == list(expected)
    assert all(r.failure_category is None for r in metrics.tool_records)
