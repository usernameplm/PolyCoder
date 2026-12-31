# tests/test_workspace.py
"""18.3.8 & 18.3.9：独立 Git worktree、局部编辑版本校验、补丁往返重放与异常边界测试。"""
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from tools.builtin.apply_edit import WorkspaceEditSession
from verification.guard import PatchFreezer, TestCommandGuard
from workspace.manager import WorkspaceError, WorkspaceManager
from workspace.metadata import ApprovalScope


@pytest.fixture
def git_repo(tmp_path: Path):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, env=env, check=True, capture_output=True)
    (repo / "calc.py").write_text(
        "# header line\n"
        "def add(a, b):\n"
        "    return a + b\n"
        "# footer line\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=test@test.com", "-c", "user.name=test", "commit", "-m", "init"],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
    )
    return repo


def test_create_and_diff(git_repo: Path):
    manager = WorkspaceManager(git_repo, worktree_root=git_repo.parent / "worktrees")
    ws = manager.create_workspace()
    assert ws.path.exists()
    (ws.path / "calc.py").write_text("def add(a, b): return a + b + 1\n", encoding="utf-8")
    diff = manager.get_diff(ws)
    assert "return a + b + 1" in diff
    assert manager.get_changed_files(ws) == ["calc.py"]
    manager.cleanup(ws, force=True)


def test_replay_includes_new_delete_rename_and_final_newline(git_repo: Path):
    """新增、删除、重命名、无末尾换行与带末尾换行均能字节级往返重放。"""
    manager = WorkspaceManager(git_repo, worktree_root=git_repo.parent / "worktrees")
    edit = manager.create_workspace()
    replay = manager.create_workspace(edit.base_commit)
    try:
        (edit.path / "calc.py").rename(edit.path / "renamed_calc.py")
        (edit.path / "test_calc.py").write_text("from renamed_calc import add\n", encoding="utf-8")
        (edit.path / "no_trailing_nl.txt").write_text("exact line without nl", encoding="utf-8")
        changes = manager.collect(edit)
        assert set(changes.files) == {"calc.py", "renamed_calc.py", "test_calc.py", "no_trailing_nl.txt"}
        assert changes.diff.endswith("\n")

        manager.apply_diff(replay, changes.diff)
        assert manager.collect(replay) == changes
        assert (replay.path / "no_trailing_nl.txt").read_text(encoding="utf-8") == "exact line without nl"
        assert not (git_repo / "test_calc.py").exists()
    finally:
        manager.cleanup(replay, force=True)
        manager.cleanup(edit, force=True)


def test_validate_write_rejects_outside(git_repo: Path):
    manager = WorkspaceManager(git_repo, worktree_root=git_repo.parent / "worktrees")
    ws = manager.create_workspace()
    try:
        with pytest.raises(WorkspaceError):
            manager.validate_write(ws, "../outside.py", ["src/"])
        with pytest.raises(WorkspaceError):
            manager.validate_write(ws, "other/file.py", ["src/"])
    finally:
        manager.cleanup(ws, force=True)


def test_original_repo_unchanged_and_dirty_repo_not_polluted(git_repo: Path):
    """原始仓库（含用户未提交脏文件）不得被修改、带入或清除。"""
    (git_repo / "dirty_local.py").write_text("user_wip = True\n", encoding="utf-8")
    manager = WorkspaceManager(git_repo, worktree_root=git_repo.parent / "worktrees")
    assert "dirty_local.py" in manager.get_dirty_files()

    original_calc = (git_repo / "calc.py").read_text(encoding="utf-8")
    ws = manager.create_workspace()
    try:
        assert not (ws.path / "dirty_local.py").exists()
        (ws.path / "calc.py").write_text("def add(a, b): return a + b + 1\n", encoding="utf-8")
        assert (git_repo / "calc.py").read_text(encoding="utf-8") == original_calc
        assert (git_repo / "dirty_local.py").read_text(encoding="utf-8") == "user_wip = True\n"
    finally:
        manager.cleanup(ws, force=True)


def test_cleanup_failure_with_uncommitted_changes(git_repo: Path):
    manager = WorkspaceManager(git_repo, worktree_root=git_repo.parent / "worktrees")
    ws = manager.create_workspace()
    (ws.path / "calc.py").write_text("def add(a, b): return a + b + 1\n", encoding="utf-8")
    with pytest.raises(WorkspaceError):
        manager.cleanup(ws, force=False)
    manager.cleanup(ws, force=True)
    assert not ws.path.exists()


