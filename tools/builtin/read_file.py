# tools/builtin/read_file.py
"""
读取本地文件内容。
Coding Agent 最常用的工具——让 Agent 能看到用户的代码文件。
安全限制：只允许读取工作目录内的文件，禁止路径穿越（../）。
"""
from pathlib import Path
from tools.base import BaseTool
from pc_monitor import probes
from core.workspace import get_workspace


class ReadFileTool(BaseTool):

    def __init__(self, workspace: str | Path | None = None):
        # 默认使用全局统一工作目录（环境变量 WORKSPACE）；传参仅用于测试/临时覆盖。
        self.workspace = Path(workspace).resolve() if workspace is not None else get_workspace()

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return (
            "读取指定路径的文件内容，返回完整代码文本。"
            "当用户提到某个文件、让你审查代码、或需要了解已有实现时调用此工具。"
            "支持 .py、.js、.ts、.go、.java、.md 等文本格式。"
        )

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径，相对于工作目录，如 'src/auth.py' 或 'main.go'",
                }
            },
            "required": ["path"],
        }

    async def execute(self, inputs: dict) -> str:
        raw_path = inputs.get("path", "").strip()
        if not raw_path:
            return probes.tool_error("错误：path 不能为空", "invalid")

        # 安全检查：解析绝对路径，确保不超出工作目录。
        # 用 Path 层级判断而非字符串 startswith——后者会把 /ws-evil 误判为在 /ws 内。
        target = (self.workspace / raw_path).resolve()
        if target != self.workspace and self.workspace not in target.parents:
            return probes.tool_error(f"错误：禁止访问工作目录之外的文件（路径穿越检测）", "error")

        if not target.exists():
            return probes.tool_error(f"错误：文件不存在：{raw_path}", "error")

        if not target.is_file():
            return probes.tool_error(f"错误：{raw_path} 是目录，请指定具体文件路径", "error")

        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return probes.tool_error(f"错误：{raw_path} 不是文本文件（可能是二进制文件）", "error")

        # 返回完整文件内容，不做长度截断。
        # 截断会让 Agent 看到的代码残缺（比如只看到前 200 行就去审查/修改），
        # 直接影响判断的正确性。上下文窗口超限由 agent_core/context.py 的
        # 压缩机制统一兜底，不应在读文件这一层提前砍内容。
        lines = text.splitlines()
        return f"文件：{raw_path}（{len(lines)} 行）\n{'─' * 40}\n{text}\n{'─' * 40}"