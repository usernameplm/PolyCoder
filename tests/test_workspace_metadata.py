# tests/test_workspace_metadata.py
import pytest
from workspace.metadata import ApprovalScope, RepositoryMetadata


def test_repository_metadata_save_load(tmp_path):
    meta = RepositoryMetadata(
        repo_url="https://github.com/psf/requests",
        license="Apache-2.0",
        base_commit="abc123",
        notes="仅用于学术研究",
    )
    path = tmp_path / "meta.json"
    meta.save(path)
    loaded = RepositoryMetadata.load(path)
    assert loaded.repo_url == meta.repo_url
    assert loaded.license == meta.license
    assert loaded.base_commit == meta.base_commit


def test_approval_scope_allows_approved_path():
    scope = ApprovalScope(approved_paths=["src/auth/"])
    assert scope.is_path_approved("src/auth/login.py")
    assert not scope.is_path_approved("src/payment/pay.py")
    assert not scope.is_path_approved("../outside.py")
    assert not scope.is_path_approved("/etc/passwd")


def test_approval_scope_rejects_too_many_files():
    scope = ApprovalScope(approved_paths=["src/"], max_files=2)
    with pytest.raises(ValueError, match="修改文件数"):
        scope.validate_diff(["src/a.py", "src/b.py", "src/c.py"], diff_lines=10)


def test_approval_scope_rejects_too_many_lines():
    scope = ApprovalScope(approved_paths=["src/"], max_lines=100)
    with pytest.raises(ValueError, match="修改行数"):
        scope.validate_diff(["src/a.py"], diff_lines=200)


def test_approval_scope_rejects_unapproved_file():
    scope = ApprovalScope(approved_paths=["src/auth/"])
    with pytest.raises(ValueError, match="不在审批范围内"):
        scope.validate_diff(["src/payment/pay.py"], diff_lines=10)
