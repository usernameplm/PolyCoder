# core/metrics.py
"""
轻量指标收集器。

在 Agentic Loop 的关键节点埋点，运行结束后打印统计数字。
这些数字可以用于：
  1. 量化 Agent 的性能（延迟、费用）
  2. 写自动化测试的断言（如：工具调用了几次？Token 消耗合理吗？）
  3. 填简历时的量化成果
"""

import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Literal


FailureCategory = Literal["spec_flaw", "misalignment", "verification_failure"]


def is_missing_context(text: str) -> bool:
    """15.13 归类和 16.1 重规划共用的答复协议，正文中的示例不算。"""
    return text.lstrip().startswith(("[MISSING_CONTEXT]", "MISSING_CONTEXT"))


def classify_failure(
    error: str = "",
    result_text: str = "",
    retried_then_succeeded: bool = False,
    adopted_low_relevance: bool = False,
) -> FailureCategory | None:
    """15.13：只根据调用方确认的信号归类，无法判定时留空。"""
    if "前置任务" in error or "MISSING_CONTEXT" in result_text:
        return "spec_flaw"
    if retried_then_succeeded:
        return "misalignment"
    if adopted_low_relevance:
        return "verification_failure"
    return None


@dataclass
class TurnRecord:
    """一轮 LLM 调用的记录（一轮 = LLM 从接收消息到返回响应）。"""

    turn_index: int
    """第几轮（从 0 开始）"""

    duration_ms: float
    """LLM 调用耗时（毫秒）。
    从发出请求到收到完整响应。"""

    input_tokens: int
    """本轮输入的 token 数（包含历史消息、system prompt、工具定义）。"""

    output_tokens: int
    """本轮 LLM 输出的 token 数。"""

    cache_read_tokens: int
    """从 Prompt Cache 命中读取的 token 数（Anthropic 专属）。
    命中缓存的 token 只收约 10% 的费用，可以大幅降低成本。"""

    cache_write_tokens: int
    """写入 Prompt Cache 的 token 数。"""

    tool_calls: list[str]
    """本轮发起的工具调用名称列表，如 ['search_knowledge_base']。"""

    stop_reason: str
    """LLM 停止的原因：
    'end_turn'  → 正常完成，不再需要工具
    'tool_use'  → 需要执行工具，Loop 继续
    'max_tokens' → 达到 token 上限，回答被截断（通常是问题）
    """

    failure_category: FailureCategory | None = None


@dataclass
class ToolRecord:
    """一次工具调用的记录。"""

    tool_name: str
    """工具名称，如 'search_knowledge_base'。"""

    duration_ms: float
    """工具执行耗时（毫秒）。"""

    success: bool
    """工具是否执行成功。"""

    error: str = ""
    """如果失败，这里存错误信息。"""

    failure_category: FailureCategory | None = None


