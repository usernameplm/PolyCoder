# coordinator/dispatcher.py
"""
任务分发器：根据任务计划，按拓扑顺序执行子任务（并行/串行），
并为最终计划中的每个节点记录结构化 NodeResult（18.1.2）与请求预算控制（18.2.11）。
"""
import asyncio
import time
from collections import defaultdict, deque
from typing import Callable
from contextvars import ContextVar
from .budget import Budget, BudgetExceeded, current_budget
from .context_compactor import compact_context
from .planner import TaskSpec
from .replan import _merge_patch, _replan_subgraph, affected_subgraph
from .results import NodeResult, TaskError, TaskStatus
from core.config import settings
from core.tracing import get_request_id, scoped_context
from pc_monitor import meter, probes
from core.metrics import SessionMetrics, classify_failure, is_missing_context
from observability.logging import logger
from observability.metrics import context_compaction_total, context_compaction_saved_chars_total
from persistence.run_recorder import StepKind, current_recorder
from providers.types import Usage
from tools.base import BaseTool
from tools.builtin.prior_output import GetPriorOutputTool


def _sum_usage(usages: list[Usage]) -> Usage:
    """把多个子 Agent 调用的用量加总成一个 Usage。"""
    total = Usage()
    for u in usages:
        total = Usage(
            input_tokens=total.input_tokens + u.input_tokens,
            output_tokens=total.output_tokens + u.output_tokens,
            cache_read_tokens=total.cache_read_tokens + u.cache_read_tokens,
            cache_write_tokens=total.cache_write_tokens + u.cache_write_tokens,
        )
    return total


def _get_sub_agents() -> dict:
    from sub_agents.code_writer import CodeWriterAgent
    from sub_agents.code_reviewer import CodeReviewerAgent
    from sub_agents.debugger import DebuggerAgent
    from sub_agents.test_writer import TestWriterAgent
    from sub_agents.knowledge_agent import KnowledgeAgent
    return {
        "code_writer":     CodeWriterAgent(),
        "code_reviewer":   CodeReviewerAgent(),
        "debugger":        DebuggerAgent(),
        "test_writer":     TestWriterAgent(),
        "knowledge_agent": KnowledgeAgent(),
    }


_agents = None

desktop_scope = ContextVar("desktop_scope", default=None)


def _get_agent(name: str):
    scope = desktop_scope.get()
    if scope is not None:
        return scope.agent(name)
    global _agents
    if _agents is None:
        _agents = _get_sub_agents()
    return _agents.get(name)


def _build_schedule(
    specs: dict[str, TaskSpec],
    settled: set[str],
) -> tuple[dict[str, int], dict[str, list[str]], deque[str]]:
    """首次规划或补丁生效后建队。已结算的依赖不会再发出解锁事件。"""
    in_degree: dict[str, int] = {}
    dependents: dict[str, list[str]] = defaultdict(list)
    for task in specs.values():
        if task.id in settled:
            continue
        pending = [d for d in task.depends_on if d not in settled]
        in_degree[task.id] = len(pending)
        for dep in pending:
            dependents[dep].append(task.id)
    return in_degree, dependents, deque(tid for tid, degree in in_degree.items() if degree == 0)


def _detect_planning_failures(
    wave: list[str], results: dict[str, str], planning_skips: set[str],
) -> list[str]:
    """只信任调度器确认的依赖阻断和子 Agent 的缺上下文协议，不对每一波调用 LLM。"""
    return [tid for tid in wave if tid in planning_skips or is_missing_context(results.get(tid, ""))]


