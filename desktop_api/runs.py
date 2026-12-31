import ast
import asyncio
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .files import encode, version


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    session_id: UUID
    file_id: str = Field(min_length=1, max_length=64)
    base_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    question: str = Field(min_length=1, max_length=4000)
    allow_model: bool = Field(default=False, strict=True)


class RepoRunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    session_id: UUID
    question: str = Field(min_length=1, max_length=4000)
    approved_paths: list[str] = Field(min_length=1)
    official_test_paths: list[str] = Field(min_length=1)
    test_command: str = Field(min_length=1, max_length=1024)
    fail_to_pass: list[str] = Field(min_length=1)
    pass_to_pass: list[str] = Field(min_length=1)
    base_commit: str | None = Field(default=None, max_length=64)
    run_mode: Literal["single_agent", "dag"] = "single_agent"
    allow_model: bool = Field(default=False, strict=True)


class Run:
    def __init__(self, req: RunInput | RepoRunInput, source: dict, *, is_repo_run: bool = False):
        self.req, self.source = req, source
        self.id = str(req.request_id)
        self.started_at = datetime.now(UTC).isoformat()
        self.status = "running"
        self.seq = self.plan_version = 0
        self.nodes: dict[str, dict] = {}
        self.candidates: dict[str, str] = {}
        self.events = deque(maxlen=200)
        self.changed = asyncio.Event()
        self.output = ""
        self.usage: dict = {}
        self.proposal: dict | None = None
        self.is_repo_run = is_repo_run
        self.repo_patch: dict | None = None
        self.test_report: dict | None = None
        self.checkpoint_id: str | None = None
        self.repo_verification: str | None = None
        self.repo_approval: str | None = None
        self.recovery_count: int = 0
        self.worker: asyncio.Task | None = None
        self.emit("run.started")

    def emit(self, kind: str, tid: str = "", detail: str = ""):
        if self.status != "running" and kind != f"run.{self.status}":
            return
        self.seq += 1
        self.events.append(
            {
                "seq": self.seq,
                "at": datetime.now(UTC).isoformat(),
                "kind": kind,
                "task_id": tid,
                "plan_version": self.plan_version,
                "agent": self.nodes.get(tid, {}).get("agent", "Coordinator"),
                "detail": detail[:160],
            }
        )
        previous, self.changed = self.changed, asyncio.Event()
        previous.set()

    def plan(self, rows: list[tuple[str, str, list[str]]]):
        if self.status != "running":
            return
        old = self.nodes
        self.nodes = {
            tid: {
                "id": tid,
                "agent": agent,
                "depends_on": deps,
                "state": old.get(tid, {}).get("state", "pending"),
            }
            for tid, agent, deps in rows
        }
        self.candidates = {k: v for k, v in self.candidates.items() if k in self.nodes}
        self.plan_version += 1
        self.emit("plan.created" if self.plan_version == 1 else "plan.replaced")

    def mark(self, tid: str, state: str):
        if self.status != "running":
            return
        if tid in self.nodes:
            self.nodes[tid]["state"] = state
        self.emit("task." + state, tid)

    def finish(self, state: str, message: str):
        if state in {"cancelled", "failed"}:
            if self.status != "running":
                return
            for tid, node in self.nodes.items():
                if node["state"] in {"pending", "started"}:
                    self.mark(tid, "cancelled" if state == "cancelled" else "skipped")
        self.candidates.clear()
        self.status, self.output = state, message
        self.emit("run." + state)

    def summary(self):
        file_id = getattr(self.req, "file_id", "repo")
        return {
            "run_id": self.id,
            "session_id": str(self.req.session_id),
            "started_at": self.started_at,
            "file_id": file_id,
            "path": self.source["path"],
            "question": self.req.question,
            "status": self.status,
            "is_repo_run": self.is_repo_run,
        }

    def snapshot(self, *, disk_stale: bool = False):
        if self.is_repo_run:
            verification = self.repo_verification or "unverified"
            if disk_stale and self.repo_approval == "pending":
                approval = "stale"
            else:
                approval = self.repo_approval or "not_required"
            base_ver = self.repo_patch["base_commit"] if self.repo_patch else (getattr(self.req, "base_commit", None) or "")
        else:
            if self.status == "review":
                approval = "stale" if disk_stale else "pending"
            elif self.status == "applied":
                approval = "accepted"
            elif self.status == "rejected":
                approval = "rejected"
            else:
                approval = "not_required"
            verification = "unverified" if self.proposal is not None else "not_required"
            base_ver = getattr(self.req, "base_version", "")

        return {
            **self.summary(),
            "seq": self.seq,
            "plan_version": self.plan_version,
            "base_version": base_ver,
            "tasks": list(self.nodes.values()),
            "events": list(self.events),
            "output": self.output,
            "usage": self.usage,
            "proposal": self.proposal,
            "verification": verification,
            "approval": approval,
            "patch_id": self.repo_patch["patch_id"] if self.repo_patch else None,
            "changed_files": list(self.repo_patch["changed_files"]) if self.repo_patch else [],
            "unified_diff": self.repo_patch["unified_diff"] if self.repo_patch else None,
            "test_report": self.test_report,
            "checkpoint_id": self.checkpoint_id,
            "recovery_count": self.recovery_count,
        }


