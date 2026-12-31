# verification/guard.py
"""
测试命令完整性校验与补丁冻结（18.3.7）。
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from coordinator.artifacts import PatchArtifact
from workspace.manager import WorkspaceInfo, WorkspaceManager
from workspace.metadata import ApprovalScope


class TestCommandGuard:
    """防止智能体篡改官方裁决测试命令或受保护测试文件。"""
    __test__ = False

    def __init__(self, allowed_commands: list[str], official_test_paths: list[str]):
        if not allowed_commands or not official_test_paths:
            raise ValueError("必须预先指定命令和受保护的裁决文件")
        self.allowed_commands = {cmd.strip() for cmd in allowed_commands if cmd.strip()}
        self.official_test_paths = frozenset(p.strip() for p in official_test_paths if p.strip())
        if not self.allowed_commands or not self.official_test_paths:
            raise ValueError("必须预先指定非空命令和受保护的裁决文件")

    def validate(self, command: str) -> str:
        """校验命令是否在白名单内，返回规范化命令。"""
        normalized = command.strip()
        if normalized not in self.allowed_commands:
            raise ValueError(
                f"测试命令不在白名单内: {normalized}。"
                f"允许: {sorted(self.allowed_commands)}"
            )
        return normalized

    def is_official_test_modified(self, changed_files: list[str]) -> bool:
        return any(
            path == entry or path.startswith(entry.rstrip("/") + "/")
            for path in changed_files
            for entry in self.official_test_paths
        )


@dataclass(frozen=True)
class FrozenPatch:
    artifact: PatchArtifact
    snapshot: WorkspaceInfo


class PatchFreezer:
    """在干净基线 worktree 上应用交付补丁并校验往返一致性，绝不直接复制开发目录。"""

    def __init__(self, manager: WorkspaceManager, guard: TestCommandGuard):
        self.manager = manager
        self.guard = guard

    @contextmanager
    def freeze(
        self,
        workspace: WorkspaceInfo,
        scope: ApprovalScope,
        expected_files: set[str],
        author_task: str,
    ) -> Iterator[FrozenPatch]:
        """调用方先停止写入。expected_files 来自编辑工具的实际净变更记录。"""
        change = self.manager.collect(workspace)
        if not change.diff or set(change.files) != set(expected_files):
            raise ValueError("空补丁或变更清单与编辑记录不一致")
        scope.validate_diff(change.files, change.lines)
        if self.guard.is_official_test_modified(change.files):
            raise ValueError("独立测试或配置发生变化")
        artifact = PatchArtifact.create(
            workspace.base_commit,
            workspace.workspace_id,
            change.files,
            change.diff,
            author_task,
        )
        replay = self.manager.create_workspace(workspace.base_commit)
        try:
            self.manager.apply_diff(replay, artifact.unified_diff)
            if self.manager.collect(replay) != change:
                raise ValueError("交付补丁与复验工作区不一致")
            yield FrozenPatch(artifact, replay)
        finally:
            self.manager.cleanup(replay, force=True)
