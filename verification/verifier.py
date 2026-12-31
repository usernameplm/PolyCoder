# verification/verifier.py
"""
独立验证器：对冻结补丁执行确定性测试裁决（18.4.3）。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Protocol

from coordinator.artifacts import TestReport
from execution.sandbox import SandboxResult
from verification.guard import FrozenPatch, TestCommandGuard
from workspace.manager import WorkspaceManager


class ExecutorProtocol(Protocol):
    image: str

    def run(self, workspace_path: str | object, command: str) -> SandboxResult:
        ...


class InvalidRun(RuntimeError):
    """没有足够的执行证据，不能判定通过。"""


@dataclass(frozen=True)
class Baseline:
    base_commit: str
    image: str
    suite_id: str
    command: str
    targets: tuple[str, ...]
    regressions: tuple[str, ...]
    results: dict[str, str]
    exit_code: int


@dataclass
class Verdict:
    reason: str
    report: TestReport | None = None
    infra_error: bool = False

    @property
    def acceptable(self) -> bool:
        return not self.infra_error and self.report is not None and self.report.is_acceptable


class IndependentVerifier:
    """独立测试裁决器。"""

    def __init__(
        self,
        sandbox: ExecutorProtocol,
        command_guard: TestCommandGuard,
        manager: WorkspaceManager,
        suite_id: str,
    ):
        self.sandbox = sandbox
        self.command_guard = command_guard
        self.manager = manager
        self.suite_id = suite_id

    @staticmethod
    def _parse_results(run: SandboxResult, expected: set[str]) -> dict[str, str]:
        if run.timeout or run.resource_terminated or run.exit_code not in (0, 1):
            raise InvalidRun("执行超时、资源终止或 pytest 未正常结束")
        try:
            report = json.loads(run.report_json or "")
            if report["exitcode"] != run.exit_code:
                raise InvalidRun("退出码与报告不一致")
            if any(c["outcome"] == "failed" for c in report.get("collectors", [])):
                raise InvalidRun("收集用例失败")
            results: dict[str, str] = {}
            for case in report["tests"]:
                key, state = case["nodeid"], case["outcome"]
                if key in results or state not in ("passed", "failed"):
                    raise InvalidRun("用例重复、跳过或发生错误")
                results[key] = state
        except (ValueError, TypeError, KeyError) as exc:
            raise InvalidRun("测试报告缺失或格式错误") from exc
        if not expected or set(results) != expected:
            raise InvalidRun("用例集合与预设清单不一致")
        if (run.exit_code == 1) != ("failed" in results.values()):
            raise InvalidRun("用例状态与退出码不一致")
        return results

    def reproduce(
        self,
        base_commit: str,
        command: str,
        fail_to_pass: list[str],
        pass_to_pass: list[str],
    ) -> Baseline:
        """编辑前执行；环境不可用和缺陷未复现分别处理。"""
        expected = set(fail_to_pass + pass_to_pass)
        if not fail_to_pass or not pass_to_pass or len(expected) != len(fail_to_pass) + len(pass_to_pass):
            raise ValueError("目标与回归集合必须非空、无重复且互斥")
        command = self.command_guard.validate(command)
        clean = self.manager.create_workspace(base_commit)
        try:
            run = self.sandbox.run(clean.path, command)
            cases = self._parse_results(run, expected)
        finally:
            self.manager.cleanup(clean, force=True)
        if any(cases[t] != "failed" for t in fail_to_pass):
            raise ValueError("目标缺陷未复现")
        if any(cases[t] != "passed" for t in pass_to_pass):
            raise ValueError("基线已有回归失败")
        return Baseline(
            clean.base_commit,
            self.sandbox.image,
            self.suite_id,
            command,
            tuple(fail_to_pass),
            tuple(pass_to_pass),
            cases,
            run.exit_code,
        )

    def verify_frozen_patch(self, baseline: Baseline, frozen: FrozenPatch) -> Verdict:
        patch, ws = frozen.artifact, frozen.snapshot
        if (baseline.image, baseline.suite_id) != (self.sandbox.image, self.suite_id):
            return Verdict("镜像或测试清单已变化，请重新跑基线", infra_error=True)
        if ws.base_commit != baseline.base_commit or patch.base_commit != baseline.base_commit:
            return Verdict("补丁与基线不匹配")
        if not patch.unified_diff or hashlib.sha256(patch.unified_diff.encode("utf-8")).hexdigest() != patch.content_hash:
            return Verdict("补丁为空或内容已变化")
        if self.manager.get_diff(ws) != patch.unified_diff:
            return Verdict("复验目录与补丁不一致")
        command = self.command_guard.validate(baseline.command)
        run = self.sandbox.run(ws.path, command)
        try:
            cases = self._parse_results(run, set(baseline.results))
        except InvalidRun as exc:
            return Verdict(str(exc), infra_error=True)
        if self.manager.get_diff(ws) != patch.unified_diff:
            return Verdict("执行期间候选发生变化")
        report = TestReport(
            report_id=uuid.uuid4().hex,
            task_id=patch.author_task,
            patch_id=patch.patch_id,
            base_commit=patch.base_commit,
            content_hash=patch.content_hash,
            command=command,
            environment={"image": baseline.image, "suite": baseline.suite_id},
            baseline_result=baseline.results,
            baseline_exit_code=baseline.exit_code,
            target_result={t: cases[t] for t in baseline.targets},
            regression_result={t: cases[t] for t in baseline.regressions},
            exit_code=run.exit_code,
            fail_to_pass=list(baseline.targets),
            pass_to_pass=list(baseline.regressions),
        )
        return Verdict("通过" if report.is_acceptable else "目标未修复或回归失败", report)
