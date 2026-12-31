# tools/builtin/read_file.py
"""
读取本地文件内容（支持按行段读取与文件版本标识，18.2.2）。
Coding Agent 最常用的工具——让 Agent 能看到用户的代码文件。
安全限制：只允许读取工作目录内的普通文本文件，禁止路径穿越（../）。
"""
import hashlib
from pathlib import Path
from coordinator.results import TaskError, ToolOutcome
from tools.base import BaseTool
from pc_monitor import probes
from core.workspace import get_workspace


class ReadFileTool(BaseTool):

    def __init__(self, workspace: str | Path | None = None, *, default_max_lines: int | None = None):
        # 传参用于隔离工作区（worktree）或测试；不传时每次动态读取全局工作目录。
        self._workspace = Path(workspace).resolve() if workspace is not None else None
        self._default_max_lines = default_max_lines

    @property
    def workspace(self) -> Path:
        return self._workspace if self._workspace is not None else get_workspace()

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return (
            "读取指定路径的文件内容，返回代码文本、行段范围与文件版本（version）。"
            "可传 start_line / end_line / max_lines 分段读取大文件。"
            "支持 .py、.js、.ts、.go、.java、.md 等 UTF-8 文本格式。"
        )

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径，相对于工作目录，如 'src/auth.py' 或 'main.go'",
                },
                "start_line": {
                    "type": "integer",
                    "description": "起始行号（从 1 开始，可选）",
                    "minimum": 1,
                },
                "end_line": {
                    "type": "integer",
                    "description": "结束行号（含本行，可选）",
                    "minimum": 1,
                },
                "max_lines": {
                    "type": "integer",
                    "description": "本次最多返回多少行（可选，大文件建议分段读取）",
                    "minimum": 1,
                },
            },
            "required": ["path"],
        }

    async def execute_outcome(self, inputs: dict) -> ToolOutcome:
        raw_path = inputs.get("path", "")
        if not isinstance(raw_path, str) or not raw_path.strip():
            msg = probes.tool_error("错误：path 不能为空", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))
        raw_path = raw_path.strip()

        ws = self.workspace
        target = (ws / raw_path).resolve()
        if target != ws and ws not in target.parents:
            msg = probes.tool_error("错误：禁止访问工作目录之外的文件（路径穿越检测）", "error")
            return ToolOutcome(content=msg, error=TaskError("path_traversal", msg))

        if not target.exists():
            msg = probes.tool_error(f"错误：文件不存在：{raw_path}", "error")
            return ToolOutcome(content=msg, error=TaskError("not_found", msg))

        if not target.is_file():
            msg = probes.tool_error(f"错误：{raw_path} 是目录，请指定具体文件路径", "error")
            return ToolOutcome(content=msg, error=TaskError("is_directory", msg))

        try:
            raw_bytes = target.read_bytes()
            if b"\x00" in raw_bytes:
                raise UnicodeDecodeError("utf-8", raw_bytes, 0, 1, "binary null byte")
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            msg = probes.tool_error(f"错误：{raw_path} 不是文本文件（可能是二进制文件）", "error")
            return ToolOutcome(content=msg, error=TaskError("binary_file", msg))

        file_version = hashlib.sha256(raw_bytes).hexdigest()
        all_lines = text.splitlines()
        total_lines = len(all_lines)

        try:
            start_line = int(inputs["start_line"]) if inputs.get("start_line") is not None else 1
            end_line = int(inputs["end_line"]) if inputs.get("end_line") is not None else total_lines
            max_lines = (
                int(inputs["max_lines"])
                if inputs.get("max_lines") is not None
                else self._default_max_lines
            )
        except (TypeError, ValueError):
            msg = probes.tool_error("错误：start_line / end_line / max_lines 必须是正整数", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))

        if start_line < 1 or (inputs.get("end_line") is not None and end_line < start_line) or (max_lines is not None and max_lines < 1):
            msg = probes.tool_error("错误：行号范围不合法（需满足 1 <= start_line <= end_line 且 max_lines >= 1）", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))

        if total_lines == 0:
            header = f"文件：{raw_path}（0 行，version={file_version}）"
            return ToolOutcome(content=f"{header}\n{'─' * 40}\n\n{'─' * 40}")

        if start_line > total_lines:
            msg = probes.tool_error(f"错误：start_line={start_line} 超出文件总行数 {total_lines}", "invalid")
            return ToolOutcome(content=msg, error=TaskError("line_out_of_range", msg))

        actual_end = min(total_lines, end_line)
        if max_lines is not None:
            actual_end = min(actual_end, start_line + max_lines - 1)

        sliced = all_lines[start_line - 1 : actual_end]
        is_sliced = start_line > 1 or actual_end < total_lines
        if is_sliced:
            numbered = "\n".join(f"{lineno:>5} | {line}" for lineno, line in enumerate(sliced, start=start_line))
            cont = f"；继续读取请传 start_line={actual_end + 1}" if actual_end < total_lines else "；已到文件末尾"
            header = f"文件：{raw_path}（第 {start_line}–{actual_end} 行 / 共 {total_lines} 行，version={file_version}{cont}）"
            return ToolOutcome(content=f"{header}\n{'─' * 40}\n{numbered}\n{'─' * 40}")

        header = f"文件：{raw_path}（{total_lines} 行，version={file_version}）"
        return ToolOutcome(content=f"{header}\n{'─' * 40}\n{text}\n{'─' * 40}")

    async def execute(self, inputs: dict) -> str:
        return (await self.execute_outcome(inputs)).content
