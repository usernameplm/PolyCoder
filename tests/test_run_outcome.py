"""
18.1（P0.1）结构化结果、失败不掩盖、鉴权/CORS、前端 Markdown 消毒、请求追踪 ID 与工具签名一致性测试。
"""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from agent_core.executor import ToolExecutor
from agent_core.loop import (
    STOP_COMPLETED,
    STOP_EMPTY,
    STOP_MAX_TURNS,
    STOP_TRUNCATED,
    run_agent_loop,
)
from coordinator import agent as agent_mod
from coordinator import dispatcher, planner
from coordinator.agent import CoordinatorAgent
from desktop_api.files import version
from desktop_api.runs import Run, RunInput, execute
from desktop_api.server import create_app
from guardrails import get_guardrails
from guardrails.tool_policy import ALWAYS_ALLOWED, DEFAULT_POLICY
from pc_monitor import meter
from providers.types import ProviderResponse, TextBlock, ToolUseBlock, Usage
from tools.builtin.run_python import RunPythonTool
from tools.registry import ToolRegistry


def _resp(block, stop_reason: str = "end_turn") -> ProviderResponse:
    blocks = block if isinstance(block, list) else ([TextBlock(text=block)] if isinstance(block, str) else [block])
    return ProviderResponse(content=blocks, stop_reason=stop_reason, usage=Usage(input_tokens=8, output_tokens=4))


def _load_main():
    with patch.dict(sys.modules, {"tools.builtin.knowledge_base": SimpleNamespace(get_kb_tool=None)}):
        import main
    return main


async def test_writer_succeeds_test_timeout_reports_partial_and_infra_error(monkeypatch):
    """18.1.2 核心反例：写入节点返回候选、测试节点超时，REST/SSE/监控一致报告 partial + infra_error。"""
    main = _load_main()
    plan_json = json.dumps({
        "tasks": [
            {"id": "edit", "agent": "code_writer", "input": "修改分页逻辑", "depends_on": []},
            {"id": "test", "agent": "test_writer", "input": "运行分页测试", "depends_on": ["edit"]},
        ]
    })
    monkeypatch.setattr(
        planner,
        "get_provider",
        lambda: SimpleNamespace(model_name="_local", chat=AsyncMock(return_value=_resp(plan_json))),
    )
    monkeypatch.setattr(
        agent_mod,
        "_store",
        SimpleNamespace(load_messages=AsyncMock(return_value=[]), append_message=AsyncMock()),
    )
    monkeypatch.setattr(main, "_coordinator", CoordinatorAgent(allow_replan=False))

    calls = []

    async def worker(*, task, context, **kwargs):
        calls.append((task, context))
        if task == "运行分页测试":
            raise TimeoutError("pytest timeout > 10s")
        return "edit done: limit capped at 50", Usage(input_tokens=5, output_tokens=3), None

    monkeypatch.setattr(dispatcher, "_get_agent", lambda _: SimpleNamespace(run=worker))

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8002") as client:
        with capture_logs() as logs, patch.object(meter, "_deliver", new_callable=AsyncMock) as delivered:
            res = await client.post("/ask", json={"question": "修改分页上限并跑测试", "session_id": "s-timeout"})
            assert res.status_code == 200
            body = res.json()
            assert body["overall_status"] == "partial"
            assert body["verification"] == "infra_error"
            assert body["error"] and "test" in body["error"] and "timeout" in body["error"]
            assert "edit done" in body["text"] and "未完成节点" in body["text"] and "test" in body["text"]
            assert body["nodes"]["edit"]["status"] == "succeeded"
            assert body["nodes"]["test"]["status"] == "failed"
            assert delivered.await_args.args[1].outcome == "partial"
            # 同一次请求可通过 request_id 在日志中完整串联
            req_id = body["request_id"]
            assert req_id
            assert any(e.get("request_id") == req_id and e.get("event") == "coordinator_start" for e in logs)
            assert any(e.get("request_id") == req_id and e.get("event") == "dispatch_task_error" for e in logs)

            # SSE 必须在 [DONE] 前发出唯一一次 run.result，且与 REST 终态一致
            sse = await client.get(
                "/ask/stream",
                params={"question": "修改分页上限并跑测试", "session_id": "s-timeout"},
            )
            frames = [
                json.loads(line[6:])
                for line in sse.text.splitlines()
                if line.startswith("data: ") and line[6:] != "[DONE]"
            ]
            run_results = [f for f in frames if f["type"] == "run.result"]
            assert len(run_results) == 1
            rr = run_results[0]
            assert rr["overall_status"] == "partial"
            assert rr["verification"] == "infra_error"
            assert rr["nodes"]["edit"]["status"] == "succeeded"
            assert rr["nodes"]["test"]["status"] == "failed"
            assert sse.text.strip().endswith("data: [DONE]")


