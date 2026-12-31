# agent_core/loop.py
"""
Agentic Loop 核心实现。

这是整个项目最关键的文件，实现了：
  1. while True 主循环（驱动 Agent 持续工作）
  2. 工具调用检测 → 并行执行 → 结果回填（统一 ToolOutcome.ok 判定）
  3. 多种结构化终止条件（completed / truncated / empty / max_turns / aborted / context_exhausted）
  4. 模型窗口预算裁剪与请求级 Budget 预留结算
  5. 流式和非流式两种模式
"""
import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Callable
from coordinator.budget import reserve_model_call, settle_model_call
from core.tracing import get_request_id
from providers.base import BaseProvider
from providers.types import (
    Message, ToolDefinition, TextBlock, ToolUseBlock,
    ContentBlock, MessageStop, TextDelta, Usage,
)
from core.metrics import (
    FailureCategory, SessionMetrics, TurnRecord, ToolRecord, classify_failure, is_missing_context,
)
from .state import LoopState
from .executor import ToolExecutor, invalid_arguments, is_retry_of
from .context import (
    ContextExhaustedError,
    compress_messages,
    estimate_tokens,
    should_compress,
)
from observability.logging import logger
from observability.tracing import tracer
from pc_monitor import meter, probes
from persistence.run_recorder import StepKind, StepStatus, current_recorder


# ── 终止原因常量 ───────────────────────────────────────────────────────────────

STOP_COMPLETED         = "completed"          # 正常完成（LLM 不再需要工具且非空非截断）
STOP_MAX_TURNS         = "max_turns"          # 达到最大轮次
STOP_ABORTED           = "aborted"            # 被外部中断或缺少执行器
STOP_TRUNCATED         = "truncated"          # 输出达到 max_tokens / length 被截断
STOP_EMPTY             = "empty"              # 最终轮无工具调用且文本为空
STOP_CONTEXT_EXHAUSTED = "context_exhausted"  # 压缩裁剪后仍超出模型输入窗口


@dataclass
class LoopResult:
    """Agentic Loop 的最终结果。"""
    text: str           # LLM 的最终回答文字
    total_usage: Usage  # 全部轮次的累计 Token 用量
    turn_count: int     # 实际执行的轮次数
    stop_reason: str    # 终止原因
    metrics: SessionMetrics | None = None   # 本次 loop 的指标汇总（15 章埋点）


