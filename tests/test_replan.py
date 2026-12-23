"""16.1：使用固定规划和子任务回复，不访问外部模型、知识库或 Redis。"""
import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from coordinator import agent, dispatcher, planner
from coordinator.planner import TaskSpec
from core.config import settings
from providers.types import ProviderResponse, TextBlock, Usage
from sub_agents.base import SubAgent


MISSING = "[MISSING_CONTEXT] 缺少分页规范"


def reply(text, tokens=10):
    return ProviderResponse(
        content=[TextBlock(text=text)], stop_reason="end_turn",
        usage=Usage(input_tokens=tokens, output_tokens=2, cache_read_tokens=1),
    )


def plan(*tasks):
    return reply(json.dumps({"tasks": [asdict(t) for t in tasks]}, ensure_ascii=False), tokens=30)


def mock_planner(monkeypatch, *responses):
    chat = AsyncMock(side_effect=responses)
    monkeypatch.setattr(planner, "get_provider", lambda: SimpleNamespace(model_name="_local", chat=chat))
    return chat


def mock_agents(monkeypatch, answers):
    calls = {}

    async def run(*, task, context, **kwargs):
        calls.setdefault(task, []).append(context)
        answer = answers[task]
        if isinstance(answer, Exception):
            raise answer
        return answer, Usage(input_tokens=5), None

    worker = SimpleNamespace(run=run)
    monkeypatch.setattr(dispatcher, "_get_agent", lambda name: worker if name == "a" else None)
    return calls


@pytest.mark.parametrize("stream", [False, True])
async def test_missing_dependency_is_repaired_in_coordinator(monkeypatch, stream):
    """同波次检索成功、审查缺上下文；换人审查，替换下游，不能泄漏中间回复。"""
    monkeypatch.setattr(settings, "allow_replan", True)
    monkeypatch.setattr(settings, "max_replans", 1)
    monkeypatch.setattr(settings, "context_compaction_enabled", False)
    store = SimpleNamespace(load_messages=AsyncMock(return_value=[]), append_message=AsyncMock())
    monkeypatch.setattr(agent, "_store", store)
    lookup = TaskSpec("t1", "knowledge_agent", "查规范")
    planner_chat = mock_planner(
        monkeypatch,
        plan(lookup, TaskSpec("t2", "code_reviewer", "初次审查"),
             TaskSpec("t3", "test_writer", "旧测试", ["t2"])),
        plan(lookup, TaskSpec("t2", "debugger", "按规范修正", ["t1"]),
             TaskSpec("t3", "test_writer", "新测试", ["t2"])),
    )

    class Specialist(SubAgent):
        name = "expert"
        system_prompt = "测试专家"

    monkeypatch.setattr(dispatcher, "_get_agent", lambda _: Specialist())
    spec_text = "上限 20 条。" + "x" * 600 + "规范末尾"
    prompts = []
    release = asyncio.Event()

    async def answer(*, messages, **kwargs):
        prompt = messages[0].content[0].text
        prompts.append(prompt)
        task = prompt.splitlines()[0]
        if stream and task == "初次审查":
            await release.wait()
        return reply({"查规范": spec_text, "初次审查": MISSING, "按规范修正": "已修正", "新测试": "测试通过"}[task])

    monkeypatch.setattr("sub_agents.base.get_provider", lambda: SimpleNamespace(model_name="_local", chat=answer))
    request = "按规范审查分页并写测试"
    coordinator = agent.CoordinatorAgent()
    with capture_logs() as logs:
        if stream:
            async with asyncio.timeout(3):
                chunks = coordinator.ask_stream(request, "s1")
                first = await anext(chunks)
                assert spec_text in first  # 成功节点不必等波次结束才能推送
                release.set()
                text = first + "".join([chunk async for chunk in chunks])
        else:
            result = await coordinator.run(request, "s1")
            text = result.text
            # 2 次规划、4 次子任务调用（含首次失败），不可漏算或重复计费。
            assert result.input_tokens == result.metrics.total_input_tokens == 100
            assert result.output_tokens == result.metrics.total_output_tokens == 12
            assert result.metrics.failure_counts == {"spec_flaw": 1}
            assert len(result.metrics.turns) == 6

    assert planner_chat.await_count == 2
    hint = planner_chat.await_args.kwargs["messages"][-1].content[0].text
    assert all(part in hint for part in (request, MISSING, "初次审查", "旧测试", "上限 20 条"))
    assert "规范末尾" not in hint
    assert len(prompts) == 4 and prompts.count("查规范") == 1
    assert spec_text in prompts[2] and "【t2_replan的结果】" in prompts[3]
    assert MISSING not in text and "**[debugger]**" in text
    assert all(text.count(part) == 1 for part in (spec_text, "已修正", "测试通过"))
    assert store.append_message.await_args.args == ("s1", "assistant", text)
    events = [e for e in logs if e["event"] == "dispatch_replanned"]
    assert len(events) == 1 and events[0]["failed"] == ["t2"] and events[0]["patch_size"] == 2


