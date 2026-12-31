import asyncio
import inspect
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
from typing import Literal, get_args

from opentelemetry import trace
from opentelemetry.trace import StatusCode
from pydantic import BaseModel, ConfigDict, Field

Stage = Literal["first", "plan", "replan", "dispatch", "wave", "task", "wait",
                "dependency", "llm", "loop", "tool", "recovered", "rag", "embed",
                "bm25", "vector", "rerank", "document", "load", "index"]
AgentName = Literal["code_writer", "code_reviewer", "debugger", "test_writer",
                    "knowledge_agent", "other"]
ToolName = Literal["read_file", "write_file", "list_dir", "run_python", "search_code",
                   "get_skill_guide", "search_knowledge_base", "get_prior_output",
                   "propose_file", "apply_edit", "create_file", "delete_file", "other"]
Result = Literal["ok", "error", "timeout", "cancelled", "direct", "fallback",
                 "json_error", "invalid", "blocked", "unresolved", "network",
                 "truncated", "empty", "max_turns", "aborted", "context_exhausted",
                 "hit", "miss", "empty_index"]
NAMES = set(get_args(AgentName)) | set(get_args(ToolName)) | {"text", "pdf", "image"}
MAINT = {"document", "load", "index"}
SPANS = {"plan", "replan", "dispatch", "wave", "task", "rag", "embed", "vector",
         "bm25", "rerank", "load", "index", "document"}
LIMIT = 256


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)
    stage: Stage
    name: AgentName | ToolName | Literal["text", "pdf", "image"] = "other"
    outcome: Result = "ok"
    seconds: float | None = Field(default=None, ge=0, le=10**8, allow_inf_nan=False)
    size: int | None = Field(default=None, ge=0, le=10**6)
    score: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)


point: ContextVar[Point | None] = ContextVar("pc_point", default=None)
background = None  # 仅在已装载 collector 的长驻服务绑定


def _append(p):
    from .meter import current
    report = current.get()
    if report is None:
        if p.stage in MAINT and background is not None:
            try:
                background(p, "background")
            except Exception:
                pass  # 监控故障不能中断预热
        return
    if len(report.points) < LIMIT:
        report.points.append(p)
    else:
        report.lost += 1


def mark(outcome: Result, expected: str = ""):
    p = point.get()
    if p is not None and (not expected or p.stage == expected):
        p.outcome = outcome


def tool_error(text, outcome="error"):
    # 在工具确定错误的分支调用；不解析正常文件内容，也不改发回模型的文本。
    mark(outcome, "tool")
    return text


def event(stage: Stage, *, name="other", outcome="ok", seconds=None):
    _append(Point(stage=stage, name=name if name in NAMES else "other",
                  outcome=outcome, seconds=seconds))


def top_score(value):
    p = point.get()
    if p is not None and p.stage == "rag" and 0 <= value <= 1:
        p.score = float(value)


@contextmanager
def step(stage: Stage, name="other", size=None):
    from .meter import current
    r = current.get()
    if stage == "plan" and r is not None and r.attempts:
        stage = "replan"
    p = Point(stage=stage, name=name if name in NAMES else "other", size=size)
    token = point.set(p)
    start = time.monotonic()
    tracer = trace.get_tracer("polycoder.steps")
    scope = (tracer.start_as_current_span("pc." + stage, record_exception=False,
                                         set_status_on_exception=False)
             if stage in SPANS else nullcontext(trace.get_current_span()))
    try:
        with scope as span:
            try:
                yield p
            except asyncio.CancelledError:
                p.outcome = "cancelled"
                raise
            except TimeoutError:
                p.outcome = "timeout"
                raise
            except Exception:
                p.outcome = "error"
                raise
            finally:
                if stage in SPANS or stage == "llm":
                    span.set_attribute("pc.outcome", p.outcome)
                    if p.outcome in {"error", "timeout", "invalid", "json_error"}:
                        span.set_status(StatusCode.ERROR)
    finally:
        point.reset(token)
        p.seconds = max(0, time.monotonic() - start)
        _append(p)


def watch(stage: Stage, name="other"):
    """兼容同步加载器和异步步骤；不改变参数、返回值及原异常。"""
    def decorate(fn):
        def label(args, kwargs):
            if stage == "task":
                return (args[0] if args else kwargs["spec"]).agent
            if stage == "tool":
                return (args[0] if args else kwargs["tc"]).name
            if stage == "loop":
                return kwargs.get("agent_name") or "other"
            return name

        def complete(p, result):
            if stage == "plan":
                tasks, reply, _, _ = result
                p.size = len(tasks)
                if not tasks and p.outcome == "ok":
                    p.outcome = "direct" if reply else "empty"
            elif stage == "loop":
                p.size = result.turn_count
                if result.stop_reason in {"max_turns", "aborted", "truncated", "empty", "context_exhausted"}:
                    from .meter import partial
                    p.outcome = result.stop_reason
                    partial()
            elif stage == "document" and not result:
                p.outcome = "empty"
            return result

        @wraps(fn)
        async def async_call(*args, **kwargs):
            with step(stage, label(args, kwargs)) as p:
                if stage == "task":
                    span = trace.get_current_span()
                    spec = args[0] if args else kwargs["spec"]
                    span.set_attribute("pc.task_id", str(spec.id)[:80])
                    span.set_attribute("pc.agent", p.name)
                return complete(p, await fn(*args, **kwargs))

        @wraps(fn)
        def sync_call(*args, **kwargs):
            with step(stage, label(args, kwargs)) as p:
                return complete(p, fn(*args, **kwargs))

        return async_call if inspect.iscoroutinefunction(fn) else sync_call
    return decorate
