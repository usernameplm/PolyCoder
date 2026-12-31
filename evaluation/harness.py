# evaluation/harness.py
"""
端到端评估运行器与单/多智能体（A/D）对照决策器（19.1.4–19.1.5）。

支持：
  - 多配置交替运行、多任务、多重复（默认 repeats=3）；
  - 严格将执行阶段（execute）与干净基线重放验证阶段（verify）分离，绝不采信模型自报成功；
  - 统计首次独立解决率（first_run_success_rate）、轮次均值/标准差、误报已验证次数（false_verified_count）、
    单位解决成本（cost_per_solved，含失败尝试开销）、协调与恢复开销；
  - 根据 19.1.5 规则给出默认策略结论（若 D 未能稳定改善解决率/返工或误报不为零，默认保留 A）。
"""
from __future__ import annotations

import asyncio
import json
import statistics
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from coordinator.artifacts import PatchArtifact
from evaluation.environment import RunEnvironment
from verification.guard import FrozenPatch, TestCommandGuard
from verification.verifier import ExecutorProtocol, IndependentVerifier, InvalidRun, Verdict
from workspace.manager import WorkspaceManager


@dataclass
class TaskInstance:
    task_id: str
    task_type: str
    repo_url: str = ""
    base_commit: str = ""
    problem_statement: str = ""
    fail_to_pass: list[str] = field(default_factory=list)
    pass_to_pass: list[str] = field(default_factory=list)
    test_command: str = ""
    repo_root: str = ""
    approved_paths: list[str] = field(default_factory=list)
    official_test_paths: list[str] = field(default_factory=list)


@dataclass
class RunConfig:
    name: str
    use_multi_agent: bool = False
    use_dag: bool = False
    use_replan: bool = False
    use_checkpoint: bool = False
    use_rag: bool = False
    use_internal_review: bool = True
    max_budget_tokens: int = 100_000


@dataclass
class Attempt:
    patch: PatchArtifact | None
    tokens_used: int | None
    cost: float | None
    claimed_verified: bool
    error: str = ""
    timeout: bool = False
    infra_error: bool = False
    planning_tokens: int = 0
    aggregation_tokens: int = 0
    cross_agent_messages: int = 0
    conflict_count: int = 0
    recovery_attempts: int = 0
    duplicate_tool_calls: int = 0
    duplicate_tokens: int = 0
    manual_rework: int = 0


@dataclass
class RunResult:
    config_name: str
    task_id: str
    run_index: int
    success: bool
    f2p_passed: bool = False
    p2p_passed: bool = False
    tokens_used: int | None = None
    cost: float | None = None
    claimed_verified: bool = False
    patch_id: str = ""
    report_id: str = ""
    duration_seconds: float = 0.0
    error: str = ""
    diff: str = ""
    # 异常分类统计
    timeout: bool = False
    infra_error: bool = False
    exception_type: str = ""
    # 协调与恢复开销
    planning_tokens: int = 0
    aggregation_tokens: int = 0
    cross_agent_messages: int = 0
    conflict_count: int = 0
    recovery_attempts: int = 0
    duplicate_tool_calls: int = 0
    duplicate_tokens: int = 0
    manual_rework: int = 0
    # MAST 失败标注（人工复核后填写）
    mast_category: str = ""
    mast_confirmed_by: str = ""