@pytest.mark.parametrize("options, answer", [
    ({}, MISSING),
    ({"allow_replan": True, "max_replans": 0}, MISSING),
    ({"allow_replan": True}, "NEEDS_FIX"),
    ({"allow_replan": True}, "说明：示例中的 [MISSING_CONTEXT] 是协议标记"),
    ({"allow_replan": True}, "知识库中无相关规范"),
])
async def test_no_extra_planning_for_disabled_or_normal_results(monkeypatch, options, answer):
    chat = mock_planner(monkeypatch)
    mock_agents(monkeypatch, {"任务": answer})
    seen = []
    results, _, _ = await dispatcher.dispatch(
        [TaskSpec("t", "a", "任务")], on_task_done=lambda _, text: seen.append(text), **options,
    )
    chat.assert_not_awaited()
    assert results == {"t": answer} and seen == [answer]


async def test_patch_id_collision_and_retained_downstream(monkeypatch):
    tasks = [
        TaskSpec("t", "a", "初次"),
        TaskSpec("t_replan", "a", "独立分支"),
        TaskSpec("child", "a", "下游", ["t", "t_replan"]),
    ]
    mock_planner(monkeypatch, plan(
        TaskSpec("extra", "a", "补查"), TaskSpec("t", "a", "修正", ["extra", "t_replan"]),
    ))
    calls = mock_agents(monkeypatch, {
        "初次": MISSING, "独立分支": "保留", "补查": "规范", "修正": "正确结果", "下游": "完毕",
    })
    results, usage, _ = await dispatcher.dispatch(tasks, allow_replan=True)
    assert calls["独立分支"] == [None]
    assert calls["修正"] == [{"extra": "规范", "t_replan": "保留"}]
    assert calls["下游"] == [{"t_replan_replan": "正确结果", "t_replan": "保留"}]
    assert results["child"] == "完毕" and "t" not in results
    assert usage.cache_read_tokens == 1
    assert tasks[2].depends_on == ["t", "t_replan"]  # 不能污染原计划


async def test_whole_branch_with_fresh_ids_does_not_run_old_join(monkeypatch):
    tasks = [
        TaskSpec("x", "a", "审查一"), TaskSpec("y", "a", "审查二"),
        TaskSpec("z", "a", "旧汇总", ["x", "y"]),
    ]
    chat = mock_planner(monkeypatch, plan(
        TaskSpec("p", "a", "补查一"), TaskSpec("q", "a", "补查二"),
        TaskSpec("r", "a", "新汇总", ["p", "q"]),
    ))
    calls = mock_agents(monkeypatch, {
        "审查一": MISSING, "审查二": MISSING, "补查一": "A", "补查二": "B", "新汇总": "AB",
    })
    results, _, _ = await dispatcher.dispatch(tasks, allow_replan=True)
    assert chat.await_count == 1
    assert results == {"p": "A", "q": "B", "r": "AB"}
    assert "旧汇总" not in calls and calls["新汇总"] == [{"p": "A", "q": "B"}]