def test_workspace_isolation_and_owner_request_check(git_repo: Path):
    """两个工作区互不影响，且异常重启后不会误认其他请求创建的工作区。"""
    manager = WorkspaceManager(git_repo, worktree_root=git_repo.parent / "worktrees")
    ws1 = manager.create_workspace(owner_request_id="req_A")
    ws2 = manager.create_workspace(owner_request_id="req_B")
    try:
        (ws1.path / "calc.py").write_text("changed\n", encoding="utf-8")
        assert "return a + b" in (ws2.path / "calc.py").read_text(encoding="utf-8")

        # 正确归属可恢复句柄；用 req_B 认领 ws1 必须拒绝
        recovered = manager.get_workspace(ws1.workspace_id, ws1.base_commit, expected_request_id="req_A")
        assert recovered.workspace_id == ws1.workspace_id
        with pytest.raises(WorkspaceError, match="归属不匹配"):
            manager.get_workspace(ws1.workspace_id, ws1.base_commit, expected_request_id="req_B")
    finally:
        manager.cleanup(ws1, force=True)
        manager.cleanup(ws2, force=True)


def test_binary_file_and_non_git_rejected(git_repo: Path, tmp_path: Path):
    with pytest.raises(WorkspaceError, match="不是 Git 仓库"):
        WorkspaceManager(tmp_path / "not_a_repo")

    manager = WorkspaceManager(git_repo, worktree_root=git_repo.parent / "worktrees")
    ws = manager.create_workspace()
    try:
        (ws.path / "blob.bin").write_bytes(b"\x89PNG\r\n\x00\x01\x02")
        with pytest.raises(WorkspaceError, match="二进制"):
            manager.collect(ws)
    finally:
        manager.cleanup(ws, force=True)


async def test_apply_edit_version_conflict_ambiguous_and_patch_freezer(git_repo: Path):
    """18.3.6 & 18.3.7：版本过期、匹配 0 处、匹配多处均拒绝写盘；通过的局部编辑不改无关行，PatchFreezer 拦截未申报新文件。"""
    manager = WorkspaceManager(git_repo, worktree_root=git_repo.parent / "worktrees")
    ws = manager.create_workspace(owner_request_id="req_edit")
    mutated_count = 0

    def on_mut():
        nonlocal mutated_count
        mutated_count += 1

    scope = ApprovalScope(approved_paths=["calc.py", "tests/"], max_files=5, max_lines=200)
    session = WorkspaceEditSession(manager, ws, ["calc.py", "tests/"], scope, on_mutated=on_mut)
    apply_tool, create_tool, _ = session.build_tools()

    try:
        orig_bytes = (ws.path / "calc.py").read_bytes()
        orig_ver = hashlib.sha256(orig_bytes).hexdigest()

        # 1. 版本过期 -> 不写盘
        r_stale = await apply_tool.execute_outcome({
            "path": "calc.py",
            "expected_version": "0" * 64,
            "old_text": "return a + b",
            "new_text": "return a + b + 1",
        })
        assert not r_stale.ok and r_stale.error.code == "version_conflict"
        assert (ws.path / "calc.py").read_bytes() == orig_bytes

        # 2. 匹配不到 -> 不写盘
        r_miss = await apply_tool.execute_outcome({
            "path": "calc.py",
            "expected_version": orig_ver,
            "old_text": "non_existent_snippet()",
            "new_text": "x",
        })
        assert not r_miss.ok and r_miss.error.code == "old_text_not_found"
        assert (ws.path / "calc.py").read_bytes() == orig_bytes

        # 3. 匹配多处（换行符 "#" 出现 2 次） -> 不写盘
        r_amb = await apply_tool.execute_outcome({
            "path": "calc.py",
            "expected_version": orig_ver,
            "old_text": "# ",
            "new_text": "## ",
        })
        assert not r_amb.ok and r_amb.error.code == "ambiguous_match"
        assert (ws.path / "calc.py").read_bytes() == orig_bytes
        assert mutated_count == 0

        # 4. 合法局部编辑 -> 精确替换且保留首尾无关行
        r_ok = await apply_tool.execute_outcome({
            "path": "calc.py",
            "expected_version": orig_ver,
            "old_text": "    return a + b\n",
            "new_text": "    return a + b + 1\n",
        })
        assert r_ok.ok and mutated_count == 1
        updated_lines = (ws.path / "calc.py").read_text(encoding="utf-8").splitlines()
        assert updated_lines[0] == "# header line" and updated_lines[-1] == "# footer line"

        # 5. 新增测试文件，并验证 PatchFreezer 要求变更清单与编辑记录完全一致
        r_create = await create_tool.execute_outcome({
            "path": "tests/test_calc_new.py",
            "content": "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 4\n",
        })
        assert r_create.ok and mutated_count == 2

        guard = TestCommandGuard(["pytest -q"], ["tests/acceptance"])
        freezer = PatchFreezer(manager, guard)

        # 若漏报新文件（expected_files 只写 calc.py），禁止未交付新文件进入复验
        with pytest.raises(ValueError, match="不一致"), freezer.freeze(ws, scope, {"calc.py"}, "t1"):
            pass

        with freezer.freeze(ws, scope, session.net_changed_files(), "t1") as frozen:
            assert set(frozen.artifact.changed_files) == {"calc.py", "tests/test_calc_new.py"}
            assert (frozen.snapshot.path / "tests" / "test_calc_new.py").is_file()
        assert not frozen.snapshot.path.exists()
    finally:
        manager.cleanup(ws, force=True)
