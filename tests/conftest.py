# tests/conftest.py
"""
pytest 公共配置和 fixtures。

Fixture 是什么：
  pytest 里的 fixture 类似于"测试准备步骤"。
  比如"每个测试都需要一个干净的知识库工具"，
  可以写成一个 fixture，测试函数在参数里声明需要它，
  pytest 就会自动创建并传进去。
"""

import pytest
from pathlib import Path


# 测试用知识库目录的绝对路径（跟着这个文件走，不依赖工作目录）
FIXTURES_KB_DIR = Path(__file__).parent / "fixtures" / "knowledge_base"


@pytest.fixture
def test_kb_dir() -> str:
    """返回测试用知识库目录的路径字符串。"""
    return str(FIXTURES_KB_DIR)


@pytest.fixture
async def loaded_kb(test_kb_dir):
    """
    返回一个已加载测试文档的 KnowledgeBaseTool 实例。

    用法（在测试函数里声明参数名即可）：
        async def test_something(loaded_kb):
            result = await loaded_kb.execute({"query": "怎么发 HTTP 请求"})

    这里用 qdrant_url=":memory:" 走纯内存向量库，测试不依赖 Docker 起的 Qdrant 服务，
    且每个测试实例互相隔离、退出即清空。
    """
    from tools.builtin.knowledge_base import KnowledgeBaseTool
    kb = KnowledgeBaseTool(kb_dir=test_kb_dir, qdrant_url=":memory:")
    await kb.ensure_loaded()
    return kb
