# evaluation/task_filter.py
"""
任务筛选与不稳定任务标记（18.4.5）。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class TaskExclusionReason(str, Enum):
    ENV_BUILD_FAILED = "env_build_failed"
    BASELINE_FAILED = "baseline_failed"
    FLAKY_TEST = "flaky_test"
    LICENSE_RESTRICTED = "license_restricted"
    TOOL_INCOMPATIBLE = "tool_incompatible"


@dataclass
class TaskFilterRecord:
    task_id: str
    included: bool
    reason: TaskExclusionReason | None = None
    details: str = ""


class TaskFilter:
    """记录任务筛选过程，确保可复核。"""

    def __init__(self):
        self.records: list[TaskFilterRecord] = []

    def include(self, task_id: str) -> None:
        self.records.append(TaskFilterRecord(task_id=task_id, included=True))

    def exclude(self, task_id: str, reason: TaskExclusionReason, details: str = "") -> None:
        self.records.append(TaskFilterRecord(
            task_id=task_id,
            included=False,
            reason=reason,
            details=details,
        ))

    def summary(self) -> dict:
        included = [r for r in self.records if r.included]
        excluded = [r for r in self.records if not r.included]
        by_reason: dict[str, int] = {}
        for r in excluded:
            key = r.reason.value if r.reason else "unknown"
            by_reason[key] = by_reason.get(key, 0) + 1
        return {
            "total": len(self.records),
            "included": len(included),
            "excluded": len(excluded),
            "exclusion_by_reason": by_reason,
        }

    def report(self) -> str:
        """生成筛选报告。"""
        lines = ["# 任务筛选报告", ""]
        for r in self.records:
            if r.included:
                lines.append(f"- [纳入] {r.task_id}")
            else:
                lines.append(
                    f"- [排除] {r.task_id}：{r.reason.value if r.reason else 'unknown'}。{r.details}"
                )
        return "\n".join(lines)