class EvaluationHarness:
    """只把独立验证且与交付物绑定的结果计为成功。"""

    def __init__(
        self,
        execute: Callable[[RunConfig, TaskInstance], Attempt],
        verify: Callable[[TaskInstance, PatchArtifact], Verdict],
        output_dir: str | Path = "evaluation/results/",
    ):
        self.execute = execute
        self.verify = verify
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def run(
        self,
        tasks: list[TaskInstance],
        configs: list[RunConfig],
        repeats: int = 3,
        environment: RunEnvironment | None = None,
    ) -> list[RunResult]:
        if not tasks or not configs or repeats < 1 or environment is None:
            raise ValueError("必须提供任务、配置、运行次数与环境快照")
        if any(
            t.task_type != "repo_fix"
            or not t.base_commit
            or not t.test_command
            or not t.fail_to_pass
            or not t.pass_to_pass
            for t in tasks
        ):
            raise ValueError("仓库修复样本缺少基线或独立验收清单")
        if len({t.task_id for t in tasks}) != len(tasks) or len({c.name for c in configs}) != len(configs):
            raise ValueError("任务或配置重名，会覆盖运行记录")
        environment.save(self.output_dir / "environment.json")

        results: list[RunResult] = []
        for i in range(repeats):
            for task in tasks:
                # 奇偶轮次交替执行不同配置，消除时段波动偏差
                ordered_configs = configs if i % 2 == 0 else list(reversed(configs))
                for config in ordered_configs:
                    result = self._run_one(config, task, i)
                    results.append(result)
                    self._save(result)
        return results

    def _run_one(self, config: RunConfig, task: TaskInstance, run_index: int) -> RunResult:
        start = time.monotonic()
        row = RunResult(config.name, task.task_id, run_index, success=False)
        try:
            attempt = self.execute(config, task)
            row.tokens_used, row.cost = attempt.tokens_used, attempt.cost
            row.claimed_verified = attempt.claimed_verified
            row.timeout, row.infra_error = attempt.timeout, attempt.infra_error
            row.planning_tokens = attempt.planning_tokens
            row.aggregation_tokens = attempt.aggregation_tokens
            row.cross_agent_messages = attempt.cross_agent_messages
            row.conflict_count = attempt.conflict_count
            row.recovery_attempts = attempt.recovery_attempts
            row.duplicate_tool_calls = attempt.duplicate_tool_calls
            row.duplicate_tokens = attempt.duplicate_tokens
            row.manual_rework = attempt.manual_rework

            patch = attempt.patch
            if patch:
                row.diff, row.patch_id = patch.unified_diff, patch.patch_id
            if attempt.error or row.timeout or row.infra_error:
                row.error = attempt.error or "执行未正常完成"
                return row
            if not patch or not patch.unified_diff or patch.base_commit != task.base_commit:
                row.error = "没有可在指定基线上复验的补丁"
                return row

            verdict = self.verify(task, patch)
            row.infra_error = verdict.infra_error
            report = verdict.report
            if not report:
                row.error = verdict.reason
                return row
            if (
                (report.patch_id, report.base_commit, report.content_hash)
                != (patch.patch_id, patch.base_commit, patch.content_hash)
                or report.command != task.test_command
                or set(report.fail_to_pass) != set(task.fail_to_pass)
                or set(report.pass_to_pass) != set(task.pass_to_pass)
            ):
                row.error = "复验报告与交付补丁或任务清单不匹配"
                return row
            row.report_id = report.report_id
            row.f2p_passed, row.p2p_passed = report.f2p_passed, report.p2p_passed
            row.success = verdict.acceptable
            row.error = "" if row.success else verdict.reason
        except Exception as e:
            row.timeout = isinstance(e, TimeoutError)
            row.infra_error = isinstance(e, InvalidRun)
            row.exception_type, row.error = type(e).__name__, str(e)
        finally:
            row.duration_seconds = time.monotonic() - start
        return row

    def _save(self, result: RunResult) -> None:
        path = self.output_dir / f"{result.config_name}_{result.task_id}_{result.run_index}.json"
        path.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8")

    def summarize(self, results: list[RunResult]) -> dict:
        """按配置汇总指标，所有超时和异常均纳入统计。"""
        by_config: dict[str, list[RunResult]] = {}
        for r in results:
            by_config.setdefault(r.config_name, []).append(r)

        summary = {}
        for name, rs in by_config.items():
            success_rates = [
                statistics.mean(1.0 if r.success else 0.0 for r in rs if r.run_index == i)
                for i in sorted({r.run_index for r in rs})
            ]
            tokens = [r.tokens_used for r in rs if r.tokens_used is not None]
            costs = [r.cost for r in rs if r.cost is not None]
            solved = sum(1 for r in rs if r.success)
            durations = [r.duration_seconds for r in rs]
            timeouts = sum(1 for r in rs if r.timeout)
            infra_errors = sum(1 for r in rs if r.infra_error)
            exceptions = sum(1 for r in rs if r.exception_type)
            regressions = sum(1 for r in rs if r.f2p_passed and not r.p2p_passed)
            first_runs = [1.0 if r.success else 0.0 for r in rs if r.run_index == 0]
            summary[name] = {
                "count": len(rs),
                "success_rate_mean": statistics.mean(success_rates),
                "success_rate_stdev": statistics.stdev(success_rates) if len(success_rates) > 1 else None,
                "first_run_success_rate": statistics.mean(first_runs) if first_runs else 0.0,
                "regression_count": regressions,
                "false_verified_count": sum(1 for r in rs if r.claimed_verified and not r.success),
                "manual_rework_total": sum(r.manual_rework for r in rs),
                "tokens_mean": statistics.mean(tokens) if len(tokens) == len(rs) else None,
                "cost_mean": statistics.mean(costs) if len(costs) == len(rs) else None,
                "cost_per_solved": sum(costs) / solved if solved and len(costs) == len(rs) else None,
                "missing_cost_count": len(rs) - len(costs),
                "duration_mean": statistics.mean(durations),
                "planning_tokens_mean": statistics.mean(r.planning_tokens for r in rs),
                "cross_agent_messages_mean": statistics.mean(r.cross_agent_messages for r in rs),
                "duplicate_tool_calls_total": sum(r.duplicate_tool_calls for r in rs),
                "duplicate_tokens_total": sum(r.duplicate_tokens for r in rs),
                # 异常必须纳入统计，不得剔除
                "timeout_count": timeouts,
                "infra_error_count": infra_errors,
                "exception_count": exceptions,
                "timeout_rate": timeouts / len(rs),
                "exception_rate": exceptions / len(rs),
            }
        return summary


