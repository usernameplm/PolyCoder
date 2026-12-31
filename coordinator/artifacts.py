# coordinator/artifacts.py
"""
结构化协同产物：PatchArtifact、ReviewReport、TestReport、EvidenceRef（18.2.8）。

所有产物都是 dataclass，可 JSON 序列化/反序列化，便于下游角色按确定字段消费与独立验证。
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime


@dataclass
class EvidenceRef:
    """统一证据引用。"""
    kind: str          # knowledge | tool_log | command_output | approval
    ref_id: str
    summary: str = ""
    url: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "EvidenceRef":
        return cls(**data)


@dataclass
class PatchArtifact:
    """一次代码修改的完整记录。"""
    patch_id: str
    base_commit: str
    workspace_id: str
    changed_files: list[str]
    unified_diff: str
    content_hash: str
    author_task: str
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @classmethod
    def create(
        cls,
        base_commit: str,
        workspace_id: str,
        changed_files: list[str],
        unified_diff: str,
        author_task: str,
    ) -> "PatchArtifact":
        content_hash = hashlib.sha256(unified_diff.encode("utf-8")).hexdigest()
        return cls(
            patch_id=f"patch_{uuid.uuid4().hex[:12]}",
            base_commit=base_commit,
            workspace_id=workspace_id,
            changed_files=list(changed_files),
            unified_diff=unified_diff,
            content_hash=content_hash,
            author_task=author_task,
        )

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "PatchArtifact":
        obj = cls(**data)
        expected = hashlib.sha256(obj.unified_diff.encode("utf-8")).hexdigest()
        if obj.content_hash != expected:
            raise ValueError("PatchArtifact content_hash 与 unified_diff 不一致")
        return obj


@dataclass
class ReviewIssue:
    """一条审查发现。"""
    severity: str      # critical | high | medium | low | info
    category: str      # security | reliability | performance | style | logic
    file: str
    line_start: int = 0
    line_end: int = 0
    symbol: str = ""
    message: str = ""
    evidence: str = ""
    suggestion: str = ""
    confidence: float = 0.5


@dataclass
class ReviewReport:
    """代码审查报告。审查结论不能代替测试通过。"""
    report_id: str
    task_id: str
    patch_id: str
    base_commit: str
    content_hash: str
    issues: list[ReviewIssue] = field(default_factory=list)
    summary: str = ""
    evidence_refs: list[EvidenceRef] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @property
    def has_blocking_issues(self) -> bool:
        return any(i.severity in ("critical", "high") for i in self.issues)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ReviewReport":
        copied = dict(data)
        copied["issues"] = [ReviewIssue(**i) if isinstance(i, dict) else i for i in copied.get("issues", [])]
        copied["evidence_refs"] = [EvidenceRef(**e) if isinstance(e, dict) else e for e in copied.get("evidence_refs", [])]
        return cls(**copied)


@dataclass
class TestReport:
    """测试执行报告。"""
    __test__ = False

    report_id: str
    task_id: str
    patch_id: str
    base_commit: str
    content_hash: str
    command: str
    environment: dict
    baseline_result: dict = field(default_factory=dict)
    target_result: dict = field(default_factory=dict)
    regression_result: dict = field(default_factory=dict)
    baseline_exit_code: int | None = None
    exit_code: int | None = None
    log_ref: str = ""
    timeout: bool = False
    resource_terminated: bool = False
    fail_to_pass: list[str] = field(default_factory=list)
    pass_to_pass: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @property
    def f2p_passed(self) -> bool:
        """目标缺陷是否由失败转为通过。"""
        return bool(self.fail_to_pass) and all(
            self.baseline_result.get(t) == "failed" and self.target_result.get(t) == "passed"
            for t in self.fail_to_pass
        )

    @property
    def p2p_passed(self) -> bool:
        """既有通过测试是否未回归。"""
        return bool(self.pass_to_pass) and all(
            self.baseline_result.get(t) == "passed" and self.regression_result.get(t) == "passed"
            for t in self.pass_to_pass
        )

    @property
    def is_acceptable(self) -> bool:
        return (
            self.baseline_exit_code == 1 and self.exit_code == 0
            and not self.timeout and not self.resource_terminated
            and self.f2p_passed and self.p2p_passed
        )

    def failed_cases(self) -> list[str]:
        """返回本次候选中仍失败的目标或回归用例列表，供修复执行者直接按字段读取。"""
        bad = [t for t in self.fail_to_pass if self.target_result.get(t) != "passed"]
        bad.extend(t for t in self.pass_to_pass if self.regression_result.get(t) != "passed")
        return bad

    def to_dict(self) -> dict:
        return {
            **asdict(self),
            "f2p_passed": self.f2p_passed,
            "p2p_passed": self.p2p_passed,
            "is_acceptable": self.is_acceptable,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TestReport":
        copied = {
            k: v for k, v in data.items()
            if k not in {"f2p_passed", "p2p_passed", "is_acceptable"}
        }
        return cls(**copied)
