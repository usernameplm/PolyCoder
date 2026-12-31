from pathlib import Path
from coordinator.results import TaskError, ToolOutcome
from tools.base import BaseTool
from pc_monitor import probes
from core.workspace import write_text_sandboxed, PathTraversalError


class WriteFileTool(BaseTool):
    def __init__(self, workspace: str | Path | None = None):
        self._workspace = Path(workspace).resolve() if workspace is not None else None

    @property
    def name(self): return "write_file"

    @property
    def description(self): return "把生成的代码写入指定路径的文件（限定在工作目录内）。仅在用户明确要求保存时使用。"

    @property
    def input_schema(self):
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目标文件路径，相对工作目录，如 'out/auth.py'"},
                "content": {"type": "string", "description": "写入的文件内容"},
            },
            "required": ["path", "content"],
        }

    async def execute_outcome(self, inputs: dict) -> ToolOutcome:
        raw_path = inputs.get("path")
        content = inputs.get("content")
        if not isinstance(raw_path, str) or not raw_path.strip() or not isinstance(content, str):
            msg = probes.tool_error("错误：path 和 content 必须是非空字符串（content 可为空文本）", "invalid")
            return ToolOutcome(content=msg, error=TaskError("invalid_arguments", msg))
        try:
            target = write_text_sandboxed(raw_path, content, workspace=self._workspace)
        except PathTraversalError as e:
            msg = probes.tool_error(f"错误：{e}", "error")
            return ToolOutcome(content=msg, error=TaskError("path_traversal", str(e)))
        except OSError as e:
            msg = probes.tool_error(f"错误：写入失败：{e}", "error")
            return ToolOutcome(content=msg, error=TaskError("io_error", str(e)))
        return ToolOutcome(content=f"已写入 {target}（{len(content)} 字符）")

    async def execute(self, inputs: dict) -> str:
        return (await self.execute_outcome(inputs)).content
