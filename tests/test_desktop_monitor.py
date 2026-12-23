import asyncio
import json
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from desktop_api.monitor import install_monitor
from desktop_api.server import create_app
from pc_monitor import collector, meter


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


def test_channel_lease_terminal_and_duplicate(monkeypatch):
    secret = uuid4().hex
    monkeypatch.setenv("PC_INGEST_CLI", secret)
    app = FastAPI()
    app.include_router(collector.router)
    packet = meter.Report(
        attempts=2,
        merged=1,
        replan_tokens=40,
        parts=[
            meter.Part(agent="planner", calls=2, inp=60),
            meter.Part(agent="code_writer", calls=1, inp=70, failures={"spec_flaw": 1}),
        ],
    ).model_dump(mode="json")
    began = sample("pc_active", channel="cli")
    label = {"channel": "cli", "outcome": "ok"}
    before = sample("pc_requests_total", **label)
    recovered = sample("pc_replanned_requests_total", channel="cli", outcome="delivered")
    with TestClient(app) as c:
        root = "/internal/pc-observe/cli/"
        assert c.post(root + "finish", json=packet).status_code == 403
        c.headers["X-PC-Ingest"] = secret
        assert c.post(root + "finish", json={**packet, "prompt": "不允许上报"}).status_code == 422
        for phase in ("lease", "lease"):
            assert c.post(root + phase, json=packet).is_success
        assert sample("pc_active", channel="cli") == began + 1
        for phase in ("finish", "finish", "lease"):
            assert c.post(root + phase, json=packet).is_success
    assert sample("pc_active", channel="cli") == began
    assert sample("pc_requests_total", **label) == before + 1
    assert sample("pc_replanned_requests_total", channel="cli", outcome="delivered") == recovered + 1


def test_monitor_needs_both_permissions(tmp_path, monkeypatch):
    pair, reader = uuid4().hex, uuid4().hex
    monkeypatch.setenv("PC_MONITOR_READ_TOKEN", reader)
    with TestClient(create_app(tmp_path, pair), base_url="http://127.0.0.1") as c:
        url = "/desktop/v1/monitor/overview"
        assert c.get(url).status_code == 401
        c.headers["Authorization"] = "Bearer " + pair
        assert c.get(url).status_code == 403
        c.headers["X-PC-Monitor"] = reader
        assert c.get(url + "?window=365d").status_code == 422
        assert c.get(url + "?channel=unknown").status_code == 422
        assert c.get("/desktop/v1/monitor/traces/invalid").status_code == 422


def test_readonly_gateway_redacts_and_degrades(monkeypatch):
    trace_id = "a" * 32
    token = uuid4().hex
    monkeypatch.setenv("PC_MONITOR_READ_TOKEN", token)
    for name in ("PROM", "LOKI", "TEMPO"):
        monkeypatch.delenv(f"PC_{name}_URL", raising=False)

    def backend(req):
        assert "authorization" not in req.headers and "x-pc-monitor" not in req.headers
        if req.url.port == 9090:
            q = req.url.params["query"]
            if "histogram_quantile" in q:
                return httpx.Response(503)
            value = "NaN" if "seconds_sum" in q else "1"
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "result": [
                            {"metric": {"channel": "web", "instance": "private"}, "value": [100, value]},
                        ]
                    },
                },
            )
        if req.url.port == 3100:
            line = (
                '{"outcome":"ok","channel":"web","elapsed_ms":25,"prompt":"private","pc_trace_id":"'
                + trace_id
                + '"}'
            )
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "result": [
                            {"values": [["1000000000", line]]},
                        ]
                    },
                },
            )
        assert req.url.path == "/api/traces/" + trace_id
        span = {
            "spanId": "one",
            "name": "pc.request",
            "startTimeUnixNano": "1000000",
            "endTimeUnixNano": "3500000",
            "attributes": [{"value": "private"}],
        }
        resource = {"attributes": [{"key": "service.name", "value": {"stringValue": "my-agent"}}]}
        return httpx.Response(
            200,
            json={
                "batches": [
                    {"resource": resource, "scopeSpans": [{"spans": [span]}]},
                ]
            },
        )

    app = FastAPI()
    install_monitor(app, "different", transport=httpx.MockTransport(backend))
    with TestClient(app, headers={"X-PC-Monitor": token}) as c:
        overview = c.get("/monitor/overview?window=1h&channel=web").json()
        assert overview["unavailable"] == ["p95"]
        assert overview["metrics"]["average"][0]["points"] == [[100000, None]]
        logs = c.get("/monitor/logs").json()
        assert logs[0]["trace_id"] == trace_id
        spans = c.get("/monitor/traces/" + trace_id).json()
        assert spans[0]["ms"] == 2.5
        assert "private" not in str([overview, logs, spans])


def test_nested_stream_and_cancellation_are_counted_once():
    async def exercise():
        try:
            async with meter.observe("web"), meter.observe("web"):
                raise asyncio.CancelledError()
        except asyncio.CancelledError:
            pass

    labels = {"channel": "web", "outcome": "cancelled"}
    before = sample("pc_requests_total", **labels)
    asyncio.run(exercise())
    assert sample("pc_requests_total", **labels) == before + 1
    assert sample("pc_active", channel="web") == 0


@pytest.mark.skipif(find_spec("coordinator") is None, reason="需要项目源码及两份补丁")
@pytest.mark.parametrize("stream", [False, True])
def test_replanning_meter_uses_leaf_metrics_once(monkeypatch, stream):
    from coordinator import dispatcher
    from coordinator.agent import CoordinatorAgent
    from providers.types import ProviderResponse, TextBlock, Usage
    from sub_agents.base import SubAgent

    class Reviewer(SubAgent):
        name = "code_reviewer"
        system_prompt = "测试用审查专家"

    def answer(text):
        return ProviderResponse(
            content=[TextBlock(text=text)],
            stop_reason="end_turn",
            usage=Usage(input_tokens=10, output_tokens=2),
        )

    def plan(task):
        return answer(
            json.dumps(
                {
                    "tasks": [
                        {"id": "t1", "agent": "code_reviewer", "input": task, "depends_on": []},
                    ]
                }
            )
        )

    model = SimpleNamespace(
        model_name="_local",
        chat=AsyncMock(
            side_effect=[
                plan("初次"),
                answer("[MISSING_CONTEXT] 还缺规范"),
                plan("修正"),
                answer("已审查"),
            ]
        ),
    )
    monkeypatch.setattr("coordinator.planner.get_provider", lambda: model)
    monkeypatch.setattr("sub_agents.base.get_provider", lambda: model)
    monkeypatch.setattr(dispatcher, "_get_agent", lambda name: Reviewer())

    async def exercise():
        agent = CoordinatorAgent(allow_replan=True, max_replans=1)
        async with meter.observe("web" if stream else "api") as report:
            if stream:
                text = "".join([s async for s in agent.ask_stream("审查")])
            else:
                text = (await agent.run("审查")).text
            assert "已审查" in text and "MISSING_CONTEXT" not in text
        return report

    r = asyncio.run(exercise())
    assert (r.attempts, r.merged, r.outcome) == (1, 1, "ok")
    assert r.replan_tokens == 12
    assert sum(p.inp + p.out for p in r.parts) == 48  # 含这 12 个，不是 60
    assert sum(p.failures.get("spec_flaw", 0) for p in r.parts) == 1
