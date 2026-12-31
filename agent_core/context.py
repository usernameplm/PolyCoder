# agent_core/context.py
"""
上下文管理：模型窗口预算检查 + 完整工具块计数 + 成对历史压缩 + 单条超大输出裁剪（18.2.2）。
"""
from __future__ import annotations

import json
import re
from providers.types import (
    ImageBlock,
    Message,
    TextBlock,
    ToolDefinition,
    ToolResultBlock,
    ToolUseBlock,
)
from observability.logging import logger

# 默认窗口与阈值（兼容旧常量引用）
MAX_CONTEXT_TOKENS = 180_000
COMPRESS_THRESHOLD = 0.8
SAFETY_MARGIN_RATIO = 0.05

_MODEL_WINDOWS: tuple[tuple[str, int], ...] = (
    ("gemini-", 1_000_000),
    ("claude-", 200_000),
    ("gpt-4o", 128_000),
    ("gpt-4.1", 128_000),
    ("deepseek", 128_000),
    ("mimo", 128_000),
)
_DEFAULT_CONSERVATIVE_WINDOW = 64_000


class ContextExhaustedError(RuntimeError):
    """压缩与拆分后仍无法装入模型输入窗口（context_exhausted）。"""


def get_model_context_window(provider=None) -> int:
    """获取 Provider 模型的上下文窗口上限；未知模型返回保守默认值并支持显式覆盖。"""
    if provider is not None:
        explicit = getattr(provider, "context_window", None)
        if isinstance(explicit, int) and explicit > 0:
            return explicit
        model_name = str(getattr(provider, "model_name", "") or "").lower()
        for prefix, limit in _MODEL_WINDOWS:
            if prefix in model_name:
                return limit
        if model_name == "_local":
            return MAX_CONTEXT_TOKENS
    return MAX_CONTEXT_TOKENS if provider is None else _DEFAULT_CONSERVATIVE_WINDOW


