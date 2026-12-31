# coordinator/task_card.py
"""
显式任务契约（TaskCard）与整图拓扑/能力校验（18.2.7）。

设计原则：
  1. 缺失关键字段、越界路径或无验收条件的 TaskCard 不得进入执行；
  2. 状态转移由协调器和验证器写入，模型不能直接宣告任务成功；
  3. 整张任务图在进入调度前校验 ID 唯一、依赖存在、无环、角色与工具能力匹配；
  4. 支持固定 schema_version 序列化/反序列化、旧版字段迁移和非法字段拒绝。
"""
from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from coordinator.results import TaskError, TaskStatus


@dataclass
class ToolPolicy:
    """工具权限与预算。"""
    allowed_tools: list[str] = field(default_factory=list)
    max_turns: int = 10
    max_tokens: int = 50_000
    timeout_seconds: int = 300

    def validate(self) -> None:
        if not isinstance(self.allowed_tools, list) or not all(isinstance(t, str) and t for t in self.allowed_tools):
            raise ValueError("allowed_tools 必须是非空工具名字符串列表")
        if not isinstance(self.max_turns, int) or isinstance(self.max_turns, bool) or self.max_turns < 1:
            raise ValueError("max_turns 必须是正整数")
        if not isinstance(self.max_tokens, int) or isinstance(self.max_tokens, bool) or self.max_tokens < 1:
            raise ValueError("max_tokens 必须是正整数")
        if not isinstance(self.timeout_seconds, int) or isinstance(self.timeout_seconds, bool) or self.timeout_seconds < 1:
            raise ValueError("timeout_seconds 必须是正整数")


_ALLOWED_CARD_KEYS = frozenset({
    "schema_version",
    "id",
    "agent",
    "input",
    "depends_on",
    "request_id",
    "plan_version",
    "goal",
    "workspace_ref",
    "base_commit",
    "owned_paths",
    "context_refs",
    "acceptance_criteria",
    "tool_policy",
    "status",
    "error",
    "created_at",
})


