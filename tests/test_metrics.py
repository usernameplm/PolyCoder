# tests/test_metrics.py
"""
SessionMetrics 单元测试。

测试所有聚合属性的计算逻辑，不调用 LLM。
每个 test_ 函数是一个独立测试用例。
"""

import time
from core.metrics import SessionMetrics, TurnRecord, ToolRecord, classify_failure, merge_metrics


def make_turn(
    turn_index: int = 0,
    duration_ms: float = 500.0,
    input_tokens: int = 100,
    output_tokens: int = 50,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    tool_calls: list[str] | None = None,
    stop_reason: str = "end_turn",
) -> TurnRecord:
    """辅助函数：快速创建 TurnRecord，测试里常用。"""
    return TurnRecord(
        turn_index=turn_index,
        duration_ms=duration_ms,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        tool_calls=tool_calls or [],
        stop_reason=stop_reason,
    )


def make_metrics(question: str = "测试问题") -> SessionMetrics:
    """辅助函数：创建空的 SessionMetrics。"""
    return SessionMetrics(session_id="test-001", question=question)


# ── 基础属性测试 ──────────────────────────────────────────────────────────────


def test_empty_metrics_zero_values():
    """没有任何记录时，所有聚合属性应该为 0。"""
    m = make_metrics()
    assert m.total_input_tokens == 0
    assert m.total_output_tokens == 0
    assert m.total_tool_calls == 0
    assert m.avg_llm_latency_ms == 0.0
    assert m.cache_hit_rate == 0.0


def test_token_accumulation():
    """多轮 LLM 调用的 token 应该累加。"""
    m = make_metrics()
    m.turns.append(make_turn(input_tokens=200, output_tokens=50))
    m.turns.append(make_turn(input_tokens=300, output_tokens=80))
    m.turns.append(make_turn(input_tokens=400, output_tokens=100))

    assert m.total_input_tokens == 900
    assert m.total_output_tokens == 230


def test_avg_llm_latency():
    """平均 LLM 延迟应该是所有轮次延迟的均值。"""
    m = make_metrics()
    m.turns.append(make_turn(duration_ms=1000.0))
    m.turns.append(make_turn(duration_ms=500.0))
    m.turns.append(make_turn(duration_ms=750.0))

    # (1000 + 500 + 750) / 3 = 750
    assert abs(m.avg_llm_latency_ms - 750.0) < 0.01


# ── Cache 命中率测试 ──────────────────────────────────────────────────────────


def test_cache_hit_rate_no_cache():
    """没有缓存命中时，命中率应该为 0。"""
    m = make_metrics()
    m.turns.append(make_turn(input_tokens=1000, cache_read_tokens=0))
    assert m.cache_hit_rate == 0.0


def test_cache_hit_rate_calculation():
    """命中率 = 缓存命中 token / 总输入 token。"""
    m = make_metrics()
    m.turns.append(make_turn(input_tokens=1000, cache_read_tokens=800))
    # 命中率 = 800 / 1000 = 0.8
    assert abs(m.cache_hit_rate - 0.8) < 0.001


def test_cache_hit_rate_multi_turn():
    """多轮时命中率基于所有轮次的总量计算。"""
    m = make_metrics()
    m.turns.append(make_turn(input_tokens=500, cache_read_tokens=400))
    m.turns.append(make_turn(input_tokens=500, cache_read_tokens=300))
    # 命中率 = (400 + 300) / (500 + 500) = 0.7
    assert abs(m.cache_hit_rate - 0.7) < 0.001


# ── 工具调用统计测试 ──────────────────────────────────────────────────────────


def test_tool_call_count():
    """tool_records 的数量应该等于 total_tool_calls。"""
    m = make_metrics()
    m.tool_records.append(ToolRecord("search_kb", 200.0, True))
    m.tool_records.append(ToolRecord("search_kb", 180.0, True))
    m.tool_records.append(ToolRecord("get_weather", 300.0, False, "网络超时"))

    assert m.total_tool_calls == 3


def test_tool_names_called():
    """tool_names_called 应该按顺序列出所有工具名。"""
    m = make_metrics()
    m.tool_records.append(ToolRecord("search_kb", 200.0, True))
    m.tool_records.append(ToolRecord("run_python", 150.0, True))

    assert m.tool_names_called == ["search_kb", "run_python"]


def test_avg_tool_latency():
    """平均工具延迟应该是所有工具耗时的均值。"""
    m = make_metrics()
    m.tool_records.append(ToolRecord("search_kb", 200.0, True))
    m.tool_records.append(ToolRecord("run_python", 100.0, True))
    # (200 + 100) / 2 = 150
    assert abs(m.avg_tool_latency_ms - 150.0) < 0.01


# ── 费用估算测试 ──────────────────────────────────────────────────────────────


