import asyncio
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .files import Files
from .monitor import install_monitor
from .runs import RepoRunInput, Run, RunInput, apply_archived_repo_run, execute, execute_repo


class Save(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_version: str
    content: str  # files.encode 以 UTF-8 字节数检查大小


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["accept", "reject", "undo"]
    proposal_version: str


class RepoDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["accept", "reject"]
    patch_id: str = Field(min_length=1, max_length=128)


def create_app(
    root: Path,
    token: str,
    mode: Literal["mock", "live"] = "mock",
    *,
    repo_runner=None,
) -> FastAPI:
    if (
        len(token) < 32
        or not token.isascii()
        or not token.isprintable()
        or token.strip() != token
        or mode not in {"mock", "live"}
    ):
        raise ValueError("请检查配对码和运行模式")
    files = Files(root)
    jobs: dict[str, Run] = {}
    writes = asyncio.Lock()
    _lazy_repo_runner = repo_runner

    def get_active_repo_runner():
        nonlocal _lazy_repo_runner
        if _lazy_repo_runner is None:
            from coordinator.repo_pipeline import RepoTaskRunner

            _lazy_repo_runner = RepoTaskRunner(
                archive_dir=files.root.parent / f".polycoder-desktop-state-{files.root.name}"
            )
        return _lazy_repo_runner

    @asynccontextmanager
    async def lifespan(app):
        if mode == "live" and (endpoint := os.getenv("PC_OTLP_ENDPOINT")):
            from observability.tracing import setup_tracing

            setup_tracing("polycoder-desktop", endpoint)
        try:
            yield
        finally:
            workers = [r.worker for r in jobs.values() if r.worker and not r.worker.done()]
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:1420",
            "tauri://localhost",
            "http://tauri.localhost",
            "https://tauri.localhost",
        ],
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID", "X-PC-Monitor"],
    )

    async def authenticated(authorization: str = Header(default="")):
        if not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "请重新配对")

    api = APIRouter(prefix="/desktop/v1", dependencies=[Depends(authenticated)])

    def find(run_id: str) -> Run:
        if run_id not in jobs:
            raise HTTPException(404, "运行不存在或服务已重启")
        return jobs[run_id]

    def snap(run: Run) -> dict:
        stale = False
        if run.is_repo_run:
            if run.status == "review" and _lazy_repo_runner is not None:
                archived = _lazy_repo_runner.get_run(run.id)
                if archived is not None and archived.outcome.approval == "stale":
                    stale = True
                    run.repo_approval = "stale"
        elif run.status == "review":
            try:
                stale = files.read(run.req.file_id)["version"] != run.req.base_version
            except HTTPException:
                stale = True
        return run.snapshot(disk_stale=stale)

    @api.get("/workspace")
    async def workspace():
        is_git = (files.root / ".git").exists()
        return {
            "workspace_id": files.workspace_id,
            "name": files.root.name,
            "mode": mode,
            "is_git_repo": is_git,
            "files": files.listing(),
            "truncated": files.truncated,
        }

    @api.get("/files/{file_id}")
    async def read(file_id: str):
        return files.read(file_id)

    @api.put("/files/{file_id}")
    async def save(file_id: str, body: Save):
        async with writes:
            return files.save(file_id, body.base_version, body.content)

    @api.get("/runs")
    async def history():
        return [r.summary() for r in reversed(jobs.values())]

    @api.post("/runs", status_code=202)
    async def start(req: RunInput):
        key = str(req.request_id)
        if key in jobs:
            if jobs[key].req != req:
                raise HTTPException(409, "相同 request_id 对应不同请求")
            return jobs[key].summary()
        if mode == "live" and not req.allow_model:
            raise HTTPException(403, "本次任务需要明确授权模型读取当前文件快照和需求")
        if len(jobs) >= 32:
            raise HTTPException(429, "运行历史已满；处理完待审批修改后重启桌面服务")
        if any(r.status == "running" or (r.worker and not r.worker.done()) for r in jobs.values()):
            raise HTTPException(409, "单用户版一次只执行一个请求")
        source = files.read(req.file_id)
        if source["version"] != req.base_version:
            raise HTTPException(409, "请重新加载文件")
        if not req.question.strip():
            raise HTTPException(422, "问题不能为空")
        run = jobs[key] = Run(req, source)
        run.worker = asyncio.create_task(execute(run, mode))
        return run.summary()

    @api.get("/runs/{run_id}")
    async def get_run(run_id: str):
        return snap(find(run_id))

    @api.get("/runs/{run_id}/events")
    async def events(run_id: str, last_event_id: int = Header(default=0, ge=0)):
        run = find(run_id)
        if last_event_id > run.seq:
            raise HTTPException(409, "游标与运行不匹配")

        async def stream():
            cursor = last_event_id
            while True:
                changed, seq = run.changed, run.seq
                terminal = run.status != "running"
                if seq > cursor:
                    data = json.dumps(snap(run), ensure_ascii=False, separators=(",", ":"))
                    yield f"id: {seq}\nevent: snapshot\ndata: {data}\n\n"
                    cursor = seq
                if terminal:
                    break
                try:
                    await asyncio.wait_for(changed.wait(), timeout=15)
                except TimeoutError:
                    yield ": heartbeat\n\n"

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @api.post("/runs/{run_id}/cancel")
    async def stop(run_id: str):
        run = find(run_id)
        if run.status == "running":
            run.finish("cancelled", "已请求取消，未写入文件")
            if run.worker:
                run.worker.cancel()
        return snap(run)

    @api.post("/runs/{run_id}/decision")
    async def decide(run_id: str, body: Decision):
        async with writes:
            run = find(run_id)
            p = run.proposal
            if p is None or p["proposal_version"] != body.proposal_version:
                raise HTTPException(409, "候选版本不匹配")
            target = {"accept": "applied", "reject": "rejected", "undo": "undone"}[body.action]
            if run.status == target:
                return snap(run)
            if run.status != ("applied" if body.action == "undo" else "review"):
                raise HTTPException(409, "当前状态不允许这一操作")
            if body.action == "accept":
                files.save(run.req.file_id, run.req.base_version, p["after"])
            elif body.action == "undo":
                files.save(run.req.file_id, p["proposal_version"], p["before"])
            run.finish(target, run.output)
            return snap(run)

    # ── 19.2.7–19.2.9 仓库级多文件补丁、独立验证报告、恢复与整批审批接口 ──

    @api.get("/repo/info")
    async def repo_info():
        from workspace.manager import WorkspaceError, WorkspaceManager

        try:
            mgr = WorkspaceManager(files.root)
            return {
                "is_git_repo": True,
                "base_commit": mgr.get_base_commit(),
                "dirty_files": mgr.get_dirty_files(),
            }
        except WorkspaceError:
            return {"is_git_repo": False, "base_commit": "", "dirty_files": []}

    @api.post("/repo/runs", status_code=202)
    async def start_repo_run(req: RepoRunInput):
        key = str(req.request_id)
        if key in jobs:
            if jobs[key].req != req:
                raise HTTPException(409, "相同 request_id 对应不同请求")
            return jobs[key].summary()
        if mode == "live" and not req.allow_model:
            raise HTTPException(403, "仓库任务需要明确授权模型读取授权目录和需求")
        if len(jobs) >= 32:
            raise HTTPException(429, "运行历史已满；处理完待审批修改后重启桌面服务")
        if any(r.status == "running" or (r.worker and not r.worker.done()) for r in jobs.values()):
            raise HTTPException(409, "单用户版一次只执行一个请求")
        if not req.question.strip():
            raise HTTPException(422, "问题不能为空")
        if not (files.root / ".git").exists():
            raise HTTPException(400, "当前项目不是 Git 仓库，无法创建独立 worktree")

        runner = get_active_repo_runner()
        run = jobs[key] = Run(req, {"path": files.root.name, "content": ""}, is_repo_run=True)
        run.worker = asyncio.create_task(execute_repo(run, req, files.root, runner))
        return run.summary()

    @api.post("/repo/runs/{run_id}/decision")
    async def decide_repo(run_id: str, body: RepoDecision):
        nonlocal files
        from coordinator.repo_pipeline import StalePatchError
        from workspace.manager import WorkspaceError

        async with writes:
            run = find(run_id)
            if not run.is_repo_run or run.repo_patch is None:
                raise HTTPException(409, "该运行不包含仓库级多文件补丁")
            target = "applied" if body.action == "accept" else "rejected"
            if run.status == target:
                return snap(run)
            if run.status != "review":
                raise HTTPException(409, "当前状态不允许这一操作")

            runner = get_active_repo_runner()
            try:
                archived = runner.decide(run_id, patch_id=body.patch_id, action=body.action)
            except StalePatchError as exc:
                run.repo_approval = "stale"
                raise HTTPException(409, str(exc)) from exc
            except (KeyError, ValueError, WorkspaceError) as exc:
                raise HTTPException(409, str(exc)) from exc

            run.repo_approval = archived.outcome.approval
            run.checkpoint_id = archived.checkpoint_id or run.checkpoint_id
            if body.action == "accept":
                # 刷新文件索引，让补丁新增的 src/ 或 tests/ 文件立即在工作台可见
                files = Files(files.root)
            run.finish(target, run.output)
            return snap(run)

    @api.post("/repo/runs/{run_id}/resume")
    async def resume_repo(run_id: str):
        from coordinator.repo_pipeline import ResumeBlockedError
        from workspace.manager import WorkspaceError

        async with writes:
            if any(r.status == "running" or (r.worker and not r.worker.done()) for r in jobs.values()):
                raise HTTPException(409, "当前已有运行中的任务")
            runner = get_active_repo_runner()
            run = jobs.get(run_id)
            try:
                archived = await runner.resume(run_id)
            except ResumeBlockedError as exc:
                if run is not None:
                    run.status = "failed"
                    run.output = str(exc)
                raise HTTPException(409, str(exc)) from exc
            except (ValueError, WorkspaceError) as exc:
                raise HTTPException(400, str(exc)) from exc

            if run is None:
                from uuid import UUID

                dummy_req = RepoRunInput(
                    request_id=UUID(run_id),
                    session_id=UUID(int=0),
                    question=archived.task_cards[-1].input if archived.task_cards else "恢复运行",
                    approved_paths=archived.approval_scope.approved_paths or ["src/"],
                    official_test_paths=["tests/acceptance"],
                    test_command=archived.test_report.command if archived.test_report else "pytest",
                    fail_to_pass=archived.test_report.fail_to_pass if archived.test_report else ["f2p"],
                    pass_to_pass=archived.test_report.pass_to_pass if archived.test_report else ["p2p"],
                    allow_model=True,
                )
                run = jobs[run_id] = Run(dummy_req, {"path": files.root.name, "content": ""}, is_repo_run=True)

            apply_archived_repo_run(run, archived)
            return snap(run)

    install_monitor(api, token)
    app.include_router(api)
    return app


def from_env():
    return create_app(
        Path(os.environ["PC_DESKTOP_ROOT"]),
        os.environ["PC_DESKTOP_TOKEN"],
        os.getenv("PC_DESKTOP_MODE", "mock"),
    )
