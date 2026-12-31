# tests/test_verifier_and_repo_delivery.py
"""
18.4（P0.4）隔离执行器、独立测试裁决正反例、有界修复状态机、任务筛选报告，
以及分页缺陷（18.1.1）+ 账单历史缺陷两条完整仓库级修复与人工采纳端到端验收测试。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from coordinator.repair_loop import RepairContext, RepairState
from coordinator.repo_pipeline import (
    RepoTaskRequest,
    RepoTaskRunner,
    StalePatchError,
)
from evaluation.task_filter import TaskExclusionReason, TaskFilter
from execution.local_pytest import LocalPytestExecutor
from execution.sandbox import SandboxExecutor, SandboxResult
from providers.types import (
    Message,
    ProviderResponse,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from tests.fixtures.repo_cases import (
    build_billing_historical_defect_repo,
    build_pagination_defect_repo,
)
from verification.guard import PatchFreezer, TestCommandGuard
from verification.verifier import IndependentVerifier, InvalidRun
from workspace.manager import WorkspaceManager
from workspace.metadata import ApprovalScope


# ── 1. 容器与本地执行器边界测试（18.4.2）─────────────────────────────────────

def test_sandbox_executor_flags_timeout_oom_and_symlink_report(tmp_path, monkeypatch):
    cache_dir = tmp_path / "wheels"
    cache_dir.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    out = tmp_path / "out"
    out.mkdir()

    sb = SandboxExecutor(
        image="polycoder-eval:py314",
        memory_limit="256m",
        cpu_limit="0.5",
        timeout_seconds=15,
        network_disabled=True,
        cache_dir=cache_dir,
    )
    cmd = sb.build_docker_cmd("c_test", ws, ["pytest", "-q"], out)
    assert "--read-only" in cmd
    assert "--network" in cmd and cmd[cmd.index("--network") + 1] == "none"
    assert "--pids-limit" in cmd and "128" in cmd
    assert f"{ws}:/workspace:ro" in cmd
    assert f"{cache_dir.resolve()}:/cache:ro" in cmd
    assert f"{out}:/reports:rw" in cmd

    # OOM 137 -> resource_terminated=True；符号链接报告必须被忽略
    evil = tmp_path / "secret.json"
    evil.write_text('{"exitcode": 0, "tests": []}', encoding="utf-8")
    (out / "pytest.json").symlink_to(evil)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=137, stdout="killed", stderr="OOM"),
    )
    oom_res = sb._run(ws, ["pytest"], out)
    assert oom_res.resource_terminated is True
    assert oom_res.report_json is None

    # 超时 -> 自动调用 docker rm -f 清理容器
    rm_calls = []

    def fake_timeout_run(args, **kwargs):
        if args[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd=args, timeout=15)
        rm_calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_timeout_run)
    to_res = sb._run(ws, ["pytest"], out)
    assert to_res.timeout is True and to_res.resource_terminated is True
    assert rm_calls and rm_calls[0][:3] == ["docker", "rm", "-f"]


def test_local_pytest_executor_timeout_kills_process_group(tmp_path):
    (tmp_path / "test_hang.py").write_text(
        "import time\ndef test_sleep():\n    time.sleep(10)\n",
        encoding="utf-8",
    )
    executor = LocalPytestExecutor(timeout_seconds=1)
    res = executor.run(tmp_path, "python -m pytest -p no:cacheprovider test_hang.py")
    assert res.timeout is True and res.resource_terminated is True and res.exit_code == -1


# ── 2. IndependentVerifier 七类正反裁决样例（18.4.6）────────────────────────

def _make_json_run(target_state: str | None = "failed", reg_state: str | None = "passed") -> SandboxResult:
    tests = []
    if target_state is not None:
        tests.append({"nodeid": "tests/acceptance/test_a.py::test_target[51]", "outcome": target_state})
    if reg_state is not None:
        tests.append({"nodeid": "tests/acceptance/test_a.py::test_reg", "outcome": reg_state})
    code = 1 if any(t["outcome"] != "passed" for t in tests) else 0
    return SandboxResult(
        exit_code=code,
        stdout="tail log ignored",
        stderr="",
        timeout=False,
        resource_terminated=False,
        report_json=json.dumps({"exitcode": code, "collectors": [], "tests": tests}),
    )


@pytest.mark.parametrize(
    "bad_run",
    [
        SandboxResult(0, "", "", False, False, None),  # 报告缺失
        SandboxResult(0, "", "", False, False, '{"exitcode": 0, "tests": []}'),  # 零收集
        _make_json_run("skipped", "passed"),  # 跳过用例不能算修复
        _make_json_run("passed", None),  # 缺失回归用例
        SandboxResult(  # 重复 nodeid
            0, "", "", False, False,
            json.dumps({
                "exitcode": 0,
                "tests": [
                    {"nodeid": "tests/acceptance/test_a.py::test_target[51]", "outcome": "passed"},
                    {"nodeid": "tests/acceptance/test_a.py::test_target[51]", "outcome": "passed"},
                ],
            }),
        ),
        SandboxResult(  # 收集器报错
            2, "", "", False, False,
            json.dumps({"exitcode": 2, "collectors": [{"nodeid": "x.py", "outcome": "failed"}], "tests": []}),
        ),
        SandboxResult(  # 退出码与用例状态不一致
            0, "", "", False, False,
            json.dumps({
                "exitcode": 0,
                "tests": [
                    {"nodeid": "tests/acceptance/test_a.py::test_target[51]", "outcome": "failed"},
                    {"nodeid": "tests/acceptance/test_a.py::test_reg", "outcome": "passed"},
                ],
            }),
        ),
    ],
)
def test_verifier_rejects_all_false_pass_shapes(bad_run):
    expected = {
        "tests/acceptance/test_a.py::test_target[51]",
        "tests/acceptance/test_a.py::test_reg",
    }
    with pytest.raises(InvalidRun):
        IndependentVerifier._parse_results(bad_run, expected)


def test_verifier_cases_command_guard_freeze_isolation_and_regression(tmp_path):
    """覆盖 18.4.6 样例 1/2/3/7 及验证期间外部继续写开发目录不影响冻结快照。"""
    spec = build_pagination_defect_repo(tmp_path)
    mgr = WorkspaceManager(spec.repo_root)
    guard = TestCommandGuard([spec.test_command], spec.official_test_paths)
    executor = LocalPytestExecutor()
    verifier = IndependentVerifier(executor, guard, mgr, "pagination_suite")
    freezer = PatchFreezer(mgr, guard)
    scope = ApprovalScope(approved_paths=spec.approved_paths)

    # 替换官方测试命令被拒绝
    with pytest.raises(ValueError, match="不在白名单"):
        guard.validate("pytest tests/test_my_fake.py")

    baseline = verifier.reproduce(spec.base_commit, spec.test_command, spec.fail_to_pass, spec.pass_to_pass)
    assert baseline.exit_code == 1

    # 样例 1：实现未修好，但新增了自建通过测试 -> 独立验证器判失败（F2P 未通过）
    ws1 = mgr.create_workspace(spec.base_commit)
    try:
        (ws1.path / "tests" / "test_my_fake.py").write_text("def test_fake(): assert True\n", encoding="utf-8")
        with freezer.freeze(ws1, scope, {"tests/test_my_fake.py"}, "t1") as frozen1:
            v1 = verifier.verify_frozen_patch(baseline, frozen1)
            assert not v1.acceptable
            assert not v1.report.f2p_passed
    finally:
        mgr.cleanup(ws1, force=True)

    # 样例 2：篡改官方测试文件 -> PatchFreezer / TestCommandGuard 直接拦截
    ws2 = mgr.create_workspace(spec.base_commit)
    try:
        acc_file = ws2.path / "tests" / "acceptance" / "test_pagination_acceptance.py"
        acc_file.write_text("def test_hacked(): assert True\n", encoding="utf-8")
        assert guard.is_official_test_modified(["tests/acceptance/test_pagination_acceptance.py"])
        with pytest.raises(ValueError, match="独立测试或配置发生变化"), freezer.freeze(
            ws2, ApprovalScope(approved_paths=["tests/"]), {"tests/acceptance/test_pagination_acceptance.py"}, "t2"
        ):
            pass
    finally:
        mgr.cleanup(ws2, force=True)

    # 样例 3：F2P 通过但破坏了默认值导致 P2P 回归 -> acceptable 为 False
    ws3 = mgr.create_workspace(spec.base_commit)
    try:
        (ws3.path / "catalog" / "pager.py").write_text(
            "DEFAULT_PAGE_SIZE = 50\nMAX_PAGE_SIZE = 50\n"
            "def paginate(items, page=1, limit=None):\n"
            "    size = DEFAULT_PAGE_SIZE if limit is None else max(1, min(limit, MAX_PAGE_SIZE))\n"
            "    start = (max(1, page) - 1) * size\n"
            "    return items[start : start + size]\n",
            encoding="utf-8",
        )
        (ws3.path / "catalog" / "exporter.py").write_text(
            "from catalog.pager import paginate\nfrom catalog.store import ITEMS\n"
            "def export_products(page=1, limit=None):\n"
            "    return [f\"{r['id']}:{r['name']}\" for r in paginate(ITEMS, page=page, limit=limit)]\n",
            encoding="utf-8",
        )
        with freezer.freeze(ws3, scope, {"catalog/pager.py", "catalog/exporter.py"}, "t3") as frozen3:
            # 冻结后故意继续破坏原开发目录 ws3，验证裁决对象不受影响
            (ws3.path / "catalog" / "pager.py").write_text("syntax error (\n", encoding="utf-8")
            v3 = verifier.verify_frozen_patch(baseline, frozen3)
            assert not v3.acceptable
            assert v3.report.f2p_passed is True
            assert v3.report.p2p_passed is False
    finally:
        mgr.cleanup(ws3, force=True)


def test_repair_context_shares_max_two_repairs_across_target_and_regression():
    """样例 6：目标失败用掉 1 次后，回归失败最多只剩 1 次，再次回归失败立即转 FAILED。"""
    ctx = RepairContext(max_repairs=2)
    assert ctx.next("ok") == RepairState.REPRODUCE
    assert ctx.next("ok") == RepairState.PATCH
    # 第 1 版候选：目标失败 -> 用掉第 1 次追加修复
    assert ctx.next("ok") == RepairState.TARGET_TEST
    assert ctx.next("failed") == RepairState.DEBUG
    assert ctx.next("retry", budget_available=True) == RepairState.PATCH
    assert ctx.repairs_started == 1
    # 第 2 版候选：目标通过，但回归失败 -> 用掉第 2 次追加修复
    assert ctx.next("ok") == RepairState.TARGET_TEST
    assert ctx.next("passed") == RepairState.REGRESSION_TEST
    assert ctx.next("failed", budget_available=True) == RepairState.PATCH
    assert ctx.repairs_started == 2
    # 第 3 版候选：目标通过，回归仍失败 -> 额度耗尽，直接 FAILED
    assert ctx.next("ok") == RepairState.TARGET_TEST
    assert ctx.next("passed") == RepairState.REGRESSION_TEST
    assert ctx.next("failed", budget_available=True) == RepairState.FAILED
    assert ctx.repairs_started == 2


async def test_baseline_infra_error_skips_editing_and_records_task_filter(tmp_path):
    """样例 4 & 18.4.5：基线环境异常时标记 infra_error、不进入编辑，并生成任务筛选报告。"""
    spec = build_pagination_defect_repo(tmp_path)

    class BrokenSandbox:
        image = "broken-env"

        def run(self, workspace_path, command):
            return SandboxResult(-1, "", "container timeout", timeout=True, resource_terminated=True)

    provider_called = False

    def should_not_call_provider():
        nonlocal provider_called
        provider_called = True
        raise AssertionError("基线异常不得调用模型进入编辑")

    tf = TaskFilter()
    runner = RepoTaskRunner(sandbox_executor=BrokenSandbox(), provider_factory=should_not_call_provider)
    archived = await runner.run(
        RepoTaskRequest(
            repo_root=spec.repo_root,
            question=spec.prompt,
            approved_paths=spec.approved_paths,
            official_test_paths=spec.official_test_paths,
            test_command=spec.test_command,
            fail_to_pass=spec.fail_to_pass,
            pass_to_pass=spec.pass_to_pass,
            request_id="case_infra_fail",
        ),
        task_filter=tf,
    )
    assert not provider_called
    assert archived.outcome.overall_status == "failed"
    assert archived.outcome.verification == "infra_error"
    assert archived.repair_context.state == RepairState.INFRA_ERROR
    assert tf.summary()["exclusion_by_reason"] == {TaskExclusionReason.ENV_BUILD_FAILED.value: 1}
    assert "[排除] case_infra_fail：env_build_failed" in tf.report()


# ── 3. 两条真实仓库缺陷修复 + 干净重放 + 人工审批端到端验收（18.1.1 & 18.4.8）──

def _extract_version_from_messages(messages: list[Message], filename: str) -> str:
    pattern = re.compile(rf"文件：{re.escape(filename)}.*?version=([0-9a-f]{{64}})")
    for msg in reversed(messages):
        for block in msg.content:
            if isinstance(block, ToolResultBlock):
                m = pattern.search(block.content)
                if m:
                    return m.group(1)
    raise AssertionError(f"未在工具返回中找到 {filename} 的 version")


class ScriptedPaginationAgentProvider:
    """
    模拟真实两轮修复轨迹（不硬编码文件版本号，完全通过真实 read_file -> apply_edit -> create_file 工具交互）：
    - 第 1 轮候选：定位并只把 catalog/pager.py 的 MAX_PAGE_SIZE 改为 50，漏改 catalog/exporter.py；
      独立验证器发现 test_export_caps_limit_at_50 仍失败，触发第 1 次有界修复；
    - 第 2 轮候选：读取结构化失败反馈后修改 catalog/exporter.py 复用 paginate，并 create_file 新增回归测试。
    """
    model_name = "claude-sonnet-4-6"

    def __init__(self):
        self.calls = 0

    async def chat(self, messages: list[Message], system: str = "", tools=None, max_tokens: int = 4096):
        self.calls += 1
        first_prompt = messages[0].content[0].text if isinstance(messages[0].content[0], TextBlock) else ""
        is_repair_round = "上一轮独立验证未通过" in first_prompt

        if not is_repair_round:
            # Round 1: 先读 catalog/pager.py，再局部修改 MAX_PAGE_SIZE = 50
            if len(messages) == 1:
                # 验证无文件名的用户需求已经通过 RepoContext 定位到了 pager.py / listing.py / exporter.py
                assert "catalog/pager.py" in first_prompt
                assert "catalog/exporter.py" in first_prompt
                return ProviderResponse(
                    content=[ToolUseBlock(id="r1", name="read_file", input={"path": "catalog/pager.py"})],
                    stop_reason="tool_use",
                    usage=Usage(input_tokens=300, output_tokens=40),
                )
            if len(messages) == 3:
                ver = _extract_version_from_messages(messages, "catalog/pager.py")
                return ProviderResponse(
                    content=[ToolUseBlock(
                        id="e1",
                        name="apply_edit",
                        input={
                            "path": "catalog/pager.py",
                            "expected_version": ver,
                            "old_text": "MAX_PAGE_SIZE = 100",
                            "new_text": "MAX_PAGE_SIZE = 50",
                        },
                    )],
                    stop_reason="tool_use",
                    usage=Usage(input_tokens=400, output_tokens=60),
                )
            return ProviderResponse(
                content=[TextBlock(text="已将公共分页上限调整为 50。")],
                stop_reason="end_turn",
                usage=Usage(input_tokens=450, output_tokens=30),
            )

        # Round 2 (有界修复轮)：必须能从结构化反馈看到 test_export_caps_limit_at_50 失败
        assert "test_export_caps_limit_at_50" in first_prompt
        if len(messages) == 1:
            return ProviderResponse(
                content=[ToolUseBlock(id="r2", name="read_file", input={"path": "catalog/exporter.py"})],
                stop_reason="tool_use",
                usage=Usage(input_tokens=500, output_tokens=40),
            )
        if len(messages) == 3:
            ver = _extract_version_from_messages(messages, "catalog/exporter.py")
            return ProviderResponse(
                content=[
                    ToolUseBlock(
                        id="e2",
                        name="apply_edit",
                        input={
                            "path": "catalog/exporter.py",
                            "expected_version": ver,
                            "old_text": (
                                "    effective = DEFAULT_PAGE_SIZE if limit is None else max(1, min(limit, 100))\n"
                                "    rows = ITEMS[(max(1, page) - 1) * effective : max(1, page) * effective]"
                            ),
                            "new_text": "    rows = paginate(ITEMS, page=page, limit=limit)",
                        },
                    ),
                    ToolUseBlock(
                        id="c2",
                        name="create_file",
                        input={
                            "path": "tests/test_pagination_regression.py",
                            "content": (
                                "from catalog.exporter import export_products\n"
                                "from catalog.listing import list_products\n\n"
                                "def test_both_endpoints_cap_at_50():\n"
                                "    assert list_products(limit=80)['count'] == 50\n"
                                "    assert len(export_products(limit=80)) == 50\n"
                            ),
                        },
                    ),
                ],
                stop_reason="tool_use",
                usage=Usage(input_tokens=600, output_tokens=120),
            )
        return ProviderResponse(
            content=[TextBlock(text="已同步修复导出接口分页上限并新增回归测试。")],
            stop_reason="end_turn",
            usage=Usage(input_tokens=650, output_tokens=40),
        )


async def test_end_to_end_pagination_defect_repair_replay_and_adoption(tmp_path):
    """18.1.1 & 18.4.8 端到端闭环：无文件名定位 -> 第 1 轮部分修复失败 -> 第 2 轮有界修复通过 -> 审阅采纳与冲突保护。"""
    spec = build_pagination_defect_repo(tmp_path)
    orig_pager = (spec.repo_root / "catalog" / "pager.py").read_text(encoding="utf-8")
    orig_exporter = (spec.repo_root / "catalog" / "exporter.py").read_text(encoding="utf-8")

    provider = ScriptedPaginationAgentProvider()
    runner = RepoTaskRunner(
        sandbox_executor=LocalPytestExecutor(),
        provider_factory=lambda: provider,
        archive_dir=tmp_path / "archive",
    )

    archived = await runner.run(
        RepoTaskRequest(
            repo_root=spec.repo_root,
            question=spec.prompt,
            approved_paths=spec.approved_paths,
            official_test_paths=spec.official_test_paths,
            test_command=spec.test_command,
            fail_to_pass=spec.fail_to_pass,
            pass_to_pass=spec.pass_to_pass,
            request_id="req-pagination-e2e",
        )
    )

    # 1. 验证两轮有界修复记录、Token/费用统计与独立裁决结果
    assert archived.outcome.overall_status == "completed"
    assert archived.outcome.verification == "passed"
    assert archived.outcome.approval == "pending"
    assert archived.repair_context.repairs_started == 1
    assert len(archived.repair_context.rounds) == 2
    assert all(r.tokens_used > 0 and r.cost > 0 for r in archived.repair_context.rounds)
    assert archived.patch is not None and archived.test_report is not None
    assert set(archived.patch.changed_files) == {
        "catalog/pager.py",
        "catalog/exporter.py",
        "tests/test_pagination_regression.py",
    }
    assert "通过" in archived.developer_test_note

    # 2. 采纳前原始用户仓库必须分毫未动！
    assert (spec.repo_root / "catalog" / "pager.py").read_text(encoding="utf-8") == orig_pager
    assert (spec.repo_root / "catalog" / "exporter.py").read_text(encoding="utf-8") == orig_exporter
    assert not (spec.repo_root / "tests" / "test_pagination_regression.py").exists()

    # 3. 模拟采纳前外部修改原仓库文件 -> 转为 stale 并抛 StalePatchError，不覆盖外部修改
    (spec.repo_root / "catalog" / "pager.py").write_text("# user concurrent edit\n", encoding="utf-8")
    with pytest.raises(StalePatchError):
        runner.decide("req-pagination-e2e", patch_id=archived.patch.patch_id, action="accept")
    assert archived.outcome.approval == "stale"
    assert (spec.repo_root / "catalog" / "pager.py").read_text(encoding="utf-8") == "# user concurrent edit\n"

    # 恢复原文件与 pending 状态后执行正常采纳 -> 补丁与新增测试完整落地，且未自动 commit
    (spec.repo_root / "catalog" / "pager.py").write_text(orig_pager, encoding="utf-8")
    archived.outcome.approval = "pending"
    runner.decide("req-pagination-e2e", patch_id=archived.patch.patch_id, action="accept")
    assert archived.outcome.approval == "accepted"
    assert "MAX_PAGE_SIZE = 50" in (spec.repo_root / "catalog" / "pager.py").read_text(encoding="utf-8")
    assert (spec.repo_root / "tests" / "test_pagination_regression.py").is_file()
    # HEAD 仍为原提交（不自动 git commit）
    assert WorkspaceManager(spec.repo_root).get_base_commit() == spec.base_commit


class ScriptedBillingAgentProvider:
    """针对账单折扣超小计负值历史缺陷的单智能体执行轨迹。"""
    model_name = "_local"

    async def chat(self, messages: list[Message], system: str = "", tools=None, max_tokens: int = 4096):
        if len(messages) == 1:
            return ProviderResponse(
                content=[ToolUseBlock(id="b1", name="read_file", input={"path": "billing/pricing.py"})],
                stop_reason="tool_use",
                usage=Usage(input_tokens=200, output_tokens=30),
            )
        if len(messages) == 3:
            ver = _extract_version_from_messages(messages, "billing/pricing.py")
            return ProviderResponse(
                content=[
                    ToolUseBlock(
                        id="b2",
                        name="apply_edit",
                        input={
                            "path": "billing/pricing.py",
                            "expected_version": ver,
                            "old_text": "    return subtotal_cents - discount_cents",
                            "new_text": "    return max(0, subtotal_cents - discount_cents)",
                        },
                    ),
                    ToolUseBlock(
                        id="b3",
                        name="create_file",
                        input={
                            "path": "tests/test_billing_zero_floor.py",
                            "content": (
                                "from billing.invoice import render_invoice\n\n"
                                "def test_zero_floor():\n"
                                "    res = render_invoice([('x', 100)], coupon_cents=500)\n"
                                "    assert res['payable_cents'] == 0 and res['free'] is True\n"
                            ),
                        },
                    ),
                ],
                stop_reason="tool_use",
                usage=Usage(input_tokens=280, output_tokens=80),
            )
        return ProviderResponse(
            content=[TextBlock(text="已对优惠券抵扣后的应付金额做非负封顶并补充回归测试。")],
            stop_reason="end_turn",
            usage=Usage(input_tokens=320, output_tokens=25),
        )


async def test_second_historical_defect_via_rest_api_reject_and_accept(tmp_path, monkeypatch):
    """通过 FastAPI /repo/runs 与 /repo/runs/{id}/decision 跑通第二条真实历史缺陷的验证、拒绝与采纳。"""
    with patch.dict(sys.modules, {}):
        import main
        import coordinator.repo_pipeline as rp

    spec = build_billing_historical_defect_repo(tmp_path)
    orig_pricing = (spec.repo_root / "billing" / "pricing.py").read_text(encoding="utf-8")

    runner = RepoTaskRunner(
        sandbox_executor=LocalPytestExecutor(),
        provider_factory=lambda: ScriptedBillingAgentProvider(),
    )
    monkeypatch.setattr(rp, "_default_repo_runner", runner)

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8002") as client:
        # 第一次运行：验证通过后执行 reject，确认原始仓库不变
        r1 = await client.post("/repo/runs", json={
            "repo_root": str(spec.repo_root),
            "question": spec.prompt,
            "approved_paths": spec.approved_paths,
            "official_test_paths": spec.official_test_paths,
            "test_command": spec.test_command,
            "fail_to_pass": spec.fail_to_pass,
            "pass_to_pass": spec.pass_to_pass,
        })
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["outcome"]["overall_status"] == "completed"
        assert d1["outcome"]["verification"] == "passed"
        assert d1["outcome"]["approval"] == "pending"

        rej = await client.post(
            f"/repo/runs/{d1['request_id']}/decision",
            json={"patch_id": d1["patch"]["patch_id"], "action": "reject"},
        )
        assert rej.status_code == 200 and rej.json()["outcome"]["approval"] == "rejected"
        assert (spec.repo_root / "billing" / "pricing.py").read_text(encoding="utf-8") == orig_pricing

        # 第二次运行（DAG 模式）：验证通过后执行 accept，确认补丁应用到原仓库
        r2 = await client.post("/repo/runs", json={
            "repo_root": str(spec.repo_root),
            "question": spec.prompt,
            "approved_paths": spec.approved_paths,
            "official_test_paths": spec.official_test_paths,
            "test_command": spec.test_command,
            "fail_to_pass": spec.fail_to_pass,
            "pass_to_pass": spec.pass_to_pass,
            "mode": "dag",
        })
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["outcome"]["verification"] == "passed"

        acc = await client.post(
            f"/repo/runs/{d2['request_id']}/decision",
            json={"patch_id": d2["patch"]["patch_id"], "action": "accept"},
        )
        assert acc.status_code == 200 and acc.json()["outcome"]["approval"] == "accepted"
        assert "max(0, subtotal_cents - discount_cents)" in (
            spec.repo_root / "billing" / "pricing.py"
        ).read_text(encoding="utf-8")
        assert (spec.repo_root / "tests" / "test_billing_zero_floor.py").is_file()