@pytest.mark.parametrize("writer_failure", [TimeoutError("network down"), "[MISSING_CONTEXT] 缺少目标源码"])
async def test_writer_failure_or_missing_context_blocks_downstream_without_replan(monkeypatch, writer_failure):
    """关闭重规划时，上游失败或 [MISSING_CONTEXT] 均不得流入下游测试节点，整体状态为 failed。"""
    plan_json = json.dumps({
        "tasks": [
            {"id": "edit", "agent": "code_writer", "input": "写代码", "depends_on": []},
            {"id": "test", "agent": "test_writer", "input": "测代码", "depends_on": ["edit"]},
        ]
    })
    monkeypatch.setattr(
        planner,
        "get_provider",
        lambda: SimpleNamespace(model_name="_local", chat=AsyncMock(return_value=_resp(plan_json))),
    )
    monkeypatch.setattr(
        agent_mod,
        "_store",
        SimpleNamespace(load_messages=AsyncMock(return_value=[]), append_message=AsyncMock()),
    )

    called_tasks = []

    async def worker(*, task, context, **kwargs):
        called_tasks.append(task)
        if isinstance(writer_failure, Exception):
            raise writer_failure
        return writer_failure, Usage(input_tokens=4), None

    monkeypatch.setattr(dispatcher, "_get_agent", lambda _: SimpleNamespace(run=worker))
    result = await CoordinatorAgent(allow_replan=False).run("修复登录逻辑并补充测试")

    assert called_tasks == ["写代码"]  # 下游测试绝不能被调用
    assert result.outcome is not None
    assert result.outcome.overall_status == "failed"
    assert result.outcome.nodes["edit"].status.value == "failed"
    assert result.outcome.nodes["test"].status.value == "blocked"


@pytest.mark.parametrize(
    "text, stop_reason, expected_loop_stop",
    [
        ("def broken(", "max_tokens", STOP_TRUNCATED),
        ("def broken(", "length", STOP_TRUNCATED),
        ("   ", "end_turn", STOP_EMPTY),
    ],
)
async def test_truncated_or_empty_output_not_treated_as_completed(monkeypatch, text, stop_reason, expected_loop_stop):
    """模型输出截断或为空时，LoopResult 保留原因，且不得解锁下游节点。"""
    provider = SimpleNamespace(
        model_name="_local",
        chat=AsyncMock(return_value=_resp(text, stop_reason=stop_reason)),
    )
    loop_res = await run_agent_loop("生成长文件", provider)
    assert loop_res.stop_reason == expected_loop_stop

    # 放入 Coordinator/Dispatcher 验证不会解锁下游
    plan_json = json.dumps({
        "tasks": [
            {"id": "w", "agent": "code_writer", "input": "生成代码", "depends_on": []},
            {"id": "t", "agent": "test_writer", "input": "验证代码", "depends_on": ["w"]},
        ]
    })
    monkeypatch.setattr(
        planner,
        "get_provider",
        lambda: SimpleNamespace(model_name="_local", chat=AsyncMock(return_value=_resp(plan_json))),
    )
    monkeypatch.setattr("sub_agents.base.get_provider", lambda: provider)
    downstream_called = False

    class MockTestAgent:
        name = "test_writer"

        async def run(self, **kwargs):
            nonlocal downstream_called
            downstream_called = True
            return "passed", Usage(), None

    from sub_agents.code_writer import CodeWriterAgent

    writer = CodeWriterAgent()
    monkeypatch.setattr(dispatcher, "_get_agent", lambda name: writer if name == "code_writer" else MockTestAgent())
    res = await CoordinatorAgent(allow_replan=False).run("生成并验证代码")
    assert not downstream_called
    assert res.outcome.overall_status == "failed"
    assert res.outcome.nodes["w"].stop_reason == expected_loop_stop
    assert res.outcome.nodes["t"].status.value == "blocked"


