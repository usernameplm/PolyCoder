# tools/registry.py
"""
工具注册表（ToolRegistry）。

统一管理所有工具的注册和查找。
Agentic Loop 里的 ToolExecutor 通过注册表找到工具实现。
"""
from .base import BaseTool
from providers.types import ToolDefinition
from observability.logging import logger


class ToolRegistry:

    def __init__(self):
        self._tools: dict[str, BaseTool] = {}

    def register(self, tool: BaseTool) -> "ToolRegistry":
        """注册一个工具。返回 self，支持链式调用。"""
        self._tools[tool.name] = tool
        logger.info("tool_registered", tool_name=tool.name)
        return self

    def get(self, name: str) -> BaseTool | None:
        """根据名称查找工具，找不到返回 None。"""
        return self._tools.get(name)

    def list_names(self) -> list[str]:
        """返回所有已注册工具的名称列表（用于错误提示）。"""
        return list(self._tools.keys())

    def get_all_definitions(self) -> list[ToolDefinition]:
        """
        返回所有工具的 ToolDefinition 列表。
        发给 LLM 时传入这个列表，LLM 就知道有哪些工具可用。
        """
        return [t.definition for t in self._tools.values()]

    @classmethod
    def default(cls) -> "ToolRegistry":
        """
        创建并返回一个已注册所有内置工具的注册表。

        这是启动 Agent 时最常用的入口：
            registry = ToolRegistry.default()
            executor = ToolExecutor(registry)
        """
        registry = cls()

        from tools.builtin.knowledge_base import get_kb_tool
        from tools.builtin.list_dir import ListDirTool
        from tools.builtin.read_file import ReadFileTool
        from tools.builtin.search_code import SearchCodeTool
        from tools.builtin.run_python import RunPythonTool
        from tools.builtin.write_file import WriteFileTool

        # 走全局单例：与 KnowledgeAgent、POST /kb/reload 端点共用同一实例，
        # 知识库热更新一处生效全局（见 knowledge_base.get_kb_tool 的说明）。
        registry.register(get_kb_tool())
        registry.register(ListDirTool())
        registry.register(ReadFileTool())
        registry.register(SearchCodeTool())
        registry.register(RunPythonTool())
        registry.register(WriteFileTool())

        return registry