@probes.watch("dispatch")
async def dispatch(
    tasks: list[TaskSpec],
    session_id: str | None = None,
    on_task_done: Callable[[TaskSpec, str], None] | None = None,
    allow_replan: bool = False,
    max_replans: int = 1,
    user_request: str | None = None,
    *,
    node_results: dict[str, NodeResult] | None = None,
    budget: Budget | None = None,
) -> tuple[dict[str, str], Usage, list[SessionMetrics]]:
    log = logger
    if session_id:
        log = log.bind(session_id=session_id)
    if rid := get_request_id():
        log = log.bind(request_id=rid)
    if not tasks:
        return {}, Usage(), []

    active_budget = budget if budget is not None else current_budget.get()
    log.info("dispatch_start", task_count=len(tasks))

    spec_by_id = {t.id: t for t in tasks}
    plan_version = 1
    registered = dict.fromkeys(spec_by_id, time.monotonic())
    scope = desktop_scope.get()
    if scope is not None:
        scope.plan(spec_by_id)

    results: dict[str, str] = {}
    errors: dict[str, str] = {}
    # 不可作为下游有效输入的节点（含异常、阻塞、[MISSING_CONTEXT]、截断/空响应）
    unusable_deps: dict[str, str] = {}
    nodes_map: dict[str, NodeResult] = {}
    network_failures: set[str] = set()
    planning_skips: set[str] = set()
    final_failures: dict[str, str] = {}

    replan_enabled = allow_replan and max_replans > 0
    replans_used = 0
    used_ids = set(spec_by_id)
    usages: list[Usage] = []
    metrics_parts: list[SessionMetrics] = []
    dispatch_metrics = SessionMetrics(session_id or "anonymous", "任务调度")

    def settled_ids() -> set[str]:
        return set(results) | set(errors) | set(unusable_deps)

    def record_skip(
        tid: str,
        reason: str,
        *,
        status: TaskStatus = TaskStatus.BLOCKED,
        code: str = "dependency_blocked",
    ) -> None:
        errors[tid] = reason
        unusable_deps[tid] = reason
        agent_name = spec_by_id[tid].agent if tid in spec_by_id else ""
        nodes_map[tid] = NodeResult(
            task_id=tid,
            agent=agent_name,
            plan_version=plan_version,
            status=status,
            stop_reason=status.value,
            error=TaskError(code=code, message=reason, retryable=False),
        )
        cause = "network" if tid in network_failures else ("unresolved" if stalled else "blocked")
        probes.event("dependency", outcome=cause)
        if scope is not None:
            scope.failed(tid, "skipped")
        category = None if (tid in network_failures or status == TaskStatus.SKIPPED) else classify_failure(error=reason)
        if category:
            dispatch_metrics.dispatch_failures.append(category)
            planning_skips.add(tid)
        current_recorder().record_skipped(
            StepKind.SUB_AGENT,
            agent_name or tid,
            task_id=tid,
            reason=reason,
        )
        log.warning("dispatch_task_skipped", task_id=tid, reason=reason, failure_category=category)

    def notify(spec: TaskSpec, text: str) -> None:
        if on_task_done and not (replan_enabled and is_missing_context(text)):
            on_task_done(spec, text)

    in_degree, dependents, ready = _build_schedule(spec_by_id, settled_ids())
    while True:
        wave = list(ready)
        ready.clear()
        stalled = not wave
        if stalled:
            done_set = settled_ids()
            wave = [tid for tid in spec_by_id if tid not in done_set]
            if not wave:
                break

        runnable: list[TaskSpec] = []
        for tid in wave:
            if stalled:
                record_skip(tid, "前置任务不存在或存在循环依赖")
                continue
            spec = spec_by_id[tid]
            failed_dep = next(
                (dep for dep in spec.depends_on if dep in errors or dep in unusable_deps),
                None,
            )
            if failed_dep:
                if failed_dep in network_failures:
                    network_failures.add(tid)
                record_skip(tid, f"前置任务 '{failed_dep}' 失败，跳过本任务")
                continue
            if active_budget is not None:
                try:
                    active_budget.start_task()
                except BudgetExceeded as exc:
                    record_skip(
                        tid,
                        f"执行预算耗尽：{exc}",
                        status=TaskStatus.SKIPPED,
                        code="budget_exhausted",
                    )
                    continue
            runnable.append(spec)

        if runnable:
            coros = [
                _run_one(spec, results, log, notify, session_id, plan_version=plan_version)
                for spec in runnable
            ]
            now = time.monotonic()
            for item in runnable:
                probes.event("wait", name=item.agent, seconds=now - registered[item.id])
            with probes.step("wave", size=len(runnable)):
                done = await asyncio.gather(*coros, return_exceptions=True)

            for spec, outcome in zip(runnable, done):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                if isinstance(outcome, Exception):
                    reason = str(outcome)
                    errors[spec.id] = reason
                    unusable_deps[spec.id] = reason
                    if scope is not None:
                        scope.failed(spec.id, "failed")
                    is_timeout = isinstance(outcome, TimeoutError)
                    is_conn = isinstance(outcome, ConnectionError)
                    is_budget = isinstance(outcome, BudgetExceeded)
                    if is_timeout or is_conn:
                        network_failures.add(spec.id)
                    err_code = (
                        "timeout"
                        if is_timeout
                        else ("budget_exhausted" if is_budget else type(outcome).__name__)
                    )
                    nodes_map[spec.id] = NodeResult(
                        task_id=spec.id,
                        agent=spec.agent,
                        plan_version=plan_version,
                        status=TaskStatus.FAILED,
                        stop_reason=err_code,
                        error=TaskError(
                            code=err_code,
                            message=reason,
                            retryable=is_timeout or is_conn,
                        ),
                    )
                    log.error("dispatch_task_error", task_id=spec.id, agent=spec.agent, error=reason)
                else:
                    text, usage, metrics = outcome
                    usages.append(usage)
                    if metrics is not None:
                        metrics_parts.append(metrics)

                    loop_stop = (
                        metrics.loop_stop_reason
                        if metrics is not None
                        else ("empty" if not text.strip() else "completed")
                    )
                    artifacts = list(metrics.artifact_refs) if metrics is not None else []

                    if is_missing_context(text):
                        results[spec.id] = text
                        unusable_deps[spec.id] = text
                        nodes_map[spec.id] = NodeResult(
                            task_id=spec.id,
                            agent=spec.agent,
                            plan_version=plan_version,
                            status=TaskStatus.FAILED,
                            text=text,
                            stop_reason="missing_context",
                            error=TaskError("missing_context", text[:200]),
                            artifact_refs=artifacts,
                        )
                    elif loop_stop != "completed":
                        results[spec.id] = text
                        unusable_deps[spec.id] = f"节点未正常完成：{loop_stop}"
                        nodes_map[spec.id] = NodeResult(
                            task_id=spec.id,
                            agent=spec.agent,
                            plan_version=plan_version,
                            status=TaskStatus.FAILED,
                            text=text,
                            stop_reason=loop_stop,
                            error=TaskError(loop_stop, f"节点 {spec.id} 未正常完成（{loop_stop}）"),
                            artifact_refs=artifacts,
                        )
                        meter.partial()
                    else:
                        results[spec.id] = text
                        nodes_map[spec.id] = NodeResult(
                            task_id=spec.id,
                            agent=spec.agent,
                            plan_version=plan_version,
                            status=TaskStatus.SUCCEEDED,
                            text=text,
                            stop_reason="completed",
                            artifact_refs=artifacts,
                        )

        bad = _detect_planning_failures(wave, results, planning_skips) if replan_enabled else []
        if bad:
            for tid in bad:
                if tid in results:
                    msg = results.pop(tid)
                    errors[tid] = msg
                    unusable_deps[tid] = msg
            affected = affected_subgraph(bad, dependents)
            if replans_used < max_replans:
                report = meter.current.get()
                if report is not None:
                    report.attempts += 1
                replans_used += 1
                try:
                    patch, _, usage, metrics = await _replan_subgraph(
                        [t for t in spec_by_id.values() if t.id in affected],
                        {tid: errors[tid] for tid in bad}, results, user_request, session_id,
                    )
                    if report is not None:
                        report.replan_tokens += usage.input_tokens + usage.output_tokens
                    usages.append(usage)
                    if metrics is not None:
                        metrics_parts.append(metrics)
                    patch = [t for t in patch if t.id not in results or t != spec_by_id[t.id]]
                    updated = _merge_patch(patch, spec_by_id, bad, affected, errors | unusable_deps, used_ids)
                    if any(_get_agent(t.agent) is None for t in patch):
                        raise ValueError("补丁引用了未注册的子 Agent")
                except Exception as exc:
                    log.warning("dispatch_replan_failed", failed=bad, attempt=replans_used,
                                error_type=type(exc).__name__, reason=str(exc)[:200])
                else:
                    spec_by_id = updated
                    plan_version += 1
                    for new_id in updated.keys() - used_ids:
                        registered[new_id] = time.monotonic()
                    if report is not None:
                        report.merged += 1
                    if scope is not None:
                        scope.plan(spec_by_id)
                    used_ids.update(updated)
                    for tid in bad:
                        errors.pop(tid, None)
                        unusable_deps.pop(tid, None)
                    in_degree, dependents, ready = _build_schedule(spec_by_id, settled_ids())
                    log.warning("dispatch_replanned", failed=bad, patch_size=len(patch), attempt=replans_used)
                    continue
            else:
                log.warning("dispatch_replan_exhausted", failed=bad, attempts=replans_used)

            for tid in bad:
                final_failures[tid] = f"任务 {tid} 未完成：{errors[tid]}"
                nodes_map[tid] = NodeResult(
                    task_id=tid,
                    agent=spec_by_id[tid].agent if tid in spec_by_id else "",
                    plan_version=plan_version,
                    status=TaskStatus.FAILED,
                    text=final_failures[tid],
                    stop_reason="replan_exhausted",
                    error=TaskError("replan_exhausted", errors[tid][:200]),
                )
                if on_task_done:
                    on_task_done(spec_by_id[tid], final_failures[tid])
            for tid in affected - set(bad):
                record_skip(tid, "前置任务未能修复，跳过本任务")

        done_now = settled_ids()
        for tid in wave:
            for child_id in dependents[tid]:
                if child_id in done_now:
                    continue
                in_degree[child_id] -= 1
                if in_degree[child_id] == 0:
                    ready.append(child_id)

    if dispatch_metrics.dispatch_failures:
        dispatch_metrics.mark_end()
        meter.part(dispatch_metrics, "dispatcher")
        metrics_parts.append(dispatch_metrics)

    if node_results is not None:
        node_results.clear()
        for tid, spec in spec_by_id.items():
            if tid in nodes_map:
                node_results[tid] = nodes_map[tid]
            else:
                node_results[tid] = NodeResult(
                    task_id=tid,
                    agent=spec.agent,
                    plan_version=plan_version,
                    status=TaskStatus.SKIPPED,
                    stop_reason="not_executed",
                    error=TaskError("not_executed", "节点未进入执行"),
                )

    if errors or unusable_deps or final_failures or any(not v.strip() or is_missing_context(v) for v in results.values()):
        meter.partial()
    return results | final_failures, _sum_usage(usages), metrics_parts