async def test_max_turns_exhausted_preserved():
    provider = SimpleNamespace(model_name="_local", chat=AsyncMock())
    res = await run_agent_loop("任务", provider, max_turns=0)
    assert res.stop_reason == STOP_MAX_TURNS
    assert res.metrics.loop_stop_reason == STOP_MAX_TURNS


async def test_run_python_exit_code_and_unverified_distinction():
    """真实子进程运行 assert 1 == 2 与 assert 1 == 1：退出码、is_error、ToolRecord、监控探针完全一致。"""
    reg = ToolRegistry().register(RunPythonTool())
    executor = ToolExecutor(reg, agent_name="test_writer", guardrails=get_guardrails())

    # 1. 失败断言：exit_code == 1, ok == False, is_error == True, ToolRecord.success == False
    outcome_fail = await RunPythonTool().execute_outcome({"code": "assert 1 == 2"})
    assert outcome_fail.exit_code == 1 and not outcome_fail.ok

    fail_call = ToolUseBlock(id="c1", name="run_python", input={"code": "assert 1 == 2"})
    prov_fail = SimpleNamespace(
        model_name="_local",
        chat=AsyncMock(side_effect=[_resp(fail_call, "tool_use"), _resp("断言失败")]),
    )
    async with meter.observe("api") as rep_fail:
        res_fail = await run_agent_loop(
            "跑断言", prov_fail, tools=reg.get_all_definitions(), executor=executor, agent_name="test_writer"
        )
    sent_block = prov_fail.chat.await_args.kwargs["messages"][-1].content[0]
    assert sent_block.is_error is True
    assert "AssertionError" in sent_block.content and "[退出码] 1" in sent_block.content
    assert res_fail.metrics.tool_records[0].success is False
    assert [p.outcome for p in rep_fail.points if p.stage == "tool"] == ["error"]

    # 2. 成功断言：exit_code == 0, ok == True, 但仍不等于独立仓库测试通过
    outcome_ok = await RunPythonTool().execute_outcome({"code": "assert 1 == 1"})
    assert outcome_ok.exit_code == 0 and outcome_ok.ok

    ok_call = ToolUseBlock(id="c2", name="run_python", input={"code": "assert 1 == 1"})
    prov_ok = SimpleNamespace(
        model_name="_local",
        chat=AsyncMock(side_effect=[_resp(ok_call, "tool_use"), _resp("代码片段通过")]),
    )
    async with meter.observe("api") as rep_ok:
        res_ok = await run_agent_loop(
            "跑断言", prov_ok, tools=reg.get_all_definitions(), executor=executor, agent_name="test_writer"
        )
    assert res_ok.stop_reason == STOP_COMPLETED
    assert res_ok.metrics.tool_records[0].success is True
    assert [p.outcome for p in rep_ok.points if p.stage == "tool"] == ["ok"]


async def test_readonly_qa_vs_modification_without_patch(monkeypatch):
    """只读问答返回 completed + not_required；明确要求改文件却只给口头回复时判为 failed。"""
    monkeypatch.setattr(
        agent_mod,
        "_store",
        SimpleNamespace(load_messages=AsyncMock(return_value=[]), append_message=AsyncMock()),
    )

    # 只读问答
    monkeypatch.setattr(
        planner,
        "get_provider",
        lambda: SimpleNamespace(
            model_name="_local",
            chat=AsyncMock(return_value=_resp('{"tasks": [], "reply": "paginate 函数按页返回切片。"}')),
        ),
    )
    qa = await CoordinatorAgent().run("解释一下 paginate 函数是干什么的")
    assert qa.outcome.overall_status == "completed"
    assert qa.outcome.verification == "not_required"
    assert qa.outcome.error is None

    # 明确修改文件请求却只回一段口头文字
    monkeypatch.setattr(
        planner,
        "get_provider",
        lambda: SimpleNamespace(
            model_name="_local",
            chat=AsyncMock(return_value=_resp('{"tasks": [], "reply": "我已经帮你改好了 src/pager.py"}')),
        ),
    )
    fake_mod = await CoordinatorAgent().run("请修改 src/pager.py 文件把上限改成 50")
    assert fake_mod.outcome.overall_status == "failed"
    assert fake_mod.outcome.verification == "unverified"
    assert fake_mod.outcome.error is not None