def decide_default_strategy(
    summary: dict,
    *,
    baseline_name: str = "A",
    dag_name: str = "D",
    min_success_gain: float = 0.05,
    max_cost_per_solved_ratio: float = 2.0,
) -> dict:
    """
    19.1.5 策略门禁：判断在真实仓库任务上是否值得默认启用多 Agent DAG（D），否则保留单 Agent（A）。
    """
    if baseline_name not in summary or dag_name not in summary:
        raise ValueError(f"汇总缺少 {baseline_name} 或 {dag_name} 配置")

    a = summary[baseline_name]
    d = summary[dag_name]

    if a["false_verified_count"] > 0 or d["false_verified_count"] > 0:
        return {
            "recommended_default": baseline_name,
            "gate_passed": False,
            "reason": (
                f"误报已验证次数不为零（{baseline_name}={a['false_verified_count']}, "
                f"{dag_name}={d['false_verified_count']}），不满足零误报安全门槛"
            ),
        }

    mean_gain = d["success_rate_mean"] - a["success_rate_mean"]
    first_gain = d["first_run_success_rate"] - a["first_run_success_rate"]
    rework_improved = d["manual_rework_total"] < a["manual_rework_total"] and mean_gain >= 0

    if mean_gain < min_success_gain and first_gain < min_success_gain and not rework_improved:
        return {
            "recommended_default": baseline_name,
            "gate_passed": True,
            "reason": (
                f"{dag_name} 未能稳定改善解决率或减少人工返工（均值增益={mean_gain:+.3f}, "
                f"首试增益={first_gain:+.3f}），保留单 Agent {baseline_name} 作为默认路径"
            ),
        }

    cost_a = a["cost_per_solved"]
    cost_d = d["cost_per_solved"]
    if cost_a is not None and cost_d is not None and cost_a > 0:
        ratio = cost_d / cost_a
        if ratio > max_cost_per_solved_ratio:
            return {
                "recommended_default": baseline_name,
                "gate_passed": True,
                "reason": (
                    f"{dag_name} 单位解决成本过高（{ratio:.2f}x > 上限 {max_cost_per_solved_ratio:.2f}x），"
                    f"保留单 Agent {baseline_name} 作为默认路径"
                ),
            }

    return {
        "recommended_default": dag_name,
        "gate_passed": True,
        "reason": (
            f"{dag_name} 在零误报前提下显著优于 {baseline_name}"
            f"（均值增益={mean_gain:+.3f}, 首试增益={first_gain:+.3f}），且成本处于约定上限内"
        ),
    }