@dataclass
class TaskCard:
    """一个可执行、可验收、可追踪的任务节点。"""

    # ── DAG 兼容字段 ────────────────────────────────────────────────
    id: str
    agent: str
    input: str
    depends_on: list[str] = field(default_factory=list)

    # ── 契约字段 ────────────────────────────────────────────────────
    request_id: str = ""
    plan_version: int = 1
    goal: str = ""
    workspace_ref: str = ""
    base_commit: str = ""
    owned_paths: list[str] = field(default_factory=list)
    context_refs: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    tool_policy: ToolPolicy = field(default_factory=ToolPolicy)

    # ── 运行时状态与序列化版本 ───────────────────────────────────────
    status: TaskStatus = TaskStatus.PENDING
    error: TaskError | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    schema_version: int = 2

    def validate(
        self,
        registered_agents: set[str] | dict[str, set[str]],
    ) -> None:
        """进入执行前必须通过的单卡校验。"""
        if self.agent not in registered_agents:
            raise ValueError(f"未注册的专家角色: {self.agent}")
        if not isinstance(self.goal, str) or not self.goal.strip() or self.goal.strip() == "处理问题":
            raise ValueError("goal 必须具体，不能只写『处理问题』")
        if not isinstance(self.base_commit, str) or not self.base_commit.strip():
            raise ValueError("仓库任务必须指定 base_commit")
        if (
            not isinstance(self.request_id, str) or not self.request_id.strip()
            or not isinstance(self.workspace_ref, str) or not self.workspace_ref.strip()
            or not isinstance(self.id, str) or not self.id.strip()
            or not isinstance(self.plan_version, int) or isinstance(self.plan_version, bool)
            or self.plan_version < 1
        ):
            raise ValueError("缺少请求、工作区、节点标识或有效计划版本")
        if (
            not isinstance(self.acceptance_criteria, list)
            or not self.acceptance_criteria
            or not all(isinstance(c, str) and c.strip() for c in self.acceptance_criteria)
        ):
            raise ValueError("至少需要一个验收条件")
        if not isinstance(self.depends_on, list) or not all(isinstance(d, str) and d.strip() for d in self.depends_on):
            raise ValueError("depends_on 必须是非空任务 ID 列表")
        if not isinstance(self.owned_paths, list):
            raise ValueError("owned_paths 必须是路径列表")
        for p in self.owned_paths:
            if not isinstance(p, str) or "\\" in p:
                raise ValueError(f"owned_paths 包含非法路径: {p}")
            path = Path(p)
            if not path.parts or path.is_absolute() or ".." in path.parts:
                raise ValueError(f"owned_paths 包含非法路径: {p}")

        self.tool_policy.validate()
        if isinstance(registered_agents, dict):
            role_tools = registered_agents[self.agent]
            unsupported = set(self.tool_policy.allowed_tools) - set(role_tools)
            if unsupported:
                raise ValueError(
                    f"角色 '{self.agent}' 不具备工具 {sorted(unsupported)}，实际可用：{sorted(role_tools)}"
                )

    def can_write_to(self, path: str) -> bool:
        """检查是否允许写入指定路径。"""
        if not isinstance(path, str) or not path.strip() or "\\" in path:
            return False
        target = Path(path)
        if not target.parts or target.is_absolute() or ".." in target.parts:
            return False
        for owned in self.owned_paths:
            owned_path = Path(owned)
            if target == owned_path or owned_path in target.parents:
                return True
        return False

    def mark_running(self) -> None:
        self.status = TaskStatus.RUNNING

    def mark_succeeded(self) -> None:
        self.status = TaskStatus.SUCCEEDED
        self.error = None

    def mark_failed(self, code: str, message: str, retryable: bool = False) -> None:
        self.status = TaskStatus.FAILED
        self.error = TaskError(code, message, retryable)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, raw: dict) -> "TaskCard":
        """反序列化并支持 v1 → v2 迁移；拒绝未知字段或损坏字段类型。"""
        if not isinstance(raw, dict):
            raise ValueError("TaskCard 数据必须是字典")
        data = dict(raw)
        version = data.get("schema_version", 1)
        if version == 1:
            # v1 迁移：旧版可能用 target_paths 表示 owned_paths，error 可能为旧 dict，缺 request_id/workspace_ref 时要求迁移补齐
            if "target_paths" in data and "owned_paths" not in data:
                data["owned_paths"] = data.pop("target_paths")
            data["schema_version"] = 2
        elif version != 2:
            raise ValueError(f"不支持的 TaskCard schema_version: {version}")

        unknown = set(data) - _ALLOWED_CARD_KEYS
        if unknown:
            raise ValueError(f"TaskCard 包含未知字段: {sorted(unknown)}")

        for req_str in ("id", "agent", "input"):
            if not isinstance(data.get(req_str), str) or not data[req_str].strip():
                raise ValueError(f"TaskCard 缺少有效字符串字段: {req_str}")

        tp_raw = data.get("tool_policy") or {}
        if not isinstance(tp_raw, dict):
            raise ValueError("tool_policy 必须是字典")
        unknown_tp = set(tp_raw) - {"allowed_tools", "max_turns", "max_tokens", "timeout_seconds"}
        if unknown_tp:
            raise ValueError(f"tool_policy 包含未知字段: {sorted(unknown_tp)}")
        policy = ToolPolicy(**tp_raw)
        policy.validate()

        status_raw = data.get("status", TaskStatus.PENDING.value)
        try:
            status = TaskStatus(status_raw)
        except ValueError as exc:
            raise ValueError(f"非法任务状态: {status_raw}") from exc

        err_raw = data.get("error")
        err_obj: TaskError | None = None
        if err_raw is not None:
            if not isinstance(err_raw, dict) or not isinstance(err_raw.get("code"), str) or not isinstance(err_raw.get("message"), str):
                raise ValueError("error 字段结构损坏")
            err_obj = TaskError(
                code=err_raw["code"],
                message=err_raw["message"],
                retryable=bool(err_raw.get("retryable", False)),
            )

        card = cls(
            id=data["id"],
            agent=data["agent"],
            input=data["input"],
            depends_on=list(data.get("depends_on", [])),
            request_id=data.get("request_id", ""),
            plan_version=data.get("plan_version", 1),
            goal=data.get("goal", ""),
            workspace_ref=data.get("workspace_ref", ""),
            base_commit=data.get("base_commit", ""),
            owned_paths=list(data.get("owned_paths", [])),
            context_refs=list(data.get("context_refs", [])),
            acceptance_criteria=list(data.get("acceptance_criteria", [])),
            tool_policy=policy,
            status=status,
            error=err_obj,
            created_at=data.get("created_at") or datetime.now(UTC).isoformat(),
            schema_version=2,
        )
        return card


def validate_task_graph(
    cards: list[TaskCard],
    registered_agents: set[str] | dict[str, set[str]],
) -> list[str]:
    """
    进入调度前校验整张 TaskCard 图（18.2.1 & 18.2.7）：
    - 非空且 ID 唯一；
    - 每张卡通过单卡契约与角色工具能力检查；
    - 所有 depends_on 目标存在；
    - 无自环或循环依赖；
    返回有效的拓扑执行顺序列表。
    """
    if not cards:
        raise ValueError("任务图不能为空")

    seen_ids: set[str] = set()
    for card in cards:
        if card.id in seen_ids:
            raise ValueError(f"任务图存在重复节点 ID: {card.id}")
        seen_ids.add(card.id)
        card.validate(registered_agents)

    graph: dict[str, list[str]] = {}
    for card in cards:
        for dep in card.depends_on:
            if dep not in seen_ids:
                raise ValueError(f"节点 '{card.id}' 引用了不存在的前置依赖 '{dep}'")
        graph[card.id] = list(card.depends_on)

    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError("任务图存在循环依赖") from exc

    return order


def new_task_id() -> str:
    return f"task_{uuid.uuid4().hex[:12]}"
