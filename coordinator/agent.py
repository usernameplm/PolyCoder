# coordinator/agent.py
"""
主协调 Agent（CoordinatorAgent）。

18.1.2 + 第 20 章升级：
  - run() 与 ask_stream() 共用同一套请求生命周期与同一个结构化聚合器
  - 保留每个最终计划节点的 NodeResult，禁止将节点超时/截断/缺上下文/空输出包装为 completed
  - 当持久化层已激活（MySQL / SQLite）时，自动写入四表（conversations / messages / agent_runs / run_steps）
    并通过 contextvars 串联 plan → sub_agent → llm_call → tool_call 轨迹树；
    未激活或单测显式 monkeypatch _store 时自动回退到轻量 SessionStore，绝不阻塞主链路。
"""
import asyncio
import contextvars
import re
from asyncio import Queue
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any, Callable

from .budget import Budget, BudgetExceeded, bind_budget, current_budget
from .planner import TaskSpec, make_plan
from .dispatcher import desktop_scope, dispatch, _sum_usage
from .results import (
    AggregatedResult,
    NodeResult,
    OverallStatus,
    TaskError,
    TaskStatus,
    VerificationState,
)
from observability.logging import logger
from observability.tracing import tracer
from pc_monitor import meter
from persistence.conversation_store import FinishReason, TurnHandle
from persistence.redis_client import create_redis_client
from persistence.run_recorder import (
    NOOP_RECORDER,
    RunRecorder,
    RunStatus,
    StepKind,
    bind_recorder,
)
from persistence.runtime import (
    get_conversation_store,
    get_writer,
    is_persistence_active,
)
from persistence.session_store import SessionStore
from persistence.utils import current_trace_id
from providers.types import Message, Usage
from core.config import settings
from core.metrics import SessionMetrics, is_missing_context, merge_metrics
from core.tracing import scoped_context
from guardrails import get_guardrails

_store = SessionStore(base_dir="sessions/", redis_client=create_redis_client())
_DEFAULT_STORE = _store

# 供 SSE 端点在流结束前读取同一次运行的最终结构化结果（run.result 事件）
last_stream_result: contextvars.ContextVar["AskResult | None"] = contextvars.ContextVar(
    "last_stream_result", default=None
)

_MODIFY_VERBS_RE = re.compile(
    r"(修改|修复|改动|重构|新增|删除|保存|写入|替换|补(?:充)?(?:回归)?测试|改为|调到|"
    r"\bfix\b|\bmodify\b|\brefactor\b|\bpatch\b|\bupdate\s+file\b)",
    re.IGNORECASE,
)
_PURE_QA_PREFIX_RE = re.compile(
    r"^\s*(解释|说明|介绍|什么是|为什么|如何理解|怎么理解|请问|你好|对比|区别|分析一下\b(?!.*修复|.*修改))",
    re.IGNORECASE,
)
_WRITE_CAPABLE_ROLES = frozenset({"code_writer", "debugger", "test_writer"})


def is_modification_request(text: str) -> bool:
    """判断用户请求是否明确要求修改代码或补充测试（区别于只读问答/解释/纯审查）。"""
    stripped = (text or "").strip()
    if not stripped:
        return False
    if "用户需求：" in stripped:
        stripped = stripped.split("用户需求：", 1)[1].strip()
    if _PURE_QA_PREFIX_RE.search(stripped) and not re.search(r"(并修复|并修改|并保存|写入文件|提交候选)", stripped):
        return False
    return bool(_MODIFY_VERBS_RE.search(stripped))


def _use_db_persistence() -> bool:
    """仅当持久化层已就绪且未被测试 monkeypatch 替换 _store 时走四表持久化。"""
    return (_store is _DEFAULT_STORE) and is_persistence_active()


async def clear_session(session_id: str):
    """清除一个会话的历史，供 FastAPI /session/clear 调用。"""
    if _use_db_persistence():
        await get_conversation_store().clear_history(session_id)
        if _store is _DEFAULT_STORE:
            await _store.clear(session_id)
    else:
        await _store.clear(session_id)


@dataclass
class AskResult:
    text: str
    input_tokens: int
    output_tokens: int
    turn_count: int = 1
    metrics: SessionMetrics | None = None
    request_id: str = ""
    outcome: AggregatedResult | None = None
    run_id: str | None = None
    message_id: int | None = None


