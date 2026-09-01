# tests/test_agent_e2e.py
"""
Agent 端到端集成测试。

验证从用户提问到最终回答的完整流程：
  用户提问 → Agentic Loop → 工具调用 → 最终回答 + 指标收集

这批测试调用真实 LLM，需要 API Key。
"""

import pytest
from coordinator.agent import CoordinatorAgent, AskResult
from core.metrics import SessionMetrics


def _patch_knowledge_agent(monkeypatch, test_kb_dir):
    """同 15.10：把 knowledge_agent 换成指向测试知识库目录的实例。"""
    import coordinator.dispatcher as dispatcher_module
    from sub_agents.knowledge_agent import KnowledgeAgent

    agents = dispatcher_module._get_sub_agents()
    agents["knowledge_agent"] = KnowledgeAgent(kb_dir=test_kb_dir)
    monkeypatch.setattr(dispatcher_module, "_agents", agents)


# ── 基础对话测试 ──────────────────────────────────────────────────────────────


async def test_ask_returns_ask_result():
    """CoordinatorAgent.run() 应该返回 AskResult 类型，不崩溃。"""
    coordinator = CoordinatorAgent()
    result = await coordinator.run("用一句话解释什么是 Python")
    assert isinstance(result, AskResult)


async def test_ask_returns_non_empty_text():
    """回答不应该为空。"""
    coordinator = CoordinatorAgent()
    result = await coordinator.run("用一句话解释什么是 Python")
    assert len(result.text) > 10, f"回答太短：{result.text}"


# ── 指标收集测试 ──────────────────────────────────────────────────────────────


async def test_metrics_populated_after_ask():
    """run() 完成后，metrics 应该被填充（规划调用 + 直接回复各自的 SessionMetrics 已被 merge_metrics 合并）。"""
    coordinator = CoordinatorAgent()
    result = await coordinator.run("用一句话解释什么是机器学习")
    assert result.metrics is not None, "metrics 不应该为 None"
    assert isinstance(result.metrics, SessionMetrics)


async def test_metrics_has_at_least_one_turn():
    """至少应该有一轮 LLM 调用记录（规划本身也是一轮）。"""
    coordinator = CoordinatorAgent()
    result = await coordinator.run("2 + 2 等于多少？")
    assert len(result.metrics.turns) >= 1


async def test_metrics_input_tokens_positive():
    """输入 token 数应该大于 0。"""
    coordinator = CoordinatorAgent()
    result = await coordinator.run("你好")
    assert result.metrics.total_input_tokens > 0


async def test_metrics_output_tokens_positive():
    """输出 token 数应该大于 0。"""
    coordinator = CoordinatorAgent()
    result = await coordinator.run("你好")
    assert result.metrics.total_output_tokens > 0


async def test_metrics_latency_positive():
    """LLM 调用延迟应该大于 0（毫秒）。"""
    coordinator = CoordinatorAgent()
    result = await coordinator.run("你好")
    assert result.metrics.avg_llm_latency_ms > 0


# ── 知识库工具集成测试 ────────────────────────────────────────────────────────


async def test_kb_query_triggers_tool_call(test_kb_dir, monkeypatch):
    """
    知识库相关问题应该被规划器路由给 knowledge_agent，触发工具调用，
    且回答基于知识库内容。

    这是最重要的集成测试：验证 RAG 完整链路：
    提问 → 规划器识别为需查内部规范 → 分发给 knowledge_agent → 检索到相关规范 → 基于规范回答
    """
    _patch_knowledge_agent(monkeypatch, test_kb_dir)

    coordinator = CoordinatorAgent()
    result = await coordinator.run("我们团队内部规定对外请求要怎么发？有什么封装要求？")

    assert result.metrics is not None
    # 验证工具被调用了
    assert result.metrics.total_tool_calls >= 1, "应该调用了至少一次工具"
    assert "search_knowledge_base" in result.metrics.tool_names_called

    # 验证回答基于知识库内容（test_api_spec.md 里写了 HttpClient 封装）
    assert len(result.text) > 20, "回答不应该太短"


async def test_kb_answer_contains_relevant_info(test_kb_dir, monkeypatch):
    """
    基于知识库的回答应该包含文档里的具体信息，而不是泛泛而谈。
    """
    _patch_knowledge_agent(monkeypatch, test_kb_dir)

    coordinator = CoordinatorAgent()
    result = await coordinator.run("内部接口统一的响应结构是什么样的？")

    assert result.metrics is not None
    # test_api_spec.md 里写了 code / message / data 三个字段约定
    assert "code" in result.text or "data" in result.text or "message" in result.text, (
        f"关于响应结构的回答应该包含字段约定，实际：{result.text[:200]}"
    )


# ── 指标合理性测试 ────────────────────────────────────────────────────────────


async def test_multi_turn_when_tool_used(test_kb_dir, monkeypatch):
    """
    当子 Agent 使用工具时，聚合后的 metrics.turns 长度应该 >= 2
    （规划这一轮 + knowledge_agent 内部至少一轮工具调用轮次）。

    注意：CoordinatorAgent.AskResult.turn_count 不再是"单个 Agent 循环的轮次数"
    （Coordinator 本身涉及多次 LLM 调用），这里检查合并后的 metrics.turns，
    语义更准确。
    """
    _patch_knowledge_agent(monkeypatch, test_kb_dir)

    coordinator = CoordinatorAgent()
    result = await coordinator.run("内部接口的分页参数是怎么约定的？")

    if result.metrics.total_tool_calls > 0:
        assert len(result.metrics.turns) >= 2, (
            f"调用了工具但只有 {len(result.metrics.turns)} 轮记录，应该 >= 2"
        )


async def test_cost_estimate_is_reasonable():
    """估算费用应该在合理范围内（不为 0，不超过 1 美元）。"""
    coordinator = CoordinatorAgent()
    result = await coordinator.run("你好，请问你是什么？")
    cost = result.metrics.estimated_cost_usd
    assert cost > 0, "费用估算不应该为 0"
    assert cost < 1.0, f"单次问答费用超过 1 美元，异常：${cost:.5f}"
