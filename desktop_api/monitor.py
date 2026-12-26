import asyncio
import json
import math
import os
import re
import secrets
import time
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Path

Window = Literal["15m", "1h", "6h", "24h"]
Source = Literal["all", "web", "api", "feishu", "cli", "desktop"]
RANGES = {
    "15m": (900, 15, "2m"),
    "1h": (3600, 60, "2m"),
    "6h": (21600, 120, "5m"),
    "24h": (86400, 300, "15m"),
}
LABELS = {"channel", "outcome", "agent", "category", "model", "kind", "stage"}
SOURCES = {"web", "api", "feishu", "cli", "desktop"}
TRACE = re.compile(r"[0-9a-f]{32}")


def queries(window: Window, source: Source):
    # 只有 FastAPI 的 Literal 枚举值可以进入模板。
    match = 'job="polycoder"' + ("" if source == "all" else f',channel="{source}"')
    rate_window = RANGES[window][2]

    def inc(name, labels=""):
        by = f" by ({labels})" if labels else ""
        return f"sum{by}(increase({name}{{{match}}}[{window}]))"

    def rate(name, label):
        return f"60 * sum by ({label})(rate({name}{{{match}}}[{rate_window}]))"

    return {
        "up": 'min(up{job="polycoder"})',
        "requests": inc("pc_requests_total", "channel,outcome"),
        "active": f"sum(pc_active{{{match}}})",
        "average": inc("pc_request_seconds_sum") + " / " + inc("pc_request_seconds_count"),
        "p95": "histogram_quantile(0.95, " + inc("pc_request_seconds_bucket", "le") + ")",
        "calls": inc("pc_model_calls_total", "model"),
        "tokens": inc("pc_tokens_total", "model,kind"),
        "cost": inc("pc_cost_usd_total", "model"),
        "workers": inc("pc_workers_total", "agent,outcome"),
        "workerTime": inc("pc_worker_seconds_total", "agent"),
        "failures": inc("pc_failures_total", "agent,category"),
        "plans": inc("pc_replans_total", "stage"),
        "recovered": inc("pc_replanned_requests_total", "outcome"),
        "extra": inc("pc_replan_tokens_total"),
        "saved": inc("pc_compaction_saved_chars_total"),
        "trafficTrend": rate("pc_requests_total", "channel"),
        "costTrend": rate("pc_cost_usd_total", "model"),
        "failureTrend": rate("pc_failures_total", "category"),
    }


def series(data):
    rows = []
    for item in data["result"][:128]:
        labels = {k: str(v)[:48] for k, v in item["metric"].items() if k in LABELS}
        points = []
        samples = item["values"] if "values" in item else [item["value"]]
        for ts, raw in samples[:360]:
            value = float(raw)
            points.append([int(ts * 1000), value if math.isfinite(value) else None])
        rows.append({"labels": labels, "points": points})
    return rows


def safe_spans(data):
    rows = []
    for batch in data.get("batches", data.get("resourceSpans", [])):
        attrs = batch.get("resource", {}).get("attributes", [])
        service = next((a["value"].get("stringValue") for a in attrs if a["key"] == "service.name"), "")
        if service not in {"my-agent", "polycoder", "polycoder-desktop", "polycoder-cli"}:
            continue
        for group in batch.get("scopeSpans", batch.get("instrumentationLibrarySpans", [])):
            for span in group.get("spans", []):
                start, end = int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])
                name = span.get("name", "")
                if not re.fullmatch(
                    r"pc\.(?:request|plan|replan|dispatch|wave|task|rag|embed|vector|bm25|"
                    r"rerank|load|index|document)|ask_request|ask_stream_request|agent_loop|turn_\d+|"
                    r"code_writer|code_reviewer|debugger|test_writer|knowledge_agent",
                    name,
                ):
                    name = "tool" if name.startswith("tool_") else "step"
                rows.append(
                    {
                        "id": str(span.get("spanId", ""))[:32],
                        "parent": str(span.get("parentSpanId", ""))[:32],
                        "name": name,
                        "at": start // 1_000_000,
                        "ms": round(max(0, end - start) / 1_000_000, 2),
                    }
                )
    return sorted(rows, key=lambda s: s["at"])[:200]


