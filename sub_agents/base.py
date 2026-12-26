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
        """
        子 Agent 的系统提示词（工作说明书）。

        写作要点：
        1. 明确角色：你是谁，专注什么领域
        2. 明确职责：你能做什么，不能做什么
        3. 输出格式：你的结果应该是什么格式
        """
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
    ) -> tuple[str, Usage, SessionMetrics | None]:
        """
        执行任务。

        参数：
            task    - 任务描述（自然语言）
            context - 前置任务的结果（由 dispatcher 注入）
            session_id - 会话标识（用于日志追踪）
            extra_tools - 仅本次任务可用的工具，如前置产出回溯工具

        返回：
            (任务结果文字, 本次调用的 Token 用量, 本次循环的会话指标)
        """
        log = logger.bind(agent=self.name, session_id=session_id) if session_id else logger.bind(agent=self.name)
        log.info("sub_agent_start", task=task[:80])

        # 把上下文注入到任务描述里
        full_task = task
        if context:
            context_str = "\n".join(f"【{k}的结果】\n{v}" for k, v in context.items())
            full_task = f"{task}\n\n参考信息（来自前置任务）：\n{context_str}"

        # system prompt 末尾拼上常驻的技能索引表（只有 name + description，很短）。
        # 不再做 TF-IDF 搜索、也不预注入任何 Skill 全文——加载与否由 LLM 自己在循环里决定。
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

        # 使用 Agentic Loop 执行任务。
        # 把 get_skill_guide 工具恒定加入注册表（和子类自己的 tools 合并），这样每个子 Agent
        # 都能按需加载 Skill；registry 恒非空、executor 恒有效。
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
            max_turns=99,
            # 输出预算给到 16k：推理型模型（如 DeepSeek v4 / Claude 思考模式）会先产出
            # 大段 thinking 块再写正文，默认 4096 会在思考阶段就被截断——表现为
            # 子 Agent 跑完多轮工具调用后"完成"却返回空文本。16k 在 DeepSeek 与
            # Claude 的输出上限之内，普通模型也只按实际用量计费。
            max_tokens=16384,
            session_id=session_id,
            agent_name=self.name,
            classify_answer=self.classify_answer,
        )

        log.info("sub_agent_done", result_chars=len(result.text))
        # 返回三元组：文字 + 用量 + 本次 loop 的指标（15 章埋点，供 Coordinator 合并）
        return result.text, result.total_usage, result.metrics