async def test_desktop_unverified_and_stale_and_missing_writer(tmp_path, monkeypatch):
    """桌面候选标记 unverified；外部改动后标记 stale 且拒绝覆盖；live 修改漏派 writer 时判 failed。"""
    src = tmp_path / "src"
    src.mkdir()
    page = src / "page.py"
    original = "def page(items, limit):\n    return items[:limit]\n"
    page.write_text(original, encoding="utf-8")
    token = uuid4().hex

    with TestClient(create_app(tmp_path, token), base_url="http://127.0.0.1") as c:
        c.headers["Authorization"] = f"Bearer {token}"
        fid = c.get("/desktop/v1/workspace").json()["files"][0]["file_id"]
        finfo = c.get(f"/desktop/v1/files/{fid}").json()
        rid = str(uuid4())
        c.post("/desktop/v1/runs", json={
            "request_id": rid,
            "session_id": str(uuid4()),
            "file_id": fid,
            "base_version": finfo["version"],
            "question": "限制页大小",
        })
        # 消费事件流等待 mock 完成
        _ = c.get(f"/desktop/v1/runs/{rid}/events")
        snap1 = c.get(f"/desktop/v1/runs/{rid}").json()
        assert snap1["status"] == "review"
        assert snap1["verification"] == "unverified"
        assert snap1["approval"] == "pending"

        # 审批前外部修改磁盘文件 -> 状态变为 stale，accept 返回 409
        page.write_text("# external edit\n", encoding="utf-8")
        snap2 = c.get(f"/desktop/v1/runs/{rid}").json()
        assert snap2["approval"] == "stale"
        resp = c.post(
            f"/desktop/v1/runs/{rid}/decision",
            json={"action": "accept", "proposal_version": snap1["proposal"]["proposal_version"]},
        )
        assert resp.status_code == 409
        assert page.read_text(encoding="utf-8") == "# external edit\n"

    # live 模式下用户要求修改但规划未派 code_writer 提交候选 -> 判为 failed 而非只读完成
    monkeypatch.delenv("PC_INGEST_DESKTOP", raising=False)
    monkeypatch.setattr("desktop_api.live.invoke", AsyncMock(return_value="建议把上限改为 50"))
    req = RunInput(
        request_id=uuid4(),
        session_id=uuid4(),
        file_id="one",
        base_version=version(original.encode()),
        question="修复分页越界问题并修改上限为 50",
        allow_model=True,
    )
    job = Run(req, {"path": "src/page.py", "content": original})
    await execute(job, "live")
    assert job.status == "failed"


async def test_auth_and_cors_enforcement(monkeypatch):
    """18.1.5：非本机访问或开启 REQUIRE_AUTH=true 时，未授权请求一律返回 401。"""
    main = _load_main()
    monkeypatch.setattr(main, "_coordinator", SimpleNamespace(run=AsyncMock(return_value=agent_mod.AskResult("ok", 1, 1))))

    # 1. 非本机客户端访问（无 Token -> 401）
    monkeypatch.delenv("REQUIRE_AUTH", raising=False)
    monkeypatch.setenv("API_TOKEN", "secret-123")
    lan_transport = httpx.ASGITransport(app=main.app, client=("192.168.1.88", 50000))
    async with httpx.AsyncClient(transport=lan_transport, base_url="http://192.168.1.10:8002") as lan_client:
        r_unauth = await lan_client.post("/session/clear", json={"session_id": "s1"})
        assert r_unauth.status_code == 401
        r_ok = await lan_client.post(
            "/ask",
            json={"question": "hi", "session_id": "s1"},
            headers={"Authorization": "Bearer secret-123"},
        )
        assert r_ok.status_code == 200

    # 2. REQUIRE_AUTH=true 时本机无 Token 也返回 401；未配 API_TOKEN 返回 500
    monkeypatch.setenv("REQUIRE_AUTH", "true")
    local_transport = httpx.ASGITransport(app=main.app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=local_transport, base_url="http://127.0.0.1:8002") as local_client:
        assert (await local_client.post("/ask", json={"question": "hi"})).status_code == 401
        assert (
            await local_client.post(
                "/ask",
                json={"question": "hi"},
                headers={"Authorization": "Bearer secret-123"},
            )
        ).status_code == 200
        monkeypatch.setenv("API_TOKEN", "")
        assert (await local_client.post("/ask", json={"question": "hi"})).status_code == 500

    # 3. CORS 收敛：不允许通配符 "*"
    assert "*" not in main.ALLOWED_ORIGINS