def install_monitor(api: APIRouter, pairing: str, *, transport=None):
    async def authorize(x_pc_monitor: str = Header(default="")):
        expected = os.getenv("PC_MONITOR_READ_TOKEN", "")
        if len(expected) < 32 or expected in (
            pairing,
            os.getenv("PC_INGEST_DESKTOP"),
            os.getenv("PC_INGEST_CLI"),
        ):
            raise HTTPException(503, "未配置独立的监控只读授权")
        if not secrets.compare_digest(x_pc_monitor.encode(), expected.encode()):
            raise HTTPException(403, "无监控权限")

    router = APIRouter(prefix="/monitor", dependencies=[Depends(authorize)])
    # 固定上游、查询模板和时间窗口；不透传用户的请求头。
    bases = {
        name: os.getenv(f"PC_{name}_URL", f"http://127.0.0.1:{port}").rstrip("/")
        for name, port in (("PROM", 9090), ("LOKI", 3100), ("TEMPO", 3200))
    }
    slots = asyncio.Semaphore(5)

    def client():
        return httpx.AsyncClient(
            timeout=httpx.Timeout(3, connect=1),
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )

    async def read(c, source, path, params):
        try:
            async with (
                asyncio.timeout(6),
                slots,
                c.stream(
                    "GET", bases[source] + path, params=params, headers={"Accept": "application/json"}
                ) as response,
            ):
                if source == "TEMPO" and response.status_code == 404:
                    raise HTTPException(404, "链路尚未到达或已过保留期")
                response.raise_for_status()
                buf = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(buf) + len(chunk) > 2_000_000:
                        raise HTTPException(502, "监控响应过大")
                    buf.extend(chunk)
            payload = json.loads(buf)
            if not isinstance(payload, dict):
                raise HTTPException(502, f"{source} 响应格式不符")
            return payload
        except httpx.HTTPError, TimeoutError, ValueError:
            raise HTTPException(502, f"{source} 暂不可用")

    @router.get("/overview")
    async def overview(window: Window = "1h", channel: Source = "all"):
        end = int(time.time())
        duration, step, _ = RANGES[window]
        expressions = queries(window, channel)
        async with client() as c:

            async def fetch(name, expression):
                trend = name.endswith("Trend")
                params = {"query": expression}
                if trend:
                    params.update(start=end - duration, end=end, step=step)
                else:
                    params["time"] = end
                path = "/api/v1/query_range" if trend else "/api/v1/query"
                result = await read(c, "PROM", path, params)
                if result.get("status") != "success":
                    raise ValueError("查询失败")
                return series(result["data"])

            values = await asyncio.gather(
                *(fetch(k, v) for k, v in expressions.items()), return_exceptions=True
            )
        metrics = {k: v if isinstance(v, list) else None for k, v in zip(expressions, values)}
        return {
            "end": end,
            "window": window,
            "channel": channel,
            "metrics": metrics,
            "unavailable": [k for k, v in metrics.items() if v is None],
        }

    @router.get("/logs")
    async def logs(window: Window = "1h", channel: Source = "all"):
        selector = '{service="polycoder"} | json | __error__="" | event="pc_run_finished"'
        if channel != "all":
            selector += f' | channel="{channel}"'
        end = time.time_ns()
        async with client() as c:
            data = await read(
                c,
                "LOKI",
                "/loki/api/v1/query_range",
                {
                    "query": selector,
                    "start": end - RANGES[window][0] * 10**9,
                    "end": end,
                    "direction": "backward",
                    "limit": 40,
                },
            )
        if data.get("status") != "success" or not isinstance(data.get("data"), dict):
            raise HTTPException(502, "Loki 查询失败")
        entries = []
        streams = data["data"].get("result")
        if not isinstance(streams, list):
            raise HTTPException(502, "Loki 响应格式不符")
        for stream in streams:
            if not isinstance(stream, dict) or not isinstance(stream.get("values"), list):
                continue
            for row in stream["values"]:
                try:
                    ts, line, *_ = row
                    item = json.loads(line)
                    source, outcome = item["channel"], item["outcome"]
                    if source not in SOURCES or outcome not in {"ok", "partial", "error", "cancelled"}:
                        continue
                    if channel != "all" and source != channel:
                        continue
                    trace_id = str(item.get("pc_trace_id", ""))
                    entries.append(
                        {
                            "at": int(ts) // 1_000_000,
                            "channel": source,
                            "outcome": outcome,
                            "ms": int(item["elapsed_ms"]),
                            "trace_id": trace_id if TRACE.fullmatch(trace_id) else "",
                        }
                    )
                except KeyError, TypeError, ValueError:
                    continue
        return sorted(entries, key=lambda item: item["at"], reverse=True)[:40]

    @router.get("/traces/{trace_id}")
    async def spans(trace_id: str = Path(pattern="^[0-9a-f]{32}$")):
        async with client() as c:
            data = await read(c, "TEMPO", f"/api/traces/{trace_id}", {})
        try:
            return safe_spans(data)
        except (AttributeError, KeyError, ValueError, TypeError) as exc:
            raise HTTPException(502, "Tempo 响应格式不符") from exc

    api.include_router(router)