@pytest.mark.parametrize("error", [ConnectionError(), TimeoutError(), RuntimeError()])
async def test_only_planning_skips_are_repaired(monkeypatch, error):
    chat = mock_planner(monkeypatch, plan(TaskSpec("child", "a", "替代步骤")))
    calls = mock_agents(monkeypatch, {"上游": error, "替代步骤": "已恢复"})
    tasks = [TaskSpec("t", "a", "上游"), TaskSpec("child", "a", "下游", ["t"])]
    results, _, _ = await dispatcher.dispatch(tasks, allow_replan=True)
    if isinstance(error, RuntimeError):
        assert results == {"child_replan": "已恢复"}
        assert chat.await_count == 1
    else:
        assert not results
        chat.assert_not_awaited()
    assert "下游" not in calls


@pytest.mark.parametrize("dep", ["不存在", "t"])
async def test_stalled_plan_can_be_repaired(monkeypatch, dep):
    chat = mock_planner(monkeypatch, plan(TaskSpec("t", "a", "修正")))
    mock_agents(monkeypatch, {"修正": "已恢复"})
    results, _, _ = await dispatcher.dispatch([TaskSpec("t", "a", "原任务", [dep])], allow_replan=True)
    assert results == {"t_replan": "已恢复"}
    assert chat.await_count == 1


@pytest.mark.parametrize("patch", [
    reply('{"tasks": [], "reply": "不能直接作为最终回复"}'),
    reply('{"tasks": [null]}'),
    plan(TaskSpec("t", "a", "修正", ["未知"])),
    plan(TaskSpec("t", "a", "修正", ["c"]), TaskSpec("c", "a", "循环", ["t"])),
    plan(TaskSpec("t", "a", "修正"), TaskSpec("t", "a", "重复")),
    plan(TaskSpec("t", "a", "修正"), TaskSpec("c", "unknown", "未知专家")),
    TimeoutError("规划器不可用"),
])
async def test_bad_patch_is_atomic_and_other_branch_continues(monkeypatch, patch):
    chat = mock_planner(monkeypatch, patch)
    calls = mock_agents(monkeypatch, {"初次": MISSING, "独立": "ok", "正常下游": "完成"})
    tasks = [
        TaskSpec("t", "a", "初次"), TaskSpec("child", "a", "不得执行", ["t"]),
        TaskSpec("ok", "a", "独立"), TaskSpec("ok2", "a", "正常下游", ["ok"]),
    ]
    results, usage, parts = await dispatcher.dispatch(tasks, allow_replan=True, max_replans=2)
    assert set(calls) == {"初次", "独立", "正常下游"}
    assert "未完成" in results["t"] and results["ok2"] == "完成"
    assert chat.await_count == 1
    if isinstance(patch, ProviderResponse):
        assert usage.input_tokens == 15 + patch.usage.input_tokens
        assert parts[0].total_input_tokens == patch.usage.input_tokens


@pytest.mark.parametrize("limit", [1, 2])
async def test_replan_limit_is_shared_across_waves(monkeypatch, limit):
    chat = mock_planner(monkeypatch, plan(TaskSpec("t", "a", "再次失败")), plan(TaskSpec("修复", "a", "成功")))
    calls = mock_agents(monkeypatch, {"初次": MISSING, "再次失败": MISSING, "成功": "完成"})
    delivered = []
    results, _, _ = await dispatcher.dispatch(
        [TaskSpec("t", "a", "初次")], allow_replan=True, max_replans=limit,
        on_task_done=lambda _, text: delivered.append(text),
    )
    assert chat.await_count == limit
    assert len(delivered) == 1 and delivered == list(results.values())
    if limit == 1:
        assert "成功" not in calls and "未完成" in delivered[0]
    else:
        assert delivered == ["完成"]
