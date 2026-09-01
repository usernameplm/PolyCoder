# tests/test_tool_accuracy.py
"""
工具调用准确率测试。

给 Agent 提出明确需要查知识库的问题，
验证 Agent 实际调用了 search_knowledge_base 工具。

这批测试需要调用 LLM，比单元测试慢（每个测试约 3-10 秒）。
需要 .env 里配置了有效的 API Key。
"""

import pytest
from coordinator.agent import CoordinatorAgent


def _patch_knowledge_agent(monkeypatch, test_kb_dir):
    """
    把 dispatcher 里注册的 knowledge_agent 换成指向测试知识库目录的实例，
    不影响真实的 knowledge_base/ 文件夹。14.11 里 KnowledgeAgent 支持传 kb_dir，
    就是为了这里能这样注入测试夹具。
    """
    import coordinator.dispatcher as dispatcher_module
    from sub_agents.knowledge_agent import KnowledgeAgent

    agents = dispatcher_module._get_sub_agents()
    agents["knowledge_agent"] = KnowledgeAgent(kb_dir=test_kb_dir)
    monkeypatch.setattr(dispatcher_module, "_agents", agents)


async def test_coding_task_with_spec_triggers_kb_tool(test_kb_dir, monkeypatch):
    """要求"按内部规范"写代码时，规划器应该先派 knowledge_agent 查规范，触发 search_knowledge_base 工具。"""
    _patch_knowledge_agent(monkeypatch, test_kb_dir)

    coordinator = CoordinatorAgent()
    result = await coordinator.run("请按我们团队的内部 API 规范，写一个调用用户服务的函数。")

    assert result.metrics is not None, "metrics 不应该为 None"
    assert "search_knowledge_base" in result.metrics.tool_names_called, (
        f"涉及内部规范的编码任务应该触发知识库工具，实际工具调用：{result.metrics.tool_names_called}"
    )


async def test_coding_style_question_triggers_kb_tool(test_kb_dir, monkeypatch):
    """问团队编码规范时，同样应该路由到 knowledge_agent 并触发工具调用。"""
    _patch_knowledge_agent(monkeypatch, test_kb_dir)

    coordinator = CoordinatorAgent()
    result = await coordinator.run("我们团队的命名和类型注解规范是怎么要求的？")

    assert result.metrics is not None
    assert "search_knowledge_base" in result.metrics.tool_names_called, (
        f"编码规范问题应该触发知识库工具，实际：{result.metrics.tool_names_called}"
    )


async def test_simple_question_does_not_need_tool():
    """
    普通问题（不需要查知识库的）应该走 direct_reply，不经过任何子 Agent，
    自然也就没有工具调用——规划器判断这类问题不需要拆解成任务。
    """
    coordinator = CoordinatorAgent()
    result = await coordinator.run("1 加 1 等于几？")

    assert result.metrics is not None
    assert not result.metrics.tool_names_called, (
        f"数学问题不应该触发任何工具调用，实际：{result.metrics.tool_names_called}"
    )
    assert "2" in result.text, f"1+1 应该等于 2，实际回答：{result.text}"