async def demo(run: Run) -> str:
    run.plan([("t1", "code_reviewer", []), ("t2", "code_writer", ["t1"]), ("t3", "test_writer", ["t2"])])
    for tid in ("t1", "t2", "t3"):
        run.mark(tid, "started")
        await asyncio.sleep(0.6)  # 只在离线演示里放慢动作，方便观察
        if tid == "t2":
            before = run.source["content"]
            after = before.replace("return items[:limit]", "return items[:max(1, min(limit, 100))]", 1)
            if run.source["path"] == "src/page.py" and before != after:
                run.candidates[tid] = after
                run.emit("tool.called", tid, "propose_file")
        run.mark(tid, "done")
    if run.candidates:
        return "候选将小于 1 的分页条数调整为 1，超过 100 的值限制为 100。"
    return "离线演示只修改 src/page.py 中的 return items[:limit]。本次未生成候选，也未调用模型。"


async def execute(run: Run, mode: Literal["mock", "live"]):
    try:
        if mode == "mock":
            complete(run, await demo(run))
            return
        from pc_monitor.meter import observe

        from .live import invoke

        async with observe("desktop", run.req.request_id) as report:
            complete(run, await invoke(run), mode="live")
            if run.status in {"failed", "cancelled"}:
                report.outcome = "error" if run.status == "failed" else "cancelled"
    except asyncio.CancelledError:
        run.finish("cancelled", "任务已取消")
        raise
    except SyntaxError:
        run.finish("failed", "候选未通过 Python 语法检查")
    except ImportError:
        run.finish("failed", "真实引擎缺少依赖，请检查 Python 环境")
    except Exception as exc:  # noqa: BLE001
        run.finish("failed", f"执行异常：{type(exc).__name__}")