@probes.watch("loop")
async def run_agent_loop(
    prompt: str,
    provider: BaseProvider,
    system: str = "",
    tools: list[ToolDefinition] | None = None,
    executor: ToolExecutor | None = None,
    max_turns: int = 10,
    max_tokens: int = 4096,
    on_text_delta: Callable[[str], None] | None = None,
    initial_messages: list[Message] | None = None,
    session_id: str | None = None,
    agent_name: str | None = None,
    classify_answer: Callable[[str, tuple[Message, ...]], FailureCategory | None] | None = None,
) -> LoopResult:
    request_id = get_request_id()
    rec = current_recorder()
    log = logger
    if session_id:
        log = log.bind(session_id=session_id)
    if request_id:
        log = log.bind(request_id=request_id)

    starting_messages = initial_messages if initial_messages is not None else [
        Message(role="user", content=[TextBlock(text=prompt)])
    ]
    state = LoopState(messages=tuple(starting_messages))

    _metrics = SessionMetrics(
        session_id=session_id or str(uuid.uuid4())[:8],
        question=prompt,
        model=provider.model_name,
    )
    previous_failure: tuple[ToolUseBlock, ToolRecord] | None = None

    with tracer.start_as_current_span(agent_name or "agent_loop") as loop_span:
        loop_span.set_attribute("session_id", session_id or "")
        if request_id:
            loop_span.set_attribute("request_id", request_id)
        loop_span.set_attribute("provider", provider.model_name)
        loop_span.set_attribute("agent.name", agent_name or "")

        while True:

            # [检查] 轮次限制（先于压缩检查，避免 turn_count 已达上限还白跑摘要调用）
            if state.turn_count >= max_turns:
                log.warning(
                    "agent_loop_max_turns",
                    turn=state.turn_count,
                    max_turns=max_turns,
                    reason=STOP_MAX_TURNS,
                )
                _metrics.loop_stop_reason = STOP_MAX_TURNS
                _metrics.mark_end()
                return LoopResult(
                    text=f"（已达最大轮次限制 {max_turns}，任务可能未完成）",
                    total_usage=state.total_usage,
                    turn_count=state.turn_count,
                    stop_reason=STOP_MAX_TURNS,
                    metrics=_metrics,
                )

            # [检查] 上下文压缩：Token 超限时自动压缩早期历史并裁剪超大工具返回
            current_messages = list(state.messages)
            if should_compress(
                current_messages,
                provider=provider,
                system=system,
                tools=tools,
                output_reserve=max_tokens,
            ):
                try:
                    current_messages = await compress_messages(
                        current_messages,
                        provider,
                        system=system,
                        tools=tools,
                        output_reserve=max_tokens,
                    )
                except ContextExhaustedError as exc:
                    log.warning("agent_loop_context_exhausted", turn=state.turn_count, detail=str(exc))
                    _metrics.loop_stop_reason = STOP_CONTEXT_EXHAUSTED
                    _metrics.mark_end()
                    return LoopResult(
                        text=f"（{exc}）",
                        total_usage=state.total_usage,
                        turn_count=state.turn_count,
                        stop_reason=STOP_CONTEXT_EXHAUSTED,
                        metrics=_metrics,
                    )
                state = LoopState(
                    messages=tuple(current_messages),
                    turn_count=state.turn_count,
                    total_usage=state.total_usage,
                    last_transition="compressed",
                )

            # [执行] 调用 LLM，收集本轮输出（含请求级 Budget 预留与结算）
            text_chunks: list[str] = []
            tool_calls: list[ToolUseBlock] = []
            turn_usage = Usage()
            turn_stop_reason: str | None = None

            input_est = estimate_tokens(list(state.messages), system=system, tools=tools)
            call_id, effective_max_tokens = reserve_model_call(input_est, max_tokens)
            actual_tokens: int | None = None

            try:
                async with rec.step(
                    StepKind.LLM_CALL,
                    provider.model_name,
                    turn_index=state.turn_count,
                    agent_name=agent_name,
                    input=None,
                ) as llm_step:
                    with (tracer.start_as_current_span(f"turn_{state.turn_count}") as turn_span,
                          probes.step("llm") as llm):
                        _t_llm = time.time()
                        if on_text_delta:
                            pending_tool_inputs: dict[str, str] = {}
                            pending_tool_names: dict[str, str] = {}

                            async for chunk in provider.stream(
                                messages=list(state.messages),
                                system=system,
                                tools=tools or None,
                                max_tokens=effective_max_tokens,
                            ):
                                from providers.types import ToolUseStart, ToolInputDelta

                                if isinstance(chunk, TextDelta):
                                    text_chunks.append(chunk.text)
                                    on_text_delta(chunk.text)

                                elif isinstance(chunk, ToolUseStart):
                                    pending_tool_names[chunk.tool_id] = chunk.tool_name

                                elif isinstance(chunk, ToolInputDelta):
                                    pending_tool_inputs.setdefault(chunk.tool_id, "")
                                    pending_tool_inputs[chunk.tool_id] += chunk.partial_json

                                elif isinstance(chunk, MessageStop):
                                    turn_usage = chunk.usage
                                    turn_stop_reason = chunk.stop_reason

                            import json
                            for tool_id, json_str in pending_tool_inputs.items():
                                try:
                                    tool_calls.append(ToolUseBlock(
                                        id=tool_id,
                                        name=pending_tool_names.get(tool_id, "unknown"),
                                        input=json.loads(json_str),
                                    ))
                                except json.JSONDecodeError:
                                    pass

                        else:
                            response = await provider.chat(
                                messages=list(state.messages),
                                system=system,
                                tools=tools or None,
                                max_tokens=effective_max_tokens,
                            )

                            for block in response.content:
                                if isinstance(block, TextBlock):
                                    text_chunks.append(block.text)
                                elif isinstance(block, ToolUseBlock):
                                    tool_calls.append(block)

                            turn_usage = response.usage
                            turn_stop_reason = response.stop_reason

                        actual_tokens = turn_usage.input_tokens + turn_usage.output_tokens
                        is_truncated = turn_stop_reason in ("max_tokens", "length")
                        if is_truncated:
                            turn_stop_reason = "max_tokens"
                            llm.outcome = "truncated"
                            if not tool_calls:
                                meter.partial()
                        elif not tool_calls and not "".join(text_chunks).strip():
                            llm.outcome = "empty"
                            meter.partial()

                        turn_span.set_attribute("input_tokens", turn_usage.input_tokens)
                        turn_span.set_attribute("output_tokens", turn_usage.output_tokens)
                        turn_span.set_attribute("tool_calls", [tc.name for tc in tool_calls])

                        _metrics.turns.append(TurnRecord(
                            turn_index=state.turn_count,
                            duration_ms=(time.time() - _t_llm) * 1000,
                            input_tokens=turn_usage.input_tokens,
                            output_tokens=turn_usage.output_tokens,
                            cache_read_tokens=turn_usage.cache_read_tokens,
                            cache_write_tokens=turn_usage.cache_write_tokens,
                            tool_calls=[tc.name for tc in tool_calls],
                            stop_reason=turn_stop_reason or "end_turn",
                        ))
                        llm_step.finish(
                            output="".join(text_chunks) if text_chunks else None,
                            usage=turn_usage,
                            stop_reason=turn_stop_reason or "end_turn",
                            data={"tool_calls": [{"id": tc.id, "name": tc.name, "input": tc.input} for tc in tool_calls]}
                            if tool_calls
                            else None,
                        )
            finally:
                settle_model_call(call_id, actual_tokens)

            # 累积 Token 用量
            state = state.next_turn("processing", turn_usage)

            # [判断] 是否有工具调用
            if not tool_calls:
                final_text = "".join(text_chunks)
                category = None
                if is_missing_context(final_text):
                    category = classify_failure(result_text=final_text)
                elif classify_answer is not None:
                    category = classify_answer(final_text, state.messages)
                if category:
                    _metrics.turns[-1].failure_category = category
                    log.warning("agent_answer_failure", agent=agent_name,
                                turn=_metrics.turns[-1].turn_index, failure_category=category)

                if turn_stop_reason in ("max_tokens", "length"):
                    final_stop = STOP_TRUNCATED
                    log.warning(
                        "agent_loop_truncated",
                        turn=state.turn_count,
                        provider_stop_reason=turn_stop_reason,
                    )
                elif not final_text.strip():
                    final_stop = STOP_EMPTY
                    log.warning(
                        "agent_loop_empty_result",
                        turn=state.turn_count,
                        provider_stop_reason=turn_stop_reason,
                        hint="最终轮无任何文本块——疑似截断或 Provider 空响应",
                    )
                else:
                    final_stop = STOP_COMPLETED

                log.info(
                    "agent_loop_complete",
                    turn=state.turn_count,
                    total_input_tokens=state.total_usage.input_tokens,
                    total_output_tokens=state.total_usage.output_tokens,
                    stop_reason=final_stop,
                )
                _metrics.loop_stop_reason = final_stop
                _metrics.mark_end()
                return LoopResult(
                    text=final_text,
                    total_usage=state.total_usage,
                    turn_count=state.turn_count,
                    stop_reason=final_stop,
                    metrics=_metrics,
                )

            # [执行] 并行执行所有工具
            if executor is None:
                log.error("agent_loop_no_executor", turn=state.turn_count)
                _metrics.loop_stop_reason = STOP_ABORTED
                _metrics.mark_end()
                return LoopResult(
                    text="（错误：Agent 决定使用工具，但未配置 ToolExecutor）",
                    total_usage=state.total_usage,
                    turn_count=state.turn_count,
                    stop_reason=STOP_ABORTED,
                    metrics=_metrics,
                )

            log.info(
                "agent_loop_turn",
                turn=state.turn_count,
                provider=provider.model_name,
                input_tokens=turn_usage.input_tokens,
                output_tokens=turn_usage.output_tokens,
                tool_calls=[tc.name for tc in tool_calls],
                stop_reason="tool_use",
            )

            @probes.watch("tool")
            async def _timed_execute(tc: ToolUseBlock):
                async with rec.step(
                    StepKind.TOOL_CALL,
                    tc.name,
                    parent_id=llm_step.step_id,
                    turn_index=state.turn_count - 1,
                    tool_use_id=tc.id,
                    input=tc.input,
                ) as tool_step:
                    t0 = time.time()
                    result_block = (await executor.execute_all([tc]))[0]
                    # 统一以 ToolOutcome.ok（映射为 result_block.is_error）为准；
                    # 兼容未实现 execute_outcome 的简单模拟对象参数错配检查。
                    failed = result_block.is_error or (
                        result_block.content.startswith("错误：") and bool(invalid_arguments(tc, tools))
                    )
                    observation = probes.point.get()
                    if failed and observation is not None and observation.outcome == "ok":
                        probes.mark("invalid" if invalid_arguments(tc, tools) else "error", "tool")
                    _metrics.tool_records.append(ToolRecord(
                        tool_name=tc.name,
                        duration_ms=(time.time() - t0) * 1000,
                        success=not failed,
                        error=result_block.content[:200] if failed else "",
                    ))
                    tool_step.finish(
                        output=result_block.content,
                        status=StepStatus.ERROR if failed else StepStatus.OK,
                        error=result_block.content[:500] if failed else None,
                    )
                    return result_block

            tool_results = list(await asyncio.gather(*[_timed_execute(tc) for tc in tool_calls]))

            if len(tool_calls) == 1:
                call, record = tool_calls[0], _metrics.tool_records[-1]
                if (record.success and previous_failure and not tool_results[0].content.startswith("错误：")
                        and is_retry_of(previous_failure[0], call, tools)):
                    failed_record = previous_failure[1]
                    failed_record.failure_category = classify_failure(retried_then_succeeded=True)
                    probes.event("recovered", name=call.name)
                    log.warning("tool_retry_succeeded", agent=agent_name, tool_name=call.name,
                                failure_category=failed_record.failure_category)
                previous_failure = None if record.success else (call, record)
            else:
                previous_failure = None

            new_messages = list(state.messages)
            assistant_content: list[ContentBlock] = []
            if text_chunks:
                assistant_content.append(TextBlock(text="".join(text_chunks)))
            assistant_content.extend(tool_calls)
            new_messages.append(Message(role="assistant", content=assistant_content))
            new_messages.append(Message(role="user", content=tool_results))

            state = LoopState(
                messages=tuple(new_messages),
                turn_count=state.turn_count,
                total_usage=state.total_usage,
                last_transition="tool_use",
            )
