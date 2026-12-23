"""五种入口各走自己的执行边界；内存 ASGI 接收端代替真实网络。"""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from prometheus_client import REGISTRY

import cli
from coordinator.agent import AskResult
from desktop_api.files import version
from desktop_api.runs import Run, RunInput, execute
from feishu.handler import MessageHandler
from pc_monitor import meter


async def test_channels_are_measured_once(monkeypatch):
    # 不启动主服务的预热或飞书长连接，也不需要安装 ML 运行时。
    with patch.dict(sys.modules, {"tools.builtin.knowledge_base": SimpleNamespace(get_kb_tool=None)}):
        import main

    def totals():
        return {
            c: REGISTRY.get_sample_value("pc_requests_total", {"channel": c, "outcome": "ok"}) or 0
            for c in ("api", "web", "feishu", "desktop", "cli")
        }

    baseline = totals()
    run = AsyncMock(return_value=AskResult("已完成", 10, 2))

    async def stream(*args, **kwargs):
        yield "第一部分"
        yield "第二部分"

    coordinator = SimpleNamespace(run=run, ask_stream=stream)
    monkeypatch.setattr(main, "_coordinator", coordinator)
    monkeypatch.setattr(cli, "_coordinator", coordinator)
    monkeypatch.delenv("PC_OTLP_ENDPOINT", raising=False)
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8002") as api:
        assert (await api.post("/ask", json={"question": "API"})).is_success
        headers = {"X-PolyCoder-Client": "web"}
        assert (await api.post("/ask", json={"question": "网页"}, headers=headers)).is_success
        events = await api.get("/ask/stream", params={"question": "流式"}, headers=headers)
        assert events.text.count("text_delta") == 2 and "[DONE]" in events.text

    feishu = MessageHandler(
        SimpleNamespace(add_reaction=AsyncMock(return_value=None), send_markdown=AsyncMock())
    )
    feishu._coordinator = coordinator
    await feishu._process("session", "receiver", "chat_id", "message", "飞书提问")
    feishu.client.send_markdown.assert_awaited_once()

    client = httpx.AsyncClient
    monkeypatch.setattr(meter.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    monkeypatch.setenv("PC_INGEST_CLI", uuid4().hex)
    monkeypatch.setenv("PC_INGEST_DESKTOP", uuid4().hex)
    questions = iter(("CLI 提问", "/usage", "exit"))
    monkeypatch.setattr("builtins.input", lambda _: next(questions))
    await cli.main()

    monkeypatch.setattr("desktop_api.live.invoke", AsyncMock(return_value="只读答复"))
    req = RunInput(
        request_id=uuid4(),
        session_id=uuid4(),
        file_id="one",
        base_version=version(b"pass"),
        question="桌面",
        allow_model=True,
    )
    job = Run(req, {"path": "src/file.py", "content": "pass"})
    await execute(job, "live")
    assert job.status == "done"
    assert {k: n - baseline[k] for k, n in totals().items()} == {
        "api": 1,
        "web": 2,
        "feishu": 1,
        "desktop": 1,
        "cli": 1,
    }
