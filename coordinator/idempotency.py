# coordinator/idempotency.py
"""
幂等键生成、两阶段写入意图登记与崩溃后磁盘对账（19.2.4–19.2.5）。

写入前先登记 pending（含前置版本 pre_version 与预期写入后版本 expected_post_version），
写入成功后登记 committed。若在写文件后、提交记录或检查点落盘前崩溃：
  - 恢复时核对磁盘实际 SHA-256：
    * 等于 expected_post_version → 自动对账为 committed，绝不重复写第二遍；
    * 等于 pre_version → 写入尚未发生，安全标为 aborted 供重试；
    * 两者皆不匹配，或属于非幂等外部操作 → 转 needs_human_confirmation 等待人工确认。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path


def _disk_version(path: Path) -> str:
    if not path.exists() and not path.is_symlink():
        return "<absent>"
    if path.is_symlink() or not path.is_file():
        return "<special>"
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass
class SideEffectRecord:
    idempotency_key: str
    tool_name: str
    args_hash: str
    status: str  # pending | committed | aborted | failed | needs_human_confirmation
    result_ref: str = ""
    path: str = ""
    pre_version: str = ""
    expected_post_version: str = ""
    non_idempotent_external: bool = False


class IdempotencyStore:
    """记录已提交与在途的副作用，防止恢复时重复执行。"""

    def __init__(self, path: str | Path = "checkpoints/idempotency.json"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.records: dict[str, SideEffectRecord] = {}
        self._load()

    def make_key(
        self,
        request_id: str,
        task_id: str,
        tool_name: str,
        args: dict,
        plan_version: int,
        effect_id: str,
    ) -> str:
        """同一次操作重试复用 effect_id；两次有意执行的相同操作使用不同编号。"""
        payload = json.dumps(
            {
                "request_id": request_id,
                "task_id": task_id,
                "plan_version": plan_version,
                "effect_id": effect_id,
                "tool_name": tool_name,
                "args": args,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def is_committed(self, key: str) -> bool:
        record = self.records.get(key)
        return record is not None and record.status == "committed"

    def get(self, key: str) -> SideEffectRecord | None:
        return self.records.get(key)

    def mark_pending(
        self,
        key: str,
        tool_name: str,
        args: dict,
        *,
        path: str = "",
        pre_version: str = "",
        expected_post_version: str = "",
        non_idempotent_external: bool = False,
    ) -> None:
        args_hash = hashlib.sha256(json.dumps(args, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.records[key] = SideEffectRecord(
            idempotency_key=key,
            tool_name=tool_name,
            args_hash=args_hash,
            status="needs_human_confirmation" if non_idempotent_external else "pending",
            path=path,
            pre_version=pre_version,
            expected_post_version=expected_post_version,
            non_idempotent_external=non_idempotent_external,
        )
        self._save()

    def mark_committed(
        self,
        key: str,
        tool_name: str,
        args: dict,
        result_ref: str = "",
        *,
        path: str = "",
        expected_post_version: str = "",
    ) -> None:
        args_hash = hashlib.sha256(json.dumps(args, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        prev = self.records.get(key)
        self.records[key] = SideEffectRecord(
            idempotency_key=key,
            tool_name=tool_name,
            args_hash=args_hash,
            status="committed",
            result_ref=result_ref,
            path=path or (prev.path if prev else ""),
            pre_version=prev.pre_version if prev else "",
            expected_post_version=expected_post_version or (prev.expected_post_version if prev else ""),
            non_idempotent_external=prev.non_idempotent_external if prev else False,
        )
        self._save()

    def reconcile_workspace(self, workspace_path: Path) -> tuple[bool, str]:
        """
        恢复时核对所有 pending 写入记录与磁盘真实文件版本：
        返回 (是否全部安全对账, 说明)。遇到非幂等外部操作或未知中间态返回 False 转人工确认。
        """
        changed = False
        for key, rec in list(self.records.items()):
            if rec.non_idempotent_external or rec.status == "needs_human_confirmation":
                return False, f"存在非幂等外部操作 '{rec.tool_name}'（key={key[:12]}），需人工确认"
            if rec.status != "pending":
                continue
            if not rec.path:
                rec.status = "needs_human_confirmation"
                self._save()
                return False, f"未记录目标路径的在途副作用 '{rec.tool_name}'，需人工确认"

            actual = _disk_version(workspace_path / rec.path)
            if rec.expected_post_version and actual == rec.expected_post_version:
                rec.status = "committed"
                rec.result_ref = f"reconciled:{rec.path}:{actual[:16]}"
                changed = True
            elif rec.pre_version and actual == rec.pre_version:
                rec.status = "aborted"
                changed = True
            else:
                rec.status = "needs_human_confirmation"
                self._save()
                return False, f"文件 '{rec.path}' 处于未知中间版本（实际={actual[:16]}），转人工检查"

        if changed:
            self._save()
        return True, "副作用记录对账一致"

    def committed_file_versions(self) -> dict[str, str]:
        """返回已提交文件操作的最终预期版本映射（path -> expected_post_version）。"""
        versions: dict[str, str] = {}
        for rec in self.records.values():
            if rec.status == "committed" and rec.path and rec.expected_post_version:
                versions[rec.path] = rec.expected_post_version
        return versions

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for item in data:
                record = SideEffectRecord(**item)
                self.records[record.idempotency_key] = record
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("操作记录损坏，不能把已执行的操作视为未执行") from exc

    def _save(self) -> None:
        data = [asdict(r) for r in self.records.values()]
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)
