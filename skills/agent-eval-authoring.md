---
name: agent-eval-authoring
description: 为子 Agent、工具或多 Agent 编排编写、审查 pytest 评测时加载。指导选择模拟或真实模型、构造最小 fixture、检查调用轨迹和回答质量，并设置评测预算。
---

# Agent 评测代码编写指南

先写一句验收条件：「给定什么输入，系统必须做什么、不得做什么？」每个用例只回答一个问题。

## 一、先选测试层

先问：**把模型回复固定下来，这条测试还能证明目标行为吗？** 能就用固定回复，只有需要判断模型自身的决策或回答质量时才调真实 LLM。

- **指标计算**：参考 `tests/test_metrics.py`。直接构造 `TurnRecord`、`ToolRecord` 和 `SessionMetrics`，用已知数据核对费用、缓存命中率或失败计数。
- **检索质量**：参考 `tests/test_rag.py`。使用 `loaded_kb` 和 `tests/fixtures/knowledge_base/` 的固定文档，分别检查命中来源和无关问题的 `found=false`。内存 Qdrant 不需要 Docker，但仍需本地向量和重排模型。
- **工具与编排**：验证参数传递、工具结果回填、依赖顺序或失败归类，用 `AsyncMock` 固定模型轨迹，参考 `tests/test_failure_classification.py`。验证模型是否**主动选对工具**才用 `tests/test_tool_accuracy.py`，该文件当前会调用真实 LLM。
- **端到端回答**：参考 `tests/test_agent_e2e.py`。从 `CoordinatorAgent.run()` 发起请求，用 `result.text` 检查关键事实，用 `result.metrics` 检查行为和开销。

## 二、给新 Agent 或工具写用例

1. **准备最小 fixture**：只保留目标行为依赖的数据。提前写明正确答案或预期轨迹，不从被测输出反推期望值。不要依赖个人工作区、历史会话或线上知识库。
2. **结构断言**：看 `metrics.tool_names_called` 和 `metrics.tool_records`。参数用工具 `execute` 的调用记录核对；并行任务只断言必要的依赖顺序，不固定谁先完成。
3. **语义断言**：核对接口名、错误码、来源或可解析的字段。若模型是模拟的，要检查系统实际传递的数据，不要把预设的模型答案当作质量证据。
4. **负向断言**：给出一个不应调用工具、检索未命中或缺少前置输入的反例。核对禁止的调用没有发生，或 `metrics.failure_counts` 中的类别和次数符合预期。空字典只表示没有已归类事件，仍要检查工具是否成功。
5. **限制开销**：直接测试 `run_agent_loop` 时设置 `max_turns` 和 `max_tokens`。真实模型用例事先约定轮次或费用上限，运行后检查 `len(metrics.turns)` 或 `metrics.estimated_cost_usd`。事后断言不能代替运行时限额。

## 三、示例：验证工具结果回填（无需 API Key）

第一轮指定回读 `t1`，第二轮结束。关键证据是第二轮模型收到的工具结果，不是模型说了「完成」。

```python
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent_core.executor import ToolExecutor
from agent_core.loop import run_agent_loop
from providers.types import ProviderResponse, TextBlock, ToolUseBlock, Usage
from tools.builtin.prior_output import GetPriorOutputTool
from tools.registry import ToolRegistry


async def test_prior_output_reaches_next_turn():
    tool = GetPriorOutputTool({"t1": "MAX_PAGE_SIZE = 50"})
    call = ToolUseBlock(id="call1", name=tool.name, input={"task_id": "t1"})
    chat = AsyncMock(side_effect=[
        ProviderResponse(content=[call], stop_reason="tool_use", usage=Usage()),
        ProviderResponse(content=[TextBlock(text="完成")], stop_reason="end_turn", usage=Usage()),
    ])
    result = await run_agent_loop(
        "回读 t1", provider=SimpleNamespace(model_name="_local", chat=chat),
        tools=[tool.definition], executor=ToolExecutor(ToolRegistry().register(tool)),
        max_turns=2, max_tokens=128,
    )

    block = chat.await_args.kwargs["messages"][-1].content[0]
    assert block.tool_use_id == call.id
    assert not block.is_error and "MAX_PAGE_SIZE = 50" in block.content
    assert result.metrics.tool_names_called == ["get_prior_output"]
    assert len(result.metrics.turns) == 2
```

## 四、避免这些反模式

- 不把正常、边界、失败和成本检查全塞进一个测试。按失败原因拆分，重复输入用 `pytest.mark.parametrize`。
- 不逐字匹配真实模型的整段回复，也不把「非空」当作「答对」。
- 不为跑一条离线用例启动整个测试目录。用 `pytest 文件路径::用例名` 定向执行，报告实际通过、失败和未运行的项。
