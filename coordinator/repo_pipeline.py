# coordinator/repo_pipeline.py
"""
仓库级缺陷修复、节点检查点恢复与人工采纳全链路闭环（18.2.3 + 18.3 + 18.4 + 19.2）。

支持：
  1. 单 Agent 与 DAG 两种执行模式共用同一工作区、预算、补丁冻结、独立验证与审批内核；
  2. 唯一套 RunCheckpoint 在 5 类关键事件（任务状态变更、补丁冻结、验证完成、局部重规划、人工审批）原子落盘；
  3. 两阶段 IdempotencyStore + RecoveryManager 精确恢复（复用已成功节点与已冻结补丁、不重复已提交写入、
     不重置剩余预算与修复轮次、外部篡改或非幂等操作自动转人工复核）；
  4. 支持故障注入点（after_plan / after_model_response / after_file_write / during_verification / after_replan），
     完整统计 recovery_count、duplicate_tool_calls 与 duplicate_tokens / duplicate_cost。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Literal

from agent_core.executor import ToolExecutor
from agent_core.loop import run_agent_loop
from coordinator.artifacts import PatchArtifact, ReviewReport, TestReport
from coordinator.budget import Budget, BudgetExceeded, bind_budget
from coordinator.idempotency import IdempotencyStore
from coordinator.recovery import RecoveryManager, compute_plan_digest
from coordinator.repair_loop import RepairContext, RepairRound, RepairState
from coordinator.repo_context import RepoContext, build_repo_context
from coordinator.results import AggregatedResult, NodeResult, TaskError, TaskStatus
from coordinator.run_checkpoint import CheckpointStore, RunCheckpoint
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


class ResumeBlockedError(WorkspaceError):
    """检查点校验不通过或存在待人工确认操作，停止自动恢复并转人工。"""


class FaultInjectedCrash(BaseException):
    """模拟进程级非捕获崩溃（绕过普通工具层的 except Exception 兜底）。"""


class _FaultInjectorProvider(BaseProvider):
    """包装底层 Provider，用于在模型响应返回后、工具执行前触发故障演练钩子。"""

    def __init__(self, inner: BaseProvider, fault_injector: Callable[[str], None] | None):
        self._inner = inner
        self._fault_injector = fault_injector
        for attr in ("context_window",):
            if hasattr(inner, attr):
                setattr(self, attr, getattr(inner, attr))

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    async def chat(self, messages, system="", tools=None, max_tokens=4096):
        resp = await self._inner.chat(messages=messages, system=system, tools=tools, max_tokens=max_tokens)
        if self._fault_injector is not None:
            self._fault_injector("after_model_response")
        return resp

    async def stream(self, messages, system="", tools=None, max_tokens=4096):
        async for chunk in self._inner.stream(messages=messages, system=system, tools=tools, max_tokens=max_tokens):
            yield chunk
        if self._fault_injector is not None:
            self._fault_injector("after_model_response")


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
    enable_checkpoint: bool = True
    config_version: str = "v1"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["repo_root"] = str(self.repo_root)
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "RepoTaskRequest":
        return cls(**data)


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
    checkpoint_id: str = ""
    plan_version: int = 1
    recovery_count: int = 0
    duplicate_tool_calls: int = 0
    duplicate_tokens: int = 0
    duplicate_cost: float = 0.0

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "base_commit": self.base_commit,
            "plan_version": self.plan_version,
            "checkpoint_id": self.checkpoint_id,
            "recovery_count": self.recovery_count,
            "duplicate_tool_calls": self.duplicate_tool_calls,
            "duplicate_tokens": self.duplicate_tokens,
            "duplicate_cost": round(self.duplicate_cost, 6),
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
    """仓库级缺陷修复、检查点恢复与人工采纳管理器。"""

    def __init__(
        self,
        *,
        sandbox_executor: ExecutorProtocol | None = None,
        provider_factory: Callable[[], BaseProvider] | None = None,
        archive_dir: str | Path | None = None,
        checkpoint_dir: str | Path | None = None,
    ):
        self._sandbox = sandbox_executor or LocalPytestExecutor()
        self._provider_factory = provider_factory or get_provider
        base_state_dir = Path(archive_dir or checkpoint_dir or "checkpoints/repo_runs").resolve()
        self._archive_dir = base_state_dir / "archives"
        self._archive_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoint_store = CheckpointStore(
            Path(checkpoint_dir).resolve() if checkpoint_dir else (base_state_dir / "runs")
        )
        self._idem_dir = base_state_dir / "idempotency"
        self._idem_dir.mkdir(parents=True, exist_ok=True)
        self._runs: dict[str, ArchivedRepoRun] = {}

    def _run_bundle_path(self, request_id: str) -> Path:
        return self._archive_dir / f"{request_id}_bundle.json"

    def _idem_path(self, request_id: str) -> Path:
        return self._idem_dir / f"{request_id}.json"

    def get_idempotency_store(self, request_id: str) -> IdempotencyStore:
        return IdempotencyStore(self._idem_path(request_id))

    def _save_bundle(
        self,
        request_id: str,
        req: RepoTaskRequest,
        cards: list[TaskCard],
        plan_version: int,
        patch: PatchArtifact | None,
        report: TestReport | None,
        repair: RepairContext,
    ) -> None:
        payload = {
            "request": req.to_dict(),
            "plan_version": plan_version,
            "cards": [c.to_dict() for c in cards],
            "patch": patch.to_dict() if patch is not None else None,
            "report": report.to_dict() if report is not None else None,
            "repair_rounds": [r.to_dict() for r in repair.rounds],
            "repairs_started": repair.repairs_started,
        }
        tmp = self._run_bundle_path(request_id).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._run_bundle_path(request_id))

    def _load_bundle(self, request_id: str) -> dict:
        p = self._run_bundle_path(request_id)
        if not p.is_file():
            raise ResumeBlockedError(f"缺少运行归档文件：{request_id}")
        return json.loads(p.read_text(encoding="utf-8"))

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

    @staticmethod
    def _build_cards_for_mode(
        request_id: str,
        workspace_id: str,
        resolved_base: str,
        req: RepoTaskRequest,
        plan_version: int = 1,
    ) -> list[TaskCard]:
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
                    plan_version=plan_version,
                    workspace_ref=workspace_id,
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
                    plan_version=plan_version,
                    workspace_ref=workspace_id,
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
                    plan_version=plan_version,
                    workspace_ref=workspace_id,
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
        return cards

    def replan_run(
        self,
        request_id: str,
        new_cards: list[TaskCard],
    ) -> RunCheckpoint:
        """
        19.2.3 事件 4（局部重规划）：递增 plan_version、重算 plan_digest 并原子更新检查点。
        """
        ckpt = self.checkpoint_store.load(request_id)
        if ckpt is None:
            raise ResumeBlockedError(f"未找到检查点: {request_id}")
        bundle = self._load_bundle(request_id)
        req = RepoTaskRequest.from_dict(bundle["request"])

        next_pv = ckpt.plan_version + 1
        edit_tool_names = {
            "read_file", "list_dir", "search_code", "run_python",
            "apply_edit", "create_file", "delete_file", "get_skill_guide",
        }
        ro_tool_names = {"read_file", "list_dir", "search_code", "get_skill_guide"}
        for c in new_cards:
            c.plan_version = next_pv
        validate_task_graph(new_cards, {"code_writer": edit_tool_names, "code_reviewer": ro_tool_names})

        digest = compute_plan_digest(new_cards, req.approved_paths, req.official_test_paths, req.test_command)
        preserved_states = {
            c.id: ckpt.task_states.get(c.id, TaskStatus.PENDING.value)
            for c in new_cards
        }
        preserved_results = {
            c.id: ckpt.task_results[c.id]
            for c in new_cards
            if c.id in ckpt.task_results and preserved_states.get(c.id) == TaskStatus.SUCCEEDED.value
        }

        updated_ckpt = dataclasses.replace(
            ckpt,
            plan_version=next_pv,
            plan_digest=digest,
            task_states=preserved_states,
            task_results=preserved_results,
            running_tasks=[],
            replan_count=ckpt.replan_count + 1,
            source_event="plan_replanned",
        )
        patch = PatchArtifact.from_dict(bundle["patch"]) if bundle.get("patch") else None
        report = TestReport.from_dict(bundle["report"]) if bundle.get("report") else None
        repair = RepairContext(
            repairs_started=bundle.get("repairs_started", 0),
            rounds=[RepairRound(**r) for r in bundle.get("repair_rounds", [])],
        )
        self._save_bundle(request_id, req, new_cards, next_pv, patch, report, repair)
        return self.checkpoint_store.save(updated_ckpt)

    async def run(
        self,
        req: RepoTaskRequest,
        *,
        task_filter: TaskFilter | None = None,
        fault_injector: Callable[[str], None] | None = None,
        on_progress: Callable[[str, dict], None] | None = None,
    ) -> ArchivedRepoRun:
        with scoped_context(request_id=req.request_id) as request_id:
            repo_root = Path(req.repo_root).resolve()
            repair = RepairContext(max_repairs=req.max_repairs)
            manager = WorkspaceManager(repo_root)
            resolved_base = manager.resolve_commit(req.base_commit)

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
            repo_meta.save(self._archive_dir / f"{request_id}_metadata.json")

            scope = ApprovalScope(approved_paths=list(req.approved_paths))
            guard = TestCommandGuard([req.test_command], list(req.official_test_paths))
            verifier = IndependentVerifier(self._sandbox, guard, manager, req.suite_id)

            # 1. 基线复现校验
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

            ws = manager.create_workspace(resolved_base, owner_request_id=request_id)
            cards = self._build_cards_for_mode(request_id, ws.workspace_id, resolved_base, req, plan_version=1)
            budget = Budget(max_tokens=req.max_budget_tokens, max_tasks=req.max_budget_tasks)
            idem_store = self.get_idempotency_store(request_id) if req.enable_checkpoint else None
            plan_digest = compute_plan_digest(cards, req.approved_paths, req.official_test_paths, req.test_command)

            ckpt = RunCheckpoint(
                request_id=request_id,
                plan_version=1,
                plan_digest=plan_digest,
                base_commit=resolved_base,
                workspace_ref=ws.workspace_id,
                task_states={c.id: TaskStatus.PENDING.value for c in cards},
                config_version=req.config_version,
                source_event="plan_created",
            )
            if req.enable_checkpoint:
                self._save_bundle(request_id, req, cards, 1, None, None, repair)
                ckpt = self.checkpoint_store.save(ckpt)
            if on_progress:
                on_progress("plan.created", {"cards": [c.to_dict() for c in cards], "plan_version": 1})

            if fault_injector is not None:
                fault_injector("after_plan")

            return await self._drive_execution(
                request_id=request_id,
                req=req,
                repo_root=repo_root,
                resolved_base=resolved_base,
                repo_meta=repo_meta,
                scope=scope,
                manager=manager,
                guard=guard,
                verifier=verifier,
                baseline=baseline,
                ws=ws,
                cards=cards,
                budget=budget,
                repair=repair,
                ckpt=ckpt,
                idem_store=idem_store,
                dirty_notice=dirty_notice,
                fault_injector=fault_injector,
                on_progress=on_progress,
                existing_patch=None,
                existing_report=None,
            )

    async def resume(
        self,
        request_id: str,
        *,
        fault_injector: Callable[[str], None] | None = None,
        on_progress: Callable[[str, dict], None] | None = None,
    ) -> ArchivedRepoRun:
        """
        从唯一 RunCheckpoint 恢复中断的仓库任务（19.2.1 & 19.2.5）：
        - 先核对校验和、计划摘要、工作区基线、归档补丁或两阶段写入对账记录；
        - 任何外部篡改或待人工确认操作立即转 needs_human_review，拒绝自动重跑；
        - 恢复已消耗预算与修复次数，复用已成功节点与已冻结补丁，不重复已提交副作用。
        """
        with scoped_context(request_id=request_id):
            ckpt = self.checkpoint_store.load(request_id)
            if ckpt is None:
                raise ResumeBlockedError(f"未找到检查点: {request_id}")

            bundle = self._load_bundle(request_id)
            req = RepoTaskRequest.from_dict(bundle["request"])
            repo_root = Path(req.repo_root).resolve()
            manager = WorkspaceManager(repo_root)
            cards = [TaskCard.from_dict(c) for c in bundle["cards"]]
            archived_patch = PatchArtifact.from_dict(bundle["patch"]) if bundle.get("patch") else None
            archived_report = TestReport.from_dict(bundle["report"]) if bundle.get("report") else None

            expected_digest = compute_plan_digest(
                cards, req.approved_paths, req.official_test_paths, req.test_command
            )
            idem_store = self.get_idempotency_store(request_id)
            recovery = RecoveryManager(manager)

            ok_resume, reason = recovery.can_resume(
                ckpt,
                plan_version=bundle["plan_version"],
                plan_digest=expected_digest,
                config_version=req.config_version,
                archived_diff=archived_patch.unified_diff if archived_patch else None,
                idempotency_store=idem_store,
            )
            if not ok_resume:
                err = TaskError("needs_human_review", f"停止自动恢复并转人工处理：{reason}")
                nodes = {
                    c.id: NodeResult(
                        task_id=c.id,
                        agent=c.agent,
                        plan_version=ckpt.plan_version,
                        status=TaskStatus.NEEDS_HUMAN_REVIEW,
                        stop_reason="needs_human_review",
                        error=err,
                    )
                    for c in cards
                }
                outcome = AggregatedResult(
                    request_id=request_id,
                    overall_status="interrupted",
                    verification="unverified",
                    summary=err.message,
                    nodes=nodes,
                    approval="not_required",
                    error=err,
                )
                repo_meta = RepositoryMetadata(
                    repo_url=req.repo_url,
                    local_path=str(repo_root),
                    license=req.license,
                    base_commit=ckpt.base_commit,
                )
                blocked_run = ArchivedRepoRun(
                    request_id=request_id,
                    repo_root=repo_root,
                    base_commit=ckpt.base_commit,
                    repo_metadata=repo_meta,
                    approval_scope=ApprovalScope(approved_paths=list(req.approved_paths)),
                    repo_context=None,
                    task_cards=cards,
                    outcome=outcome,
                    checkpoint_id=ckpt.checkpoint_id,
                    plan_version=ckpt.plan_version,
                    recovery_count=ckpt.recovery_count + 1,
                )
                self._runs[request_id] = blocked_run
                raise ResumeBlockedError(err.message)

            # 恢复运行态：将上次崩溃时处于 running 的节点转为 interrupted；预算扣除已花及未结算预留额
            restored_states = recovery.restore_task_states(ckpt)
            in_flight_tokens = sum(ckpt.reservations.values())
            budget = Budget(
                max_tokens=req.max_budget_tokens,
                max_tasks=req.max_budget_tasks,
                spent_tokens=ckpt.spent_tokens + in_flight_tokens,
                spent_tasks=ckpt.spent_tasks,
            )
            repair = RepairContext(
                state=RepairState.PATCH,
                repairs_started=ckpt.repairs_started,
                max_repairs=req.max_repairs,
                rounds=[RepairRound(**r) for r in bundle.get("repair_rounds", [])],
            )
            ckpt.task_states = restored_states
            ckpt.running_tasks = []
            ckpt.reservations = {}
            ckpt.spent_tokens = budget.spent_tokens
            ckpt.recovery_count += 1
            ckpt.source_event = "resumed"
            ckpt = self.checkpoint_store.save(ckpt)

            ws = manager.get_workspace(
                ckpt.workspace_ref,
                ckpt.base_commit,
                expected_request_id=request_id,
            )
            scope = ApprovalScope(approved_paths=list(req.approved_paths))
            guard = TestCommandGuard([req.test_command], list(req.official_test_paths))
            verifier = IndependentVerifier(self._sandbox, guard, manager, req.suite_id)
            baseline = verifier.reproduce(
                ckpt.base_commit,
                req.test_command,
                list(req.fail_to_pass),
                list(req.pass_to_pass),
            )
            repo_meta = RepositoryMetadata(
                repo_url=req.repo_url,
                local_path=str(repo_root),
                license=req.license,
                base_commit=ckpt.base_commit,
            )

            return await self._drive_execution(
                request_id=request_id,
                req=req,
                repo_root=repo_root,
                resolved_base=ckpt.base_commit,
                repo_meta=repo_meta,
                scope=scope,
                manager=manager,
                guard=guard,
                verifier=verifier,
                baseline=baseline,
                ws=ws,
                cards=cards,
                budget=budget,
                repair=repair,
                ckpt=ckpt,
                idem_store=idem_store,
                dirty_notice=[],
                fault_injector=fault_injector,
                on_progress=on_progress,
                existing_patch=archived_patch,
                existing_report=archived_report,
            )

    async def _drive_execution(
        self,
        *,
        request_id: str,
        req: RepoTaskRequest,
        repo_root: Path,
        resolved_base: str,
        repo_meta: RepositoryMetadata,
        scope: ApprovalScope,
        manager: WorkspaceManager,
        guard: TestCommandGuard,
        verifier: IndependentVerifier,
        baseline,
        ws,
        cards: list[TaskCard],
        budget: Budget,
        repair: RepairContext,
        ckpt: RunCheckpoint,
        idem_store: IdempotencyStore | None,
        dirty_notice: list[str],
        fault_injector: Callable[[str], None] | None,
        on_progress: Callable[[str, dict], None] | None,
        existing_patch: PatchArtifact | None,
        existing_report: TestReport | None,
    ) -> ArchivedRepoRun:
        log = logger.bind(request_id=request_id)
        freezer = PatchFreezer(manager, guard)
        metrics_parts: list[SessionMetrics] = []
        nodes: dict[str, NodeResult] = {}
        latest_patch: PatchArtifact | None = existing_patch
        latest_report: TestReport | None = existing_report
        dev_test_note = ""
        cleanup_worktree = False

        def save_ckpt(event_name: str) -> None:
            nonlocal ckpt
            if not req.enable_checkpoint:
                return
            ckpt.spent_tokens = budget.spent_tokens
            ckpt.spent_tasks = budget.spent_tasks
            ckpt.reservations = dict(budget.reservations)
            ckpt.repairs_started = repair.repairs_started
            ckpt.idempotency_keys = (
                {k: rec.status for k, rec in idem_store.records.items()}
                if idem_store is not None
                else {}
            )
            ckpt.source_event = event_name
            self._save_bundle(request_id, req, cards, ckpt.plan_version, latest_patch, latest_report, repair)
            ckpt = self.checkpoint_store.save(ckpt)

        try:
            repo_ctx = build_repo_context(
                ws.path,
                req.question,
                base_commit=resolved_base,
                excluded_paths=req.official_test_paths,
            )
            initial_touched = set(idem_store.committed_file_versions()) if idem_store else set()
            if latest_patch is not None:
                initial_touched.update(latest_patch.changed_files)

            session = WorkspaceEditSession(
                manager=manager,
                workspace=ws,
                owned_paths=list(req.approved_paths),
                approval_scope=scope,
                idempotency_store=idem_store,
                request_id=request_id,
                plan_version=ckpt.plan_version,
                fault_injector=fault_injector,
                initial_touched_paths=initial_touched,
            )

            tok_active = repo_workspace_active.set(True)
            try:
                with bind_budget(budget):
                    # 1. 处理前置只读节点（若已在检查点 succeeded 则直接复用，绝不重复调模型！）
                    prior_review_notes = ""
                    for ro_card in cards[:-1]:
                        saved_state = ckpt.task_states.get(ro_card.id)
                        if saved_state == TaskStatus.SUCCEEDED.value and ro_card.id in ckpt.task_results:
                            prior_review_notes = ckpt.task_results[ro_card.id].get("text", "")
                            ro_card.mark_succeeded()
                            nodes[ro_card.id] = NodeResult(
                                task_id=ro_card.id,
                                agent=ro_card.agent,
                                plan_version=ckpt.plan_version,
                                status=TaskStatus.SUCCEEDED,
                                text=prior_review_notes,
                                stop_reason="completed",
                            )
                            continue

                        was_interrupted = saved_state == "interrupted"
                        budget.start_task()
                        ro_card.mark_running()
                        ckpt.task_states[ro_card.id] = TaskStatus.RUNNING.value
                        ckpt.running_tasks = [ro_card.id]
                        save_ckpt("task_started")
                        if on_progress:
                            on_progress("task.started", {"task_id": ro_card.id, "agent": ro_card.agent})

                        ro_res = await self._run_worker_turn(
                            agent_name=ro_card.agent,
                            system="你是一名只读代码定位与审查专家，请指出所有需要修改的文件、函数及边界。",
                            prompt=f"任务需求：{req.question}\n\n{repo_ctx.to_prompt_block()}",
                            tools=[ReadFileTool(ws.path), ListDirTool(ws.path), SearchCodeTool(ws.path)],
                            max_turns=ro_card.tool_policy.max_turns,
                            max_tokens=req.max_output_tokens,
                            fault_injector=fault_injector,
                        )
                        if ro_res.metrics:
                            metrics_parts.append(ro_res.metrics)
                            ckpt.spent_cost += ro_res.metrics.estimated_cost_usd
                            if was_interrupted:
                                ckpt.duplicate_tokens += ro_res.metrics.total_input_tokens + ro_res.metrics.total_output_tokens
                                ckpt.duplicate_cost += ro_res.metrics.estimated_cost_usd

                        ckpt.running_tasks = []
                        if ro_res.stop_reason == "completed":
                            ro_card.mark_succeeded()
                            prior_review_notes = ro_res.text
                            ckpt.task_states[ro_card.id] = TaskStatus.SUCCEEDED.value
                            ckpt.task_results[ro_card.id] = {"text": ro_res.text}
                            nodes[ro_card.id] = NodeResult(
                                task_id=ro_card.id,
                                agent=ro_card.agent,
                                plan_version=ckpt.plan_version,
                                status=TaskStatus.SUCCEEDED,
                                text=ro_res.text,
                                stop_reason="completed",
                            )
                            save_ckpt("task_completed")
                            if on_progress:
                                on_progress("task.done", {"task_id": ro_card.id, "agent": ro_card.agent})
                        else:
                            ro_card.mark_failed(ro_res.stop_reason, "定位审查未正常完成")
                            ckpt.task_states[ro_card.id] = TaskStatus.FAILED.value
                            nodes[ro_card.id] = NodeResult(
                                task_id=ro_card.id,
                                agent=ro_card.agent,
                                plan_version=ckpt.plan_version,
                                status=TaskStatus.FAILED,
                                text=ro_res.text,
                                stop_reason=ro_res.stop_reason,
                                error=ro_card.error,
                            )
                            save_ckpt("task_completed")

                    writer_card = cards[-1]

                    # 2. 若恢复前补丁已冻结且工作区逐字节一致，但验证尚未完成（如测试超时中断），直接复用该冻结补丁进入验证！
                    if (
                        latest_patch is not None
                        and ckpt.latest_patch_id == latest_patch.patch_id
                        and ckpt.verification_state not in {"passed", "failed"}
                    ):
                        assert manager.get_diff(ws) == latest_patch.unified_diff
                        replay = manager.create_workspace(resolved_base)
                        try:
                            manager.apply_diff(replay, latest_patch.unified_diff)
                            from verification.guard import FrozenPatch as _FP
                            if fault_injector is not None:
                                fault_injector("during_verification")
                            verdict = verifier.verify_frozen_patch(baseline, _FP(latest_patch, replay))
                            latest_report = verdict.report
                            dev_test_note = self._check_developer_tests(replay.path, req.official_test_paths)
                        finally:
                            manager.cleanup(replay, force=True)

                        nodes[writer_card.id] = NodeResult(
                            task_id=writer_card.id,
                            agent=writer_card.agent,
                            plan_version=ckpt.plan_version,
                            status=TaskStatus.SUCCEEDED,
                            text=ckpt.task_results.get(writer_card.id, {}).get("text", "复用已冻结补丁完成复验"),
                            stop_reason="completed",
                            artifact_refs=[latest_patch.patch_id] + ([latest_report.report_id] if latest_report else []),
                        )
                        repair.next("ok")
                        if verdict.infra_error or latest_report is None:
                            repair.next("infra_error")
                            ckpt.verification_state = "infra_error"
                        elif latest_report.f2p_passed and verdict.acceptable:
                            repair.next("passed")
                            repair.next("passed")
                            repair.next("ok")
                            repair.best_patch_id = latest_patch.patch_id
                            ckpt.latest_report_id = latest_report.report_id
                            ckpt.verification_state = "passed"
                            ckpt.approvals[latest_patch.patch_id] = "pending"
                        else:
                            ckpt.verification_state = "failed"
                            if not latest_report.f2p_passed:
                                repair.next("failed")
                                repair.next(
                                    "retry" if repair.can_retry() else "exhausted",
                                    budget_available=budget.available > 0,
                                )
                            else:
                                repair.next("passed")
                                repair.next("failed", budget_available=budget.available > 0)
                        save_ckpt("verification_completed")

                    # 3. 常规或继续修复循环
                    round_feedback = ""
                    if repair.state == RepairState.PATCH and latest_patch is not None and latest_report is not None:
                        round_feedback = self._format_repair_feedback(latest_patch, latest_report)

                    round_no = len(repair.rounds)
                    while repair.state == RepairState.PATCH:
                        round_no += 1
                        task_id = writer_card.id if round_no == 1 else f"{writer_card.id}_repair_{round_no - 1}"
                        was_interrupted = ckpt.task_states.get(task_id) == "interrupted"
                        session.bind_task(task_id, ckpt.plan_version)

                        try:
                            if not was_interrupted:
                                budget.start_task()
                        except BudgetExceeded as exc:
                            repair.state = RepairState.FAILED
                            ckpt.task_states[task_id] = TaskStatus.SKIPPED.value
                            nodes[task_id] = NodeResult(
                                task_id=task_id,
                                agent="code_writer",
                                plan_version=ckpt.plan_version,
                                status=TaskStatus.SKIPPED,
                                stop_reason="budget_exhausted",
                                error=TaskError("budget_exhausted", str(exc)),
                            )
                            save_ckpt("task_completed")
                            break

                        ckpt.task_states[task_id] = TaskStatus.RUNNING.value
                        ckpt.running_tasks = [task_id]
                        save_ckpt("task_started")
                        if on_progress:
                            on_progress("task.started", {"task_id": task_id, "agent": "code_writer"})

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
                        try:
                            loop_res = await self._run_worker_turn(
                                agent_name="code_writer",
                                system=_SINGLE_EXECUTOR_SYSTEM,
                                prompt="\n\n".join(prompt_parts),
                                tools=edit_tools,
                                max_turns=req.max_turns_per_round,
                                max_tokens=req.max_output_tokens,
                                fault_injector=fault_injector,
                            )
                        except BudgetExceeded as exc:
                            ckpt.running_tasks = []
                            ckpt.task_states[task_id] = TaskStatus.FAILED.value
                            repair.state = RepairState.FAILED
                            nodes[task_id] = NodeResult(
                                task_id=task_id,
                                agent="code_writer",
                                plan_version=ckpt.plan_version,
                                status=TaskStatus.FAILED,
                                stop_reason="budget_exhausted",
                                error=TaskError("budget_exhausted", str(exc)),
                            )
                            save_ckpt("task_completed")
                            break

                        ckpt.running_tasks = []
                        ckpt.duplicate_tool_calls += session.duplicate_tool_calls
                        session.duplicate_tool_calls = 0

                        round_tokens = 0
                        round_cost = 0.0
                        if loop_res.metrics is not None:
                            metrics_parts.append(loop_res.metrics)
                            round_tokens = loop_res.metrics.total_input_tokens + loop_res.metrics.total_output_tokens
                            round_cost = loop_res.metrics.estimated_cost_usd
                            ckpt.spent_cost += round_cost
                            if was_interrupted:
                                ckpt.duplicate_tokens += round_tokens
                                ckpt.duplicate_cost += round_cost

                        if loop_res.stop_reason != "completed":
                            ckpt.task_states[task_id] = TaskStatus.FAILED.value
                            nodes[task_id] = NodeResult(
                                task_id=task_id,
                                agent="code_writer",
                                plan_version=ckpt.plan_version,
                                status=TaskStatus.FAILED,
                                text=loop_res.text,
                                stop_reason=loop_res.stop_reason,
                                error=TaskError(loop_res.stop_reason, f"编辑轮未正常完成：{loop_res.stop_reason}"),
                            )
                            repair.next("empty")
                            save_ckpt("task_completed")
                            break

                        ckpt.task_states[task_id] = TaskStatus.SUCCEEDED.value
                        ckpt.task_results[task_id] = {"text": loop_res.text}
                        save_ckpt("task_completed")

                        # 冻结补丁（生成全新 patch_id 并先写 patch_frozen 检查点，再进独立验证！）
                        verdict: Verdict | None = None
                        freeze_error: str | None = None
                        try:
                            with freezer.freeze(ws, scope, session.net_changed_files(), task_id) as frozen:
                                latest_patch = frozen.artifact
                                ckpt.latest_patch_id = latest_patch.patch_id
                                ckpt.patch_hash = latest_patch.content_hash
                                ckpt.verification_state = "running"
                                save_ckpt("patch_frozen")

                                if fault_injector is not None:
                                    fault_injector("during_verification")

                                verdict = verifier.verify_frozen_patch(baseline, frozen)
                                latest_report = verdict.report
                                dev_test_note = self._check_developer_tests(frozen.snapshot.path, req.official_test_paths)
                        except (ValueError, WorkspaceError) as exc:
                            freeze_error = str(exc)

                        if freeze_error is not None or latest_patch is None or verdict is None:
                            ckpt.task_states[task_id] = TaskStatus.FAILED.value
                            nodes[task_id] = NodeResult(
                                task_id=task_id,
                                agent="code_writer",
                                plan_version=ckpt.plan_version,
                                status=TaskStatus.FAILED,
                                text=loop_res.text,
                                stop_reason="invalid_patch",
                                error=TaskError("invalid_patch", freeze_error or "未生成有效补丁"),
                            )
                            repair.next("empty")
                            save_ckpt("verification_completed")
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
                            ckpt.latest_report_id = latest_report.report_id

                        nodes[task_id] = NodeResult(
                            task_id=task_id,
                            agent="code_writer",
                            plan_version=ckpt.plan_version,
                            status=TaskStatus.SUCCEEDED,
                            text=loop_res.text,
                            stop_reason="completed",
                            artifact_refs=refs,
                        )
                        if on_progress:
                            on_progress("task.done", {"task_id": task_id, "agent": "code_writer"})

                        repair.next("ok")  # PATCH -> TARGET_TEST
                        if verdict.infra_error or latest_report is None:
                            repair.next("infra_error")
                            ckpt.verification_state = "infra_error"
                            save_ckpt("verification_completed")
                            break

                        if not latest_report.f2p_passed:
                            ckpt.verification_state = "failed"
                            repair.next("failed")
                            next_state = repair.next(
                                "retry" if repair.can_retry() else "exhausted",
                                budget_available=budget.available > 0,
                            )
                            save_ckpt("verification_completed")
                            if next_state == RepairState.PATCH:
                                round_feedback = self._format_repair_feedback(latest_patch, latest_report)
                            continue

                        repair.next("passed")  # TARGET_TEST -> REGRESSION_TEST
                        if not verdict.acceptable:
                            ckpt.verification_state = "failed"
                            next_state = repair.next("failed", budget_available=budget.available > 0)
                            save_ckpt("verification_completed")
                            if next_state == RepairState.PATCH:
                                round_feedback = self._format_repair_feedback(latest_patch, latest_report)
                            continue

                        repair.next("passed")
                        repair.next("ok")
                        repair.best_patch_id = latest_patch.patch_id
                        ckpt.verification_state = "passed"
                        ckpt.approvals[latest_patch.patch_id] = "pending"
                        writer_card.mark_succeeded()
                        save_ckpt("verification_completed")
                        break
            finally:
                repo_workspace_active.reset(tok_active)

            # 正常跑完终态（非中途未捕获崩溃）后可安全回收临时 worktree（INFRA_ERROR 保留现场以便 resume 复验）
            cleanup_worktree = repair.state != RepairState.INFRA_ERROR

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
            unverified = ["尚未人工采纳写回原仓库"]
            if isinstance(self._sandbox, LocalPytestExecutor):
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
                checkpoint_id=ckpt.checkpoint_id,
                plan_version=ckpt.plan_version,
                recovery_count=ckpt.recovery_count,
                duplicate_tool_calls=ckpt.duplicate_tool_calls,
                duplicate_tokens=ckpt.duplicate_tokens,
                duplicate_cost=ckpt.duplicate_cost,
            )
            self._runs[request_id] = archived
            log.info(
                "repo_task_finished",
                overall_status=outcome.overall_status,
                verification=outcome.verification,
                approval=outcome.approval,
                repairs=repair.repairs_started,
                recovery_count=ckpt.recovery_count,
            )
            return archived
        finally:
            if cleanup_worktree:
                manager.cleanup(ws, force=True)

    async def _run_worker_turn(
        self,
        *,
        agent_name: str,
        system: str,
        prompt: str,
        tools: list,
        max_turns: int,
        max_tokens: int,
        fault_injector: Callable[[str], None] | None = None,
    ):
        reg = ToolRegistry()
        reg.register(get_skill_guide_tool())
        for t in tools:
            reg.register(t)
        full_sys = f"{system}\n\n{UNTRUSTED_DATA_PROMPT}\n\n{SKILL_INDEX}"
        executor = ToolExecutor(reg, agent_name=agent_name, guardrails=get_guardrails())
        raw_provider = self._provider_factory()
        provider = (
            _FaultInjectorProvider(raw_provider, fault_injector)
            if fault_injector is not None
            else raw_provider
        )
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

    def _record_approval_checkpoint(self, request_id: str, patch_id: str, status: str) -> None:
        try:
            ckpt = self.checkpoint_store.load(request_id)
        except ValueError:
            ckpt = None
        if ckpt is not None:
            ckpt.approvals[patch_id] = status
            ckpt.source_event = "approval_updated"
            saved = self.checkpoint_store.save(ckpt)
            if request_id in self._runs:
                self._runs[request_id].checkpoint_id = saved.checkpoint_id

    def decide(
        self,
        request_id: str,
        *,
        patch_id: str,
        action: Literal["accept", "reject"],
    ) -> ArchivedRepoRun:
        archived = self._runs.get(request_id)
        if archived is None:
            raise KeyError(f"未找到运行记录: {request_id}")
        if archived.patch is None or archived.patch.patch_id != patch_id:
            raise ValueError("patch_id 与归档候选不匹配")

        if action == "reject":
            if archived.outcome.approval == "accepted":
                raise ValueError("已采纳应用的补丁不能直接标记为拒绝")
            archived.outcome.approval = "rejected"
            self._record_approval_checkpoint(request_id, patch_id, "rejected")
            return archived

        if archived.outcome.approval == "accepted":
            return archived
        if archived.outcome.verification != "passed" or archived.outcome.overall_status != "completed":
            raise ValueError("未通过独立验证的补丁禁止采纳应用")
        if hashlib.sha256(archived.patch.unified_diff.encode("utf-8")).hexdigest() != archived.patch.content_hash:
            raise ValueError("归档补丁哈希校验失败")

        if self._refresh_stale_state(archived):
            self._record_approval_checkpoint(request_id, patch_id, "stale")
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
            self._record_approval_checkpoint(request_id, patch_id, "stale")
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
        self._record_approval_checkpoint(request_id, patch_id, "accepted")
        return archived


_default_repo_runner: RepoTaskRunner | None = None


def get_repo_runner() -> RepoTaskRunner:
    global _default_repo_runner
    if _default_repo_runner is None:
        _default_repo_runner = RepoTaskRunner()
    return _default_repo_runner
