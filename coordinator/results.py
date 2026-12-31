# coordinator/results.py
"""
结构化任务结果与聚合状态（18.1.2）。

分开表达四件事：
1. 工具调用结果（ToolOutcome）
2. 节点交付状态（NodeResult / TaskStatus）
3. 独立验证结论（AggregatedResult.verification）
4. 人工采纳状态（AggregatedResult.approval）
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Literal

OverallStatus = Literal["completed", "partial", "failed", "cancelled", "interrupted"]
VerificationState = Literal["not_required", "unverified", "passed", "failed", "infra_error"]
ApprovalState = Literal["not_required", "pending", "accepted", "rejected", "stale"]


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    NEEDS_HUMAN_REVIEW = "needs_human_review"


@dataclass
class TaskError:
    code: str
    message: str
    retryable: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ToolOutcome:
    content: str
    exit_code: int | None = None    # 普通读取工具无退出码
    error: TaskError | None = None  # 调用异常、超时、参数错误等

    @property
    def ok(self) -> bool:
        return self.error is None and self.exit_code in (None, 0)


@dataclass
class NodeResult:
    task_id: str
    status: TaskStatus
    text: str = ""
    error: TaskError | None = None
    stop_reason: str = ""
    artifact_refs: list[str] = field(default_factory=list)
    agent: str = ""
    plan_version: int = 1

    @property
    def is_success(self) -> bool:
        return self.status == TaskStatus.SUCCEEDED

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "agent": self.agent,
            "plan_version": self.plan_version,
            "status": self.status.value,
            "text": self.text,
            "stop_reason": self.stop_reason,
            "error": self.error.to_dict() if self.error is not None else None,
            "artifact_refs": list(self.artifact_refs),
        }


@dataclass
class AggregatedResult:
    request_id: str
    overall_status: OverallStatus
    verification: VerificationState
    summary: str
    nodes: dict[str, NodeResult]
    patch_id: str | None = None
    test_report_id: str | None = None
    approval: ApprovalState = "not_required"
    error: TaskError | None = None

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "overall_status": self.overall_status,
            "verification": self.verification,
            "approval": self.approval,
            "summary": self.summary,
            "patch_id": self.patch_id,
            "test_report_id": self.test_report_id,
            "error": self.error.to_dict() if self.error is not None else None,
            "nodes": {tid: node.to_dict() for tid, node in self.nodes.items()},
        }
