# tests/test_task_card.py
"""18.2.9 & 18.2.12：TaskCard 契约、整图拓扑/能力校验、序列化版本迁移与协同产物协议测试。"""
import pytest

from coordinator.artifacts import PatchArtifact, ReviewIssue, ReviewReport, TestReport
from coordinator.results import TaskStatus
from coordinator.task_card import TaskCard, ToolPolicy, validate_task_graph


def test_missing_base_commit_rejected():
    card = TaskCard(
        id="t1",
        agent="code_writer",
        input="修复登录 Bug",
        goal="让登录接口不再返回 500",
        acceptance_criteria=["目标测试通过"],
    )
    with pytest.raises(ValueError, match="base_commit"):
        card.validate({"code_writer"})


def test_owned_paths_rejects_traversal():
    card = TaskCard(
        id="t1",
        request_id="r1",
        workspace_ref="ws1",
        agent="code_writer",
        input="修复登录 Bug",
        goal="让登录接口不再返回 500",
        base_commit="abc123",
        owned_paths=["../outside.py"],
        acceptance_criteria=["目标测试通过"],
    )
    with pytest.raises(ValueError, match="owned_paths"):
        card.validate({"code_writer"})


def test_can_write_to():
    card = TaskCard(
        id="t1",
        request_id="r1",
        workspace_ref="ws1",
        agent="code_writer",
        input="修复登录 Bug",
        goal="让登录接口不再返回 500",
        base_commit="abc123",
        owned_paths=["src/auth/"],
        acceptance_criteria=["目标测试通过"],
    )
    card.validate({"code_writer"})
    assert card.can_write_to("src/auth/login.py")
    assert not card.can_write_to("src/payment/pay.py")
    assert not card.can_write_to("../login.py")


def _valid_card(tid: str = "t1", agent: str = "code_writer", depends_on=None, tools=None) -> TaskCard:
    return TaskCard(
        id=tid,
        request_id="req_1",
        workspace_ref="ws_1",
        agent=agent,
        input=f"执行 {tid}",
        depends_on=depends_on or [],
        goal="将分页上限统一收敛为 50",
        base_commit="deadbeef",
        owned_paths=["catalog/", "tests/"],
        acceptance_criteria=["目标测试由失败转通过", "既有测试无回归"],
        tool_policy=ToolPolicy(allowed_tools=tools or ["read_file"]),
    )


def test_graph_validation_rejects_duplicate_missing_cycle_and_capability_mismatch():
    caps = {
        "code_writer": {"read_file", "apply_edit", "list_dir"},
        "code_reviewer": {"read_file", "list_dir", "search_code"},
    }
    # 正常拓扑
    c1 = _valid_card("t1", "code_reviewer", tools=["read_file"])
    c2 = _valid_card("t2", "code_writer", depends_on=["t1"], tools=["read_file", "apply_edit"])
    assert validate_task_graph([c1, c2], caps) == ["t1", "t2"]

    # 重复 ID
    with pytest.raises(ValueError, match="重复节点 ID"):
        validate_task_graph([c1, _valid_card("t1", "code_writer")], caps)

    # 不存在的依赖
    with pytest.raises(ValueError, match="不存在的前置依赖"):
        validate_task_graph([_valid_card("t2", depends_on=["missing"])], caps)

    # 循环依赖
    a = _valid_card("a", depends_on=["b"])
    b = _valid_card("b", depends_on=["a"])
    with pytest.raises(ValueError, match="循环依赖"):
        validate_task_graph([a, b], caps)

    # 角色能力不符（给只读 reviewer 授权写工具）
    bad_role = _valid_card("r1", "code_reviewer", tools=["apply_edit"])
    with pytest.raises(ValueError, match="不具备工具"):
        validate_task_graph([bad_role], caps)


def test_task_card_serialization_migration_and_corrupt_fields():
    card = _valid_card("t1")
    card.mark_failed("verify_err", "F2P 未通过", retryable=True)
    dumped = card.to_dict()
    loaded = TaskCard.from_dict(dumped)
    assert loaded.id == "t1"
    assert loaded.status == TaskStatus.FAILED
    assert loaded.error is not None and loaded.error.code == "verify_err" and loaded.error.retryable

    # v1 迁移：target_paths -> owned_paths
    v1_payload = {
        "schema_version": 1,
        "id": "legacy_1",
        "agent": "code_writer",
        "input": "旧版节点",
        "request_id": "req_old",
        "workspace_ref": "ws_old",
        "goal": "迁移测试",
        "base_commit": "123456",
        "target_paths": ["app/"],
        "acceptance_criteria": ["测试通过"],
    }
    migrated = TaskCard.from_dict(v1_payload)
    assert migrated.schema_version == 2
    assert migrated.owned_paths == ["app/"]
    migrated.validate({"code_writer"})

    # 未知字段、损坏状态、损坏 error 字段必须拒绝
    with pytest.raises(ValueError, match="未知字段"):
        TaskCard.from_dict({**dumped, "unexpected_field": 1})
    with pytest.raises(ValueError, match="非法任务状态"):
        TaskCard.from_dict({**dumped, "status": "not_a_status"})
    with pytest.raises(ValueError, match="error 字段结构损坏"):
        TaskCard.from_dict({**dumped, "error": "raw string"})


def test_structured_artifacts_roundtrip_and_field_consumption():
    patch = PatchArtifact.create(
        base_commit="abc123",
        workspace_id="ws_01",
        changed_files=["catalog/pager.py", "tests/test_pager.py"],
        unified_diff="diff --git a/catalog/pager.py b/catalog/pager.py\n+MAX_PAGE_SIZE = 50\n",
        author_task="t1",
    )
    restored_patch = PatchArtifact.from_dict(patch.to_dict())
    assert restored_patch.changed_files == ["catalog/pager.py", "tests/test_pager.py"]

    # 篡改 diff 时哈希校验失败
    tampered = patch.to_dict()
    tampered["unified_diff"] += "# tampered\n"
    with pytest.raises(ValueError, match="content_hash"):
        PatchArtifact.from_dict(tampered)

    report = TestReport(
        report_id="rep_1",
        task_id="t1",
        patch_id=patch.patch_id,
        base_commit=patch.base_commit,
        content_hash=patch.content_hash,
        command="pytest tests/acceptance",
        environment={"image": "local"},
        baseline_result={"t_f2p": "failed", "t_p2p": "passed"},
        target_result={"t_f2p": "failed"},
        regression_result={"t_p2p": "passed"},
        baseline_exit_code=1,
        exit_code=1,
        fail_to_pass=["t_f2p"],
        pass_to_pass=["t_p2p"],
    )
    assert not report.is_acceptable
    assert report.failed_cases() == ["t_f2p"]
    assert TestReport.from_dict(report.to_dict()).failed_cases() == ["t_f2p"]

    rev = ReviewReport(
        report_id="rev_1",
        task_id="t2",
        patch_id=patch.patch_id,
        base_commit=patch.base_commit,
        content_hash=patch.content_hash,
        issues=[ReviewIssue(severity="high", category="logic", file="catalog/pager.py", line_start=3, message="上限未改")],
    )
    assert rev.has_blocking_issues
    assert ReviewReport.from_dict(rev.to_dict()).has_blocking_issues
