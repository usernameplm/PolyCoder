# persistence/run_recorder.py
"""
运行轨迹记录器（20.9）：基于 contextvars 构建 plan / sub_agent → llm_call → tool_call 树。
"""
import asyncio
import itertools
import json
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from providers.types import Usage
from .utils import clip, now, to_json


class StepKind:
    PLAN = "plan"
    SUB_AGENT = "sub_agent"
    LLM_CALL = "llm_call"
    TOOL_CALL = "tool_call"


class StepStatus:
    RUNNING = "running"
    OK = "ok"
    ERROR = "error"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class RunStatus:
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class _Scope:
    step_id: str
    agent_name: str
    task_id: str


_current_recorder: ContextVar["RunRecorder | None"] = ContextVar("polycoder_run_recorder", default=None)
_current_scope: ContextVar[_Scope | None] = ContextVar("polycoder_step_scope", default=None)


@dataclass
class StepHandle:
    step_id: str
    kind: str
    name: str
    agent_name: str
    task_id: str
    turn_index: int | None
    started_at: float
    status: str = StepStatus.OK
    output: Any = None
    usage: Usage | None = None
    error: str | None = None
    stop_reason: str | None = None
    data: dict = field(default_factory=dict)
    input_truncated: bool = False

    def finish(
        self,
        *,
        output: Any = None,
        usage: Usage | None = None,
        status: str | None = None,
        error: str | None = None,
        stop_reason: str | None = None,
        data: dict | None = None,
    ) -> None:
        if output is not None:
            self.output = output
        if usage is not None:
            self.usage = usage
        if status is not None:
            self.status = status
        if error is not None:
            self.error = error
        if stop_reason is not None:
            self.stop_reason = stop_reason
        if data:
            self.data.update(data)


_INSERT_STEP = """
INSERT INTO run_steps (run_id, step_id, parent_step_id, seq, kind, name, agent_name, task_id,
                       turn_index, tool_use_id, status, input_json, started_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'running', %s, %s)
"""

_UPDATE_STEP = """
UPDATE run_steps
SET status = %s, output_text = %s, truncated = %s, input_tokens = %s, output_tokens = %s,
    stop_reason = %s, error = %s, data_json = %s, finished_at = %s, duration_ms = %s
WHERE run_id = %s AND step_id = %s
"""

_INSERT_SKIPPED = """
INSERT INTO run_steps (run_id, step_id, parent_step_id, seq, kind, name, agent_name, task_id,
                       status, error, started_at, finished_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'skipped', %s, %s, %s)
"""

_UPDATE_RUN = """
UPDATE agent_runs
SET status = %s, error_message = %s, finished_at = %s, duration_ms = %s,
    llm_calls = %s, tool_calls = %s, tool_errors = %s, sub_agent_calls = %s,
    input_tokens = %s, output_tokens = %s
WHERE run_id = %s AND status = 'running'
"""


