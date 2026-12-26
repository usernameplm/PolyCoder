import os
import secrets
import time
from collections import OrderedDict
from threading import Lock
from typing import Literal, get_args

import structlog
from fastapi import APIRouter, Header, HTTPException
from prometheus_client import Counter, Gauge, Histogram

from . import series
from .meter import Agent, Category, Channel, Model, Outcome, Report

router = APIRouter()
log = structlog.get_logger()
requests = Counter("pc_requests_total", "Completed requests", ["channel", "outcome"])
active = Gauge("pc_active", "Active leases", ["channel"])
latency = Histogram(
    "pc_request_seconds",
    "Execution time",
    ["channel"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600),
)
calls = Counter("pc_model_calls_total", "Reported LLM turns", ["channel", "model"])
tokens = Counter("pc_tokens_total", "Reported tokens", ["channel", "model", "kind"])
cost = Counter("pc_cost_usd_total", "Estimated USD", ["channel", "model"])
workers = Counter("pc_workers_total", "Worker attempts", ["channel", "agent", "outcome"])
seconds = Counter("pc_worker_seconds_total", "Worker time", ["channel", "agent"])
failures = Counter("pc_failures_total", "MAST events", ["channel", "agent", "category"])
plans = Counter("pc_replans_total", "Replanning counts", ["channel", "stage"])
recovered = Counter("pc_replanned_requests_total", "Replanned requests", ["channel", "outcome"])
extra = Counter("pc_replan_tokens_total", "Replanning input plus output", ["channel"])
saved = Counter("pc_compaction_saved_chars_total", "Saved characters", ["channel"])

lock = Lock()
leases = {}
closed = OrderedDict()


def prune(now):
    for key, deadline in list(leases.items()):
        if deadline <= now:
            del leases[key]
            series.expired.labels(key[0]).inc()
    while closed and (len(closed) > 10000 or next(iter(closed.values())) <= now):
        closed.popitem(last=False)


def alive(channel):
    with lock:
        prune(time.monotonic())
        return sum(c == channel for c, _ in leases)


# 预建有界序列。Prometheus 先采到零基线，才能看到随后第一次增量。
for ch in get_args(Channel):
    active.labels(ch).set_function(lambda c=ch: alive(c))
    latency.labels(ch)
    extra.labels(ch)
    saved.labels(ch)
    for state in get_args(Outcome):
        requests.labels(ch, state)
    for stage in ("attempt", "merged"):
        plans.labels(ch, stage)
    for result in ("delivered", "incomplete"):
        recovered.labels(ch, result)
    for model in get_args(Model):
        calls.labels(ch, model)
        cost.labels(ch, model)
        for kind in ("input", "output", "cache_read", "cache_write"):
            tokens.labels(ch, model, kind)
    for agent in get_args(Agent):
        if agent not in ("planner", "dispatcher"):
            seconds.labels(ch, agent)
            for state in ("ok", "error"):
                workers.labels(ch, agent, state)
        for category in get_args(Category):
            failures.labels(ch, agent, category)


def receive(channel: Channel, r: Report, finish: bool):
    key = (channel, r.key)
    with lock:
        now = time.monotonic()
        prune(now)
        if key in closed:
            return
        if not finish:
            if key in leases or len(leases) < 10000:
                leases[key] = now + 90
            return
        leases.pop(key, None)
        closed[key] = now + 3600

    requests.labels(channel, r.outcome).inc()
    latency.labels(channel).observe(r.seconds)
    saved.labels(channel).inc(r.saved_chars)
    plans.labels(channel, "attempt").inc(r.attempts)
    plans.labels(channel, "merged").inc(r.merged)
    extra.labels(channel).inc(r.replan_tokens)
    if r.attempts:
        delivered = r.merged > 0 and r.outcome == "ok"
        recovered.labels(channel, "delivered" if delivered else "incomplete").inc()
    for p in r.parts:
        calls.labels(channel, p.model).inc(p.calls)
        cost.labels(channel, p.model).inc(p.usd)
        for kind, value in (
            ("input", p.inp),
            ("output", p.out),
            ("cache_read", p.cache),
            ("cache_write", p.cache_write),
        ):
            tokens.labels(channel, p.model, kind).inc(value)
        if p.agent not in ("planner", "dispatcher"):
            workers.labels(channel, p.agent, "error" if p.failed else "ok").inc()
            seconds.labels(channel, p.agent).inc(p.seconds)
        for category, count in p.failures.items():
            failures.labels(channel, p.agent, category).inc(count)
    try:
        series.publish(channel, r)
    except Exception as exc:
        log.warning("pc_series_failed", error_type=type(exc).__name__)
    log.info(
        "pc_run_finished",
        request_id=str(r.key),
        channel=channel,
        outcome=r.outcome,
        elapsed_ms=round(r.seconds * 1000),
        pc_trace_id=r.trace_id,
    )


@router.post("/internal/pc-observe/{channel}/{phase}", include_in_schema=False)
async def ingest(
    channel: Literal["desktop", "cli"],
    phase: Literal["lease", "finish"],
    body: Report,
    x_pc_ingest: str = Header(default=""),
):
    expected = os.getenv("PC_INGEST_" + channel.upper(), "")
    other = os.getenv("PC_INGEST_CLI" if channel == "desktop" else "PC_INGEST_DESKTOP")
    if (
        len(expected) < 32
        or expected == other
        or not secrets.compare_digest(expected.encode(), x_pc_ingest.encode())
    ):
        raise HTTPException(403, "无上报权限")
    if body.merged > body.attempts:
        raise HTTPException(422, "合并数不能大于尝试数")
    receive(channel, body, phase == "finish")
    return {"ok": True}
