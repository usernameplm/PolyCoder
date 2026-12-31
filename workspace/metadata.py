# workspace/metadata.py
"""
仓库元数据与审批范围（18.3.4）。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path


@dataclass
class RepositoryMetadata:
    """仓库来源与许可信息。"""
    repo_url: str = ""
    local_path: str = ""
    license: str = ""
    license_file: str = ""
    base_commit: str = ""
    default_branch: str = "main"
    recorded_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    notes: str = ""

    def save(self, path: str | Path) -> None:
        Path(path).write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path: str | Path) -> "RepositoryMetadata":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(**data)


@dataclass
class ApprovalScope:
    """人工审批范围：本次任务允许修改的文件和目录。"""
    approved_paths: list[str] = field(default_factory=list)
    approved_by: str = ""
    approved_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    max_files: int = 50
    max_lines: int = 2000

    def is_path_approved(self, path: str) -> bool:
        if not isinstance(path, str) or not path.strip() or "\\" in path:
            return False
        target = Path(path)
        if not target.parts or target.is_absolute() or ".." in target.parts:
            return False
        for approved in self.approved_paths:
            approved_path = Path(approved)
            if target == approved_path or approved_path in target.parents:
                return True
        return False

    def validate_diff(self, changed_files: list[str], diff_lines: int) -> None:
        """校验 Diff 是否超出审批范围。"""
        if len(changed_files) > self.max_files:
            raise ValueError(
                f"修改文件数 {len(changed_files)} 超出审批上限 {self.max_files}"
            )
        if diff_lines > self.max_lines:
            raise ValueError(
                f"修改行数 {diff_lines} 超出审批上限 {self.max_lines}"
            )
        for f in changed_files:
            if not self.is_path_approved(f):
                raise ValueError(f"文件 {f} 不在审批范围内")