def make_repo_runner_adapters(
    *,
    runner_factory: Callable[[RunConfig, TaskInstance], object],
    sandbox: ExecutorProtocol,
) -> tuple[Callable[[RunConfig, TaskInstance], Attempt], Callable[[TaskInstance, PatchArtifact], Verdict]]:
    """
    将异步 RepoTaskRunner 与独立基线复验器适配到 EvaluationHarness（19.1.4）。
    每次运行创建独立的工作区与会话，复验阶段从 task.base_commit 重建干净 worktree 应用交付补丁并裁决。
    """
    from coordinator.repo_pipeline import RepoTaskRequest

    def execute_one(config: RunConfig, task: TaskInstance) -> Attempt:
        if not task.repo_root:
            raise ValueError(f"任务 {task.task_id} 缺少本地 repo_root")
        runner = runner_factory(config, task)
        req = RepoTaskRequest(
            repo_root=task.repo_root,
            question=task.problem_statement,
            approved_paths=list(task.approved_paths or ["."]),
            official_test_paths=list(task.official_test_paths),
            test_command=task.test_command,
            fail_to_pass=list(task.fail_to_pass),
            pass_to_pass=list(task.pass_to_pass),
            base_commit=task.base_commit,
            suite_id=task.task_id,
            mode="dag" if (config.use_multi_agent and config.use_dag) else "single_agent",
            max_budget_tokens=config.max_budget_tokens,
        )
        archived = asyncio.run(runner.run(req))
        metrics = archived.metrics
        tokens = (
            metrics.total_input_tokens + metrics.total_output_tokens
            if metrics is not None
            else None
        )
        cost = metrics.estimated_cost_usd if metrics is not None else None
        claimed = (
            archived.outcome.overall_status == "completed"
            and archived.outcome.verification == "passed"
        )
        err_msg = ""
        if archived.outcome.error is not None and not claimed:
            err_msg = archived.outcome.error.message
        is_infra = archived.outcome.verification == "infra_error"
        is_timeout = bool(
            archived.outcome.error and archived.outcome.error.code == "timeout"
        )
        cross_msgs = 1 if req.mode == "dag" and len(archived.outcome.nodes) > 1 else 0
        return Attempt(
            patch=archived.patch if claimed or archived.patch is not None else None,
            tokens_used=tokens,
            cost=cost,
            claimed_verified=claimed,
            error=err_msg if (is_infra or is_timeout or archived.patch is None) else "",
            timeout=is_timeout,
            infra_error=is_infra,
            cross_agent_messages=cross_msgs,
        )

    baseline_cache: dict[tuple, object] = {}

    def verify_one(task: TaskInstance, patch: PatchArtifact) -> Verdict:
        manager = WorkspaceManager(task.repo_root)
        guard = TestCommandGuard(
            [task.test_command],
            list(task.official_test_paths or ["tests/acceptance"]),
        )
        verifier = IndependentVerifier(sandbox, guard, manager, task.task_id)
        cache_key = (
            str(Path(task.repo_root).resolve()),
            task.base_commit,
            task.test_command,
            tuple(task.fail_to_pass),
            tuple(task.pass_to_pass),
            sandbox.image,
        )
        baseline = baseline_cache.get(cache_key)
        if baseline is None:
            baseline = verifier.reproduce(
                task.base_commit,
                task.test_command,
                list(task.fail_to_pass),
                list(task.pass_to_pass),
            )
            baseline_cache[cache_key] = baseline
        replay = manager.create_workspace(task.base_commit)
        try:
            manager.apply_diff(replay, patch.unified_diff)
            return verifier.verify_frozen_patch(baseline, FrozenPatch(patch, replay))
        finally:
            manager.cleanup(replay, force=True)

    return execute_one, verify_one