async def _prepare_context(
    spec: TaskSpec, raw_context: dict[str, str], log,
) -> tuple[dict[str, str], list[BaseTool] | None]:
    """只压缩当前任务的依赖副本，其他下游任务仍从完整产出独立分配预算。"""
    if not settings.context_compaction_enabled or not raw_context:
        return raw_context, None

    if sum(map(len, raw_context.values())) > settings.context_budget_chars:
        report = await asyncio.to_thread(compact_context, spec.input, raw_context)
        truncated = report.truncated_ids
        if truncated:
            context_compaction_total.labels(result="truncated").inc()
            context_compaction_saved_chars_total.inc(report.saved_chars)
            if (record := meter.current.get()) is not None:
                record.saved_chars += report.saved_chars
            log.info(
                "context_compacted", task_id=spec.id, truncated=truncated,
                original_chars=report.original_chars, kept_chars=report.kept_chars,
                saved_chars=report.saved_chars,
            )
            recall = GetPriorOutputTool({dep: raw_context[dep] for dep in truncated})
            return report.context, [recall]

    context_compaction_total.labels(result="passthrough").inc()
    return raw_context, None


@probes.watch("task")
async def _run_one(
    spec: TaskSpec,
    prior_results: dict[str, str],
    log=None,
    on_task_done: Callable[[TaskSpec, str], None] | None = None,
    session_id: str | None = None,
    *,
    plan_version: int = 1,
) -> tuple[str, Usage, SessionMetrics | None]:
    """执行单个任务，把前置任务的结果注入 context。"""
    if log is None:
        log = logger
    with scoped_context(session_id=session_id, task_id=spec.id, plan_version=plan_version):
        agent = _get_agent(spec.agent)
        if agent is None:
            raise ValueError(f"未知子 Agent：'{spec.agent}'。已注册：{list(_get_sub_agents().keys())}")

        raw_context = {
            dep: prior_results[dep]
            for dep in spec.depends_on
            if dep in prior_results and not is_missing_context(prior_results[dep])
        }
        context, extra_tools = await _prepare_context(spec, raw_context, log)

        log.info("dispatch_task_start", agent=spec.agent, task_id=spec.id,
                 depends_on=spec.depends_on, context_keys=list(context.keys()))
        scope = desktop_scope.get()
        if scope is not None:
            scope.start(spec, agent)
        rec = current_recorder()
        async with rec.step(
            StepKind.SUB_AGENT,
            spec.agent,
            agent_name=spec.agent,
            task_id=spec.id,
            input={
                "task": spec.input,
                "depends_on": spec.depends_on,
                "context_keys": list(context.keys()),
            },
        ) as step:
            text, usage, metrics = await meter.measure_agent(spec.agent, agent.run(
                task=spec.input, context=context or None, extra_tools=extra_tools, session_id=session_id,
            ))
            step.finish(output=text, usage=usage)
        if scope is not None:
            scope.end(spec, agent, text)
            if getattr(agent, "candidate", None) is not None and metrics is not None:
                metrics.artifact_refs.append(f"desktop_candidate:{spec.id}")
        log.info("dispatch_task_done", agent=spec.agent, task_id=spec.id, result_chars=len(text))
        if on_task_done:
            loop_stop = metrics.loop_stop_reason if metrics is not None else "completed"
            if loop_stop == "completed":
                on_task_done(spec, text)
        return text, usage, metrics