def apply_archived_repo_run(run: Run, archived) -> None:
    """将后端 RepoTaskRunner 的真实补丁、TestReport、Checkpoint 与状态同步到桌面 Run。"""
    run.checkpoint_id = archived.checkpoint_id or None
    run.recovery_count = archived.recovery_count
    run.repo_verification = archived.outcome.verification
    run.repo_approval = archived.outcome.approval
    run.repo_patch = archived.patch.to_dict() if archived.patch is not None else None
    run.test_report = archived.test_report.to_dict() if archived.test_report is not None else None
    metrics = archived.metrics
    if metrics is not None:
        run.usage = {
            "input_tokens": metrics.total_input_tokens,
            "output_tokens": metrics.total_output_tokens,
            "turns": len(metrics.turns),
            "estimated_cost_usd": metrics.estimated_cost_usd,
            "failure_counts": metrics.failure_counts,
        }
    if (
        archived.outcome.overall_status == "completed"
        and archived.outcome.verification == "passed"
        and archived.patch is not None
        and archived.test_report is not None
    ):
        for node in run.nodes.values():
            if node["state"] in {"pending", "started"}:
                node["state"] = "done"
        run.status = "running"
        run.emit("test.passed", detail=f"独立测试裁决通过 · {archived.patch.patch_id}")
        run.finish("review", archived.outcome.summary)
    else:
        reason = (
            archived.outcome.error.message
            if archived.outcome.error is not None
            else (archived.outcome.summary or "仓库任务未通过独立验证")
        )
        run.status = "running"
        run.finish("failed", reason)


async def execute_repo(run: Run, req: RepoRunInput, root: Path, repo_runner):
    from coordinator.repo_pipeline import RepoTaskRequest
    from pc_monitor.meter import observe

    def handle_progress(kind: str, payload: dict) -> None:
        if kind == "plan.created":
            cards = payload.get("cards", [])
            run.plan([(c["id"], c["agent"], list(c.get("depends_on", []))) for c in cards])
        elif kind == "task.started":
            tid = payload.get("task_id", "")
            if tid not in run.nodes:
                run.nodes[tid] = {"id": tid, "agent": payload.get("agent", "code_writer"), "depends_on": [], "state": "pending"}
            run.mark(tid, "started")
        elif kind == "task.done":
            tid = payload.get("task_id", "")
            if tid in run.nodes:
                run.mark(tid, "done")

    try:
        async with observe("desktop", req.request_id) as report:
            archived = await repo_runner.run(
                RepoTaskRequest(
                    repo_root=root,
                    question=req.question,
                    approved_paths=list(req.approved_paths),
                    official_test_paths=list(req.official_test_paths),
                    test_command=req.test_command,
                    fail_to_pass=list(req.fail_to_pass),
                    pass_to_pass=list(req.pass_to_pass),
                    base_commit=req.base_commit,
                    mode=req.run_mode,
                    request_id=str(req.request_id),
                ),
                on_progress=handle_progress,
            )
            apply_archived_repo_run(run, archived)
            if run.status in {"failed", "cancelled"}:
                report.outcome = "error" if run.status == "failed" else "cancelled"
    except asyncio.CancelledError:
        run.finish("cancelled", "任务已取消")
        raise
    except Exception as exc:  # noqa: BLE001
        run.finish("failed", f"仓库任务执行异常：{type(exc).__name__}: {exc}")


def complete(run: Run, answer: str, *, mode: Literal["mock", "live"] = "mock"):
    """只允许最新计划中所有任务均完成的单一候选进入审批。"""
    if run.status != "running":
        return
    if any(t["state"] != "done" for t in run.nodes.values()):
        run.finish("failed", "存在失败或未交付任务，请检查执行轨迹")
        return
    if not run.candidates:
        if mode == "live":
            from coordinator.agent import is_modification_request
            if is_modification_request(run.req.question):
                run.finish("failed", "修改请求未提交文件候选（缺少 code_writer 候选产出）")
                return
        run.finish("done", answer or "本次没有文件修改")
        return
    if len(run.candidates) != 1:
        run.finish("failed", "多个任务提交了候选，请拆分请求后重试")
        return
    after = next(iter(run.candidates.values()))
    if not after.strip() or after == run.source["content"]:
        run.finish("failed", "候选为空或没有实际变化")
        return
    digest = version(encode(after))
    if run.source["path"].lower().endswith(".py"):
        ast.parse(after)  # 只解析，不执行用户代码
        run.emit("check.passed", detail="Python 语法通过；未执行测试")
    run.proposal = {"before": run.source["content"], "after": after, "proposal_version": digest}
    run.finish("review", answer)
