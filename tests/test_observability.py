import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from prometheus_client import REGISTRY

from agent_core.executor import ToolExecutor
from agent_core.loop import run_agent_loop
from coordinator import dispatcher
from coordinator.agent import CoordinatorAgent
from pc_monitor import collector, meter, probes
from providers.types import ProviderResponse, TextBlock, ToolUseBlock, Usage
from sub_agents.base import SubAgent
from tools.builtin.prior_output import GetPriorOutputTool
from tools.registry import ToolRegistry


def value(metric, **labels):
    return REGISTRY.get_sample_value(metric, labels) or 0


def answer(content):
    is_text = isinstance(content, str)
    return ProviderResponse(content=[TextBlock(text=content) if is_text else content],
                            stop_reason="end_turn" if is_text else "tool_use",
                            usage=Usage(input_tokens=10, output_tokens=2, cache_write_tokens=3))


def model(*responses):
    return SimpleNamespace(model_name="_local", chat=AsyncMock(side_effect=responses))


@pytest.mark.parametrize("stream", [False, True])
async def test_planning_wave_and_recovery(monkeypatch, stream):
    class Expert(SubAgent):
        name = "code_reviewer"
        system_prompt = "离线审查"

    def plan(task):
        return answer(json.dumps({"tasks": [{"id": "t", "agent": "code_reviewer",
                                             "input": task, "depends_on": []}]}))

    llm = model(plan("原任务"), answer("[MISSING_CONTEXT] 规范缺失"), plan("修正任务"), answer("已交付"))
    monkeypatch.setattr("coordinator.planner.get_provider", lambda: llm)
    monkeypatch.setattr("sub_agents.base.get_provider", lambda: llm)
    monkeypatch.setattr(dispatcher, "_get_agent", lambda name: Expert())
    engine = CoordinatorAgent(allow_replan=True)
    labels = {"channel": "api", "outcome": "ok"}
    before = value("pc_requests_total", **labels)
    async with meter.observe("api") as r:
        if stream:
            assert "已交付" in "".join([s async for s in engine.ask_stream("审查")])
        else:
            assert "已交付" in (await engine.run("审查")).text
    stages = [p.stage for p in r.points]
    assert stages.count("plan") == stages.count("replan") == 1
    assert stages.count("wave") == stages.count("wait") == 2
    assert r.peak_workers == 1
    assert (r.attempts, r.merged, r.replan_tokens) == (1, 1, 12)
    assert sum(p.inp + p.out for p in r.parts) == 48
    assert sum(p.cache_write for p in r.parts) == 12
    assert value("pc_requests_total", **labels) - before == 1


async def test_tool_failure_retry_and_original_response():
    tool = GetPriorOutputTool({"t1": "原文"})
    bad = ToolUseBlock(id="a", name=tool.name, input={"task_id": "t1", "offset": "错"})
    good = ToolUseBlock(id="b", name=tool.name, input={"task_id": "t1", "offset": 0})
    labels = {"channel": "web", "tool": tool.name}
    before = value("pc_tool_recovered_total", **labels)
    async with meter.observe("web") as r:
        result = await run_agent_loop("回读", model(answer(bad), answer(good), answer("完成")),
                                      tools=[tool.definition], executor=ToolExecutor(ToolRegistry().register(tool)))
    assert result.text == "完成"
    assert [p.outcome for p in r.points if p.stage == "tool"] == ["invalid", "ok"]
    assert value("pc_tool_recovered_total", **labels) - before == 1
    assert sum(p.stage == "llm" for p in r.points) == 3


async def test_concurrency_is_not_wave_width():
    gate = asyncio.Event()
    both = asyncio.Event()
    started = []

    async def worker():
        started.append(1)
        if len(started) == 2:
            both.set()
        await gate.wait()
        return "ok", Usage(), None

    async with meter.observe("web") as r:
        handles = [asyncio.create_task(meter.measure_agent("debugger", worker())) for _ in range(2)]
        await asyncio.wait_for(both.wait(), 1)
        gate.set()
        await asyncio.gather(*handles)
    assert r.peak_workers == 2 and r._busy == 0


async def test_miss_is_not_an_error_and_duplicate_report_is_ignored():
    labels = {"channel": "feishu", "stage": "rag", "outcome": "miss"}
    before = value("pc_stage_events_total", **labels)
    async with meter.observe("feishu") as r:
        with probes.step("rag"):
            with probes.step("rerank"):
                await asyncio.sleep(0)
            probes.top_score(.08)
            probes.mark("miss", "rag")
    collector.receive("feishu", meter.Report.model_validate_json(r.model_dump_json()), True)
    assert value("pc_stage_events_total", **labels) - before == 1
    assert r.outcome == "ok"
    assert next(p.score for p in r.points if p.stage == "rag") == .08


async def test_stopped_loop_is_not_a_success():
    async with meter.observe("api") as r:
        result = await run_agent_loop("无预算", model(), max_turns=0)
    assert result.stop_reason == "max_turns" and r.outcome == "partial"
    assert any(p.stage == "loop" and p.outcome == "max_turns" for p in r.points)


async def test_capacity_is_bounded_and_failure_is_visible():
    async with meter.observe("web") as r:
        for _ in range(probes.LIMIT + 2):
            probes.event("dependency", outcome="blocked")
    assert len(r.points) == probes.LIMIT and r.lost == 2
    assert probes.point.get() is None and meter.current.get() is None