def _sync_monitor_outcome(overall: OverallStatus) -> None:
    """将结构化请求终态同步到 pc_monitor，不额外注册第二份请求计数器。"""
    if desktop_scope.get() is not None:
        return
    report = meter.current.get()
    if report is None or report.outcome == "cancelled":
        return
    if overall == "partial":
        meter.partial()
    elif overall in ("failed", "interrupted"):
        report.outcome = "error"


def _format_failure_section(failed_nodes: list[NodeResult]) -> str:
    lines = ["**[未完成节点]**"]
    for node in failed_nodes:
        role = f" ({node.agent})" if node.agent else ""
        reason = node.error.message if node.error else (node.stop_reason or node.status.value)
        lines.append(f"- `{node.task_id}`{role} [{node.status.value}]: {reason}")
    return "\n".join(lines)


def _aggregate_with_nodes(
    request_id: str,
    user_request: str,
    ordered_specs: list[TaskSpec],
    results: dict[str, str],
    nodes: dict[str, NodeResult],
) -> AggregatedResult:
    """唯一聚合器：同时产出给用户看的正文和机器可判定的 AggregatedResult。"""
    succeeded: list[NodeResult] = []
    failed: list[NodeResult] = []
    seen_ids: set[str] = set()

    for spec in ordered_specs:
        if spec.id in seen_ids:
            continue
        seen_ids.add(spec.id)
        node = nodes.get(spec.id)
        if node is None:
            continue
        if node.is_success:
            succeeded.append(node)
        else:
            failed.append(node)

    for tid, node in nodes.items():
        if tid not in seen_ids:
            seen_ids.add(tid)
            if node.is_success:
                succeeded.append(node)
            else:
                failed.append(node)

    has_write_or_test_role = any(
        (n.agent in _WRITE_CAPABLE_ROLES) for n in nodes.values()
    )
    mod_requested = is_modification_request(user_request)

    if len(succeeded) == 1 and not failed:
        prose = succeeded[0].text
    else:
        parts = []
        for node in succeeded:
            label = node.agent or node.task_id
            parts.append(f"**[{label}]**\n{node.text}")
        prose = "\n\n---\n\n".join(parts)

    if failed:
        failure_block = _format_failure_section(failed)
        summary = f"{prose}\n\n---\n\n{failure_block}" if prose.strip() else failure_block

        has_infra_failure = any(
            (n.error and n.error.code in {"timeout", "ConnectionError", "infra_error"})
            for n in failed
        )
        verification: VerificationState
        if has_infra_failure and (has_write_or_test_role or mod_requested):
            verification = "infra_error"
        elif has_write_or_test_role or mod_requested:
            verification = "unverified"
        else:
            verification = "not_required"

        first_err = next((n.error for n in failed if n.error is not None), None) or TaskError(
            "task_failed", "存在未完成的子任务"
        )
        failed_desc = "；".join(
            f"{n.task_id}({n.agent or '-'}): {n.error.message if n.error else n.status.value}"
            for n in failed
        )
        top_error = TaskError(
            code=first_err.code,
            message=f"未完成节点：{failed_desc}",
            retryable=first_err.retryable,
        )
        overall: OverallStatus = "partial" if succeeded else "failed"
        return AggregatedResult(
            request_id=request_id,
            overall_status=overall,
            verification=verification,
            summary=summary,
            nodes=dict(nodes),
            approval="not_required",
            error=top_error,
        )

    if mod_requested and not has_write_or_test_role:
        err = TaskError("no_writer_scheduled", "修改请求未安排具备代码修改能力的执行角色")
        notice = f"{prose}\n\n---\n\n**[未完成修改]** {err.message}" if prose.strip() else err.message
        return AggregatedResult(
            request_id=request_id,
            overall_status="failed",
            verification="unverified",
            summary=notice,
            nodes=dict(nodes),
            approval="not_required",
            error=err,
        )

    if has_write_or_test_role:
        return AggregatedResult(
            request_id=request_id,
            overall_status="partial",
            verification="unverified",
            summary=prose,
            nodes=dict(nodes),
            approval="not_required",
            error=TaskError("unverified", "尚未执行独立仓库测试裁决"),
        )

    return AggregatedResult(
        request_id=request_id,
        overall_status="completed",
        verification="not_required",
        summary=prose,
        nodes=dict(nodes),
        approval="not_required",
        error=None,
    )


