# tools/builtin/search_code.py
"""
在工作目录中搜索代码符号（函数名、类名、关键词），支持分页（18.2.2）。
相当于 grep，帮助 Agent 在不知道具体文件路径时定位代码位置。
"""
import re
from pathlib import Path
from coordinator.results import TaskError, ToolOutcome
from tools.base import BaseTool
from pc_monitor import probes
from core.workspace import get_workspace

_CODE_EXTENSIONS = {".py", ".js", ".ts", ".tsx", ".go", ".java", ".cpp", ".c", ".rs", ".md", ".toml", ".json", ".yaml", ".yml"}
_EXCLUDED_DIRS = {"__pycache__", "node_modules", ".git", ".venv", ".desktop-build", ".pytest_cache", "dist", "build"}


class SearchCodeTool(BaseTool):

    def __init__(self, workspace: str | Path | None = None):
        self._workspace = Path(workspace).resolve() if workspace is not None else None

    @property
    def workspace(self) -> Path:
        return self._workspace if self._workspace is not None else get_workspace()

    @property
    def name(self) -> str:
        return "search_code"

    @property
    def description(self) -> str:
        return (
            "在代码库中搜索函数名、类名、变量名或任意关键词，返回匹配的文件和行号。"
            "支持 offset / max_results 分页读取。"
        )

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "要搜索的关键词、函数名或类名",
                },
                "file_pattern": {
                    "type": "string",
                    "description": "文件名通配符，如 '*.py'（默认搜索所有代码文件）",
                    "default": "*",
                },
                "offset": {
                    "type": "integer",
                    "description": "分页起始偏移（默认 0）",
                    "default": 0,
                    "minimum": 0,
                },
                "max_results": {
                    "type": "integer",
                    "description": "最多返回多少条结果（默认 20）",
                    "default": 20,
                    "minimum": 1,
                },
            },
            "required": ["keyword"],
        }

    async def execute_outcome(self, inputs: dict) -> ToolOutcome:
        raw_kw = inputs.get("keyword", "")
        if not isinstance(raw_kw, str) or not raw_kw.strip():
            msg = probes.tool_error("错误：keyword 不能为空", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))
        keyword = raw_kw.strip()
        file_pattern = str(inputs.get("file_pattern", "*"))

        try:
            offset = max(0, int(inputs.get("offset", 0)))
            max_results = max(1, int(inputs.get("max_results", 20)))
        except (TypeError, ValueError):
            msg = probes.tool_error("错误：offset 和 max_results 必须是整数", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))

        ws = self.workspace
        all_matches: list[str] = []
        pattern = re.compile(re.escape(keyword), re.IGNORECASE)

        for path in sorted(ws.rglob(file_pattern)):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(ws).parts
            if any(part.startswith(".") or part in _EXCLUDED_DIRS for part in rel_parts):
                continue
            if path.suffix.lower() not in _CODE_EXTENSIONS:
                continue

            try:
                lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
            except Exception:
                continue

            rel_path = path.relative_to(ws)
            for lineno, line in enumerate(lines, 1):
                if pattern.search(line):
                    all_matches.append(f"{rel_path}:{lineno}  {line.strip()}")

        if not all_matches:
            return ToolOutcome(content=f"未找到包含 '{keyword}' 的代码（搜索范围：{file_pattern}）")

        total = len(all_matches)
        page = all_matches[offset : offset + max_results]
        end = offset + len(page)
        result = f"搜索 '{keyword}' 共 {total} 条匹配（当前显示 {offset + 1}–{end}）：\n" if page else f"搜索 '{keyword}' 共 {total} 条匹配（offset={offset} 已超出末尾）：\n"
        result += "\n".join(page)
        if end < total:
            result += f"\n\n（还有 {total - end} 条匹配，继续读取请传 offset={end}）"
        return ToolOutcome(content=result)

    async def execute(self, inputs: dict) -> str:
        return (await self.execute_outcome(inputs)).content
