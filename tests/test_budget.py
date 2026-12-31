# tests/test_budget.py
"""18.2.10–18.2.12：请求级 Budget 并发预留、超时保守结算与端到端编排阻断测试。"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from coordinator import agent as agent_mod
from coordinator import dispatcher, planner
from coordinator.agent import CoordinatorAgent
from coordinator.budget import Budget, BudgetExceeded
from providers.types import ProviderResponse, TextBlock, Usage
from sub_agents.base import SubAgent


def test_parallel_reservations_and_timeout():
    budget = Budget(max_tokens=1000, max_tasks=1)
    budget.start_task()
    with pytest.raises(BudgetExceeded):
        budget.start_task()
    budget.reserve("a", 200, 500)
    with pytest.raises(BudgetExceeded):
        budget.reserve("b", 200, 400)
    budget.settle("a", 300)
    budget.reserve("b", 200, 400)
    budget.settle("b", None)
    assert budget.available == 100


def test_budget_rejects_invalid_or_negative_values():
    budget = Budget(max_tokens=500, max_tasks=2)
    with pytest.raises(ValueError):
        budget.reserve("", 10, 10)
    with pytest.raises(ValueError):
        budget.reserve("c1", -1, 10)
    with pytest.raises(ValueError):
        budget.reserve("c1", 10, 0)
    budget.reserve("c1", 100, 100)
    with pytest.raises(ValueError):
        budget.reserve("c1", 10, 10)  # 重复 call_id
    with pytest.raises(ValueError):
        budget.settle("c1", -5)


async def test_coordinator_shares_single_budget_across_plan_and_tasks(monkeypatch):
    """规划 + 子任务共用同一份请求预算；超出 max_tasks 或 Token 额度后不再启动后续节点。"""
    monkeypatch.setattr(
        agent_mod,
        "_store",
        SimpleNamespace(load_messages=AsyncMock(return_value=[]), append_message=AsyncMock()),
    )
    plan_json = json.dumps({
        "tasks": [
            {"id": "t1", "agent": "code_reviewer", "input": "审查一", "depends_on": []},
            {"id": "t2", "agent": "code_reviewer", "input": "审查二", "depends_on": ["t1"]},
        ]
    })

    class Reviewer(SubAgent):
        name = "code_reviewer"
        system_prompt = "审查专家"

    def reply(text, inp=100, out=50):
        return ProviderResponse(
            content=[TextBlock(text=text)],
            stop_reason="end_turn",
            usage=Usage(input_tokens=inp, output_tokens=out),
        )

    llm = SimpleNamespace(
        model_name="_local",
        chat=AsyncMock(side_effect=[reply(plan_json, 80, 40), reply("t1 审查完毕", 120, 60)]),
    )
    monkeypatch.setattr(planner, "get_provider", lambda: llm)
    monkeypatch.setattr("sub_agents.base.get_provider", lambda: llm)
    monkeypatch.setattr(dispatcher, "_get_agent", lambda _: Reviewer())

    # max_tasks=1：规划消耗 Token，t1 占掉唯一 1 个节点名额，t2 必须因预算跳过且不再调 LLM
    budget = Budget(max_tokens=5_000, max_tasks=1)
    res = await CoordinatorAgent().run("审查两个模块", budget=budget)

    assert llm.chat.await_count == 2  # 规划 1 次 + t1 1 次，t2 未调用模型
    assert budget.spent_tasks == 1
    assert budget.spent_tokens == (80 + 40) + (120 + 60)
    assert res.outcome is not None
    assert res.outcome.overall_status == "partial"
    assert res.outcome.nodes["t1"].status.value == "succeeded"
    assert res.outcome.nodes["t2"].status.value == "skipped"
    assert res.outcome.nodes["t2"].error.code == "budget_exhausted"
