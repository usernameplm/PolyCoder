# tests/test_checkpoint_and_desktop_repo.py
"""
19.2（P1.2）唯一 RunCheckpoint、敏感信息脱敏、四类故障注入点精确恢复、篡改/非幂等转人工，
以及 Desktop 后端多文件补丁 + TestReport + 版本冲突审批验收测试。
"""
from __future__ import annotations

import re
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from coordinator.idempotency import IdempotencyStore
from coordinator.repo_pipeline import (
    FaultInjectedCrash,
    RepoTaskRequest,
    RepoTaskRunner,
    ResumeBlockedError,
)
from coordinator.run_checkpoint import CheckpointStore, RunCheckpoint
from coordinator.task_card import TaskCard, ToolPolicy
from desktop_api.server import create_app
from execution.local_pytest import LocalPytestExecutor
from providers.types import (
    Message,
    ProviderResponse,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from tests.fixtures.repo_cases import build_billing_historical_defect_repo


FAKE_SK = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
FAKE_GH = "ghp_" + "x" * 36


def test_checkpoint_sanitizer_checksum_and_monotonic_plan_version(tmp_path):
    """19.2.2 & 19.2.3：敏感键与密钥值绝不明文落盘；损坏文件与旧 plan_version 覆盖均被拦截。"""
    store = CheckpointStore(tmp_path / "ckpts")
    ckpt = RunCheckpoint(
        request_id="req_sec",
        plan_version=2,
        plan_digest="digest_v2",
        base_commit="abc123",
        workspace_ref="ws_1",
        task_results={
            "t1": {
                "api_key": FAKE_SK,
                "note": f"leaked {FAKE_SK} and {FAKE_GH} and Bearer eyJhbGciOiJIUzI1NiJ9",
            }
        },
        spent_tokens=420,
    )
    saved = store.save(ckpt)
    raw_disk = (tmp_path / "ckpts" / "req_sec.json").read_text(encoding="utf-8")
    assert FAKE_SK not in raw_disk
    assert FAKE_GH not in raw_disk
    assert "eyJhbGciOiJIUzI1NiJ9" not in raw_disk
    assert "***REDACTED***" in raw_disk

    loaded = store.load("req_sec")
    assert loaded is not None and loaded.spent_tokens == 420

    # 旧 plan_version=1 禁止覆盖已存在的 v2
    stale_v1 = RunCheckpoint(
        request_id="req_sec",
        plan_version=1,
        plan_digest="digest_v1",
        base_commit="abc123",
        workspace_ref="ws_1",
    )
    with pytest.raises(ValueError, match="旧计划版本"):
        store.save(stale_v1)

    # 篡改磁盘正文后 checksum 不一致 -> 抛 ValueError
    p = tmp_path / "ckpts" / "req_sec.json"
    p.write_text(raw_disk.replace('"spent_tokens": 420', '"spent_tokens": 0'), encoding="utf-8")
    with pytest.raises(ValueError, match="损坏"):
        store.load("req_sec")


class _ResumableBillingProvider:
    model_name = "claude-sonnet-4-6"

    def __init__(self):
        self.review_calls = 0
        self.writer_calls = 0

    async def chat(self, messages: list[Message], system: str = "", tools=None, max_tokens: int = 4096):
        if "只读代码定位与审查专家" in system:
            self.review_calls += 1
            return ProviderResponse(
                content=[TextBlock(text="定位到 billing/pricing.py 的 compute_payable 需要非负封顶。")],
                stop_reason="end_turn",
                usage=Usage(input_tokens=120, output_tokens=30),
            )

        self.writer_calls += 1
        if len(messages) == 1:
            return ProviderResponse(
                content=[ToolUseBlock(id="r1", name="read_file", input={"path": "billing/pricing.py"})],
                stop_reason="tool_use",
                usage=Usage(input_tokens=180, output_tokens=25),
            )
        if len(messages) == 3:
            ver = None
            for b in messages[-1].content:
                if isinstance(b, ToolResultBlock):
                    m = re.search(r"version=([0-9a-f]{64})", b.content)
                    if m:
                        ver = m.group(1)
            # 若发生在 after_file_write 恢复后，磁盘文件已经是修改后的新内容！
            last_text = messages[-1].content[0].content if isinstance(messages[-1].content[0], ToolResultBlock) else ""
            if "max(0, subtotal_cents - discount_cents)" in last_text:
                # 故意再尝试一次对旧锚点的重复创建，检验 CreateFile 幂等去重计数
                return ProviderResponse(
                    content=[ToolUseBlock(
                        id="c_dup",
                        name="create_file",
                        input={
                            "path": "tests/test_zero_floor.py",
                            "content": "from billing.pricing import compute_payable\ndef test_z(): assert compute_payable(10, 50) == 0\n",
                        },
                    )],
                    stop_reason="tool_use",
                    usage=Usage(input_tokens=200, output_tokens=30),
                )

            assert ver
            return ProviderResponse(
                content=[
                    ToolUseBlock(
                        id="e1",
                        name="apply_edit",
                        input={
                            "path": "billing/pricing.py",
                            "expected_version": ver,
                            "old_text": "    return subtotal_cents - discount_cents",
                            "new_text": "    return max(0, subtotal_cents - discount_cents)",
                        },
                    ),
                    ToolUseBlock(
                        id="c1",
                        name="create_file",
                        input={
                            "path": "tests/test_zero_floor.py",
                            "content": "from billing.pricing import compute_payable\ndef test_z(): assert compute_payable(10, 50) == 0\n",
                        },
                    ),
                ],
                stop_reason="tool_use",
                usage=Usage(input_tokens=240, output_tokens=60),
            )
        return ProviderResponse(
            content=[TextBlock(text="已完成修复与测试创建。")],
            stop_reason="end_turn",
            usage=Usage(input_tokens=260, output_tokens=20),
        )


@pytest.mark.parametrize(
    "fault_point",
    ["after_plan", "after_model_response", "after_file_write", "during_verification"],
)
async def test_four_fault_injection_points_resume_cleanly_with_identical_diff(tmp_path, fault_point):
    """19.2.6 & 19.2.10：规划后、模型响应后、写文件后、验证中四处崩溃均可精确恢复，最终 Diff 100% 一致。"""
    spec = build_billing_historical_defect_repo(tmp_path / f"case_{fault_point}")
    provider = _ResumableBillingProvider()
    runner = RepoTaskRunner(
        sandbox_executor=LocalPytestExecutor(),
        provider_factory=lambda: provider,
        archive_dir=tmp_path / f"state_{fault_point}",
    )

    # 先跑一次无故障基准，拿到预期参考 Diff
    ref_spec = build_billing_historical_defect_repo(tmp_path / f"ref_{fault_point}")
    ref_runner = RepoTaskRunner(
        sandbox_executor=LocalPytestExecutor(),
        provider_factory=lambda: _ResumableBillingProvider(),
        archive_dir=tmp_path / f"ref_state_{fault_point}",
    )
    ref_run = await ref_runner.run(
        RepoTaskRequest(
            repo_root=ref_spec.repo_root,
            question=ref_spec.prompt,
            approved_paths=ref_spec.approved_paths,
            official_test_paths=ref_spec.official_test_paths,
            test_command=ref_spec.test_command,
            fail_to_pass=ref_spec.fail_to_pass,
            pass_to_pass=ref_spec.pass_to_pass,
            mode="dag",
        )
    )
    expected_diff = ref_run.patch.unified_diff

    # 在指定故障点触发首次崩溃（若为 after_model_response，让 locate_review 先成功完成，在 writer 第 1 轮响应后崩溃！）
    fired = False

    def inject(point: str) -> None:
        nonlocal fired
        if fired or point != fault_point:
            return
        if point == "after_model_response" and provider.writer_calls == 0:
            return  # 让前置 locate_review 节点完成并落盘检查点，验证恢复时跳过已成功节点
        if point == "after_file_write":
            # 让 apply_edit + create_file 中第一个写入落盘后模拟进程级崩溃（尚未标记 committed 与任务检查点）
            fired = True
            raise FaultInjectedCrash("injected crash right after disk write")
        fired = True
        raise FaultInjectedCrash(f"injected crash at {point}")

    req_id = f"run-{fault_point}"
    with pytest.raises(FaultInjectedCrash, match="injected crash"):
        await runner.run(
            RepoTaskRequest(
                repo_root=spec.repo_root,
                question=spec.prompt,
                approved_paths=spec.approved_paths,
                official_test_paths=spec.official_test_paths,
                test_command=spec.test_command,
                fail_to_pass=spec.fail_to_pass,
                pass_to_pass=spec.pass_to_pass,
                mode="dag",
                request_id=req_id,
            ),
            fault_injector=inject,
        )
    assert fired

    review_calls_before_resume = provider.review_calls
    writer_calls_before_resume = provider.writer_calls

    # 显式按原 request_id 恢复执行
    resumed = await runner.resume(req_id)
    assert resumed.outcome.overall_status == "completed"
    assert resumed.outcome.verification == "passed"
    assert resumed.outcome.approval == "pending"
    assert resumed.recovery_count == 1
    assert resumed.patch is not None
    assert resumed.patch.unified_diff == expected_diff  # 恢复后最终 Diff 逐字节一致！

    if fault_point != "after_plan":
        # locate_review 已在崩溃前 succeeded，恢复时绝不重复调用审查模型！
        assert provider.review_calls == review_calls_before_resume
    if fault_point == "during_verification":
        # 补丁已在崩溃前冻结，恢复时直接逐字节校验并复验，0 次重复 writer 模型调用！
        assert provider.writer_calls == writer_calls_before_resume
    if fault_point in {"after_model_response", "after_file_write"}:
        # 中断节点重跑产生的重复 Token 可统计
        assert resumed.duplicate_tokens > 0


async def test_external_worktree_tamper_replan_and_non_idempotent_block_auto_resume(tmp_path):
    """19.2.5 & 19.2.10：worktree 被外部篡改或存在非幂等外部操作时，停止自动恢复并转人工处理；支持重规划更新检查点。"""
    spec = build_billing_historical_defect_repo(tmp_path / "tamper_case")
    runner = RepoTaskRunner(
        sandbox_executor=LocalPytestExecutor(),
        provider_factory=lambda: _ResumableBillingProvider(),
        archive_dir=tmp_path / "tamper_state",
    )

    def crash_after_plan(point: str):
        if point == "after_plan":
            raise RuntimeError("stop after plan")

    with pytest.raises(RuntimeError):
        await runner.run(
            RepoTaskRequest(
                repo_root=spec.repo_root,
                question=spec.prompt,
                approved_paths=spec.approved_paths,
                official_test_paths=spec.official_test_paths,
                test_command=spec.test_command,
                fail_to_pass=spec.fail_to_pass,
                pass_to_pass=spec.pass_to_pass,
                request_id="req_tamper",
            ),
            fault_injector=crash_after_plan,
        )

    # 1. 验证局部重规划触发检查点更新（plan_version 1 -> 2）
    ckpt1 = runner.checkpoint_store.load("req_tamper")
    assert ckpt1.plan_version == 1
    new_card = TaskCard(
        id="patch_impl_v2",
        request_id="req_tamper",
        workspace_ref=ckpt1.workspace_ref,
        agent="code_writer",
        input=spec.prompt,
        goal="重规划后的修复节点",
        base_commit=ckpt1.base_commit,
        owned_paths=list(spec.approved_paths),
        acceptance_criteria=["目标测试通过"],
        tool_policy=ToolPolicy(allowed_tools=["read_file", "apply_edit", "create_file"]),
    )
    ckpt2 = runner.replan_run("req_tamper", [new_card])
    assert ckpt2.plan_version == 2 and ckpt2.replan_count == 1

    # 2. 在 worktree 中注入未授权外部修改 -> resume 必须拒绝并标记 needs_human_review
    from workspace.manager import WorkspaceManager

    mgr = WorkspaceManager(spec.repo_root)
    ws_path = mgr.worktree_root / ckpt2.workspace_ref
    (ws_path / "billing" / "pricing.py").write_text("# external unauthorized edit\n", encoding="utf-8")

    with pytest.raises(ResumeBlockedError, match="停止自动恢复"):
        await runner.resume("req_tamper")
    blocked = runner.get_run("req_tamper")
    assert blocked is not None
    assert blocked.outcome.overall_status == "interrupted"
    assert all(n.status.value == "needs_human_review" for n in blocked.outcome.nodes.values())

    # 3. 非幂等外部操作默认标记 needs_human_confirmation，阻止自动重放
    idem = IdempotencyStore(tmp_path / "ext_idem.json")
    ext_key = idem.make_key("r1", "t1", "send_webhook", {"url": "https://example.com"}, 1, "eff1")
    idem.mark_pending(ext_key, "send_webhook", {"url": "https://example.com"}, non_idempotent_external=True)
    ok, msg = idem.reconcile_workspace(ws_path)
    assert not ok and "非幂等外部操作" in msg


def test_desktop_multi_file_repo_patch_test_report_stale_and_atomic_accept(tmp_path):
    """19.2.7–19.2.10：桌面后端展示真实 patch_id、TestReport 与审批状态；外部改动转 stale 报 409；通过后原子应用多文件并刷新文件树。"""
    spec = build_billing_historical_defect_repo(tmp_path / "desk_repo")
    # desktop_api.files.Files 枚举 src/ 与 tests/，补一个 src/readme.md 供基础清单核对
    (spec.repo_root / "src").mkdir(exist_ok=True)
    (spec.repo_root / "src" / "readme.md").write_text("# billing\n", encoding="utf-8")

    runner = RepoTaskRunner(
        sandbox_executor=LocalPytestExecutor(),
        provider_factory=lambda: _ResumableBillingProvider(),
        archive_dir=tmp_path / "desk_state",
    )
    token = uuid4().hex
    orig_pricing = (spec.repo_root / "billing" / "pricing.py").read_text(encoding="utf-8")

    with TestClient(create_app(spec.repo_root, token, "live", repo_runner=runner), base_url="http://127.0.0.1") as c:
        c.headers["Authorization"] = f"Bearer {token}"
        info = c.get("/desktop/v1/repo/info").json()
        assert info["is_git_repo"] is True and info["base_commit"] == spec.base_commit

        rid = str(uuid4())
        start_resp = c.post("/desktop/v1/repo/runs", json={
            "request_id": rid,
            "session_id": str(uuid4()),
            "question": spec.prompt,
            "approved_paths": spec.approved_paths,
            "official_test_paths": spec.official_test_paths,
            "test_command": spec.test_command,
            "fail_to_pass": spec.fail_to_pass,
            "pass_to_pass": spec.pass_to_pass,
            "run_mode": "dag",
            "allow_model": True,
        })
        assert start_resp.status_code == 202

        # 订阅事件流直到运行进入 review
        _ = c.get(f"/desktop/v1/runs/{rid}/events")
        snap = c.get(f"/desktop/v1/runs/{rid}").json()
        assert snap["status"] == "review"
        assert snap["is_repo_run"] is True
        assert snap["verification"] == "passed"
        assert snap["approval"] == "pending"
        assert snap["patch_id"] and snap["checkpoint_id"]
        assert set(snap["changed_files"]) == {"billing/pricing.py", "tests/test_zero_floor.py"}
        assert snap["test_report"]["is_acceptable"] is True

        # 审批前原仓库文件仍未改变
        assert (spec.repo_root / "billing" / "pricing.py").read_text(encoding="utf-8") == orig_pricing
        assert not (spec.repo_root / "tests" / "test_zero_floor.py").exists()

        # 外部篡改原仓库文件 -> 查询与审批均识别 stale（409），绝不部分写入新测试文件
        (spec.repo_root / "billing" / "pricing.py").write_text("# concurrent edit\n", encoding="utf-8")
        stale_snap = c.get(f"/desktop/v1/runs/{rid}").json()
        assert stale_snap["approval"] == "stale"
        conflict = c.post(
            f"/desktop/v1/repo/runs/{rid}/decision",
            json={"action": "accept", "patch_id": snap["patch_id"]},
        )
        assert conflict.status_code == 409
        assert not (spec.repo_root / "tests" / "test_zero_floor.py").exists()

        # 恢复原文件并重置归档审批状态为 pending 后采纳 -> 多文件补丁原子落盘，且新测试文件进入桌面 workspace 清单
        (spec.repo_root / "billing" / "pricing.py").write_text(orig_pricing, encoding="utf-8")
        runner._runs[rid].outcome.approval = "pending"
        runner._runs[rid].run_approval = "pending"
        c_run = runner.get_run(rid)
        assert c_run.outcome.approval == "pending"

        # 同步桌面侧缓存标记以演练正常采纳
        applied = c.post(
            f"/desktop/v1/repo/runs/{rid}/decision",
            json={"action": "accept", "patch_id": snap["patch_id"]},
        )
        assert applied.status_code == 200
        applied_json = applied.json()
        assert applied_json["status"] == "applied"
        assert applied_json["approval"] == "accepted"
        assert "max(0, subtotal_cents - discount_cents)" in (
            spec.repo_root / "billing" / "pricing.py"
        ).read_text(encoding="utf-8")
        assert (spec.repo_root / "tests" / "test_zero_floor.py").is_file()

        ws_files = {f["path"] for f in c.get("/desktop/v1/workspace").json()["files"]}
        assert "tests/test_zero_floor.py" in ws_files
