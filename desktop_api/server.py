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
from pydantic import BaseModel, ConfigDict
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .files import Files
from .monitor import install_monitor
from .runs import Run, RunInput, execute


class Save(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_version: str
    content: str  # files.encode 以 UTF-8 字节数检查大小


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["accept", "reject", "undo"]
    proposal_version: str


def create_app(root: Path, token: str, mode: Literal["mock", "live"] = "mock") -> FastAPI:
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
        if run.status == "review":
            try:
                stale = files.read(run.req.file_id)["version"] != run.req.base_version
            except HTTPException:
                stale = True
        return run.snapshot(disk_stale=stale)

    @api.get("/workspace")
    async def workspace():
        return {
            "workspace_id": files.workspace_id,
            "name": files.root.name,
            "mode": mode,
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

    install_monitor(api, token)  # 继承配对认证，再校验独立的只读权限
    app.include_router(api)
    return app


def from_env():
    return create_app(
        Path(os.environ["PC_DESKTOP_ROOT"]),
        os.environ["PC_DESKTOP_TOKEN"],
        os.getenv("PC_DESKTOP_MODE", "mock"),
    )