def test_web_markdown_xss_sanitization():
    """18.1.6：调用真实 static/markdown.js 验证 XSS 剥离且正常 Markdown 渲染保留。"""
    md_js = Path(__file__).resolve().parent.parent / "static" / "markdown.js"
    node_script = f"""
import {{ renderMarkdown }} from {json.dumps(md_js.as_uri())};
const assert = (cond, msg) => {{ if (!cond) {{ console.error(msg); process.exit(1); }} }};

const xss1 = renderMarkdown('<script>alert(1)</script>hello');
assert(!xss1.includes('<script'), 'script not stripped: ' + xss1);
assert(xss1.includes('hello'), 'hello missing');

const xss2 = renderMarkdown('<img src=x onerror=alert(2)>hello');
assert(!xss2.includes('onerror') && !xss2.includes('<img'), 'img onerror not stripped: ' + xss2);

const xss3 = renderMarkdown('[click](javascript:alert(1))');
assert(!xss3.includes('javascript:'), 'javascript uri not stripped: ' + xss3);

const xss4 = renderMarkdown('<iframe src="https://evil.com"></iframe>text');
assert(!xss4.includes('<iframe') && xss4.includes('text'), 'iframe not stripped: ' + xss4);

const code = renderMarkdown('```python\\nprint("hello")\\n```');
assert(code.includes('<pre>') && code.includes('<code') && code.includes('print'), 'code block broken: ' + code);

const inline = renderMarkdown('使用 `print()` 输出');
assert(inline.includes('<code>print()</code>'), 'inline code broken: ' + inline);

const link = renderMarkdown('[GitHub](https://github.com)');
assert(link.includes('href="https://github.com"') && link.includes('GitHub'), 'https link broken: ' + link);

const table = renderMarkdown('| A | B |\\n|---|---|\\n| 1 | 2 |');
assert(table.includes('<table>') && table.includes('<td>1</td>'), 'table broken: ' + table);

const list = renderMarkdown('# 标题\\n\\n- 项目1\\n- 项目2');
assert(list.includes('<h1>') && list.includes('<li>项目1</li>'), 'heading/list broken: ' + list);
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", node_script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


async def test_metrics_endpoint_and_tool_signature_audit():
    """18.1.7 & 18.1.9：Prometheus 指标可抓取，且各角色工具集与 DEFAULT_POLICY / Skills 一致。"""
    main = _load_main()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8002") as client:
        metrics_resp = await client.get("/metrics")
        assert metrics_resp.status_code == 200
        assert "agent_active_requests" in metrics_resp.text or "active_requests" in metrics_resp.text
        assert "tool_calls_total" in metrics_resp.text or "pc_tool_calls_total" in metrics_resp.text

    # 核对 ToolRegistry 公开定义
    defs = {t.name: t.input_schema for t in ToolRegistry.default().get_all_definitions()}
    assert {"read_file", "write_file", "list_dir", "search_code", "run_python", "search_knowledge_base"} <= set(defs)
    for schema in defs.values():
        assert schema.get("type") == "object" and "properties" in schema

    # 核对 5 个专家子 Agent 的实际 tools 与 DEFAULT_POLICY 完全一致
    sub_agents = dispatcher._get_sub_agents()
    assert set(sub_agents) == set(DEFAULT_POLICY)
    for name, instance in sub_agents.items():
        actual_tools = {t.name for t in instance.tools}
        expected_tools = set(DEFAULT_POLICY[name].tools)
        assert actual_tools == expected_tools, f"{name}: {actual_tools} != {expected_tools}"

    # 核对 skills/security.md 引用真实模块而非不存在的旧模块名
    sec_md = (Path(__file__).resolve().parent.parent / "skills" / "security.md").read_text(encoding="utf-8")
    assert "core/workspace.py" in sec_md and "core/validation.py" in sec_md
    assert "sandbox.py" not in sec_md
    assert ALWAYS_ALLOWED == {"get_skill_guide", "get_prior_output"}
