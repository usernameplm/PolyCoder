# coordinator/recovery.py
"""
故障恢复校验与状态重建（19.2.5）。

恢复前按顺序校验：
  1. 检查点自身 SHA-256 校验和；
  2. 独立归档的 plan_version 与 plan_digest（防止篡改或旧检查点覆盖新计划）；
  3. config_version 一致性；
  4. 非幂等外部待确认操作拦截；
  5. Git worktree 基线、归属 request_id 与实际改动内容（对比归档补丁或已对账的幂等写入记录）。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from coordinator.idempotency import IdempotencyStore
from coordinator.run_checkpoint import RunCheckpoint
from coordinator.task_card import TaskCard
from workspace.manager import WorkspaceError, WorkspaceManager


def compute_plan_digest(
    cards: list[TaskCard],
    approved_paths: list[str],
    official_test_paths: list[str],
    test_command: str,
) -> str:
    """从归档的任务图、节点输入、授权范围和验收条件计算确定性摘要。"""
    payload = {
        "cards": [
            {
                "id": c.id,
                "agent": c.agent,
                "input": c.input,
                "depends_on": list(c.depends_on),
                "goal": c.goal,
                "owned_paths": list(c.owned_paths),
                "acceptance_criteria": list(c.acceptance_criteria),
            }
            for c in cards
        ],
        "approved_paths": sorted(approved_paths),
        "official_test_paths": sorted(official_test_paths),
        "test_command": test_command.strip(),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _disk_sha256(path: Path) -> str:
    if not path.exists() and not path.is_symlink():
        return "<absent>"
    if path.is_symlink() or not path.is_file():
        return "<special>"
    return hashlib.sha256(path.read_bytes()).hexdigest()


class RecoveryManager:
    def __init__(self, workspace_manager: WorkspaceManager):
        self.workspace_manager = workspace_manager

    def can_resume(
        self,
        ckpt: RunCheckpoint,
        *,
        plan_version: int,
        plan_digest: str,
        config_version: str,
        archived_diff: str | None,
        idempotency_store: IdempotencyStore | None = None,
    ) -> tuple[bool, str]:
        """恢复前的完整性与版本检查；任何不一致均拒绝自动恢复并转人工。"""
        if ckpt.compute_checksum() != ckpt.checksum:
            return False, "检查点校验失败"
        if not plan_digest or (ckpt.plan_version, ckpt.plan_digest) != (plan_version, plan_digest):
            return False, "计划已变化"
        if ckpt.config_version != config_version:
            return False, "执行配置已变化"
        if ckpt.pending_external_ops:
            return False, "存在待人工确认的非幂等外部操作"

        try:
            ws = self.workspace_manager.get_workspace(
                ckpt.workspace_ref,
                ckpt.base_commit,
                expected_request_id=ckpt.request_id if (self.workspace_manager.worktree_root / ".owners" / f"{ckpt.workspace_ref}.json").is_file() else None,
            )
            if idempotency_store is not None:
                ok_idem, reason = idempotency_store.reconcile_workspace(ws.path)
                if not ok_idem:
                    return False, reason
            change = self.workspace_manager.collect(ws)
            actual = change.diff
        except WorkspaceError as e:
            return False, f"worktree 校验失败: {e}"

        if ckpt.latest_patch_id:
            if not archived_diff or actual != archived_diff:
                return False, "工作区与归档补丁不一致"
            if hashlib.sha256(actual.encode("utf-8")).hexdigest() != ckpt.patch_hash:
                return False, "补丁内容与检查点不一致"
        elif actual:
            # 尚未冻结 PatchArtifact 时若工作区已有改动，必须全部能由已对账的幂等写入记录精确解释
            if idempotency_store is None or archived_diff or ckpt.patch_hash:
                return False, "存在未确认的变更"
            committed = idempotency_store.committed_file_versions()
            if not committed or not set(change.files).issubset(set(committed)):
                return False, "存在未确认的外部文件变更"
            for rel_file in change.files:
                if _disk_sha256(ws.path / rel_file) != committed.get(rel_file):
                    return False, f"文件 {rel_file} 内容与工具幂等审计记录不一致"
        elif archived_diff or ckpt.patch_hash:
            return False, "归档补丁与检查点状态不一致"

        return True, "版本一致，继续核对节点证据"

    def restore_task_states(self, ckpt: RunCheckpoint) -> dict[str, str]:
        """恢复任务状态：running 标记为 interrupted。"""
        states = dict(ckpt.task_states)
        for task_id in ckpt.running_tasks:
            if states.get(task_id) == "running":
                states[task_id] = "interrupted"
        return states
