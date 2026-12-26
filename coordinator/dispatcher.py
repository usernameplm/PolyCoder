# coordinator/dispatcher.py
"""
任务分发器：根据任务计划，按拓扑顺序执行子任务（并行/串行）。
"""
import asyncio
import time
from collections import defaultdict, deque
from typing import Callable
from contextvars import ContextVar
from .context_compactor import compact_context
from .planner import TaskSpec
from .replan import _merge_patch, _replan_subgraph, affected_subgraph
from core.config import settings
from pc_monitor import meter, probes
from core.metrics import SessionMetrics, classify_failure, is_missing_context
from observability.logging import logger
from observability.metrics import context_compaction_total, context_compaction_saved_chars_total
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
    """
    返回"agent名称 → SubAgent实例"的映射。
    ★ 替换点：添加新子 Agent 时在这里注册。
    """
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
    specs: dict[str, TaskSpec], results: dict[str, str], errors: dict[str, str],
) -> tuple[dict[str, int], dict[str, list[str]], deque[str]]:
    """首次规划或补丁生效后建队。已结算的依赖不会再发出解锁事件。"""
    in_degree: dict[str, int] = {}
    dependents: dict[str, list[str]] = defaultdict(list)
    for task in specs.values():
        if task.id in results or task.id in errors:
            continue
        pending = [d for d in task.depends_on if d not in results and d not in errors]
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
) -> tuple[dict[str, str], Usage, list[SessionMetrics]]:
    """
    按拓扑顺序执行所有任务，返回
    ({task_id: 结果文字} 的映射, 全部子任务汇总用量, 子任务和调度阶段的指标列表)。

    算法（拓扑排序 + 波次并行）：
    1. 找出所有没有依赖的任务（入度为 0）→ 波次 1
    2. 并行执行当前波次
    3. 可选：在波次末修正规划，复用已完成结果。每次尝试都消耗请求级预算。
    4. 更新依赖计数，找出新解锁的任务 → 波次 2
    5. 重复直到所有任务完成
    """
    log = logger.bind(session_id=session_id) if session_id else logger
    if not tasks:
        return {}, Usage(), []

    log.info("dispatch_start", task_count=len(tasks))

    # 建立索引
    spec_by_id = {t.id: t for t in tasks}
    registered = dict.fromkeys(spec_by_id, time.monotonic())
    scope = desktop_scope.get()
    if scope is not None:
        scope.plan(spec_by_id)
    results: dict[str, str] = {}
    errors: dict[str, str] = {}
    network_failures: set[str] = set()
    planning_skips: set[str] = set()
    final_failures: dict[str, str] = {}
    replan_enabled = allow_replan and max_replans > 0
    replans_used = 0
    used_ids = set(spec_by_id)
    usages: list[Usage] = []
    metrics_parts: list[SessionMetrics] = []
    dispatch_metrics = SessionMetrics(session_id or "anonymous", "任务调度")

    def record_skip(tid: str, reason: str) -> None:
        # 只传调度器生成的原因，不拿上游异常文本猜分类。网络故障导致的级联跳过不是规划缺陷。
        errors[tid] = reason
        cause = "network" if tid in network_failures else ("unresolved" if stalled else "blocked")
        probes.event("dependency", outcome=cause)
        if scope is not None:
            scope.failed(tid, "skipped")
        category = None if tid in network_failures else classify_failure(error=reason)
        if category:
            dispatch_metrics.dispatch_failures.append(category)
            planning_skips.add(tid)
        log.warning("dispatch_task_skipped", task_id=tid, reason=reason, failure_category=category)

    def notify(spec: TaskSpec, text: str) -> None:
        # SSE 无法撤回，只有可能被替换的答复需要暂缓；正常任务仍完成即推送。
        if on_task_done and not (replan_enabled and is_missing_context(text)):
            on_task_done(spec, text)

    in_degree, dependents, ready = _build_schedule(spec_by_id, results, errors)
    while True:
        # 取出当前所有就绪任务（这一批并行执行）
        wave = list(ready)
        ready.clear()
        stalled = not wave
        if stalled:
            # 缺失依赖或环会让节点永远进不了 ready，作为最后一批阻断任务处理。
            wave = [tid for tid in spec_by_id if tid not in results and tid not in errors]
            if not wave:
                break

        # 分类：可执行 vs 被阻断（前置任务失败）
        runnable = []
        for tid in wave:
            if stalled:
                record_skip(tid, "前置任务不存在或存在循环依赖")
                continue
            spec = spec_by_id[tid]
            failed_dep = next(
                (dep for dep in spec.depends_on if dep in errors),
                None,
            )
            if failed_dep:
                if failed_dep in network_failures:
                    network_failures.add(tid)
                record_skip(tid, f"前置任务 '{failed_dep}' 失败，跳过本任务")
            else:
                runnable.append(spec)

        # 并行执行这一波次的所有任务
        if runnable:
            coros = [_run_one(spec, results, log, notify, session_id) for spec in runnable]
            now = time.monotonic()
            for item in runnable:
                probes.event("wait", name=item.agent, seconds=now - registered[item.id])
            with probes.step("wave", size=len(runnable)):
                done = await asyncio.gather(*coros, return_exceptions=True)

            for spec, outcome in zip(runnable, done):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                if isinstance(outcome, Exception):
                    errors[spec.id] = str(outcome)
                    if scope is not None:
                        scope.failed(spec.id, "failed")
                    if isinstance(outcome, (TimeoutError, ConnectionError)):
                        network_failures.add(spec.id)
                    log.error("dispatch_task_error", task_id=spec.id, agent=spec.agent, error=str(outcome))
                else:
                    text, usage, metrics = outcome
                    results[spec.id] = text
                    usages.append(usage)
                    if metrics is not None:
                        metrics_parts.append(metrics)

        bad = _detect_planning_failures(wave, results, planning_skips) if replan_enabled else []
        if bad:
            for tid in bad:
                if tid in results:
                    errors[tid] = results.pop(tid)  # 缺上下文的回复不能作为可复用产出
            affected = affected_subgraph(bad, dependents)
            if replans_used < max_replans:
                report = meter.current.get()
                if report is not None:
                    report.attempts += 1
                replans_used += 1  # 空计划、非法补丁和请求异常同样消耗一次机会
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
                    # 模型有时会把原计划的成功步骤一并抄回，只复用它的产出。
                    patch = [t for t in patch if t.id not in results or t != spec_by_id[t.id]]
                    updated = _merge_patch(patch, spec_by_id, bad, affected, errors, used_ids)
                    if any(_get_agent(t.agent) is None for t in patch):
                        raise ValueError("补丁引用了未注册的子 Agent")
                except Exception as exc:
                    log.warning("dispatch_replan_failed", failed=bad, attempt=replans_used,
                                error_type=type(exc).__name__, reason=str(exc)[:200])
                else:
                    spec_by_id = updated
                    for new_id in updated.keys() - used_ids:
                        registered[new_id] = time.monotonic()
                    if report is not None:
                        report.merged += 1
                    if scope is not None:
                        scope.plan(spec_by_id)
                    used_ids.update(updated)
                    for tid in bad:
                        errors.pop(tid)
                    in_degree, dependents, ready = _build_schedule(spec_by_id, results, errors)
                    log.warning("dispatch_replanned", failed=bad, patch_size=len(patch), attempt=replans_used)
                    continue  # 旧波次已在建队时结算，不能再减一次入度
            else:
                log.warning("dispatch_replan_exhausted", failed=bad, attempts=replans_used)

            # 兜底：只向用户报告最终失败，不能让下游消费诊断文本或为同一阻断重复规划。
            for tid in bad:
                final_failures[tid] = f"任务 {tid} 未完成：{errors[tid]}"
                if on_task_done:
                    on_task_done(spec_by_id[tid], final_failures[tid])
            for tid in affected - set(bad):
                record_skip(tid, "前置任务未能修复，跳过本任务")

        # 更新依赖计数，解锁下一波次
        for tid in wave:
            for child_id in dependents[tid]:
                if child_id in results or child_id in errors:
                    continue
                in_degree[child_id] -= 1
                if in_degree[child_id] == 0:
                    ready.append(child_id)

    if dispatch_metrics.dispatch_failures:
        dispatch_metrics.mark_end()
        meter.part(dispatch_metrics, "dispatcher")
        metrics_parts.append(dispatch_metrics)

    if errors or final_failures or any(not v.strip() or is_missing_context(v) for v in results.values()):
        meter.partial()
    return results | final_failures, _sum_usage(usages), metrics_parts


