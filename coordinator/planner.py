# coordinator/planner.py
"""
任务规划器：调用 LLM，把用户请求（及可选的只读仓库探索摘要 RepoContext）拆分成结构化任务计划（JSON）。
"""
import json
import re
from dataclasses import dataclass, field
from agent_core.context import (
    ContextExhaustedError,
    compress_messages,
    estimate_tokens,
    should_compress,
)
from coordinator.budget import reserve_model_call, settle_model_call
from core.tracing import get_request_id
from providers.router import get_provider
from providers.types import Message, TextBlock, Usage
from observability.logging import logger
from pc_monitor import meter, probes


@dataclass
class TaskSpec:
    """单个任务的规格。"""
    id: str
    agent: str           # 对应哪个子 Agent 的 name
    input: str           # 任务描述（发给子 Agent 的 prompt）
    depends_on: list[str] = field(default_factory=list)


_COORDINATOR_SYSTEM = """
你是一个 Coding Agent 的任务协调者。接收用户的代码相关请求，拆分为子任务并以 JSON 格式返回计划。

可用的子 Agent：
- code_writer：代码生成与修改专家，支持目录浏览、代码搜索、分段读取、写入与验证
- code_reviewer：代码审查专家（只读），检查安全漏洞、逻辑错误、代码质量
- debugger：调试专家，定位复现并修复 Bug，运行代码验证修复效果
- test_writer：测试专家，生成 pytest 单元测试（仅限写测试文件），覆盖正常/边界/异常场景
- knowledge_agent：检索团队内部 API 规范、编码规范、错误码等技术约定。
  当编码 / 审查任务需要遵循内部规范时，先用它查出规范，再把结果作为上下文
  交给 code_writer / code_reviewer（作为它们的前置依赖任务）。

任务拆分原则：
- 代码审查 + 修复 + 写测试 → 三个串行任务（review → debug → test_writer）
- 多个独立文件的只读审查 → 并行任务
- 简单的代码生成请求 → 单个 code_writer 任务
- 需要遵循内部规范的编码请求 → knowledge_agent（查规范）在前，code_writer /
  code_reviewer（用规范）在后，用 depends_on 串起来

输出格式（严格遵守，不要有其他文字）：
{
  "tasks": [
    {
      "id": "t1",
      "agent": "agent名称（五选一）",
      "input": "给该 agent 的具体任务描述（需包含文件名、函数名等上下文）",
      "depends_on": []
    }
  ]
}

规则：
- depends_on 为 [] 表示可与其他无依赖任务并行执行
- depends_on 为 ["t1"] 表示需要 t1 完成后才能执行（t1 的结果会自动注入）
- 只输出 JSON，不要有任何其他文字
- 如果请求只是纯问答/解释、不需要修改文件或调用子 Agent，返回 {"tasks": [], "reply": "直接回复的内容"}
"""


@probes.watch("plan")
async def make_plan(
    user_request: str,
    session_id: str | None = None,
    history: list[Message] | None = None,
    *,
    repo_context_prompt: str | None = None,
) -> tuple[list[TaskSpec], str | None, Usage, "SessionMetrics"]:
    import time
    import uuid
    from core.metrics import SessionMetrics, TurnRecord

    log = logger
    if session_id:
        log = log.bind(session_id=session_id)
    if rid := get_request_id():
        log = log.bind(request_id=rid)
    provider = get_provider()

    effective_prompt = (
        f"{user_request}\n\n{repo_context_prompt}" if repo_context_prompt else user_request
    )
    messages: list[Message] = list(history) if history else []
    messages.append(Message(role="user", content=[TextBlock(text=effective_prompt)]))

    # 18.2.2：规划器同样遵守模型上下文窗口，必要时先压缩早期会话历史
    if should_compress(
        messages,
        provider=provider,
        system=_COORDINATOR_SYSTEM,
        output_reserve=2048,
    ):
        messages = await compress_messages(
            messages,
            provider,
            system=_COORDINATOR_SYSTEM,
            output_reserve=2048,
        )

    metrics = SessionMetrics(
        session_id=session_id or str(uuid.uuid4())[:8],
        question=user_request,
        model=provider.model_name,
    )

    input_est = estimate_tokens(messages, system=_COORDINATOR_SYSTEM)
    call_id, effective_max_tokens = reserve_model_call(input_est, 2048)
    actual_tokens: int | None = None
    _t0 = time.time()
    try:
        response = await provider.chat(
            messages=messages,
            system=_COORDINATOR_SYSTEM,
            max_tokens=effective_max_tokens,
        )
        actual_tokens = response.usage.input_tokens + response.usage.output_tokens
    finally:
        settle_model_call(call_id, actual_tokens)

    metrics.turns.append(TurnRecord(
        turn_index=0,
        duration_ms=(time.time() - _t0) * 1000,
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
        cache_read_tokens=response.usage.cache_read_tokens,
        cache_write_tokens=response.usage.cache_write_tokens,
        tool_calls=[],
        stop_reason=response.stop_reason or "end_turn",
    ))
    if response.stop_reason in ("max_tokens", "length"):
        metrics.loop_stop_reason = "truncated"
    metrics.mark_end()
    meter.part(metrics)

    raw_text = ""
    for block in response.content:
        if isinstance(block, TextBlock):
            raw_text += block.text

    tasks, direct_reply = _parse_plan(raw_text, log)
    return tasks, direct_reply, response.usage, metrics


def _parse_plan(text: str, log=None) -> tuple[list[TaskSpec], str | None]:
    """解析 LLM 输出的 JSON 任务计划。"""
    if log is None:
        log = logger
    cleaned = re.sub(r"```(?:json)?\s*", "", text).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1:
        probes.mark("fallback")
        return [], text.strip()

    try:
        plan = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError as e:
        probes.mark("json_error")
        meter.partial()
        log.warning("planner_json_error", position=e.pos)
        return [], text.strip()

    tasks_raw = plan.get("tasks", [])
    direct_reply = plan.get("reply")

    if not tasks_raw:
        return [], direct_reply if direct_reply is not None else text.strip()

    if not isinstance(tasks_raw, list) or not all(isinstance(t, dict) for t in tasks_raw):
        probes.mark("invalid")
        meter.partial()
        log.warning("planner_invalid_tasks")
        return [], text.strip()

    specs = [
        TaskSpec(
            id=t.get("id", f"t{i}"),
            agent=t.get("agent", ""),
            input=t.get("input", ""),
            depends_on=t.get("depends_on", []),
        )
        for i, t in enumerate(tasks_raw)
    ]

    return specs, None
