# coordinator/repo_pipeline.py
"""
仓库级缺陷修复端到端闭环（18.2.3 + 18.3 + 18.4）。

将以下组件串成单一、可审计的仓库运行生命周期（单 Agent 与 DAG 共用同一基座）：
  1. 记录 RepositoryMetadata、ApprovalScope 与原始工作区文件基线版本；
  2. 在干净基线 worktree 上执行 IndependentVerifier.reproduce()，区分环境失败与缺陷未复现；
  3. 创建请求专属 Git worktree，执行只读 RepoContext 探索，校验 TaskCard 与请求级 Budget；
  4. 执行局部编辑（apply_edit / create_file / delete_file）→ PatchFreezer 干净重放冻结 → IndependentVerifier 裁决；
  5. 若目标或回归失败，按 RepairContext 共享最多两次追加修复（总计最多三版候选），结构化传入失败用例与上轮补丁；
  6. 归档 PatchArtifact、TestReport、AggregatedResult，清理临时 worktree，保持用户原仓库不变；
  7. 人工采纳（accept / reject）前整批核对仓库 HEAD、受影响文件磁盘版本与补丁哈希，冲突转 stale 并拒绝覆盖。
"""
from __future__ import annotations

import hashlib
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

from agent_core.executor import ToolExecutor
from agent_core.loop import run_agent_loop
from coordinator.artifacts import PatchArtifact, ReviewReport, TestReport
from coordinator.budget import Budget, BudgetExceeded, bind_budget
from coordinator.repair_loop import RepairContext, RepairState
from coordinator.repo_context import RepoContext, build_repo_context
from coordinator.results import AggregatedResult, NodeResult, TaskError, TaskStatus
from coordinator.task_card import TaskCard, ToolPolicy, validate_task_graph
from core.metrics import SessionMetrics, merge_metrics
from core.tracing import scoped_context
from evaluation.task_filter import TaskExclusionReason, TaskFilter
from execution.local_pytest import LocalPytestExecutor
from guardrails import UNTRUSTED_DATA_PROMPT, get_guardrails
from guardrails.tool_policy import repo_workspace_active
from observability.logging import logger
from providers.base import BaseProvider
from providers.router import get_provider
from skills import SKILL_INDEX, get_skill_guide_tool
from tools.builtin.apply_edit import WorkspaceEditSession
from tools.builtin.list_dir import ListDirTool
from tools.builtin.read_file import ReadFileTool
from tools.builtin.run_python import RunPythonTool
from tools.builtin.search_code import SearchCodeTool
from tools.registry import ToolRegistry
from verification.guard import PatchFreezer, TestCommandGuard
from verification.verifier import ExecutorProtocol, IndependentVerifier, InvalidRun, Verdict
from workspace.manager import WorkspaceError, WorkspaceManager
from workspace.metadata import ApprovalScope, RepositoryMetadata


class StalePatchError(WorkspaceError):
    """采纳前原始仓库基线或目标文件已发生外部变更。"""


@dataclass
class RepoTaskRequest:
    repo_root: str | Path
    question: str
    approved_paths: list[str]
    official_test_paths: list[str]
    test_command: str
    fail_to_pass: list[str]
    pass_to_pass: list[str]
    base_commit: str | None = None
    suite_id: str = "default"
    mode: Literal["single_agent", "dag"] = "single_agent"
    max_repairs: int = 2
    max_budget_tokens: int = 120_000
    max_budget_tasks: int = 12
    max_turns_per_round: int = 20
    max_output_tokens: int = 8192
    request_id: str | None = None
    repo_url: str = ""
    license: str = "MIT"