async def _prepare_context(
    spec: TaskSpec, raw_context: dict[str, str], log,
) -> tuple[dict[str, str], list[BaseTool] | None]:
    """只压缩当前任务的依赖副本，其他下游任务仍从完整产出独立分配预算。"""
    if not settings.context_compaction_enabled or not raw_context:
        return raw_context, None

    if sum(map(len, raw_context.values())) > settings.context_budget_chars:
        # 相关性计算可能加载并运行 embedding 模型，不能阻塞同一波次的其他任务。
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
) -> tuple[str, Usage, SessionMetrics | None]:
    """执行单个任务，把前置任务的结果注入 context。"""
    if log is None:
        log = logger
    agent = _get_agent(spec.agent)
    if agent is None:
        raise ValueError(f"未知子 Agent：'{spec.agent}'。已注册：{list(_get_sub_agents().keys())}")

    raw_context = {dep: prior_results[dep] for dep in spec.depends_on if dep in prior_results}
    context, extra_tools = await _prepare_context(spec, raw_context, log)

    # depends_on / context_keys：排查"调度依赖是否正确、前置结果有没有注入"用——
    # 前者看规划的依赖边，后者看实际拿到的结果键（两者应一致，不一致说明前置任务失败被跳过）
    log.info("dispatch_task_start", agent=spec.agent, task_id=spec.id,
             depends_on=spec.depends_on, context_keys=list(context.keys()))
    scope = desktop_scope.get()
    if scope is not None:
        scope.start(spec, agent)
    text, usage, metrics = await meter.measure_agent(spec.agent, agent.run(
        task=spec.input, context=context or None, extra_tools=extra_tools, session_id=session_id,
    ))
    if scope is not None:
        scope.end(spec, agent, text)
    log.info("dispatch_task_done", agent=spec.agent, task_id=spec.id, result_chars=len(text))
    if on_task_done:
        # 在这里调用（_run_one 完成的时刻），而不是等 dispatch() 里整个波次的
        # asyncio.gather 都结束——这样 ask_stream() 才能做到"哪个子任务先跑完就先推送"。
        on_task_done(spec, text)
    return text, usage, metrics