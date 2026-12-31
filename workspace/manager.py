# workspace/manager.py
"""
版本化仓库工作区管理（18.3.5）。

每个开发请求对应一个独立的 Git worktree：
  - 原始仓库不作为默认写入目标，也不触碰用户的暂存区或未提交修改；
  - 在临时 GIT_INDEX_FILE 中收集新增、修改、删除并导出字节级保真统一 Diff；
  - 通过请求归属元数据防止异常退出后误认其他请求的工作区；
  - 最终可在干净基线 worktree 上重放补丁并逐项比对。
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path


class WorkspaceError(RuntimeError):
    """工作区操作失败。"""


@dataclass
class WorkspaceInfo:
    workspace_id: str
    path: Path
    base_commit: str
    repo_root: Path
    owner_request_id: str = ""


@dataclass
class ChangeSet:
    files: list[str]
    lines: int
    diff: str


class WorkspaceManager:
    """管理基于 Git worktree 的隔离工作区。"""

    def __init__(self, repo_root: str | Path, worktree_root: str | Path | None = None):
        self.repo_root = Path(repo_root).resolve()
        if not (self.repo_root / ".git").exists():
            raise WorkspaceError(f"不是 Git 仓库: {self.repo_root}")
        self.worktree_root = Path(
            worktree_root or self.repo_root.parent / f".polycoder-worktrees-{self.repo_root.name}"
        ).resolve()
        self.worktree_root.mkdir(parents=True, exist_ok=True)
        self._owners_dir = self.worktree_root / ".owners"
        self._owners_dir.mkdir(parents=True, exist_ok=True)

    def _owner_file(self, workspace_id: str) -> Path:
        return self._owners_dir / f"{workspace_id}.json"

    def _run(
        self,
        *args: str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        data: bytes | None = None,
    ) -> str:
        """不做换行转换；只有读取 commit ID 的调用方可以去掉末尾换行。"""
        base_env = {
            **(env or os.environ),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        result = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-c", "core.autocrlf=false", *args],
            cwd=cwd or self.repo_root,
            capture_output=True,
            env=base_env,
            input=data,
            check=False,
        )
        if result.returncode != 0:
            raise WorkspaceError(result.stderr.decode("utf-8", errors="replace").strip())
        try:
            return result.stdout.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceError("当前版本只支持 UTF-8 文本补丁") from exc

    def get_base_commit(self) -> str:
        return self._run("rev-parse", "HEAD").strip()

    def resolve_commit(self, ref: str | None = None) -> str:
        target = ref or "HEAD"
        return self._run("rev-parse", "--verify", "--end-of-options", f"{target}^{{commit}}").strip()

    def get_dirty_files(self) -> list[str]:
        """检查原始仓库是否存在未提交变更（只读提示，不 stash、不清除）。"""
        out = self._run("status", "--porcelain=v1", "-z")
        dirty: list[str] = []
        for entry in out.split("\0"):
            if len(entry) > 3:
                dirty.append(entry[3:])
        return dirty

    def create_workspace(
        self,
        base_commit: str | None = None,
        *,
        owner_request_id: str = "",
    ) -> WorkspaceInfo:
        """创建独立 worktree，并记录归属 request_id。"""
        ref = base_commit or "HEAD"
        base = self._run("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").strip()
        workspace_id = f"ws_{uuid.uuid4().hex[:12]}"
        path = self.worktree_root / workspace_id
        self._run("worktree", "add", "--detach", str(path), base)
        info = WorkspaceInfo(
            workspace_id=workspace_id,
            path=path,
            base_commit=base,
            repo_root=self.repo_root,
            owner_request_id=owner_request_id,
        )
        self._owner_file(workspace_id).write_text(
            json.dumps(
                {
                    "workspace_id": workspace_id,
                    "base_commit": base,
                    "repo_root": str(self.repo_root),
                    "owner_request_id": owner_request_id,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return info

    def get_workspace(
        self,
        workspace_id: str,
        expected_base: str,
        *,
        expected_request_id: str | None = None,
    ) -> WorkspaceInfo:
        """基线和请求归属均来自原始记录，防止误认其他请求遗留的工作区。"""
        if not workspace_id or "/" in workspace_id or "\\" in workspace_id or ".." in workspace_id:
            raise WorkspaceError(f"非法工作区标识: {workspace_id}")
        path = (self.worktree_root / workspace_id).resolve()
        if path.parent != self.worktree_root or not (path / ".git").is_file():
            raise WorkspaceError(f"工作区不存在: {workspace_id}")

        owner_meta_path = self._owner_file(workspace_id)
        recorded_owner = ""
        if owner_meta_path.is_file():
            try:
                meta = json.loads(owner_meta_path.read_text(encoding="utf-8"))
                recorded_owner = str(meta.get("owner_request_id", ""))
                if meta.get("base_commit") and meta["base_commit"] != expected_base:
                    raise WorkspaceError("工作区记录的基线与预期不一致")
            except (ValueError, OSError) as exc:
                if isinstance(exc, WorkspaceError):
                    raise
                raise WorkspaceError("工作区归属元数据损坏") from exc
        elif expected_request_id:
            raise WorkspaceError("缺少工作区归属元数据，拒绝认领未知工作区")

        if expected_request_id is not None and recorded_owner != expected_request_id:
            raise WorkspaceError(
                f"工作区归属不匹配：期望 request_id={expected_request_id}，实际={recorded_owner or '<anonymous>'}"
            )

        ws = WorkspaceInfo(
            workspace_id=workspace_id,
            path=path,
            base_commit=expected_base,
            repo_root=self.repo_root,
            owner_request_id=recorded_owner,
        )
        self.assert_unchanged(ws)
        return ws

    def collect(self, workspace: WorkspaceInfo) -> ChangeSet:
        """调用方持有该工作区的写锁；文件清单和补丁都来自同一份临时索引快照。"""
        self.assert_unchanged(workspace)

        # 先拒绝工作区中的符号链接，防止将特殊文件打入索引
        for p in workspace.path.rglob("*"):
            if ".git" in p.relative_to(workspace.path).parts:
                continue
            if p.is_symlink():
                rel = p.relative_to(workspace.path).as_posix()
                raise WorkspaceError(f"不支持符号链接修改: {rel}")

        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}

            def git(*args: str) -> str:
                return self._run(*args, cwd=workspace.path, env=env)

            git("read-tree", workspace.base_commit)
            git("add", "-A", "--", ".")
            opts = ("diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv")
            stats = git(*opts, "--numstat", "-z", workspace.base_commit, "--")
            files: list[str] = []
            lines = 0
            for row in stats.split("\0"):
                if not row:
                    continue
                added, deleted, path = row.split("\t", 2)
                if "-" in (added, deleted):
                    raise WorkspaceError(f"不支持二进制修改: {path}")
                # 二次确认磁盘新增/修改文件不含 NUL 字节（Git 可能把极短含 NUL 文本视作可 diff 或反之）
                disk_file = workspace.path / path
                if disk_file.is_file() and b"\x00" in disk_file.read_bytes():
                    raise WorkspaceError(f"不支持二进制修改: {path}")
                files.append(path)
                lines += int(added) + int(deleted)
            diff = git(
                *opts,
                "--no-color",
                "--full-index",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                workspace.base_commit,
                "--",
            )
            return ChangeSet(files, lines, diff)

    def get_diff(self, workspace: WorkspaceInfo) -> str:
        """获取工作区相对于 base_commit 的统一 Diff。"""
        return self.collect(workspace).diff

    def get_changed_files(self, workspace: WorkspaceInfo) -> list[str]:
        return self.collect(workspace).files

    def apply_diff(self, workspace: WorkspaceInfo, diff: str) -> None:
        """在干净 worktree 中重新应用补丁，用于复验。"""
        if not diff or self.collect(workspace).files:
            raise WorkspaceError("需要非空补丁和干净基线")
        data = diff.encode("utf-8")
        self._run("apply", "--check", "-", cwd=workspace.path, data=data)
        self._run("apply", "-", cwd=workspace.path, data=data)

    def assert_unchanged(self, workspace: WorkspaceInfo) -> None:
        """检查仓库归属和 HEAD。"""
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if self._run(*common, cwd=workspace.path) != self._run(*common):
            raise WorkspaceError("工作区不属于原仓库")
        current = self._run("rev-parse", "HEAD", cwd=workspace.path).strip()
        if current != workspace.base_commit:
            raise WorkspaceError(
                f"worktree 基线被修改: 期望 {workspace.base_commit}, 实际 {current}"
            )

    def cleanup(self, workspace: WorkspaceInfo, force: bool = False) -> None:
        """仅清理本管理器分配的临时工作区；失败交给上层记录，不能兜底删除未知目录。"""
        if workspace.path.resolve().parent != self.worktree_root or workspace.repo_root != self.repo_root:
            raise WorkspaceError("不是当前管理器的工作区")
        options = ["--force"] if force else []
        self._run("worktree", "remove", *options, str(workspace.path))
        self._owner_file(workspace.workspace_id).unlink(missing_ok=True)

    def validate_write(self, workspace: WorkspaceInfo, path: str, owned_paths: list[str]) -> None:
        """校验写入路径是否越界。"""
        if not isinstance(path, str) or not path.strip() or "\\" in path:
            raise WorkspaceError(f"非法路径: {path}")
        raw_rel = Path(path)
        if raw_rel.is_absolute() or ".." in raw_rel.parts:
            raise WorkspaceError(f"越界写入: {path}")
        ws_resolved = workspace.path.resolve()
        target = (ws_resolved / raw_rel).resolve()
        if not target.is_relative_to(ws_resolved):
            raise WorkspaceError(f"越界写入: {path}")
        rel = target.relative_to(ws_resolved)
        for owned in owned_paths:
            owned_path = Path(owned)
            if rel == owned_path or owned_path in rel.parents:
                return
        raise WorkspaceError(f"路径不在 owned_paths 范围内: {path}")