class CoordinatorAgent:
    """主协调 Agent：接收用户请求，规划任务，分发执行，聚合结果。"""

    def __init__(
        self,
        *,
        allow_replan: bool | None = None,
        max_replans: int | None = None,
        budget: Budget | None = None,
    ):
        self.allow_replan = settings.allow_replan if allow_replan is None else allow_replan
        self.max_replans = settings.max_replans if max_replans is None else max_replans
        self._explicit_budget = budget

    def _resolve_budget(self, override: Budget | None = None) -> Budget | None:
        if override is not None:
            return override
        if self._explicit_budget is not None:
            return self._explicit_budget
        existing = current_budget.get()
        if existing is not None:
            return existing
        if settings.request_max_tokens > 0 or settings.request_max_tasks > 0:
            return Budget(
                max_tokens=settings.request_max_tokens or 10**9,
                max_tasks=settings.request_max_tasks or 10**6,
            )
        return None

    async def _execute_core(
        self,
        user_request: str,
        session_id: str | None = None,
        *,
        span_name: str = "ask_request",
        entry: str = "ask",
        user_id: str = "",
        source: str = "web",
        stream_emit: Callable[[str], None] | None = None,
        event_emit: Callable[[str, dict[str, Any]], None] | None = None,
        precreated_turn: TurnHandle | None = None,
        budget: Budget | None = None,
    ) -> AskResult:
        guard = get_guardrails()
        req_budget = self._resolve_budget(budget)
        streamed_chunks: list[str] = []
        use_db = _use_db_persistence()
        conv_store = get_conversation_store() if use_db else None
        turn: TurnHandle | None = precreated_turn

        def emit_chunk(chunk_str: str) -> None:
            safe_chunk = guard.filter_output(chunk_str)
            if stream_emit is not None:
                streamed_chunks.append(safe_chunk)
                stream_emit(safe_chunk)
                if conv_store is not None and turn is not None and precreated_turn is None:
                    conv_store.update_partial_nowait(turn, "".join(streamed_chunks))
            if event_emit is not None and safe_chunk:
                event_emit("text.delta", {"text": safe_chunk})

        with (
            tracer.start_as_current_span(span_name, attributes={"session_id": session_id or ""}),
            scoped_context(session_id=session_id or "") as request_id,
            bind_budget(req_budget),
        ):
            log = logger.bind(request_id=request_id)
            if session_id:
                log = log.bind(session_id=session_id)
            log.info("coordinator_start", request=user_request[:80], stream=stream_emit is not None)
            guard.scan_user_input(user_request, session_id=session_id)

            history: list[Message] | None = None
            recorder: RunRecorder = NOOP_RECORDER

            if use_db and conv_store is not None:
                if session_id is not None:
                    history = await conv_store.load_history(
                        session_id,
                        max_turns=settings.persist_history_turns,
                        mode=settings.persist_history_mode,
                        max_chars=settings.persist_history_max_chars,
                    )
                    if turn is None:
                        turn = await conv_store.try_begin_turn(
                            session_id,
                            user_request,
                            user_id=user_id,
                            source=source,
                            entry=entry,
                            trace_id=current_trace_id(),
                        )
                if turn is not None:
                    recorder = RunRecorder(
                        turn.run_id,
                        get_writer(),
                        started_at=turn.started_at,
                        max_field_chars=settings.persist_max_field_chars,
                    )
            elif session_id is not None:
                history = await _store.load_messages(session_id, max_turns=10)
                await _store.append_message(session_id, "user", user_request)

            usages: list[Usage] = []
            metrics_parts: list[SessionMetrics] = []

            try:
                with bind_recorder(recorder):
                    try:
                        async with recorder.step(
                            StepKind.PLAN,
                            "make_plan",
                            input={"question": user_request},
                        ) as plan_step:
                            tasks, direct_reply, plan_usage, plan_metrics = await make_plan(
                                user_request, session_id=session_id, history=history,
                            )
                            plan_payload = (
                                {"direct_reply": direct_reply}
                                if direct_reply is not None
                                else {
                                    "tasks": [
                                        {
                                            "id": t.id,
                                            "agent": t.agent,
                                            "input": t.input,
                                            "depends_on": t.depends_on,
                                        }
                                        for t in tasks
                                    ]
                                }
                            )
                            plan_step.finish(output=plan_payload, usage=plan_usage)
                            recorder.set_plan(plan_payload)
                        usages.append(plan_usage)
                        metrics_parts.append(plan_metrics)
                    except BudgetExceeded as exc:
                        err = TaskError("budget_exhausted", f"规划阶段预算耗尽：{exc}")
                        msg = guard.filter_output(f"**[未完成]** {err.message}")
                        emit_chunk(msg)
                        outcome = AggregatedResult(
                            request_id=request_id,
                            overall_status="failed",
                            verification="unverified" if is_modification_request(user_request) else "not_required",
                            summary=msg,
                            nodes={},
                            error=err,
                        )
                        _sync_monitor_outcome(outcome.overall_status)
                        await recorder.finish_run(RunStatus.FAILED, error=err.message)
                        if use_db and conv_store is not None:
                            if precreated_turn is None:
                                await conv_store.finish_turn(
                                    turn,
                                    text=msg,
                                    finish_reason=FinishReason.ERROR,
                                    usage=Usage(),
                                    error=err.message,
                                )
                        elif session_id is not None:
                            await _store.append_message(session_id, "assistant", msg)
                        return AskResult(
                            text=msg,
                            input_tokens=0,
                            output_tokens=0,
                            metrics=merge_metrics(session_id or "anonymous", user_request, metrics_parts),
                            request_id=request_id,
                            outcome=outcome,
                            run_id=turn.run_id if turn else None,
                            message_id=turn.assistant_message_id if turn else None,
                        )

                    if direct_reply is not None:
                        log.info("coordinator_direct_reply", reply_chars=len(direct_reply))
                        filtered_reply = guard.filter_output(direct_reply)
                        if not filtered_reply.strip():
                            err = TaskError("empty", "模型返回空响应")
                            outcome = AggregatedResult(
                                request_id=request_id,
                                overall_status="failed",
                                verification="not_required",
                                summary="",
                                nodes={},
                                error=err,
                            )
                        elif is_modification_request(user_request) and re.search(
                            r"([a-zA-Z0-9_/.-]+\.py|仓库|文件)", user_request
                        ):
                            err = TaskError("no_modification", "修改请求仅返回了只读文本答复，未生成任何代码变更")
                            outcome = AggregatedResult(
                                request_id=request_id,
                                overall_status="failed",
                                verification="unverified",
                                summary=f"{filtered_reply}\n\n---\n\n**[未完成修改]** {err.message}",
                                nodes={},
                                error=err,
                            )
                            filtered_reply = outcome.summary
                        else:
                            outcome = AggregatedResult(
                                request_id=request_id,
                                overall_status="completed",
                                verification="not_required",
                                summary=filtered_reply,
                                nodes={},
                                error=None,
                            )
                        if filtered_reply:
                            emit_chunk(filtered_reply)
                        text = filtered_reply
                    elif not tasks:
                        log.warning("coordinator_empty_plan")
                        text = "无法理解请求，请提供更多信息。"
                        emit_chunk(text)
                        outcome = AggregatedResult(
                            request_id=request_id,
                            overall_status="failed",
                            verification="not_required",
                            summary=text,
                            nodes={},
                            error=TaskError("empty_plan", text),
                        )
                    else:
                        log.info(
                            "coordinator_plan",
                            task_count=len(tasks),
                            agents=[t.agent for t in tasks],
                            task_ids=[t.id for t in tasks],
                        )
                        if event_emit is not None:
                            event_emit(
                                "plan_ready",
                                {
                                    "tasks": [
                                        {"id": t.id, "agent": t.agent, "depends_on": t.depends_on}
                                        for t in tasks
                                    ]
                                },
                            )

                        delivered: list[TaskSpec] = []
                        node_results: dict[str, NodeResult] = {}

                        def on_task_done(spec: TaskSpec, chunk_text: str):
                            delivered.append(spec)
                            if event_emit is not None:
                                event_emit("task_done", {"task_id": spec.id, "agent": spec.agent})
                            if (stream_emit is not None or event_emit is not None) and not is_missing_context(chunk_text):
                                emit_chunk(f"**[{spec.agent}]**\n{chunk_text}\n\n---\n\n")

                        results, dispatch_usage, dispatch_metrics = await dispatch(
                            tasks,
                            session_id=session_id,
                            user_request=user_request,
                            allow_replan=self.allow_replan,
                            max_replans=self.max_replans,
                            on_task_done=on_task_done
                            if (self.allow_replan or stream_emit is not None or event_emit is not None)
                            else None,
                            node_results=node_results,
                            budget=req_budget,
                        )
                        usages.append(dispatch_usage)
                        metrics_parts.extend(dispatch_metrics)

                        changed = results.keys() - {t.id for t in tasks}
                        ordered_specs = delivered if changed else tasks
                        outcome = _aggregate_with_nodes(
                            request_id=request_id,
                            user_request=user_request,
                            ordered_specs=ordered_specs,
                            results=results,
                            nodes=node_results,
                        )
                        text = guard.filter_output(outcome.summary)
                        outcome.summary = text

                        if stream_emit is not None or event_emit is not None:
                            failed_nodes = [n for n in node_results.values() if not n.is_success]
                            if failed_nodes:
                                emit_chunk(guard.filter_output(_format_failure_section(failed_nodes) + "\n"))
                            if stream_emit is not None:
                                text = "".join(streamed_chunks)

                    _sync_monitor_outcome(outcome.overall_status)
                    total = _sum_usage(usages)

                    is_empty_err = not text.strip()
                    run_status = RunStatus.FAILED if is_empty_err else RunStatus.COMPLETED
                    fin_reason = FinishReason.ERROR if is_empty_err else FinishReason.STOP
                    err_text = outcome.error.message if (is_empty_err and outcome.error) else None

                    await recorder.finish_run(run_status, error=err_text)
                    if use_db and conv_store is not None:
                        if precreated_turn is None:
                            await conv_store.finish_turn(
                                turn,
                                text=text,
                                finish_reason=fin_reason,
                                usage=total,
                                error=err_text,
                            )
                    elif session_id is not None:
                        await _store.append_message(session_id, "assistant", text)

                    return AskResult(
                        text=text,
                        input_tokens=total.input_tokens,
                        output_tokens=total.output_tokens,
                        metrics=merge_metrics(session_id or "anonymous", user_request, metrics_parts),
                        request_id=request_id,
                        outcome=outcome,
                        run_id=turn.run_id if turn else None,
                        message_id=turn.assistant_message_id if turn else None,
                    )
            except asyncio.CancelledError:
                partial_text = "".join(streamed_chunks)
                await recorder.finish_run(RunStatus.CANCELLED, error="cancelled")
                if use_db and conv_store is not None and precreated_turn is None:
                    await conv_store.finish_turn(
                        turn,
                        text=partial_text,
                        finish_reason=FinishReason.CANCEL,
                        usage=_sum_usage(usages),
                        error="cancelled",
                    )
                raise
            except Exception as exc:
                err_str = f"{type(exc).__name__}: {exc}"
                partial_text = "".join(streamed_chunks)
                await recorder.finish_run(RunStatus.FAILED, error=err_str)
                if use_db and conv_store is not None and precreated_turn is None:
                    await conv_store.finish_turn(
                        turn,
                        text=partial_text,
                        finish_reason=FinishReason.ERROR,
                        usage=_sum_usage(usages),
                        error=err_str,
                    )
                raise

    async def run(
        self,
        user_request: str,
        session_id: str | None = None,
        *,
        user_id: str = "",
        source: str = "web",
        budget: Budget | None = None,
    ) -> AskResult:
        return await self._execute_core(
            user_request,
            session_id=session_id,
            span_name="ask_request",
            entry="ask",
            user_id=user_id,
            source=source,
            stream_emit=None,
            budget=budget,
        )

    async def ask_stream(
        self,
        user_request: str,
        session_id: str | None = None,
        *,
        user_id: str = "",
        source: str = "web",
        budget: Budget | None = None,
    ) -> AsyncGenerator[str, None]:
        """
        流式版本的 run()：与 run() 共用同一个 _execute_core 与 _aggregate_with_nodes。
        结束时将完整 AskResult 存入 last_stream_result，供 SSE 端点发出唯一一次 run.result。
        """
        last_stream_result.set(None)
        queue: Queue[str | None] = Queue()

        def emit(safe_chunk: str) -> None:
            queue.put_nowait(safe_chunk)

        async def run_loop() -> AskResult:
            try:
                res = await self._execute_core(
                    user_request,
                    session_id=session_id,
                    span_name="ask_stream_request",
                    entry="stream",
                    user_id=user_id,
                    source=source,
                    stream_emit=emit,
                    budget=budget,
                )
                return res
            finally:
                queue.put_nowait(None)

        loop_task = asyncio.create_task(run_loop())

        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                yield chunk

            final_res = await loop_task
            last_stream_result.set(final_res)
        finally:
            if not loop_task.done():
                loop_task.cancel()
                await asyncio.gather(loop_task, return_exceptions=True)


def _aggregate(tasks, results: dict[str, str]) -> str:
    """兼容旧辅助调用：把多个子任务结果拼合成完整回复。"""
    if len(results) == 1:
        return next(iter(results.values()))

    parts = []
    for task in tasks:
        if task.id in results:
            parts.append(f"**[{task.agent}]**\n{results[task.id]}")

    return "\n\n---\n\n".join(parts)
