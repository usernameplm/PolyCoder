# tests/test_evaluation_harness.py
"""
19.1（P1.1）单 Agent（A）与 DAG（D）对照评估运行器、10 题 × 3 次重复实验、零误报门禁与默认策略决策测试。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from coordinator.repo_pipeline import RepoTaskRunner
from evaluation.environment import RunEnvironment
from evaluation.harness import (
    Attempt,
    EvaluationHarness,
    RunConfig,
    TaskInstance,
    decide_default_strategy,
    make_repo_runner_adapters,
)
from execution.local_pytest import LocalPytestExecutor
from providers.types import (
    Message,
    ProviderResponse,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from tests.fixtures.benchmark_10 import BenchmarkCase, build_10_task_benchmark


def test_run_environment_captures_uv_lock_and_roundtrips(tmp_path):
    env = RunEnvironment.capture(
        model_provider="anthropic",
        model_name="claude-sonnet-4-6",
        docker_image="",
        tool_set=["read_file", "apply_edit", "create_file"],
        max_turns=15,
        task_snapshot="suite-v1",
    )
    assert env.python_version
    assert len(env.requirements_hash) == 64  # uv.lock 哈希
    out = tmp_path / "env.json"
    env.save(out)
    loaded = RunEnvironment.load(out)
    assert loaded.requirements_hash == env.requirements_hash
    assert loaded.model_name == "claude-sonnet-4-6"


def test_strategy_decision_rules_and_false_verified_gate():
    # 1. 出现任何误报已验证 -> gate_passed=False，强制退回 A
    bad_summary = {
        "A": {"false_verified_count": 0, "success_rate_mean": 0.6, "first_run_success_rate": 0.6, "manual_rework_total": 2, "cost_per_solved": 0.05},
        "D": {"false_verified_count": 1, "success_rate_mean": 0.9, "first_run_success_rate": 0.9, "manual_rework_total": 0, "cost_per_solved": 0.08},
    }
    d1 = decide_default_strategy(bad_summary)
    assert not d1["gate_passed"] and d1["recommended_default"] == "A"

    # 2. D 没有明显提升解决率且成本更高 -> 保留 A 作为默认路径
    flat_summary = {
        "A": {"false_verified_count": 0, "success_rate_mean": 0.8, "first_run_success_rate": 0.8, "manual_rework_total": 1, "cost_per_solved": 0.04},
        "D": {"false_verified_count": 0, "success_rate_mean": 0.8, "first_run_success_rate": 0.8, "manual_rework_total": 1, "cost_per_solved": 0.09},
    }
    d2 = decide_default_strategy(flat_summary)
    assert d2["gate_passed"] and d2["recommended_default"] == "A"

    # 3. D 显著提升解决率但单位解决成本超上限（3.0x > 2.0x） -> 仍保留 A
    costly_summary = {
        "A": {"false_verified_count": 0, "success_rate_mean": 0.5, "first_run_success_rate": 0.5, "manual_rework_total": 3, "cost_per_solved": 0.05},
        "D": {"false_verified_count": 0, "success_rate_mean": 0.8, "first_run_success_rate": 0.8, "manual_rework_total": 1, "cost_per_solved": 0.16},
    }
    d3 = decide_default_strategy(costly_summary, max_cost_per_solved_ratio=2.0)
    assert d3["recommended_default"] == "A"

    # 4. D 零误报、显著提升解决率且成本可控 -> 推荐启用 D
    good_summary = {
        "A": {"false_verified_count": 0, "success_rate_mean": 0.6, "first_run_success_rate": 0.6, "manual_rework_total": 4, "cost_per_solved": 0.05},
        "D": {"false_verified_count": 0, "success_rate_mean": 0.8, "first_run_success_rate": 0.8, "manual_rework_total": 1, "cost_per_solved": 0.08},
    }
    d4 = decide_default_strategy(good_summary, max_cost_per_solved_ratio=2.0)
    assert d4["gate_passed"] and d4["recommended_default"] == "D"


class _BenchmarkProvider:
    """
    在真实 Git worktree 与真实工具链上执行 10 题基准测试的受控模型：
    - t09 模拟超时异常（检验异常纳入统计且不剔除分母）；
    - t10 在配置 A 模拟漏改、在配置 D 经定位审查提示后修复成功（检验 A/D 差异与独立验证器复核）；
    - 其余 8 题在 A 和 D 均通过真实 read_file -> apply_edit -> create_file 完成修复。
    """
    model_name = "claude-sonnet-4-6"

    def __init__(self, case_by_id: dict[str, BenchmarkCase], config: RunConfig, task: TaskInstance):
        self.case = case_by_id[task.task_id]
        self.config = config
        self.task = task

    async def chat(self, messages: list[Message], system: str = "", tools=None, max_tokens: int = 4096):
        if self.task.task_id == "t09_avg_empty":
            raise TimeoutError("simulated model timeout on t09")

        # DAG 的只读定位审查节点
        if "只读代码定位与审查专家" in system:
            return ProviderResponse(
                content=[TextBlock(text=f"请重点修改 {self.case.target_file} 并补回归测试。")],
                stop_reason="end_turn",
                usage=Usage(input_tokens=150, output_tokens=30),
            )

        # 编辑执行者节点
        if len(messages) == 1:
            return ProviderResponse(
                content=[ToolUseBlock(id="rd", name="read_file", input={"path": self.case.target_file})],
                stop_reason="tool_use",
                usage=Usage(input_tokens=200, output_tokens=30),
            )
        if len(messages) == 3:
            ver = None
            for b in messages[-1].content:
                if isinstance(b, ToolResultBlock):
                    m = re.search(r"version=([0-9a-f]{64})", b.content)
                    if m:
                        ver = m.group(1)
            assert ver
            # 在 t10 上，配置 A 故意只写测试漏改实现（测试反例：实现未修好绝不能误报 verified！）
            if self.task.task_id == "t10_slug_collapse" and not self.config.use_dag:
                return ProviderResponse(
                    content=[ToolUseBlock(
                        id="cf_only",
                        name="create_file",
                        input={"path": self.case.new_test_file, "content": self.case.new_test_code},
                    )],
                    stop_reason="tool_use",
                    usage=Usage(input_tokens=220, output_tokens=40),
                )

            return ProviderResponse(
                content=[
                    ToolUseBlock(
                        id="ed",
                        name="apply_edit",
                        input={
                            "path": self.case.target_file,
                            "expected_version": ver,
                            "old_text": self.case.old_snippet,
                            "new_text": self.case.new_snippet,
                        },
                    ),
                    ToolUseBlock(
                        id="cf",
                        name="create_file",
                        input={"path": self.case.new_test_file, "content": self.case.new_test_code},
                    ),
                ],
                stop_reason="tool_use",
                usage=Usage(input_tokens=260, output_tokens=70),
            )
        return ProviderResponse(
            content=[TextBlock(text="已完成候选修改。")],
            stop_reason="end_turn",
            usage=Usage(input_tokens=280, output_tokens=20),
        )


def test_10_task_ab_comparison_3_repeats_interleaved_and_zero_false_verified(tmp_path):
    """19.1.6 验收：10 个仓库任务 × A/D 两配置 × 3 次重复 = 60 次完整重放复验，零误报已验证。"""
    cases = build_10_task_benchmark(tmp_path / "repos")
    case_map = {c.instance.task_id: c for c in cases}
    tasks = [c.instance for c in cases]

    sandbox = LocalPytestExecutor()
    state_dir = tmp_path / "eval_state"

    def make_runner(cfg: RunConfig, t: TaskInstance) -> RepoTaskRunner:
        return RepoTaskRunner(
            sandbox_executor=sandbox,
            provider_factory=lambda: _BenchmarkProvider(case_map, cfg, t),
            archive_dir=state_dir / f"{cfg.name}_{t.task_id}",
        )

    exec_fn, verify_fn = make_repo_runner_adapters(runner_factory=make_runner, sandbox=sandbox)
    out_dir = tmp_path / "results"
    harness = EvaluationHarness(execute=exec_fn, verify=verify_fn, output_dir=out_dir)

    cfg_a = RunConfig("A")
    cfg_d = RunConfig("D", use_multi_agent=True, use_dag=True)
    env = RunEnvironment.capture("anthropic", "claude-sonnet-4-6", "", task_snapshot="10-tasks-v1")

    results = harness.run(tasks, [cfg_a, cfg_d], repeats=3, environment=env)
    assert len(results) == 60
    assert (out_dir / "environment.json").is_file()

    # 检查奇偶轮交替执行顺序：第 0 轮首题先 A 后 D；第 1 轮首题先 D 后 A
    r_round0 = [r.config_name for r in results[:2]]
    r_round1 = [r.config_name for r in results[20:22]]
    assert r_round0 == ["A", "D"] and r_round1 == ["D", "A"]

    summary = harness.summarize(results)
    # t09 超时（每组 3 次）必须全部保留在总分母 30 中；两组误报已验证次数必须严格为 0！
    assert summary["A"]["count"] == 30 and summary["D"]["count"] == 30
    assert summary["A"]["timeout_count"] == 3 and summary["D"]["timeout_count"] == 3
    assert summary["A"]["false_verified_count"] == 0
    assert summary["D"]["false_verified_count"] == 0

    # A 解决 8/10 = 0.80，D 解决 9/10 = 0.90（增益 +0.10 >= 0.05），零误报且成本比在 2x 内
    assert abs(summary["A"]["first_run_success_rate"] - 0.8) < 1e-6
    assert abs(summary["D"]["first_run_success_rate"] - 0.9) < 1e-6
    decision = decide_default_strategy(summary)
    assert decision["gate_passed"] is True
    assert decision["recommended_default"] == "D"