@dataclass
class SessionMetrics:
    """一次完整 Agent 会话的指标汇总。"""

    session_id: str
    """会话 ID，用于追踪和日志关联。"""

    question: str
    """用户的原始问题。"""

    model: str = "claude-sonnet-4-6"
    """本次会话使用的模型 id，用于费用估算按 Provider 取价。
    埋点时由 run_agent_loop 传入 provider.model_name 填入（见 15.5 修改点 4）；
    这里的默认值只是占位，本地自部署模型可填 "_local"（单价 0）。"""

    turns: list[TurnRecord] = field(default_factory=list)
    """所有轮次的 LLM 调用记录。"""

    tool_records: list[ToolRecord] = field(default_factory=list)
    """所有工具调用记录（跨所有轮次）。"""

    _start_time: float = field(default_factory=time.time, repr=False)
    """会话开始时间戳，用于计算端到端延迟。"""

    _end_time: float | None = field(default=None, repr=False)
    """会话结束时间戳。会话跑完时调 mark_end() 冻结；未冻结时 total_duration_ms 用当前时刻。"""

    dispatch_failures: list[FailureCategory] = field(default_factory=list)
    """调度阶段被跳过的任务没有 LLM 轮次或工具调用，单独计数，避免虚增用量。"""

    loop_stop_reason: str = "completed"
    """本次 Agentic Loop 的最终停止原因（completed / truncated / empty / max_turns / aborted / context_exhausted）。"""

    artifact_refs: list[str] = field(default_factory=list)
    """本次子任务生成的结构化产物引用列表（如 patch_id / report_id）。"""

    def mark_end(self) -> None:
        """会话结束时调用一次，冻结端到端耗时。
        ⚠️ 必须显式冻结：否则 total_duration_ms 会一直读 time.time()，
        而 merge_metrics 合并出的新对象 _start_time 是「合并那一刻」，
        导致合并后的总延迟 ≈ 0，报告数字完全失真。"""
        self._end_time = time.time()

    # ── 聚合属性（自动从 turns 和 tool_records 计算）────────────────────────

    @property
    def total_duration_ms(self) -> float:
        """会话总耗时（毫秒）。已 mark_end() 则用冻结的结束时刻，否则用当前时刻。"""
        end = self._end_time if self._end_time is not None else time.time()
        return (end - self._start_time) * 1000

    @property
    def total_input_tokens(self) -> int:
        """所有轮次的输入 token 总数。"""
        return sum(t.input_tokens for t in self.turns)

    @property
    def total_output_tokens(self) -> int:
        """所有轮次的输出 token 总数。"""
        return sum(t.output_tokens for t in self.turns)

    @property
    def total_cache_read_tokens(self) -> int:
        """从缓存命中的 token 总数。"""
        return sum(t.cache_read_tokens for t in self.turns)

    @property
    def total_cache_write_tokens(self) -> int:
        """写入 Prompt Cache 的 token 总数（Anthropic 缓存写入按 1.25× 输入价计费，不是免费的）。"""
        return sum(t.cache_write_tokens for t in self.turns)

    @property
    def cache_hit_rate(self) -> float:
        """Prompt Cache 命中率（命中 token / 总输入 token）。
        0.0 表示完全没有命中，1.0 表示全部命中（不可能发生）。"""
        total = self.total_input_tokens
        if total == 0:
            return 0.0
        return self.total_cache_read_tokens / total

    @property
    def avg_llm_latency_ms(self) -> float:
        """平均每轮 LLM 调用耗时（毫秒）。"""
        if not self.turns:
            return 0.0
        return sum(t.duration_ms for t in self.turns) / len(self.turns)

    @property
    def total_tool_calls(self) -> int:
        """工具被调用的总次数（跨所有轮次）。"""
        return len(self.tool_records)

    @property
    def avg_tool_latency_ms(self) -> float:
        """平均工具执行耗时（毫秒）。"""
        if not self.tool_records:
            return 0.0
        return sum(r.duration_ms for r in self.tool_records) / len(self.tool_records)

    @property
    def tool_names_called(self) -> list[str]:
        """按调用顺序列出所有被调用的工具名（含重复）。"""
        return [r.tool_name for r in self.tool_records]

    @property
    def failure_counts(self) -> dict[FailureCategory, int]:
        """按已归类的事件计数，不把同一工具失败再算作一轮失败。"""
        counts = Counter(self.dispatch_failures)
        counts.update(t.failure_category for t in self.turns if t.failure_category)
        counts.update(r.failure_category for r in self.tool_records if r.failure_category)
        return dict(counts)

    @property
    def estimated_cost_usd(self) -> float:
        """按 self.model 的定价估算费用（USD）。

        ⚠️ 本项目是多 Provider 接入，费用不能写死成 Claude 单价——GPT/Gemini/本地模型
        跑出来若按 Claude 计价会严重失真。这里用一张按模型索引的价目表，且**把缓存写入
        成本也算进去**（Anthropic 缓存写入按 1.25× 输入价，之前当免费是系统性低估）。

        价目表单位：美元/百万 token，(input, cache_read, cache_write, output)。
        本地模型（Ollama/vLLM 自部署）单价填 0。价格会变，以各家官网为准。
        """
        # 每百万 token 单价：(输入, 缓存命中, 缓存写入, 输出)
        PRICES = {
            "claude-sonnet-4-6":     (3.0, 0.30, 3.75, 15.0),   # 项目默认模型（见 config.llm_model）
            "claude-sonnet-4-5":     (3.0, 0.30, 3.75, 15.0),
            "claude-opus-4-1":       (15.0, 1.50, 18.75, 75.0),
            "gpt-4o":                (2.5, 1.25, 0.0, 10.0),   # OpenAI 无独立缓存写入价
            "gpt-4o-mini":           (0.15, 0.075, 0.0, 0.60),
            "gemini-2.5-pro":        (1.25, 0.3125, 0.0, 10.0),
            # 本项目实际使用的模型（2026-08 补录，价格以各家官网为准）
            "deepseek-v4-pro":       (0.27, 0.07, 0.0, 1.10),
            "mimo-v2.5":             (1.0, 0.02, 0.0, 2.0),
            "_local":                (0.0, 0.0, 0.0, 0.0),      # 自部署本地模型
        }
        # 未知模型给一个保守的通用兜底价，并（可选）在这里打日志提醒补价
        p_in, p_cache_r, p_cache_w, p_out = PRICES.get(self.model, (3.0, 0.30, 3.75, 15.0))

        normal_input = self.total_input_tokens - self.total_cache_read_tokens
        return (
            normal_input * p_in / 1_000_000
            + self.total_cache_read_tokens * p_cache_r / 1_000_000
            + self.total_cache_write_tokens * p_cache_w / 1_000_000
            + self.total_output_tokens * p_out / 1_000_000
        )

    # ── 报告输出 ─────────────────────────────────────────────────────────────

    def print_report(self):
        """打印可截图的统计报告。运行结束后调用。"""
        divider = "─" * 52
        print(f"\n{divider}")
        print(f"  会话统计报告")
        print(f"{divider}")
        print(f"  问题：{self.question[:40]}{'...' if len(self.question) > 40 else ''}")
        print(f"  会话 ID：{self.session_id}")
        print(divider)
        print(f"  LLM 调用轮次   : {len(self.turns)} 轮")
        print(f"  平均 LLM 延迟  : {self.avg_llm_latency_ms:.0f} ms")
        print(f"  总端到端延迟   : {self.total_duration_ms:.0f} ms")
        print(divider)
        print(f"  总输入 Token   : {self.total_input_tokens:,}")
        print(f"  总输出 Token   : {self.total_output_tokens:,}")
        if self.total_cache_read_tokens > 0:
            print(f"  缓存命中 Token : {self.total_cache_read_tokens:,}"
                  f"  ({self.cache_hit_rate:.0%})")
        print(f"  估算费用       : ${self.estimated_cost_usd:.5f} USD")
        print(divider)
        if self.tool_records:
            print(f"  工具调用次数   : {self.total_tool_calls} 次")
            print(f"  平均工具延迟   : {self.avg_tool_latency_ms:.0f} ms")
            for rec in self.tool_records:
                status = "✓" if rec.success else "✗"
                print(f"    {status} {rec.tool_name}  ({rec.duration_ms:.0f} ms)")
        if failures := self.failure_counts:
            print(f"  失败分类       : {failures}")
        print(divider)

    def to_dict(self) -> dict:
        """转成字典，方便写入日志或 JSON 文件。"""
        return {
            "session_id": self.session_id,
            "question": self.question,
            "total_turns": len(self.turns),
            "total_tool_calls": self.total_tool_calls,
            "tool_names": self.tool_names_called,
            "failure_counts": self.failure_counts,
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "cache_hit_rate": round(self.cache_hit_rate, 3),
            "avg_llm_latency_ms": round(self.avg_llm_latency_ms, 1),
            "total_duration_ms": round(self.total_duration_ms, 1),
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
        }