def test_cost_estimation_basic():
    """费用估算：非缓存输入按输入价、输出按输出价。"""
    m = make_metrics()
    m.model = "claude-sonnet-4-6"
    m.turns.append(make_turn(input_tokens=1_000_000, output_tokens=1_000_000))
    # 100 万输入 × $3/M + 100 万输出 × $15/M = 3 + 15 = 18 USD
    assert abs(m.estimated_cost_usd - 18.0) < 0.001


def test_cost_estimation_local_model_free():
    """本地模型（_local）费用应为 0。"""
    m = make_metrics()
    m.model = "_local"
    m.turns.append(make_turn(input_tokens=100_000, output_tokens=50_000))
    assert m.estimated_cost_usd == 0.0


# ── mark_end / 端到端时长测试 ─────────────────────────────────────────────────


def test_mark_end_freezes_duration():
    """mark_end() 后 total_duration_ms 应该冻结，不再随时间增长。"""
    m = make_metrics()
    time.sleep(0.02)
    m.mark_end()
    d1 = m.total_duration_ms
    time.sleep(0.02)
    d2 = m.total_duration_ms
    assert abs(d2 - d1) < 0.1, "mark_end 后时长应该被冻结"


# ── merge_metrics 测试（15.6） ────────────────────────────────────────────────


def test_merge_metrics_combines_turns_and_tools():
    """合并后的 turns / tool_records 应该是各部分的拼接。"""
    p1 = make_metrics("规划")
    p1.turns.append(make_turn(input_tokens=100, output_tokens=50))
    p1.mark_end()

    p2 = make_metrics("子Agent")
    p2.turns.append(make_turn(input_tokens=200, output_tokens=80))
    p2.tool_records.append(ToolRecord("search_knowledge_base", 300.0, True))
    p2.mark_end()

    merged = merge_metrics("s1", "总问题", [p1, p2])
    assert len(merged.turns) == 2
    assert merged.total_input_tokens == 300
    assert merged.total_tool_calls == 1
    assert merged.tool_names_called == ["search_knowledge_base"]


def test_merge_metrics_duration_spans_parts():
    """合并后的端到端时长 = 最早子调用开始 → 最晚子调用结束（不是 ≈0）。"""
    p1 = make_metrics()
    p1._start_time = time.time() - 10.0   # 10 秒前开始
    p1._end_time = time.time() - 5.0
    p2 = make_metrics()
    p2._start_time = time.time() - 8.0
    p2._end_time = time.time() - 2.0

    merged = merge_metrics("s1", "q", [p1, p2])
    # 跨度 ≈ 10 - 2 = 8 秒（p1 开始 → p2 结束）
    assert 7.0 * 1000 < merged.total_duration_ms < 9.0 * 1000


def test_merge_metrics_empty_parts():
    """parts 为空时应返回一个空 metrics（不崩溃）。"""
    merged = merge_metrics("s1", "q", [])
    assert merged.total_input_tokens == 0
    assert merged.turns == []


def test_merge_metrics_takes_first_model():
    """model 取第一个子调用的（费用按其 Provider 价目估算）。"""
    p1 = make_metrics(); p1.model = "deepseek-v4-pro"; p1.mark_end()
    p2 = make_metrics(); p2.model = "claude-sonnet-4-6"; p2.mark_end()
    merged = merge_metrics("s1", "q", [p1, p2])
    assert merged.model == "deepseek-v4-pro"


def test_classify_failure_uses_only_explicit_signals():
    assert classify_failure(error="前置任务 't1' 失败，跳过本任务") == "spec_flaw"
    assert classify_failure(result_text="[MISSING_CONTEXT] 缺少规范") == "spec_flaw"
    assert classify_failure(retried_then_succeeded=True) == "misalignment"
    assert classify_failure(adopted_low_relevance=True) == "verification_failure"
    assert classify_failure(error="网络超时") is None
    assert classify_failure(result_text="未找到相关内容") is None
    assert classify_failure() is None


def test_unclassified_records_keep_report_quiet(capsys):
    metrics = make_metrics()
    metrics.turns.append(make_turn())
    metrics.tool_records.append(ToolRecord("read_file", 10, False, "文件不存在"))
    assert metrics.turns[0].failure_category is None
    assert metrics.tool_records[0].failure_category is None
    assert metrics.to_dict()["failure_counts"] == {}
    metrics.print_report()
    assert "失败分类" not in capsys.readouterr().out


def test_failure_counts_merge_and_report(capsys):
    first, second = make_metrics(), make_metrics()
    turn = make_turn()
    turn.failure_category = "verification_failure"
    first.turns.append(turn)
    first.tool_records.append(ToolRecord("read_file", 10, False, failure_category="misalignment"))
    second.tool_records.append(ToolRecord("write_file", 20, False, failure_category="misalignment"))
    second.dispatch_failures.append("spec_flaw")

    merged = merge_metrics("s", "question", [first, second])
    expected = {"verification_failure": 1, "misalignment": 2, "spec_flaw": 1}
    assert merged.failure_counts == merged.to_dict()["failure_counts"] == expected
    merged.print_report()
    report = capsys.readouterr().out
    assert "失败分类" in report
    assert all(name in report for name in expected)
