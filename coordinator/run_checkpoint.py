# coordinator/run_checkpoint.py
"""
唯一的运行级执行检查点（RunCheckpoint，19.2.1–19.2.2）。

支持：
  - 保存请求标识、计划版本与计划摘要、基线与工作区、节点状态与结果引用、最新补丁 ID 与哈希、
    已消耗与在途预留预算、已使用修复轮次、重规划次数、幂等键、审批状态及恢复开销；
  - 保存前自动经 CheckpointSanitizer 脱敏，再计算正文 SHA-256 校验值并原子替换；
  - 阻止旧 plan_version 覆盖已落盘的新计划检查点；
  - 损坏、截断或请求不符时显式抛 ValueError 转人工检查，绝不静默退回重跑。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path


@dataclass
class RunCheckpoint:
    request_id: str
    plan_version: int
    plan_digest: str
    base_commit: str
    workspace_ref: str
    task_states: dict[str, str] = field(default_factory=dict)
    task_results: dict[str, dict] = field(default_factory=dict)
    latest_patch_id: str = ""
    patch_hash: str = ""
    latest_report_id: str = ""
    verification_state: str = "unverified"
    spent_tokens: int = 0
    spent_tasks: int = 0
    reservations: dict[str, int] = field(default_factory=dict)
    repairs_started: int = 0
    spent_cost: float = 0.0
    replan_count: int = 0
    running_tasks: list[str] = field(default_factory=list)
    idempotency_keys: dict[str, str] = field(default_factory=dict)
    approvals: dict[str, str] = field(default_factory=dict)
    pending_external_ops: list[dict] = field(default_factory=list)
    recovery_count: int = 0
    duplicate_tool_calls: int = 0
    duplicate_tokens: int = 0
    duplicate_cost: float = 0.0
    config_version: str = "v1"
    checkpoint_id: str = field(default_factory=lambda: f"ckpt_{uuid.uuid4().hex[:12]}")
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    source_event: str = ""
    checksum: str = ""

    def compute_checksum(self) -> str:
        data = asdict(self)
        data.pop("checksum", None)  # 写入与读回时都只计算正文，不能把校验值本身算进去
        payload = json.dumps(data, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def finalize(self) -> None:
        self.checksum = self.compute_checksum()


class CheckpointStore:
    """检查点存储，原子写入 + 脱敏 + 版本单调保护。"""

    def __init__(self, root: str | Path = "checkpoints/runs/"):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, request_id: str) -> Path:
        return self.root / f"{request_id}.json"

    def save(self, ckpt: RunCheckpoint) -> RunCheckpoint:
        from coordinator.checkpoint_sanitizer import CheckpointSanitizer

        path = self._path(ckpt.request_id)
        if path.exists():
            existing = self.load(ckpt.request_id)
            if existing is not None and ckpt.plan_version < existing.plan_version:
                raise ValueError(
                    f"拒绝用旧计划版本 v{ckpt.plan_version} 覆盖已有新计划版本 v{existing.plan_version}"
                )

        sanitized = CheckpointSanitizer().sanitize(ckpt)
        sanitized.finalize()
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(asdict(sanitized), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(path)
        return sanitized

    def load(self, request_id: str) -> RunCheckpoint | None:
        path = self._path(request_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            ckpt = RunCheckpoint(**data)
            if ckpt.request_id != request_id or ckpt.checksum != ckpt.compute_checksum():
                raise ValueError("检查点与请求不符或记录已损坏，转人工检查")
            return ckpt
        except (json.JSONDecodeError, TypeError, KeyError) as exc:
            raise ValueError("无法解析检查点，不能按新任务自动重跑") from exc

    def delete(self, request_id: str) -> None:
        self._path(request_id).unlink(missing_ok=True)
