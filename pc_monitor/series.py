from typing import get_args
from prometheus_client import Counter, Histogram
from . import probes
from .meter import Channel

SECONDS = (.005, .01, .025, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120, 300, 600)
SIZES = (0, 1, 2, 3, 4, 6, 8, 12, 16, 32, 64, 128)
events = Counter("pc_stage_events_total", "Step outcomes", ["channel", "stage", "outcome"])
duration = Histogram("pc_stage_seconds", "Step time", ["channel", "stage"], buckets=SECONDS)
plan_size = Histogram("pc_plan_tasks", "Planned tasks", ["channel", "phase"], buckets=SIZES)
width = Histogram("pc_wave_width", "Runnable tasks", ["channel"], buckets=SIZES)
peak = Histogram("pc_worker_peak", "Peak concurrent workers", ["channel"], buckets=SIZES)
wait = Histogram("pc_worker_wait_seconds", "Registration to dispatch", ["channel", "agent"], buckets=SECONDS)
turns = Histogram("pc_loop_turns", "Turns per loop", ["channel", "agent"], buckets=SIZES)
tools = Counter("pc_tool_calls_total", "Tool attempts", ["channel", "tool", "outcome"])
tool_time = Histogram("pc_tool_seconds", "Tool execution time", ["channel", "tool"], buckets=SECONDS)
recovered = Counter("pc_tool_recovered_total", "Recovered tool calls", ["channel", "tool"])
top = Histogram("pc_rag_top_score", "Top score before filtering", ["channel"],
                buckets=(0, .1, .2, .3, .4, .5, .6, .7, .8, .9, 1))
maintenance = Counter("pc_maintenance_events_total", "Knowledge indexing outcomes",
                      ["source", "stage", "kind", "outcome"])
maintenance_time = Histogram("pc_maintenance_seconds", "Knowledge indexing time",
                             ["source", "stage"], buckets=SECONDS)
expired = Counter("pc_lease_expired_total", "Lost heartbeats", ["channel"])
lost = Counter("pc_points_dropped_total", "Truncated step samples", ["channel"])
legacy_tools = None


def link_legacy(old_active, old_tools, alive):
    """旧图兼容：绑定已注册的对象；不是第三套请求计数。"""
    global legacy_tools
    old_active.set_function(lambda: sum(alive(c) for c in get_args(Channel)))
    legacy_tools = old_tools


def maintenance_point(p, source):
    kind = p.name if p.name in {"text", "image", "pdf"} else "all"
    maintenance.labels(source, p.stage, kind, p.outcome).inc()
    if p.seconds is not None:
        maintenance_time.labels(source, p.stage).observe(p.seconds)


probes.background = maintenance_point


def publish(channel, report):
    lost.labels(channel).inc(report.lost)
    peak.labels(channel).observe(report.peak_workers)
    for p in report.points:
        stage = p.stage
        if stage in probes.MAINT:
            maintenance_point(p, "request")
            continue
        events.labels(channel, stage, p.outcome).inc()
        if p.seconds is not None:
            duration.labels(channel, stage).observe(p.seconds)
        agent = p.name if p.name in get_args(probes.AgentName) else "other"
        tool = p.name if p.name in get_args(probes.ToolName) else "other"
        if stage in {"plan", "replan"} and p.size is not None:
            plan_size.labels(channel, stage).observe(p.size)
        elif stage == "wave" and p.size is not None:
            width.labels(channel).observe(p.size)
        elif stage == "wait" and p.seconds is not None:
            wait.labels(channel, agent).observe(p.seconds)
        elif stage == "loop" and p.size is not None:
            turns.labels(channel, agent).observe(p.size)
        elif stage == "tool":
            tools.labels(channel, tool, p.outcome).inc()
            if p.seconds is not None:
                tool_time.labels(channel, tool).observe(p.seconds)
            if legacy_tools is not None:
                legacy_tools.labels(tool_name=tool, status="success" if p.outcome == "ok" else "error").inc()
        elif stage == "recovered":
            recovered.labels(channel, tool).inc()
        elif stage == "rag" and p.score is not None:
            top.labels(channel).observe(p.score)


for channel in get_args(Channel):
    expired.labels(channel)
    lost.labels(channel)
    peak.labels(channel)
    width.labels(channel)
    top.labels(channel)
    for phase in ("plan", "replan"):
        plan_size.labels(channel, phase)
    for stage in get_args(probes.Stage):
        if stage not in probes.MAINT:
            duration.labels(channel, stage)
    for outcome in ("hit", "miss", "empty_index", "error", "timeout"):
        events.labels(channel, "rag", outcome)
    for name in get_args(probes.ToolName):
        recovered.labels(channel, name)
        tool_time.labels(channel, name)
        for outcome in ("ok", "invalid", "timeout", "cancelled", "error"):
            tools.labels(channel, name, outcome)