def merge_metrics(session_id: str, question: str, parts: list[SessionMetrics]) -> SessionMetrics:
    """把多个子调用（规划 + 各子 Agent）各自的 SessionMetrics 合并成一份汇总。

    Coordinator 一次 run() 背后是多次 run_agent_loop（规划一次 + 每个子 Agent 各次），
    每次各自产出一个 SessionMetrics——本函数把它们合并为请求级汇总。

    ⚠️ 端到端时长必须显式接管：新建的 merged 其 _start_time 是「此刻」，
    直接用会算出 ≈0。真实跨度 = 最早的子调用开始 → 最晚的子调用结束。
    这里的「端到端」是各子调用时间跨度的并集上界；若子 Agent 并行跑，
    它等于墙钟时间（wall-clock），而非各段耗时相加。
    """
    model = parts[0].model if parts else "claude-sonnet-4-6"
    merged = SessionMetrics(session_id=session_id, question=question, model=model)
    for part in parts:
        merged.turns.extend(part.turns)
        merged.tool_records.extend(part.tool_records)
        merged.dispatch_failures.extend(part.dispatch_failures)
        merged.artifact_refs.extend(part.artifact_refs)
        if part.loop_stop_reason != "completed" and merged.loop_stop_reason == "completed":
            merged.loop_stop_reason = part.loop_stop_reason
    starts = [p._start_time for p in parts]
    ends = [p._end_time for p in parts if p._end_time is not None]
    if starts:
        merged._start_time = min(starts)
        # 子调用可能有未 mark_end 的，用其 _start_time 兜底，避免 max() 空序列
        merged._end_time = max(ends) if ends else max(starts)
    return merged
