"""14.15 依赖上下文压缩：使用固定相关性分数和模拟 Provider，无需模型或 API Key。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from prometheus_client import REGISTRY

from coordinator import dispatcher
from coordinator.context_compactor import (
    CORE_MARK, DETAIL_MARK, OUTPUT_CONVENTION,
    allocate_budgets, compact_context, compact_one, split_sections,
)
from coordinator.planner import TaskSpec
from core.config import settings
from providers.types import ProviderResponse, TextBlock, ToolUseBlock, Usage
from tools.builtin.prior_output import GetPriorOutputTool

LONG_STORY = "复现过程：先构造输入，再观察输出。" * 300
FIX_CODE = "```python\ndef fix(page: int) -> int:\n    return max(page, 1)\n```"


def test_under_budget_is_untouched():
    raw = {"t1": "短结果", "t2": "另一个短结果"}
    relevance = Mock()
    report = compact_context("写测试", raw, total_budget=sum(map(len, raw.values())), relevance_fn=relevance)
    assert report.context == raw
    assert report.truncated_ids == []
    assert report.saved_chars == 0
    relevance.assert_not_called()


def test_code_block_is_always_kept():
    text = f"{LONG_STORY}\n根因是页码可能为 0，修复如下：\n{FIX_CODE}\n验证通过。"
    new, truncated = compact_one("t1", text, budget=800)
    assert truncated and len(new) < len(text) // 3
    assert FIX_CODE in new
    assert "get_prior_output" in new
    assert new.startswith("复现过程") and new.endswith("验证通过。")


def test_code_literals_and_unclosed_fences():
    literal = f'```python\nprint("{CORE_MARK}")\n```'
    unclosed = "```python\n" + "x = 1\n" * 200
    text = f"{LONG_STORY}\n{literal}\n{LONG_STORY}\n{FIX_CODE}\n{LONG_STORY}\n{unclosed}"
    new, truncated = compact_one("t1", text, budget=800)
    assert truncated
    assert new.index(literal) < new.index(FIX_CODE)
    assert new.endswith(unclosed)
    assert new.count("get_prior_output") == 1


def test_core_section_is_kept_in_full():
    body = f"最终结论：分页参数必须 >= 1。\n{FIX_CODE}\n" + "重要结论。" * 300
    text = f"{CORE_MARK}\n{body}\n{DETAIL_MARK}\n{LONG_STORY}"
    core, rest = split_sections(text)
    assert core == f"{CORE_MARK}\n{body}" and rest.startswith(DETAIL_MARK)
    new, truncated = compact_one("t1", text, budget=1000)
    assert truncated and new.startswith(core)
    assert compact_one("t1", core, budget=1000) == (core, False)


def test_narrative_keeps_head_and_tail():
    text = "头" * 700 + "中" * 2000 + "尾" * 300
    new, truncated = compact_one("t1", text, budget=1000)
    assert truncated and new.startswith("头" * 700) and new.endswith("尾" * 300)
    assert "中" not in new and "已省略 2000 字" in new


def test_never_drops_a_dependency():
    raw = dict.fromkeys(["t1", "t2", "t3"], LONG_STORY)
    report = compact_context("写测试", raw, total_budget=1500, min_per_dep=400,
                             relevance_fn=lambda task, texts: [0.0, 0.0, 0.0])
    assert report.truncated_ids == list(raw)
    for dep, text in report.context.items():
        assert text.startswith("复现过程") and f'task_id="{dep}"' in text
        assert raw[dep] == LONG_STORY
    assert report.saved_chars == 3 * len(LONG_STORY) - sum(map(len, report.context.values())) > 0


def test_relevance_only_shifts_budget():
    raw = {"t1": LONG_STORY, "t2": LONG_STORY, "t3": "短产出" * 10}
    budgets = allocate_budgets("任务", raw, total_budget=4000, min_per_dep=500,
                               relevance_fn=lambda task, texts: [0.9, 0.1, 0.5])
    assert budgets["t3"] == len(raw["t3"])
    assert budgets["t1"] > budgets["t2"] >= 500
    assert sum(budgets.values()) == 4000


def test_relevance_failure_falls_back_to_equal_split():
    broken = Mock(side_effect=RuntimeError("模型不可用"))
    budgets = allocate_budgets("任务", {"t1": LONG_STORY, "t2": LONG_STORY}, 4000, 500, broken)
    assert budgets == {"t1": 2000, "t2": 2000}


@pytest.mark.parametrize("scores", [[0.9], [float("nan"), 0.9]])
def test_invalid_relevance_falls_back_to_equal_split(scores):
    budgets = allocate_budgets("任务", {"t1": LONG_STORY, "t2": LONG_STORY}, 4000, 500,
                               relevance_fn=lambda task, texts: scores)
    assert budgets == {"t1": 2000, "t2": 2000}


async def test_prior_output_tool_pages_through_original():
    text = "0123456789" * 1000
    tool = GetPriorOutputTool({"t1": text})
    first = await tool.execute({"task_id": "t1", "limit": 300})
    assert first.startswith(text[:300]) and "offset 设为 300" in first
    middle = await tool.execute({"task_id": "t1", "offset": 300, "limit": 99999})
    assert middle.startswith(text[300:8300]) and "offset 设为 8300" in middle
    last = await tool.execute({"task_id": "t1", "offset": 8300})
    assert last.startswith(text[8300:]) and "已到结尾" in last
    assert (await tool.execute({"task_id": "t9"})).startswith("错误")
    assert (await tool.execute({"task_id": "t1", "offset": "abc"})).startswith("错误")


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "context_compaction_enabled", True)
    monkeypatch.setattr(settings, "context_budget_chars", 1000)
    monkeypatch.setattr(settings, "context_min_chars_per_dep", 500)
    monkeypatch.setattr(settings, "context_compaction_use_relevance", False)


async def test_dispatcher_injects_compacted_context(enabled, monkeypatch):
    spec = TaskSpec(id="t3", agent="test_writer", input="写测试", depends_on=["t1", "t2"])
    prior = {"t1": LONG_STORY + FIX_CODE, "t2": "短结果", "other": "非依赖"}
    run = AsyncMock(return_value=("ok", Usage(), None))
    monkeypatch.setattr(dispatcher, "_get_agent", lambda name: SimpleNamespace(run=run))
    log, done = Mock(), Mock()
    counter = "context_compaction_saved_chars_total"
    before = REGISTRY.get_sample_value(counter)
    result = await dispatcher._run_one(spec, prior, log=log, on_task_done=done)

    assert result == run.return_value
    done.assert_called_once_with(spec, "ok")
    context = run.await_args.kwargs["context"]
    assert set(context) == {"t1", "t2"} and context["t2"] == "短结果"
    assert FIX_CODE in context["t1"] and len(context["t1"]) < len(LONG_STORY)
    tool, = run.await_args.kwargs["extra_tools"]
    assert tool.name == "get_prior_output"
    assert tool.input_schema["properties"]["task_id"]["enum"] == ["t1"]
    assert (await tool.execute({"task_id": "t2"})).startswith("错误")
    saved = len(prior["t1"]) - len(context["t1"])
    assert REGISTRY.get_sample_value(counter) - before == saved
    log.info.assert_any_call(
        "context_compacted", task_id="t3", truncated=["t1"],
        original_chars=len(prior["t1"]) + len(prior["t2"]),
        kept_chars=sum(map(len, context.values())), saved_chars=saved,
    )


async def test_passthrough_does_not_register_a_tool(enabled):
    spec = TaskSpec(id="t2", agent="test_writer", input="写测试", depends_on=["t1"])
    counter = "context_compaction_total"
    labels = {"result": "passthrough"}
    before = REGISTRY.get_sample_value(counter, labels) or 0
    for raw in ({"t1": "短结果"}, {"t1": FIX_CODE * 100}):
        assert await dispatcher._prepare_context(spec, raw, Mock()) == (raw, None)
    assert REGISTRY.get_sample_value(counter, labels) == before + 2


async def test_recall_through_agent_loop_and_switch_off(enabled, monkeypatch):
    """只替换 Provider；经过真实的子 Agent、注册表、工具执行器和会话埋点。"""
    from sub_agents.test_writer import TestWriterAgent

    agent = TestWriterAgent()
    monkeypatch.setattr(dispatcher, "_get_agent", lambda name: agent)
    marker = "只在原文中出现"
    prior = {"t1": LONG_STORY + marker + LONG_STORY}
    spec = TaskSpec(id="t2", agent=agent.name, input="写测试", depends_on=["t1"])
    recall = ToolUseBlock(id="call1", name="get_prior_output", input={
        "task_id": "t1", "offset": len(LONG_STORY), "limit": len(marker),
    })
    answer = ProviderResponse(content=[TextBlock(text="完成")], stop_reason="end_turn", usage=Usage())
    chat = AsyncMock(side_effect=[
        ProviderResponse(content=[recall], stop_reason="tool_use", usage=Usage(input_tokens=10)),
        answer, answer,
    ])
    monkeypatch.setattr("sub_agents.base.get_provider", lambda: SimpleNamespace(model_name="fake", chat=chat))

    text, usage, metrics = await dispatcher._run_one(spec, prior)
    first, second = (call.kwargs for call in chat.await_args_list)
    assert first["system"].endswith(OUTPUT_CONVENTION)
    assert marker not in first["messages"][0].content[0].text
    assert "get_prior_output" in {tool.name for tool in first["tools"]}
    assert second["messages"][-1].content[0].content.startswith(marker)
    assert text == "完成" and usage.input_tokens == 10
    assert metrics.tool_names_called == ["get_prior_output"]

    # 同一实例再次执行，关闭开关后不得沿用上一次任务的工具、提示或压缩结果。
    monkeypatch.setattr(settings, "context_compaction_enabled", False)
    await dispatcher._run_one(spec, prior)
    last = chat.await_args.kwargs
    assert OUTPUT_CONVENTION not in last["system"]
    assert prior["t1"] in last["messages"][0].content[0].text
    assert "get_prior_output" not in {tool.name for tool in last["tools"]}
