import asyncio
import os
import time
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from typing import Annotated, Literal, get_args
from uuid import UUID, uuid4

import httpx
import structlog
from opentelemetry import trace
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from . import probes

Channel = Literal["desktop", "web", "feishu", "cli", "api"]
Agent = Literal[
    "planner",
    "dispatcher",
    "code_writer",
    "code_reviewer",
    "debugger",
    "test_writer",
    "knowledge_agent",
    "other",
]
Model = Literal[
    "claude-sonnet-4-6",
    "claude-sonnet-4-5",
    "claude-opus-4-1",
    "gpt-4o",
    "gpt-4o-mini",
    "gemini-2.5-pro",
    "deepseek-v4-pro",
    "mimo-v2.5",
    "_local",
    "other",
]
Category = Literal["spec_flaw", "misalignment", "verification_failure"]
Outcome = Literal["ok", "partial", "error", "cancelled"]
Count = Annotated[int, Field(ge=0, le=10**10)]
Amount = Annotated[float, Field(ge=0, le=10**8, allow_inf_nan=False)]
log = structlog.get_logger()


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: Agent
    model: Model = "other"
    failed: bool = False
    seconds: Amount = 0
    calls: Count = 0
    inp: Count = 0
    out: Count = 0
    cache: Count = 0
    cache_write: Count = 0
    usd: Amount = 0
    failures: dict[Category, Count] = Field(default_factory=dict)


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: UUID = Field(default_factory=uuid4)
    points: list[probes.Point] = Field(default_factory=list, max_length=probes.LIMIT)
    lost: Count = 0
    peak_workers: Count = 0
    _busy: int = PrivateAttr(default=0)
    _started: float = PrivateAttr(default=0)
    trace_id: str = Field(default="", pattern=r"^(?:[0-9a-f]{32})?$")
    outcome: Outcome = "ok"
    seconds: Amount = 0
    attempts: Count = 0
    merged: Count = 0
    replan_tokens: Count = 0
    saved_chars: Count = 0
    parts: list[Part] = Field(default_factory=list, max_length=512)


current: ContextVar[Report | None] = ContextVar("pc_report", default=None)


def part(m, agent="planner", seconds=0.0, failed=False):
    r = current.get()
    if r is None:
        return
    name = agent if agent in get_args(Agent) else "other"
    try:
        row = Part(agent=name, seconds=max(0, seconds), failed=failed)
        if m is not None:
            row = Part(
                agent=name,
                seconds=max(0, seconds),
                failed=failed,
                model=m.model if m.model in get_args(Model) else "other",
                calls=len(m.turns),
                inp=m.total_input_tokens,
                out=m.total_output_tokens,
                cache=m.total_cache_read_tokens,
                cache_write=m.total_cache_write_tokens,
                usd=max(0, m.estimated_cost_usd),
                failures=m.failure_counts,
            )
        if len(r.parts) < 512:
            r.parts.append(row)
        else:
            r.lost += 1
            log.warning("pc_report_limit")
    except AttributeError, TypeError, ValueError:
        log.warning("pc_part_invalid")


def first_result():
    r = current.get()
    if r is not None:
        probes.event("first", seconds=time.monotonic() - r._started)


def partial():
    r = current.get()
    if r is not None and r.outcome == "ok":
        r.outcome = "partial"


async def measure_agent(name, call):
    from core.metrics import is_missing_context

    start = time.monotonic()
    r = current.get()
    if r is not None:
        r._busy += 1
        r.peak_workers = max(r.peak_workers, r._busy)
    try:
        text, usage, metrics = await call
    except BaseException:
        part(None, name, time.monotonic() - start, failed=True)
        raise
    finally:
        if r is not None:
            r._busy -= 1
    part(metrics, name, time.monotonic() - start, failed=not text.strip() or is_missing_context(text))
    return text, usage, metrics


async def _deliver(channel: Channel, r: Report, finish: bool):
    """上报失败不影响原任务。外部进程只发送有界数字、枚举和关联 ID。"""
    try:
        if channel not in ("desktop", "cli"):
            from .collector import receive

            receive(channel, r, finish)
            return
        secret = os.getenv("PC_INGEST_" + channel.upper(), "")
        if len(secret) < 32:
            return  # 未配置上报，仍可独立运行
        payload = r if finish else Report(key=r.key)
        phase = "finish" if finish else "lease"
        url = f"http://127.0.0.1:8002/internal/pc-observe/{channel}/{phase}"
        async with httpx.AsyncClient(timeout=0.6, trust_env=False, follow_redirects=False) as client:
            res = await client.post(
                url, headers={"X-PC-Ingest": secret}, json=payload.model_dump(mode="json")
            )
            res.raise_for_status()
    except Exception as exc:  # noqa: BLE001 — 上报故障不能覆盖执行结果或阻止任务启动
        log.warning("pc_report_dropped", channel=channel, error_type=type(exc).__name__)


async def _heartbeat(channel, r):
    while True:
        await asyncio.sleep(30)
        await _deliver(channel, r, False)


@asynccontextmanager
async def observe(channel: Channel, key: UUID | None = None):
    existing = current.get()
    if existing is not None:  # 嵌套调用复用上下文，不重复计数
        yield existing
        return
    r = Report(key=key or uuid4())
    with trace.get_tracer("polycoder").start_as_current_span(
        "pc.request",
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        ctx = span.get_span_context()
        if ctx.is_valid:
            r.trace_id = format(ctx.trace_id, "032x")
        span.set_attribute("pc.channel", channel)
        span.set_attribute("pc.request_id", str(r.key))
        await _deliver(channel, r, False)
        heartbeat = asyncio.create_task(_heartbeat(channel, r))
        token = current.set(r)
        start = r._started = time.monotonic()
        try:
            yield r
        except asyncio.CancelledError, GeneratorExit:
            r.outcome = "cancelled"
            raise
        except Exception:
            r.outcome = "error"
            raise
        finally:
            r.seconds = time.monotonic() - start
            span.set_attribute("pc.outcome", r.outcome)
            current.reset(token)
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
            await _deliver(channel, r, True)
