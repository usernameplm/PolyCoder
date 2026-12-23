import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from coordinator.dispatcher import desktop_scope
from core.config import settings
from desktop_api.files import version
from desktop_api.runs import Run, RunInput, execute
from providers.types import ProviderResponse, TextBlock, ToolUseBlock, Usage


def response(block, stop="end_turn"):
    return ProviderResponse(content=[block], stop_reason=stop, usage=Usage(input_tokens=10))


@pytest.mark.asyncio
async def test_desktop_scope(monkeypatch):
    spec = {"id": "t1", "agent": "code_writer", "input": "生成候选", "depends_on": []}
    plan = response(TextBlock(text=json.dumps({"tasks": [spec]})))
    draft = response(
        ToolUseBlock(id="c1", name="propose_file", input={"content": "limit = 100\n"}), "tool_use"
    )
    chat = AsyncMock(side_effect=[plan, draft, response(TextBlock(text="请审阅"))])
    model = SimpleNamespace(chat=chat, model_name="_local")
    monkeypatch.setattr("coordinator.planner.get_provider", lambda: model)
    monkeypatch.setattr("sub_agents.base.get_provider", lambda: model)
    source = {"file_id": "one", "path": "src/page.py", "content": "limit = 10\n"}
    req = RunInput(
        request_id=uuid4(),
        session_id=uuid4(),
        question="改为 100",
        file_id="one",
        base_version=version(source["content"].encode()),
    )
    job = Run(req, source)
    await execute(job, "live")
    assert desktop_scope.get() is None
    assert job.status == "review" and job.proposal["after"] == "limit = 100\n"
    names = {tool.name for tool in chat.await_args_list[1].kwargs["tools"]}
    assert names == {"get_skill_guide", "propose_file"}
    assert job.usage["input_tokens"] == 30
    assert [e["kind"] for e in job.events if e["task_id"] == "t1"] == [
        "task.started",
        "tool.called",
        "task.done",
    ]


async def test_live_replan_retires_old_candidate_and_preserves_history(monkeypatch):
    monkeypatch.setattr(settings, "allow_replan", True)
    monkeypatch.setattr(settings, "max_replans", 1)
    monkeypatch.delenv("PC_INGEST_DESKTOP", raising=False)

    def plan(task):
        spec = {"id": "t1", "agent": "code_writer", "input": task, "depends_on": []}
        return response(TextBlock(text=json.dumps({"tasks": [spec]})))

    def propose(content):
        return response(ToolUseBlock(id="c", name="propose_file", input={"content": content}), "tool_use")

    chat = AsyncMock(
        side_effect=[
            plan("初始计划"),
            propose("limit = 1"),
            response(TextBlock(text="[MISSING_CONTEXT] 未提供上限")),
            plan("修正后的计划"),
            propose("limit = 100"),
            response(TextBlock(text="请审阅")),
        ]
    )
    model = SimpleNamespace(model_name="_local", chat=chat)
    monkeypatch.setattr("coordinator.planner.get_provider", lambda: model)
    monkeypatch.setattr("sub_agents.base.get_provider", lambda: model)
    req = RunInput(
        request_id=uuid4(),
        session_id=uuid4(),
        question="修正上限",
        allow_model=True,
        file_id="page",
        base_version=version(b"limit = 10"),
    )
    job = Run(req, {"path": "src/page.py", "content": "limit = 10"})
    await execute(job, "live")
    assert job.plan_version == 2 and list(job.nodes) == ["t1_replan"]
    assert job.status == "review" and job.proposal["after"] == "limit = 100"
    assert job.usage["failure_counts"] == {"spec_flaw": 1}
    assert any(e["kind"] == "task.failed" and e["plan_version"] == 1 for e in job.events)
    assert [e["kind"] for e in job.events].count("plan.replaced") == 1
    assert "MISSING_CONTEXT" not in job.output


@pytest.mark.parametrize("candidate", ["", "def bad(:\n", "a = 1\r\n", "原文"])
async def test_invalid_proposal_never_becomes_approvable(monkeypatch, candidate):
    monkeypatch.delenv("PC_INGEST_DESKTOP", raising=False)

    async def fake_invoke(run):
        run.candidates["test"] = candidate
        return "done"

    monkeypatch.setattr("desktop_api.live.invoke", fake_invoke)
    req = RunInput(
        request_id=uuid4(),
        session_id=uuid4(),
        question="测试",
        file_id="a",
        base_version=version("原文".encode()),
        allow_model=True,
    )
    job = Run(req, {"path": "src/a.py", "content": "原文"})
    await execute(job, "live")
    assert job.status == "failed"
    assert job.proposal is None
