# sub_agents/base.py
"""
SubAgent 基类。

专家子 Agent 提供 name、system_prompt 和可选工具，共用 run() 执行逻辑。
"""
from abc import ABC, abstractmethod
from agent_core.loop import run_agent_loop
from agent_core.executor import ToolExecutor
from coordinator.context_compactor import OUTPUT_CONVENTION
from core.config import settings
from core.metrics import FailureCategory, SessionMetrics
from core.tracing import get_request_id
from guardrails import UNTRUSTED_DATA_PROMPT, get_guardrails
from providers.router import get_provider
from providers.types import Message, Usage
from tools.base import BaseTool
from tools.registry import ToolRegistry
from skills import SKILL_INDEX, get_skill_guide_tool
from observability.logging import logger


class SubAgent(ABC):

    @property
    @abstractmethod
    def name(self) -> str:
        """子 Agent 的名称标识（和任务计划里的 agent 字段一致）。"""
        ...

    @property
    @abstractmethod
    def system_prompt(self) -> str:
        """子 Agent 的系统提示词（工作说明书）。"""
        ...

    @property
    def tools(self):
        """子 Agent 可用的工具列表（默认无工具，子类按需覆盖）。"""
        return []

    def classify_answer(self, text: str, messages: tuple[Message, ...]) -> FailureCategory | None:
        """子类仅在有明确证据时给最终轮次归类。"""
        return None

    def on_tool_call(self, name: str) -> None:
        """可选的工具活动通知，由需要展示执行过程的客户端实现。"""

    async def run(
        self,
        task: str,
        context: dict[str, str] | None = None,
        session_id: str | None = None,
        extra_tools: list[BaseTool] | None = None,
        *,
        max_turns: int = 99,
        max_tokens: int = 16384,
    ) -> tuple[str, Usage, SessionMetrics | None]:
        """
        执行任务。返回 (任务结果文字, 本次调用的 Token 用量, 本次循环的会话指标)。
        指标中的 loop_stop_reason 与 artifact_refs 同步携带终止原因和产物引用（18.1.2）。
        """
        log = logger.bind(agent=self.name)
        if session_id:
            log = log.bind(session_id=session_id)
        if rid := get_request_id():
            log = log.bind(request_id=rid)
        log.info("sub_agent_start", task=task[:80])

        full_task = task
        if context:
            context_str = "\n".join(f"【{k}的结果】\n{v}" for k, v in context.items())
            full_task = f"{task}\n\n参考信息（来自前置任务）：\n{context_str}"

        system = (
            f"{self.system_prompt}\n\n"
            "如果缺少完成本任务必需的上游任务产出，且无法通过工具获取，请在回复开头输出 "
            "[MISSING_CONTEXT]，简述缺少什么并停止。正常的检索未命中或工具故障不使用此标记。"
        )
        if settings.guardrail_injection_scan:
            system = f"{system}\n\n{UNTRUSTED_DATA_PROMPT}"
        if SKILL_INDEX:
            system = f"{system}\n\n{SKILL_INDEX}"
        if settings.context_compaction_enabled:
            system = f"{system}\n\n{OUTPUT_CONVENTION}"

        provider = get_provider()

        registry = ToolRegistry()
        registry.register(get_skill_guide_tool())
        for tool in self.tools:
            registry.register(tool)
        for tool in extra_tools or []:
            registry.register(tool)

        executor = ToolExecutor(
            registry, agent_name=self.name, guardrails=get_guardrails(), on_call=self.on_tool_call
        )

        result = await run_agent_loop(
            prompt=full_task,
            provider=provider,
            system=system,
            tools=registry.get_all_definitions(),
            executor=executor,
            max_turns=max_turns,
            max_tokens=max_tokens,
            session_id=session_id,
            agent_name=self.name,
            classify_answer=self.classify_answer,
        )

        log.info(
            "sub_agent_done",
            result_chars=len(result.text),
            stop_reason=getattr(result, "stop_reason", "completed"),
        )
        return result.text, result.total_usage, result.metrics