class RunRecorder:

    def __init__(
        self,
        run_id: str,
        writer,
        *,
        started_at: float | None = None,
        max_field_chars: int = 20_000,
        enabled: bool = True,
    ):
        self.run_id = run_id
        self.enabled = enabled
        self._writer = writer
        self._seq = itertools.count(1)
        self._max = max_field_chars
        self.started_at = started_at or now()
        self.llm_calls = 0
        self.tool_calls = 0
        self.tool_errors = 0
        self.sub_agent_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def _next_step_id(self) -> tuple[int, str]:
        seq = next(self._seq)
        return seq, f"{self.run_id[:8]}-{seq}"

    @asynccontextmanager
    async def step(
        self,
        kind: str,
        name: str = "",
        *,
        parent_id: str | None = None,
        agent_name: str | None = None,
        task_id: str | None = None,
        turn_index: int | None = None,
        tool_use_id: str = "",
        input: Any = None,
    ):
        scope = _current_scope.get()
        if parent_id is None and scope is not None:
            parent_id = scope.step_id
        if agent_name is None:
            agent_name = scope.agent_name if scope else ""
        if task_id is None:
            task_id = scope.task_id if scope else ""
        name, agent_name, task_id, tool_use_id = (
            name[:255],
            agent_name[:255],
            task_id[:128],
            tool_use_id[:128],
        )

        seq, step_id = self._next_step_id()
        handle = StepHandle(
            step_id=step_id,
            kind=kind,
            name=name,
            agent_name=agent_name,
            task_id=task_id,
            turn_index=turn_index,
            started_at=now(),
        )

        if self.enabled:
            input_json, handle.input_truncated = (
                to_json(input, self._max) if input is not None else (None, False)
            )
            self._writer.enqueue(
                _INSERT_STEP,
                (
                    self.run_id,
                    step_id,
                    parent_id,
                    seq,
                    kind,
                    name,
                    agent_name,
                    task_id,
                    turn_index,
                    tool_use_id,
                    input_json,
                    handle.started_at,
                ),
            )

        token = _current_scope.set(_Scope(step_id, agent_name, task_id))
        try:
            yield handle
        except asyncio.CancelledError:
            handle.status = StepStatus.CANCELLED
            handle.error = handle.error or "cancelled"
            raise
        except Exception as e:
            handle.status = StepStatus.ERROR
            handle.error = f"{type(e).__name__}: {e}"
            raise
        finally:
            _current_scope.reset(token)
            self._close(handle)

    def _close(self, h: StepHandle) -> None:
        u = h.usage or Usage()
        if h.kind in (StepKind.PLAN, StepKind.LLM_CALL):
            self.llm_calls += 1
            self.input_tokens += u.input_tokens
            self.output_tokens += u.output_tokens
        elif h.kind == StepKind.TOOL_CALL:
            self.tool_calls += 1
            if h.status == StepStatus.ERROR:
                self.tool_errors += 1
        elif h.kind == StepKind.SUB_AGENT:
            self.sub_agent_calls += 1

        if not self.enabled:
            return
        finished = now()
        out = h.output
        if out is not None and not isinstance(out, str):
            out = json.dumps(out, ensure_ascii=False, default=str)
        out_text, out_truncated = clip(out, self._max) if out is not None else (None, False)
        data_json = to_json(h.data, self._max)[0] if h.data else None
        self._writer.enqueue(
            _UPDATE_STEP,
            (
                h.status,
                out_text,
                int(h.input_truncated or out_truncated),
                u.input_tokens,
                u.output_tokens,
                h.stop_reason,
                clip(h.error, 2000)[0] if h.error else None,
                data_json,
                finished,
                int((finished - h.started_at) * 1000),
                self.run_id,
                h.step_id,
            ),
        )

    def record_skipped(self, kind: str, name: str, *, task_id: str = "", reason: str = "") -> None:
        if not self.enabled:
            return
        scope = _current_scope.get()
        name, task_id = name[:255], task_id[:128]
        seq, step_id = self._next_step_id()
        ts = now()
        self._writer.enqueue(
            _INSERT_SKIPPED,
            (
                self.run_id,
                step_id,
                scope.step_id if scope else None,
                seq,
                kind,
                name,
                name if kind == StepKind.SUB_AGENT else (scope.agent_name if scope else ""),
                task_id,
                reason,
                ts,
                ts,
            ),
        )

    def set_plan(self, plan: Any) -> None:
        if not self.enabled:
            return
        self._writer.enqueue(
            "UPDATE agent_runs SET plan_json = %s WHERE run_id = %s",
            (to_json(plan, self._max)[0], self.run_id),
        )

    async def finish_run(self, status: str, *, error: str | None = None) -> None:
        if not self.enabled:
            return
        finished = now()
        self._writer.enqueue(
            _UPDATE_RUN,
            (
                status,
                clip(error, 2000)[0] if error else None,
                finished,
                int((finished - self.started_at) * 1000),
                self.llm_calls,
                self.tool_calls,
                self.tool_errors,
                self.sub_agent_calls,
                self.input_tokens,
                self.output_tokens,
                self.run_id,
            ),
        )
        await self._writer.flush()


class _NullWriter:
    def enqueue(self, sql: str, params: tuple = ()) -> None:
        pass

    async def flush(self) -> None:
        pass


NOOP_RECORDER = RunRecorder("noop0000", _NullWriter(), enabled=False)


def current_recorder() -> RunRecorder:
    return _current_recorder.get() or NOOP_RECORDER


@contextmanager
def bind_recorder(recorder: RunRecorder):
    rec_token = _current_recorder.set(recorder)
    scope_token = _current_scope.set(None)
    try:
        yield recorder
    finally:
        _current_scope.reset(scope_token)
        _current_recorder.reset(rec_token)
