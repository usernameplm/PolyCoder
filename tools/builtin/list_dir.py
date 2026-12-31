from pathlib import Path
from coordinator.results import TaskError, ToolOutcome
from tools.base import BaseTool
from pc_monitor import probes
from core.workspace import get_workspace, resolve_safe_path, PathTraversalError

_EXCLUDED_DIRS = {"__pycache__", "node_modules", ".git", ".venv", ".desktop-build", ".pytest_cache", "dist", "build"}


class ListDirTool(BaseTool):
    def __init__(self, workspace: str | Path | None = None):
        self._workspace = Path(workspace).resolve() if workspace is not None else None

    @property
    def workspace(self) -> Path:
        return self._workspace if self._workspace is not None else get_workspace()

    @property
    def name(self): return "list_dir"

    @property
    def description(self): return "列出指定目录下的文件和子目录。了解项目结构时使用。"

    @property
    def input_schema(self):
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目录路径，相对工作目录，默认为工作目录根", "default": "."},
                "depth": {"type": "integer", "description": "显示深度（1=仅当前层，默认 2）", "default": 2},
            },
        }

    async def execute_outcome(self, inputs: dict) -> ToolOutcome:
        raw_path = inputs.get("path", ".")
        if not isinstance(raw_path, str):
            msg = probes.tool_error("错误：path 必须是字符串", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))
        try:
            depth = min(max(1, int(inputs.get("depth", 2))), 4)
        except (TypeError, ValueError):
            msg = probes.tool_error("错误：depth 必须是整数", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))
        try:
            ws = self.workspace
            base = resolve_safe_path(raw_path, workspace=ws)
        except PathTraversalError as e:
            msg = probes.tool_error(f"错误：{e}", "error")
            return ToolOutcome(content=msg, error=TaskError("path_traversal", str(e)))
        if not base.exists():
            msg = probes.tool_error(f"错误：目录不存在：{raw_path}", "error")
            return ToolOutcome(content=msg, error=TaskError("not_found", msg))
        if not base.is_dir():
            msg = probes.tool_error(f"错误：{raw_path} 不是目录", "error")
            return ToolOutcome(content=msg, error=TaskError("not_a_directory", msg))

        lines = [str(base.relative_to(ws)) or "."]
        for p in sorted(base.rglob("*")):
            rel = p.relative_to(base)
            if len(rel.parts) > depth:
                continue
            if any(part.startswith(".") or part in _EXCLUDED_DIRS for part in rel.parts):
                continue
            indent = "  " * (len(rel.parts) - 1)
            lines.append(f"{indent}{'📁 ' if p.is_dir() else '📄 '}{p.name}")
        return ToolOutcome(content="\n".join(lines))

    async def execute(self, inputs: dict) -> str:
        return (await self.execute_outcome(inputs)).content