@dataclass
class ArchivedRepoRun:
    request_id: str
    repo_root: Path
    base_commit: str
    repo_metadata: RepositoryMetadata
    approval_scope: ApprovalScope
    repo_context: RepoContext | None
    task_cards: list[TaskCard]
    outcome: AggregatedResult
    patch: PatchArtifact | None = None
    test_report: TestReport | None = None
    review_report: ReviewReport | None = None
    repair_context: RepairContext = field(default_factory=RepairContext)
    dirty_files_notice: list[str] = field(default_factory=list)
    developer_test_note: str = ""
    unverified_items: list[str] = field(default_factory=list)
    metrics: SessionMetrics | None = None
    base_file_versions: dict[str, str | None] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "base_commit": self.base_commit,
            "outcome": self.outcome.to_dict(),
            "patch": self.patch.to_dict() if self.patch else None,
            "test_report": self.test_report.to_dict() if self.test_report else None,
            "review_report": self.review_report.to_dict() if self.review_report else None,
            "repair_state": self.repair_context.state.value,
            "repairs_started": self.repair_context.repairs_started,
            "repair_rounds": [r.to_dict() for r in self.repair_context.rounds],
            "repo_context_files": [h.path for h in (self.repo_context.hits if self.repo_context else [])],
            "dirty_files_notice": list(self.dirty_files_notice),
            "developer_test_note": self.developer_test_note,
            "unverified_items": list(self.unverified_items),
        }


def _file_sha256_or_none(path: Path) -> str | None:
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        return "<non-regular-file>"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot_repo_versions(repo_root: Path, rel_paths: list[str]) -> dict[str, str | None]:
    return {rel: _file_sha256_or_none(repo_root / rel) for rel in rel_paths}


_SINGLE_EXECUTOR_SYSTEM = """
你是一名严谨的软件工程修复执行者，正在独立的 Git worktree 中修复真实仓库缺陷。

工作规范：
1. 先根据已提供的 RepoContext，用 read_file 读取需要修改的文件（获取最新 64 位 version）以及相关调用方和已有测试；
2. 用 apply_edit(path, expected_version, old_text, new_text) 对现有文件做最小局部修改；严禁破坏无关行为或触碰受保护的验收测试；
3. 如需求要求补充回归测试，用 create_file 在 tests/ 下新增开发者测试文件（不要修改 tests/acceptance）；
4. 可用 run_python 快速自检修改后的模块与新增测试；
5. 完成后简要总结根因与所改文件，不要自行宣告独立验收已通过（系统会自动运行独立验证器裁决）。
""".strip()


