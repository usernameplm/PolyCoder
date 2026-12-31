# agent/executor.py
"""
并行工具执行器。

LLM 在一轮里可能同时决定调用多个工具（比如"查天气"和"查汇率"同时执行）。
ToolExecutor 用 asyncio.gather() 并行执行，比串行快很多。

任意一个工具失败时，返回 is_error=True 的结果，而不是整体崩溃，
这样 LLM 能看到错误信息并决定如何继续（重试、换工具、或告知用户）。
"""
import asyncio
from providers.types import ToolDefinition, ToolUseBlock, ToolResultBlock
from observability.tracing import tracer
from pc_monitor import probes


def invalid_arguments(call: ToolUseBlock, tools: list[ToolDefinition] | None) -> set[str]:
    """只用于识别重试前后的参数错配；不拦截调用，也不替模型重试。"""
    schema = next((t.input_schema for t in tools or [] if t.name == call.name), {})
    invalid = {key for key in schema.get("required", []) if key not in call.input or call.input[key] == ""}
    for key, value in call.input.items():
        rule = schema.get("properties", {}).get(key, {})
        if rule.get("type") == "integer" and type(value) is not int:
            invalid.add(key)
        if rule.get("type") == "string" and not isinstance(value, str):
            invalid.add(key)
        if "enum" in rule and value not in rule["enum"]:
            invalid.add(key)
    return invalid


def is_retry_of(previous: ToolUseBlock, current: ToolUseBlock, tools: list[ToolDefinition] | None) -> bool:
    """同名不代表重试（例如读了另一个文件）：必须原样重试或只修正错误参数。"""
    if previous.name != current.name:
        return False
    if previous.input == current.input:
        return True
    invalid = invalid_arguments(previous, tools)
    if not invalid or invalid_arguments(current, tools):
        return False
    return (
        {k: v for k, v in previous.input.items() if k not in invalid}
        == {k: v for k, v in current.input.items() if k not in invalid}
    )


class ToolExecutor:

    def __init__(self, registry, *, agent_name: str | None = None, guardrails=None, on_call=None):
        """
        registry：工具注册表，根据工具名找到工具实现。
        agent_name：工具白名单使用的子 Agent 名称。
        guardrails：可选安全护栏，None 表示不启用。
        on_call：可选的执行通知，只传入已注册工具名，不传参数或返回内容。
        """
        self.registry = registry
        self.agent_name = agent_name
        self.guardrails = guardrails
        self.on_call = on_call

    async def execute_all(self, tool_calls: list[ToolUseBlock]) -> list[ToolResultBlock]:
        """
        并行执行所有工具调用。

        返回和 tool_calls 顺序一致的 ToolResultBlock 列表。
        即使某个工具失败，也会返回对应位置的错误结果，不跳过。
        """
        if not tool_calls:
            return []

        tasks = [self._execute_one(tc) for tc in tool_calls]
        return list(await asyncio.gather(*tasks))

    async def _execute_one(self, tool_call: ToolUseBlock) -> ToolResultBlock:
        """执行单个工具调用，捕获所有异常，包装成 ToolResultBlock。"""

        with tracer.start_as_current_span(f"tool_{tool_call.name}") as tool_span:
            tool_span.set_attribute("tool.name", tool_call.name)

            if self.registry is None:
                tool_span.set_attribute("tool.error", "no_registry")
                return ToolResultBlock(
                    tool_use_id=tool_call.id,
                    content="错误：未配置工具注册表（ToolRegistry）",
                    is_error=True,
                )

            tool = self.registry.get(tool_call.name)

            if tool is None:
                tool_span.set_attribute("tool.error", "not_registered")
                return ToolResultBlock(
                    tool_use_id=tool_call.id,
                    content=f"错误：工具 '{tool_call.name}' 未注册。已注册的工具：{self.registry.list_names()}",
                    is_error=True,
                )

            if self.guardrails is not None:
                decision = self.guardrails.check_tool_call(self.agent_name, tool_call.name, tool_call.input)
                if not decision.allowed:
                    tool_span.set_attribute("tool.error", "guardrail_denied")
                    return ToolResultBlock(
                        tool_use_id=tool_call.id,
                        content=f"已被安全策略拒绝：{decision.reason}",
                        is_error=True,
                    )

            try:
                if self.on_call is not None:
                    self.on_call(tool_call.name)
                if hasattr(tool, "execute_outcome"):
                    outcome = await tool.execute_outcome(tool_call.input)
                    content = outcome.content
                    ok = outcome.ok
                else:
                    result = await tool.execute(tool_call.input)
                    content = str(result)
                    ok = True
                if ok and self.guardrails is not None:
                    content = self.guardrails.filter_tool_result(self.agent_name, tool_call.name, content)
                if not ok:
                    tool_span.set_attribute("tool.error", "outcome_failed")
                return ToolResultBlock(
                    tool_use_id=tool_call.id,
                    content=content,
                    is_error=not ok,
                )
            except Exception as e:
                if isinstance(e, TimeoutError):
                    probes.mark("timeout", "tool")
                tool_span.set_attribute("tool.error", type(e).__name__)
                return ToolResultBlock(
                    tool_use_id=tool_call.id,
                    content=f"工具执行失败（{tool_call.name}）: {type(e).__name__}: {e}",
                    is_error=True,
                )