def available_input_tokens(provider=None, *, output_reserve: int = 4096) -> int:
    """扣除输出预留与安全余量后的单次输入可用 Token 上界。"""
    window = get_model_context_window(provider)
    safety = max(64, int(window * SAFETY_MARGIN_RATIO))
    # 若测试设置了极小窗口，output_reserve 最多占窗口一半，保留基本输入空间用于验证续读/压缩
    effective_reserve = min(max(0, output_reserve), max(64, window // 2))
    return max(64, window - effective_reserve - min(safety, window // 4))


def _block_chars(block) -> int:
    if isinstance(block, TextBlock):
        return len(block.text)
    if isinstance(block, ToolUseBlock):
        raw_args = json.dumps(block.input, ensure_ascii=False, default=str)
        return len(block.name) + len(block.id) + len(raw_args) + 24
    if isinstance(block, ToolResultBlock):
        return len(block.content) + len(block.tool_use_id) + 24
    if isinstance(block, ImageBlock):
        return 2_000
    return len(str(block))


def estimate_tokens(
    messages: list[Message],
    *,
    system: str = "",
    tools: list[ToolDefinition] | None = None,
) -> int:
    """
    保守估算单次请求输入的 Token 数（含 system、tools 定义、消息文本、工具调用参数与工具返回全文）。
    """
    total_chars = len(system)
    if tools:
        for tool in tools:
            schema_str = json.dumps(tool.input_schema, ensure_ascii=False, default=str)
            total_chars += len(tool.name) + len(tool.description) + len(schema_str) + 16
    for msg in messages:
        for block in msg.content:
            total_chars += _block_chars(block)
    if total_chars <= 0:
        return 0
    return max(1, int(total_chars * 0.8))


def should_compress(
    messages: list[Message],
    *,
    provider=None,
    system: str = "",
    tools: list[ToolDefinition] | None = None,
    output_reserve: int = 4096,
) -> bool:
    """判断是否需要压缩历史或裁剪超大工具输出。"""
    estimated = estimate_tokens(messages, system=system, tools=tools)
    if provider is None and not system and not tools:
        threshold = int(MAX_CONTEXT_TOKENS * COMPRESS_THRESHOLD)
    else:
        threshold = int(available_input_tokens(provider, output_reserve=output_reserve) * COMPRESS_THRESHOLD)
    if estimated > threshold:
        logger.info("context_compress_triggered", estimated_tokens=estimated, threshold=threshold)
        return True
    return False


_FAILURE_LINE_RE = re.compile(
    r"(FAILED\b|AssertionError|Error:|Exception:|Traceback|\[退出码\]|version=[0-9a-f]{16,}|start_line=\d+)",
    re.IGNORECASE,
)


def truncate_tool_output(content: str, max_chars: int) -> str:
    """裁剪超大工具输出：保留首个错误/失败用例、头部上下文、末尾摘要与续读提示。"""
    if len(content) <= max_chars or max_chars <= 0:
        return content

    lines = content.splitlines()
    important: list[str] = []
    for idx, line in enumerate(lines):
        if _FAILURE_LINE_RE.search(line):
            start = max(0, idx - 1)
            end = min(len(lines), idx + 3)
            snippet = "\n".join(lines[start:end])
            if snippet not in important:
                important.append(snippet)
            if sum(len(x) for x in important) >= max_chars // 3:
                break

    important_text = "\n".join(important)
    remaining = max(80, max_chars - len(important_text) - 120)
    head_budget = max(40, int(remaining * 0.55))
    tail_budget = max(30, remaining - head_budget)

    head = content[:head_budget]
    tail = content[-tail_budget:] if tail_budget < len(content) else ""
    omitted = max(0, len(content) - len(head) - len(tail))

    parts = [head]
    if important_text and important_text not in head and important_text not in tail:
        parts.append(f"\n[保留关键失败/定位信息]\n{important_text}")
    parts.append(f"\n...（已按窗口预算省略 {omitted} 字符；如需后续代码行请用 read_file 指定 start_line/max_lines 分段续读）...\n")
    if tail:
        parts.append(tail)
    joined = "".join(parts)
    return joined[:max_chars] if len(joined) > max_chars else joined


def has_orphan_tool_blocks(messages: list[Message]) -> bool:
    """检查消息序列是否存在孤立的 ToolUseBlock 或 ToolResultBlock。"""
    pending_ids: set[str] | None = None
    for msg in messages:
        use_ids = {b.id for b in msg.content if isinstance(b, ToolUseBlock)}
        res_ids = {b.tool_use_id for b in msg.content if isinstance(b, ToolResultBlock)}
        if pending_ids is not None:
            if msg.role != "user" or res_ids != pending_ids:
                return True
            pending_ids = None
        elif res_ids:
            return True
        if use_ids:
            if msg.role != "assistant":
                return True
            pending_ids = use_ids
    return pending_ids is not None


def _safe_split_index(messages: list[Message], desired_keep_count: int) -> int:
    """寻找不会拆散 (assistant ToolUseBlock, user ToolResultBlock) 成对关系的切分点。"""
    if len(messages) <= desired_keep_count:
        return 0
    idx = len(messages) - desired_keep_count
    # 若切分点恰好落在包含 ToolResultBlock 的 user 消息上，回退一格把配对的 assistant(ToolUseBlock) 一起保留；
    # 摘要消息本身是 user(TextBlock)，后面紧跟 assistant(ToolUseBlock) + user(ToolResultBlock) 正好合法交替。
    while idx > 0 and any(isinstance(b, ToolResultBlock) for b in messages[idx].content):
        idx -= 1
    return max(0, idx)


def _format_message_for_summary(msg: Message, per_block_cap: int = 1200) -> str:
    role_label = "用户" if msg.role == "user" else "助手"
    chunks: list[str] = []
    for block in msg.content:
        if isinstance(block, TextBlock):
            text = block.text if len(block.text) <= per_block_cap else truncate_tool_output(block.text, per_block_cap)
            chunks.append(f"[{role_label}]: {text}")
        elif isinstance(block, ToolUseBlock):
            args_preview = json.dumps(block.input, ensure_ascii=False, default=str)[:300]
            chunks.append(f"[助手调用工具 {block.name}]: {args_preview}")
        elif isinstance(block, ToolResultBlock):
            flag = "失败" if block.is_error else "成功"
            excerpt = truncate_tool_output(block.content, per_block_cap)
            chunks.append(f"[工具结果 {block.tool_use_id} ({flag})]: {excerpt}")
    return "\n".join(chunks)


def _shrink_tool_results_in_place(messages: list[Message], max_chars_per_result: int) -> list[Message]:
    shrunk: list[Message] = []
    for msg in messages:
        new_blocks = []
        for block in msg.content:
            if isinstance(block, ToolResultBlock) and len(block.content) > max_chars_per_result:
                new_blocks.append(
                    ToolResultBlock(
                        tool_use_id=block.tool_use_id,
                        content=truncate_tool_output(block.content, max_chars_per_result),
                        is_error=block.is_error,
                    )
                )
            else:
                new_blocks.append(block)
        shrunk.append(Message(role=msg.role, content=new_blocks))
    return shrunk


async def compress_messages(
    messages: list[Message],
    provider,
    keep_recent_turns: int = 8,
    *,
    system: str = "",
    tools: list[ToolDefinition] | None = None,
    output_reserve: int = 4096,
) -> list[Message]:
    """
    压缩对话历史并裁剪超大工具返回，保证：
    1. 工具调用与工具返回成对保留或成对替换，绝不留下孤立块；
    2. 摘要同时覆盖文本、已读文件位置/版本、失败用例和约束；
    3. 即使不足 keep_recent_turns 轮，单条超大工具输出也会按窗口裁剪；
    4. 压缩后重新计数，仍超限时抛出 ContextExhaustedError（context_exhausted）。
    """
    from coordinator.budget import reserve_model_call, settle_model_call

    limit_tokens = available_input_tokens(provider, output_reserve=output_reserve)
    keep_count = keep_recent_turns * 2
    split_idx = _safe_split_index(messages, keep_count)

    result_messages = list(messages)
    if split_idx > 0:
        old_messages = messages[:split_idx]
        recent_messages = list(messages[split_idx:])

        per_block_cap = max(200, min(1500, int(limit_tokens * 0.4) // max(1, len(old_messages))))
        history_text = "\n".join(_format_message_for_summary(m, per_block_cap=per_block_cap) for m in old_messages)
        max_prompt_chars = max(300, int(limit_tokens * 0.75))
        if len(history_text) > max_prompt_chars:
            history_text = truncate_tool_output(history_text, max_prompt_chars)

        summary_prompt = (
            "请对以下历史对话与工具执行记录进行简洁摘要，保留：用户需求与约束、"
            "已读取的文件路径/行段/version、已作出的修改、失败测试用例与首个错误原因、下一步计划。\n\n"
            f"历史记录：\n{history_text}\n\n请输出摘要："
        )
        summary_sys = "你是专业的编程任务上下文摘要助手，请保留关键技术事实与未解决错误。"
        sum_msgs = [Message(role="user", content=[TextBlock(text=summary_prompt)])]
        desired_sum_out = min(800, max(64, limit_tokens // 3))
        in_est = estimate_tokens(sum_msgs, system=summary_sys)
        call_id, eff_max = reserve_model_call(in_est, desired_sum_out)
        actual_sum_tokens: int | None = None
        try:
            summary_response = await provider.chat(
                messages=sum_msgs,
                system=summary_sys,
                max_tokens=eff_max,
            )
            actual_sum_tokens = summary_response.usage.input_tokens + summary_response.usage.output_tokens
        finally:
            settle_model_call(call_id, actual_sum_tokens)

        summary_text = "".join(
            block.text for block in summary_response.content if isinstance(block, TextBlock)
        )
        summary_prefix = f"【对话历史摘要】\n{summary_text}"
        if recent_messages and recent_messages[0].role == "user" and not any(
            isinstance(b, ToolResultBlock) for b in recent_messages[0].content
        ):
            # 合并进首条普通 user 消息，保持严格的 user/assistant 角色交替
            merged_first = [TextBlock(text=summary_prefix + "\n\n")] + list(recent_messages[0].content)
            result_messages = [Message(role="user", content=merged_first)] + recent_messages[1:]
        else:
            result_messages = [Message(role="user", content=[TextBlock(text=summary_prefix)])] + recent_messages

        logger.info(
            "context_compress_completed",
            original_count=len(messages),
            recent_count=len(recent_messages),
        )

    # 若单个或近期工具结果本身超大，逐级收紧单个工具结果的字符预算
    overhead_tokens = estimate_tokens([], system=system, tools=tools)
    for divisor in (2, 4, 8, 16):
        if estimate_tokens(result_messages, system=system, tools=tools) <= limit_tokens:
            break
        remaining_chars = max(120, int((limit_tokens - overhead_tokens) / 0.8) // divisor)
        result_messages = _shrink_tool_results_in_place(result_messages, remaining_chars)

    # 若仍超窗且还有多轮，保留首条 user(摘要/初始问题)，成对移除最早的 (assistant, user) 轮次
    while len(result_messages) >= 4 and estimate_tokens(result_messages, system=system, tools=tools) > limit_tokens:
        if result_messages[1].role == "assistant" and result_messages[2].role == "user":
            result_messages = [result_messages[0]] + result_messages[3:]
        else:
            break

    if has_orphan_tool_blocks(result_messages):
        raise ContextExhaustedError("压缩后工具消息配对校验失败")

    if estimate_tokens(result_messages, system=system, tools=tools) > limit_tokens:
        raise ContextExhaustedError("context_exhausted：压缩与裁剪后仍超出模型上下文窗口")

    return result_messages