class RepoTaskRunner:
    """仓库级缺陷修复与人工采纳管理器。"""

    def __init__(
        self,
        *,
        sandbox_executor: ExecutorProtocol | None = None,
        provider_factory: Callable[[], BaseProvider] | None = None,
        archive_dir: str | Path | None = None,
    ):
        self._sandbox = sandbox_executor or LocalPytestExecutor()
        self._provider_factory = provider_factory or get_provider
        self._archive_dir = Path(archive_dir).resolve() if archive_dir else None
        if self._archive_dir:
            self._archive_dir.mkdir(parents=True, exist_ok=True)
        self._runs: dict[str, ArchivedRepoRun] = {}

    def get_run(self, request_id: str) -> ArchivedRepoRun | None:
        archived = self._runs.get(request_id)
        if archived is not None:
            self._refresh_stale_state(archived)
        return archived

    def _refresh_stale_state(self, archived: ArchivedRepoRun) -> bool:
        if archived.outcome.approval != "pending" or archived.patch is None:
            return archived.outcome.approval == "stale"
        try:
            mgr = WorkspaceManager(archived.repo_root)
            if mgr.get_base_commit() != archived.base_commit:
                archived.outcome.approval = "stale"
                return True
        except WorkspaceError:
            archived.outcome.approval = "stale"
            return True

        for rel_path, expected_ver in archived.base_file_versions.items():
            actual_ver = _file_sha256_or_none(archived.repo_root / rel_path)
            if actual_ver != expected_ver:
                archived.outcome.approval = "stale"
                return True
        return False

    async def run(
        self,
        req: RepoTaskRequest,
        *,
        task_filter: TaskFilter | None = None,
    ) -> ArchivedRepoRun:
        with scoped_context(request_id=req.request_id) as request_id:
            log = logger.bind(request_id=request_id)
            repo_root = Path(req.repo_root).resolve()
            repair = RepairContext(max_repairs=req.max_repairs)

            manager = WorkspaceManager(repo_root)
            base_commit = (
                manager.create_workspace(req.base_commit, owner_request_id=f"probe_{request_id}")
            )
            resolved_base = base_commit.base_commit
            manager.cleanup(base_commit, force=True)

            dirty_files = manager.get_dirty_files()
            dirty_notice = (
                [f"原始工作区存在未提交文件（本次未带入、亦未清除）：{', '.join(dirty_files)}"]
                if dirty_files
                else []
            )

            repo_meta = RepositoryMetadata(
                repo_url=req.repo_url,
                local_path=str(repo_root),
                license=req.license,
                base_commit=resolved_base,
            )
            if self._archive_dir is not None:
                repo_meta.save(self._archive_dir / f"{request_id}_metadata.json")

            scope = ApprovalScope(approved_paths=list(req.approved_paths))
            guard = TestCommandGuard([req.test_command], list(req.official_test_paths))
            verifier = IndependentVerifier(self._sandbox, guard, manager, req.suite_id)
            freezer = PatchFreezer(manager, guard)

            # 1. BASELINE_CHECK & REPRODUCE（进入编辑前先复现旧版缺陷）
            try:
                baseline = verifier.reproduce(
                    resolved_base,
                    req.test_command,
                    list(req.fail_to_pass),
                    list(req.pass_to_pass),
                )
            except InvalidRun as exc:
                repair.next("infra_error")
                if task_filter is not None:
                    task_filter.exclude(request_id, TaskExclusionReason.ENV_BUILD_FAILED, str(exc))
                err = TaskError("baseline_infra_error", f"基线测试环境异常：{exc}")
                outcome = AggregatedResult(
                    request_id=request_id,
                    overall_status="failed",
                    verification="infra_error",
                    summary=err.message,
                    nodes={},
                    approval="not_required",
                    error=err,
                )
                archived = ArchivedRepoRun(
                    request_id=request_id,
                    repo_root=repo_root,
                    base_commit=resolved_base,
                    repo_metadata=repo_meta,
                    approval_scope=scope,
                    repo_context=None,
                    task_cards=[],
                    outcome=outcome,
                    repair_context=repair,
                    dirty_files_notice=dirty_notice,
                )
                self._runs[request_id] = archived
                return archived
            except ValueError as exc:
                repair.next("ok")
                repair.next("failed")
                if task_filter is not None:
                    task_filter.exclude(request_id, TaskExclusionReason.BASELINE_FAILED, str(exc))
                err = TaskError("baseline_not_reproduced", str(exc))
                outcome = AggregatedResult(
                    request_id=request_id,
                    overall_status="failed",
                    verification="failed",
                    summary=err.message,
                    nodes={},
                    approval="not_required",
                    error=err,
                )
                archived = ArchivedRepoRun(
                    request_id=request_id,
                    repo_root=repo_root,
                    base_commit=resolved_base,
                    repo_metadata=repo_meta,
                    approval_scope=scope,
                    repo_context=None,
                    task_cards=[],
                    outcome=outcome,
                    repair_context=repair,
                    dirty_files_notice=dirty_notice,
                )
                self._runs[request_id] = archived
                return archived

            if task_filter is not None:
                task_filter.include(request_id)
            repair.next("ok")   # BASELINE_CHECK -> REPRODUCE
            repair.next("ok")   # REPRODUCE -> PATCH

            # 2. 创建独立开发 worktree，执行只读探索，生成并校验 TaskCard 与请求级 Budget
            ws = manager.create_workspace(resolved_base, owner_request_id=request_id)
            budget = Budget(max_tokens=req.max_budget_tokens, max_tasks=req.max_budget_tasks)
            metrics_parts: list[SessionMetrics] = []
            nodes: dict[str, NodeResult] = {}
            latest_patch: PatchArtifact | None = None
            latest_report: TestReport | None = None
            dev_test_note = ""

            try:
                repo_ctx = build_repo_context(
                    ws.path,
                    req.question,
                    base_commit=resolved_base,
                    excluded_paths=req.official_test_paths,
                )

                edit_tool_names = [
                    "read_file", "list_dir", "search_code", "run_python",
                    "apply_edit", "create_file", "delete_file", "get_skill_guide",
                ]
                ro_tool_names = ["read_file", "list_dir", "search_code", "get_skill_guide"]
                agent_caps = {
                    "code_writer": set(edit_tool_names),
                    "code_reviewer": set(ro_tool_names),
                }

                if req.mode == "dag":
                    cards = [
                        TaskCard(
                            id="locate_review",
                            request_id=request_id,
                            workspace_ref=ws.workspace_id,
                            agent="code_reviewer",
                            input=req.question,
                            goal="核对缺陷根因、调用方与修改边界",
                            base_commit=resolved_base,
                            owned_paths=[],
                            acceptance_criteria=["明确根因与受影响调用方"],
                            tool_policy=ToolPolicy(
                                allowed_tools=ro_tool_names,
                                max_turns=min(8, req.max_turns_per_round),
                                max_tokens=req.max_budget_tokens // 2,
                            ),
                        ),
                        TaskCard(
                            id="patch_impl",
                            request_id=request_id,
                            workspace_ref=ws.workspace_id,
                            agent="code_writer",
                            input=req.question,
                            depends_on=["locate_review"],
                            goal=req.question[:120],
                            base_commit=resolved_base,
                            owned_paths=list(req.approved_paths),
                            acceptance_criteria=["目标测试由失败转通过", "既有测试无回归"],
                            tool_policy=ToolPolicy(
                                allowed_tools=edit_tool_names,
                                max_turns=req.max_turns_per_round,
                                max_tokens=req.max_budget_tokens,
                            ),
                        ),
                    ]
                else:
                    cards = [
                        TaskCard(
                            id="patch_impl",
                            request_id=request_id,
                            workspace_ref=ws.workspace_id,
                            agent="code_writer",
                            input=req.question,
                            goal=req.question[:120],
                            base_commit=resolved_base,
                            owned_paths=list(req.approved_paths),
                            acceptance_criteria=["目标测试由失败转通过", "既有测试无回归"],
                            tool_policy=ToolPolicy(
                                allowed_tools=edit_tool_names,
                                max_turns=req.max_turns_per_round,
                                max_tokens=req.max_budget_tokens,
                            ),
                        )
                    ]
                validate_task_graph(cards, agent_caps)

                invalidated = False

                def on_mutated() -> None:
                    nonlocal invalidated
                    invalidated = True

                session = WorkspaceEditSession(
                    manager=manager,
                    workspace=ws,
                    owned_paths=list(req.approved_paths),
                    approval_scope=scope,
                    on_mutated=on_mutated,
                )

                tok_active = repo_workspace_active.set(True)
                try:
                    with bind_budget(budget):
                        prior_review_notes = ""
                        if req.mode == "dag":
                            ro_card = cards[0]
                            budget.start_task()
                            ro_card.mark_running()
                            ro_res = await self._run_worker_turn(
                                ws_path=ws.path,
                                agent_name="code_reviewer",
                                system="你是一名只读代码定位与审查专家，请指出所有需要修改的文件、函数及边界。",
                                prompt=f"任务需求：{req.question}\n\n{repo_ctx.to_prompt_block()}",
                                tools=[ReadFileTool(ws.path), ListDirTool(ws.path), SearchCodeTool(ws.path)],
                                max_turns=ro_card.tool_policy.max_turns,
                                max_tokens=req.max_output_tokens,
                            )
                            if ro_res.metrics:
                                metrics_parts.append(ro_res.metrics)
                            if ro_res.stop_reason == "completed":
                                ro_card.mark_succeeded()
                                prior_review_notes = ro_res.text
                                nodes[ro_card.id] = NodeResult(
                                    task_id=ro_card.id,
                                    agent="code_reviewer",
                                    status=TaskStatus.SUCCEEDED,
                                    text=ro_res.text,
                                    stop_reason="completed",
                                )
                            else:
                                ro_card.mark_failed(ro_res.stop_reason, "定位审查未正常完成")
                                nodes[ro_card.id] = NodeResult(
                                    task_id=ro_card.id,
                                    agent="code_reviewer",
                                    status=TaskStatus.FAILED,
                                    text=ro_res.text,
                                    stop_reason=ro_res.stop_reason,
                                    error=ro_card.error,
                                )

                        writer_card = cards[-1]
                        round_feedback = ""
                        round_no = 0

                        while repair.state == RepairState.PATCH:
                            round_no += 1
                            task_id = writer_card.id if round_no == 1 else f"{writer_card.id}_repair_{round_no - 1}"
                            try:
                                budget.start_task()
                            except BudgetExceeded as exc:
                                repair.state = RepairState.FAILED
                                nodes[task_id] = NodeResult(
                                    task_id=task_id,
                                    agent="code_writer",
                                    status=TaskStatus.SKIPPED,
                                    stop_reason="budget_exhausted",
                                    error=TaskError("budget_exhausted", str(exc)),
                                )
                                break

                            prompt_parts = [
                                f"用户需求：{req.question}",
                                f"允许修改的路径范围：{req.approved_paths}（严禁修改受保护路径 {req.official_test_paths}）",
                                repo_ctx.to_prompt_block(),
                            ]
                            if prior_review_notes:
                                prompt_parts.append(f"前置定位结论：\n{prior_review_notes}")
                            if round_feedback:
                                prompt_parts.append(round_feedback)

                            edit_tools = [
                                ReadFileTool(ws.path),
                                ListDirTool(ws.path),
                                SearchCodeTool(ws.path),
                                RunPythonTool(ws.path),
                                *session.build_tools(),
                            ]
                            invalidated = False
                            try:
                                loop_res = await self._run_worker_turn(
                                    ws_path=ws.path,
                                    agent_name="code_writer",
                                    system=_SINGLE_EXECUTOR_SYSTEM,
                                    prompt="\n\n".join(prompt_parts),
                                    tools=edit_tools,
                                    max_turns=req.max_turns_per_round,
                                    max_tokens=req.max_output_tokens,
                                )
                            except BudgetExceeded as exc:
                                repair.state = RepairState.FAILED
                                nodes[task_id] = NodeResult(
                                    task_id=task_id,
                                    agent="code_writer",
                                    status=TaskStatus.FAILED,
                                    stop_reason="budget_exhausted",
                                    error=TaskError("budget_exhausted", str(exc)),
                                )
                                break

                            round_tokens = 0
                            round_cost = 0.0
                            if loop_res.metrics is not None:
                                metrics_parts.append(loop_res.metrics)
                                round_tokens = loop_res.metrics.total_input_tokens + loop_res.metrics.total_output_tokens
                                round_cost = loop_res.metrics.estimated_cost_usd

                            if loop_res.stop_reason != "completed":
                                nodes[task_id] = NodeResult(
                                    task_id=task_id,
                                    agent="code_writer",
                                    status=TaskStatus.FAILED,
                                    text=loop_res.text,
                                    stop_reason=loop_res.stop_reason,
                                    error=TaskError(loop_res.stop_reason, f"编辑轮未正常完成：{loop_res.stop_reason}"),
                                )
                                repair.next("empty")
                                break

                            # 3. 冻结候选补丁并在干净基线上重放执行独立测试
                            verdict: Verdict | None = None
                            freeze_error: str | None = None
                            try:
                                with freezer.freeze(ws, scope, session.net_changed_files(), task_id) as frozen:
                                    latest_patch = frozen.artifact
                                    verdict = verifier.verify_frozen_patch(baseline, frozen)
                                    latest_report = verdict.report
                                    dev_test_note = self._check_developer_tests(frozen.snapshot.path, req.official_test_paths)
                            except (ValueError, WorkspaceError) as exc:
                                freeze_error = str(exc)

                            if freeze_error is not None or latest_patch is None or verdict is None:
                                nodes[task_id] = NodeResult(
                                    task_id=task_id,
                                    agent="code_writer",
                                    status=TaskStatus.FAILED,
                                    text=loop_res.text,
                                    stop_reason="invalid_patch",
                                    error=TaskError("invalid_patch", freeze_error or "未生成有效补丁"),
                                )
                                repair.next("empty")
                                break

                            repair.record_round(
                                patch_id=latest_patch.patch_id,
                                unified_diff=latest_patch.unified_diff,
                                tokens_used=round_tokens,
                                cost=round_cost,
                                test_result=verdict.reason,
                            )

                            refs = [latest_patch.patch_id]
                            if latest_report is not None:
                                refs.append(latest_report.report_id)
                            nodes[task_id] = NodeResult(
                                task_id=task_id,
                                agent="code_writer",
                                status=TaskStatus.SUCCEEDED,
                                text=loop_res.text,
                                stop_reason="completed",
                                artifact_refs=refs,
                            )

                            # 4. 按独立裁决结果推进有界修复状态机
                            repair.next("ok")  # PATCH -> TARGET_TEST
                            if verdict.infra_error or latest_report is None:
                                repair.next("infra_error")
                                break

                            if not latest_report.f2p_passed:
                                repair.next("failed")  # TARGET_TEST -> DEBUG
                                next_state = repair.next(
                                    "retry" if repair.can_retry() else "exhausted",
                                    budget_available=budget.available > 0,
                                )
                                if next_state == RepairState.PATCH:
                                    round_feedback = self._format_repair_feedback(latest_patch, latest_report)
                                continue

                            repair.next("passed")  # TARGET_TEST -> REGRESSION_TEST
                            if not verdict.acceptable:
                                next_state = repair.next(
                                    "failed",
                                    budget_available=budget.available > 0,
                                )
                                if next_state == RepairState.PATCH:
                                    round_feedback = self._format_repair_feedback(latest_patch, latest_report)
                                continue

                            repair.next("passed")  # REGRESSION_TEST -> REVIEW
                            repair.next("ok")      # REVIEW -> READY_FOR_HUMAN
                            repair.best_patch_id = latest_patch.patch_id
                            writer_card.mark_succeeded()
                            break
                finally:
                    repo_workspace_active.reset(tok_active)

                # 5. 构建最终结构化交付结论与原始仓库文件基线快照
                base_versions = (
                    _snapshot_repo_versions(repo_root, latest_patch.changed_files)
                    if latest_patch is not None
                    else {}
                )
                outcome = self._build_final_outcome(
                    request_id=request_id,
                    repair=repair,
                    nodes=nodes,
                    patch=latest_patch,
                    report=latest_report,
                    dev_note=dev_test_note,
                )
                unverified: list[str] = ["尚未人工采纳写回原仓库"]
                if not isinstance(self._sandbox, LocalPytestExecutor):
                    pass
                else:
                    unverified.append("本次在受控本地子进程执行 pytest，未使用 Linux 容器隔离")

                archived = ArchivedRepoRun(
                    request_id=request_id,
                    repo_root=repo_root,
                    base_commit=resolved_base,
                    repo_metadata=repo_meta,
                    approval_scope=scope,
                    repo_context=repo_ctx,
                    task_cards=cards,
                    outcome=outcome,
                    patch=latest_patch,
                    test_report=latest_report,
                    repair_context=repair,
                    dirty_files_notice=dirty_notice,
                    developer_test_note=dev_test_note,
                    unverified_items=unverified,
                    metrics=merge_metrics(request_id, req.question, metrics_parts),
                    base_file_versions=base_versions,
                )
                self._runs[request_id] = archived
                log.info(
                    "repo_task_finished",
                    overall_status=outcome.overall_status,
                    verification=outcome.verification,
                    approval=outcome.approval,
                    repairs=repair.repairs_started,
                )
                return archived
            finally:
                manager.cleanup(ws, force=True)

    async def _run_worker_turn(
        self,
        *,
        ws_path: Path,
        agent_name: str,
        system: str,
        prompt: str,
        tools: list,
        max_turns: int,
        max_tokens: int,
    ):
        reg = ToolRegistry()
        reg.register(get_skill_guide_tool())
        for t in tools:
            reg.register(t)
        full_sys = f"{system}\n\n{UNTRUSTED_DATA_PROMPT}\n\n{SKILL_INDEX}"
        executor = ToolExecutor(reg, agent_name=agent_name, guardrails=get_guardrails())
        provider = self._provider_factory()
        return await run_agent_loop(
            prompt=prompt,
            provider=provider,
            system=full_sys,
            tools=reg.get_all_definitions(),
            executor=executor,
            max_turns=max_turns,
            max_tokens=max_tokens,
            agent_name=agent_name,
        )

    @staticmethod
    def _format_repair_feedback(patch: PatchArtifact, report: TestReport) -> str:
        failed = report.failed_cases()
        return (
            "【上一轮独立验证未通过——请基于以下确定性结构化产物继续局部修复】\n"
            f"- 上一轮 patch_id: {patch.patch_id}\n"
            f"- 已改动文件: {patch.changed_files}\n"
            f"- 仍失败的独立用例: {failed}\n"
            f"- 上一轮 Diff:\n```diff\n{patch.unified_diff[:3000]}\n```\n"
            "请先重新 read_file 获取当前文件最新 version，再用 apply_edit 修复问题，切勿删除回归测试。"
        )

    def _check_developer_tests(self, snapshot_path: Path, official_paths: list[str]) -> str:
        """单独运行开发者测试（非官方验收目录）作为辅助证据，不影响官方裁决结论。"""
        protected = tuple(p.rstrip("/") for p in official_paths)
        dev_tests = [
            p.relative_to(snapshot_path).as_posix()
            for p in sorted(snapshot_path.rglob("test_*.py"))
            if not any(
                p.relative_to(snapshot_path).as_posix() == o
                or p.relative_to(snapshot_path).as_posix().startswith(o + "/")
                for o in protected
            )
        ]
        if not dev_tests:
            return "无开发者自建测试文件"
        if not isinstance(self._sandbox, LocalPytestExecutor):
            return f"包含开发者测试文件：{', '.join(dev_tests)}"
        cmd = "python -m pytest -p no:cacheprovider " + " ".join(dev_tests)
        res = self._sandbox.run(snapshot_path, cmd)
        status_str = "通过" if res.exit_code == 0 and not res.timeout else f"失败(exit={res.exit_code})"
        return f"开发者测试（{', '.join(dev_tests)}）：{status_str}"

    @staticmethod
    def _build_final_outcome(
        *,
        request_id: str,
        repair: RepairContext,
        nodes: dict[str, NodeResult],
        patch: PatchArtifact | None,
        report: TestReport | None,
        dev_note: str,
    ) -> AggregatedResult:
        all_nodes_ok = bool(nodes) and all(n.is_success for n in nodes.values())

        if (
            repair.state == RepairState.READY_FOR_HUMAN
            and all_nodes_ok
            and patch is not None
            and report is not None
            and report.is_acceptable
            and report.patch_id == patch.patch_id
            and report.content_hash == patch.content_hash
        ):
            summary = (
                f"补丁 `{patch.patch_id}` 已在干净基线 `{patch.base_commit[:12]}` 上通过独立复验，"
                f"变更文件：{', '.join(patch.changed_files)}。{dev_note}。等待人工审阅采纳。"
            )
            return AggregatedResult(
                request_id=request_id,
                overall_status="completed",
                verification="passed",
                summary=summary,
                nodes=dict(nodes),
                patch_id=patch.patch_id,
                test_report_id=report.report_id,
                approval="pending",
                error=None,
            )

        if repair.state == RepairState.INFRA_ERROR:
            err = TaskError("infra_error", "候选验证阶段发生测试环境异常或报告缺失")
            return AggregatedResult(
                request_id=request_id,
                overall_status="partial" if patch is not None else "failed",
                verification="infra_error",
                summary=err.message,
                nodes=dict(nodes),
                patch_id=patch.patch_id if patch else None,
                test_report_id=report.report_id if report else None,
                approval="not_required",
                error=err,
            )

        if patch is not None:
            reason = (
                f"经过 {len(repair.rounds)} 轮候选仍未通过独立验证（未通过用例：{report.failed_cases() if report else '未知'}）"
            )
            err = TaskError("verification_failed", reason)
            return AggregatedResult(
                request_id=request_id,
                overall_status="partial",
                verification="failed" if report is not None else "unverified",
                summary=reason,
                nodes=dict(nodes),
                patch_id=patch.patch_id,
                test_report_id=report.report_id if report else None,
                approval="not_required",
                error=err,
            )

        first_node_err = next((n.error for n in nodes.values() if n.error is not None), None)
        err = first_node_err or TaskError("patch_failed", "未能生成有效可验证的仓库补丁")
        return AggregatedResult(
            request_id=request_id,
            overall_status="failed",
            verification="failed",
            summary=err.message,
            nodes=dict(nodes),
            approval="not_required",
            error=err,
        )

    def decide(
        self,
        request_id: str,
        *,
        patch_id: str,
        action: Literal["accept", "reject"],
    ) -> ArchivedRepoRun:
        """
        人工采纳或拒绝已归档补丁（18.4.7）：
        - 采纳前整批核对仓库 HEAD、所有受影响文件磁盘版本与补丁内容哈希；
        - 任何冲突均标记 approval='stale' 并抛 StalePatchError（不部分落盘、不覆盖外部修改）；
        - 采纳仅应用统一 Diff 到工作区，绝不自动 git commit 或 git push。
        """
        archived = self._runs.get(request_id)
        if archived is None:
            raise KeyError(f"未找到运行记录: {request_id}")
        if archived.patch is None or archived.patch.patch_id != patch_id:
            raise ValueError("patch_id 与归档候选不匹配")

        if action == "reject":
            if archived.outcome.approval == "accepted":
                raise ValueError("已采纳应用的补丁不能直接标记为拒绝")
            archived.outcome.approval = "rejected"
            return archived

        # accept 分支
        if archived.outcome.approval == "accepted":
            return archived
        if archived.outcome.verification != "passed" or archived.outcome.overall_status != "completed":
            raise ValueError("未通过独立验证的补丁禁止采纳应用")
        if hashlib.sha256(archived.patch.unified_diff.encode("utf-8")).hexdigest() != archived.patch.content_hash:
            raise ValueError("归档补丁哈希校验失败")

        if self._refresh_stale_state(archived):
            raise StalePatchError("目标仓库基线或受影响文件已发生变化，候选已转为 stale，拒绝覆盖")

        diff_bytes = archived.patch.unified_diff.encode("utf-8")
        check_proc = subprocess.run(
            ["git", "apply", "--check", "-"],
            cwd=archived.repo_root,
            input=diff_bytes,
            capture_output=True,
            check=False,
        )
        if check_proc.returncode != 0:
            archived.outcome.approval = "stale"
            err_detail = check_proc.stderr.decode("utf-8", errors="replace").strip()
            raise StalePatchError(f"git apply 预检冲突，候选已转为 stale：{err_detail}")

        apply_proc = subprocess.run(
            ["git", "apply", "-"],
            cwd=archived.repo_root,
            input=diff_bytes,
            capture_output=True,
            check=False,
        )
        if apply_proc.returncode != 0:
            err_detail = apply_proc.stderr.decode("utf-8", errors="replace").strip()
            raise WorkspaceError(f"应用补丁失败：{err_detail}")

        archived.outcome.approval = "accepted"
        return archived


_default_repo_runner: RepoTaskRunner | None = None


def get_repo_runner() -> RepoTaskRunner:
    global _default_repo_runner
    if _default_repo_runner is None:
        _default_repo_runner = RepoTaskRunner()
    return _default_repo_runner
