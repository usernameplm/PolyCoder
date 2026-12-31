# tools/builtin/apply_edit.py
"""
带版本前置检查与路径所有权控制的局部编辑工具集（18.3.6）。

仅在 18.3 的独立 Git worktree 会话（WorkspaceEditSession）内启用：
  - apply_edit(path, expected_version, old_text, new_text)：核对版本 + 唯一命中替换，无关行原样保留
  - create_file(path, content)：显式新建不存在的文件，禁止覆盖已有文件
  - delete_file(path, expected_version)：核对版本后显式删除文件
任何写操作成功都会记录净变更文件并立即使旧测试结果失效。
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from collections.abc import Callable
from pathlib import Path

from coordinator.results import TaskError, ToolOutcome
from core.validation import ValidationError, validate_relative_path
from pc_monitor import probes
from tools.base import BaseTool
from workspace.manager import WorkspaceError, WorkspaceInfo, WorkspaceManager
from workspace.metadata import ApprovalScope


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_utf8(target: Path, content: str) -> str:
    if "\x00" in content:
        raise ValueError("不允许写入含空字节的二进制内容")
    data = content.encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = (target.stat().st_mode & 0o777) if target.exists() else 0o644
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".pc-edit-", delete=False) as f:
            tmp_path = Path(f.name)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return _sha256_bytes(data)


class WorkspaceEditSession:
    """绑定单个隔离 worktree 的单写入者编辑会话。"""

    def __init__(
        self,
        manager: WorkspaceManager,
        workspace: WorkspaceInfo,
        owned_paths: list[str],
        approval_scope: ApprovalScope,
        *,
        on_mutated: Callable[[], None] | None = None,
    ):
        self.manager = manager
        self.workspace = workspace
        self.owned_paths = list(owned_paths)
        self.approval_scope = approval_scope
        self.write_lock = asyncio.Lock()
        self._touched_paths: set[str] = set()
        self._on_mutated = on_mutated

    def check_target(self, raw_path: str) -> tuple[str, Path]:
        rel = validate_relative_path(raw_path).as_posix()
        self.manager.validate_write(self.workspace, rel, self.owned_paths)
        if not self.approval_scope.is_path_approved(rel):
            raise WorkspaceError(f"文件 '{rel}' 不在 ApprovalScope 审批范围内")
        target = self.workspace.path / rel
        if target.is_symlink():
            raise WorkspaceError(f"禁止编辑符号链接: {rel}")
        return rel, target

    def record_mutation(self, rel_path: str) -> None:
        self._touched_paths.add(rel_path)
        if self._on_mutated is not None:
            self._on_mutated()

    def net_changed_files(self) -> set[str]:
        """返回相对 base_commit 实际发生净变更的文件集合（若改后又还原，自动剔除）。"""
        actual = set(self.manager.get_changed_files(self.workspace))
        return actual & self._touched_paths if actual <= self._touched_paths else actual

    def build_tools(self) -> list[BaseTool]:
        return [
            ApplyEditTool(self),
            CreateFileTool(self),
            DeleteFileTool(self),
        ]


class ApplyEditTool(BaseTool):
    def __init__(self, session: WorkspaceEditSession):
        self._session = session

    @property
    def name(self) -> str:
        return "apply_edit"

    @property
    def description(self) -> str:
        return (
            "在隔离工作区中对已有文件执行带版本检查的局部替换。"
            "必须先用 read_file 获取最新 version，并保证 old_text 非空且在文件中唯一匹配。"
        )

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作区的文件路径"},
                "expected_version": {"type": "string", "description": "read_file 返回的 64 位文件 version"},
                "old_text": {"type": "string", "description": "待替换的原始片段（必须非空且唯一出现一次）"},
                "new_text": {"type": "string", "description": "替换后的新片段"},
            },
            "required": ["path", "expected_version", "old_text", "new_text"],
            "additionalProperties": False,
        }

    async def execute_outcome(self, inputs: dict) -> ToolOutcome:
        raw_path = inputs.get("path", "")
        expected_version = inputs.get("expected_version", "")
        old_text = inputs.get("old_text", "")
        new_text = inputs.get("new_text", "")

        if (
            not isinstance(raw_path, str)
            or not isinstance(expected_version, str)
            or not expected_version.strip()
            or not isinstance(old_text, str)
            or not old_text
            or not isinstance(new_text, str)
        ):
            msg = probes.tool_error("错误：path / expected_version / old_text 必须是非空字符串，new_text 必须是字符串", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))

        if old_text == new_text:
            msg = probes.tool_error("错误：new_text 与 old_text 完全相同，未产生修改", "invalid")
            return ToolOutcome(content=msg, error=TaskError("no_op_edit", msg))

        async with self._session.write_lock:
            try:
                rel, target = self._session.check_target(raw_path)
            except (ValidationError, WorkspaceError) as exc:
                msg = probes.tool_error(f"错误：{exc}", "error")
                return ToolOutcome(content=msg, error=TaskError("scope_violation", str(exc)))

            if not target.exists() or not target.is_file():
                msg = probes.tool_error(f"错误：文件不存在：{rel}（新建文件请使用 create_file）", "error")
                return ToolOutcome(content=msg, error=TaskError("not_found", msg))

            try:
                raw_bytes = target.read_bytes()
                if b"\x00" in raw_bytes:
                    raise UnicodeDecodeError("utf-8", raw_bytes, 0, 1, "binary")
                current_text = raw_bytes.decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                msg = probes.tool_error(f"错误：无法作为 UTF-8 文本读取 {rel}：{exc}", "error")
                return ToolOutcome(content=msg, error=TaskError("unreadable_file", msg))

            actual_version = _sha256_bytes(raw_bytes)
            if actual_version != expected_version.strip():
                msg = probes.tool_error(
                    f"错误：文件版本冲突（期望 {expected_version[:16]}…，当前实际 {actual_version}），请重新调用 read_file 读取后再编辑",
                    "error",
                )
                return ToolOutcome(content=msg, error=TaskError("version_conflict", msg, retryable=True))

            occurrences = current_text.count(old_text)
            if occurrences == 0:
                msg = probes.tool_error(f"错误：在 {rel} 中未找到匹配的 old_text，请重新 read_file 核对精确上下文", "error")
                return ToolOutcome(content=msg, error=TaskError("old_text_not_found", msg, retryable=True))
            if occurrences > 1:
                msg = probes.tool_error(
                    f"错误：old_text 在 {rel} 中匹配了 {occurrences} 处，请补充更多上下文行使其唯一",
                    "error",
                )
                return ToolOutcome(content=msg, error=TaskError("ambiguous_match", msg, retryable=True))

            updated_text = current_text.replace(old_text, new_text, 1)
            try:
                new_version = _atomic_write_utf8(target, updated_text)
            except (OSError, ValueError) as exc:
                msg = probes.tool_error(f"错误：写入失败：{exc}", "error")
                return ToolOutcome(content=msg, error=TaskError("write_failed", str(exc)))

            self._session.record_mutation(rel)
            return ToolOutcome(
                content=f"已局部更新 {rel}（新 version={new_version}）"
            )

    async def execute(self, inputs: dict) -> str:
        return (await self.execute_outcome(inputs)).content


class CreateFileTool(BaseTool):
    def __init__(self, session: WorkspaceEditSession):
        self._session = session

    @property
    def name(self) -> str:
        return "create_file"

    @property
    def description(self) -> str:
        return "在隔离工作区中显式创建一个尚不存在的新文本文件（如新增回归测试文件）。不能覆盖已有文件。"

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "新文件相对路径，如 'tests/test_pagination_regression.py'"},
                "content": {"type": "string", "description": "完整 UTF-8 文本内容"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        }

    async def execute_outcome(self, inputs: dict) -> ToolOutcome:
        raw_path = inputs.get("path", "")
        content = inputs.get("content", "")
        if not isinstance(raw_path, str) or not raw_path.strip() or not isinstance(content, str):
            msg = probes.tool_error("错误：path 必须是非空字符串，content 必须是字符串", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))

        async with self._session.write_lock:
            try:
                rel, target = self._session.check_target(raw_path)
            except (ValidationError, WorkspaceError) as exc:
                msg = probes.tool_error(f"错误：{exc}", "error")
                return ToolOutcome(content=msg, error=TaskError("scope_violation", str(exc)))

            if target.exists():
                msg = probes.tool_error(f"错误：文件 {rel} 已存在，修改已有文件必须使用 apply_edit", "error")
                return ToolOutcome(content=msg, error=TaskError("already_exists", msg))

            try:
                new_version = _atomic_write_utf8(target, content)
            except (OSError, ValueError) as exc:
                msg = probes.tool_error(f"错误：创建文件失败：{exc}", "error")
                return ToolOutcome(content=msg, error=TaskError("write_failed", str(exc)))

            self._session.record_mutation(rel)
            return ToolOutcome(content=f"已创建新文件 {rel}（version={new_version}）")

    async def execute(self, inputs: dict) -> str:
        return (await self.execute_outcome(inputs)).content


class DeleteFileTool(BaseTool):
    def __init__(self, session: WorkspaceEditSession):
        self._session = session

    @property
    def name(self) -> str:
        return "delete_file"

    @property
    def description(self) -> str:
        return "在隔离工作区中核对 expected_version 后显式删除指定文件。"

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "待删除文件的相对路径"},
                "expected_version": {"type": "string", "description": "read_file 返回的当前文件 version"},
            },
            "required": ["path", "expected_version"],
            "additionalProperties": False,
        }

    async def execute_outcome(self, inputs: dict) -> ToolOutcome:
        raw_path = inputs.get("path", "")
        expected_version = inputs.get("expected_version", "")
        if not isinstance(raw_path, str) or not raw_path.strip() or not isinstance(expected_version, str) or not expected_version.strip():
            msg = probes.tool_error("错误：path 和 expected_version 不能为空", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))

        async with self._session.write_lock:
            try:
                rel, target = self._session.check_target(raw_path)
            except (ValidationError, WorkspaceError) as exc:
                msg = probes.tool_error(f"错误：{exc}", "error")
                return ToolOutcome(content=msg, error=TaskError("scope_violation", str(exc)))

            if not target.exists() or not target.is_file():
                msg = probes.tool_error(f"错误：文件不存在：{rel}", "error")
                return ToolOutcome(content=msg, error=TaskError("not_found", msg))

            actual_version = _sha256_bytes(target.read_bytes())
            if actual_version != expected_version.strip():
                msg = probes.tool_error(f"错误：删除前版本冲突（实际 {actual_version}）", "error")
                return ToolOutcome(content=msg, error=TaskError("version_conflict", msg, retryable=True))

            target.unlink()
            self._session.record_mutation(rel)
            return ToolOutcome(content=f"已删除文件 {rel}")

    async def execute(self, inputs: dict) -> str:
        return (await self.execute_outcome(inputs)).content
