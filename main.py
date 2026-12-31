"""
main.py — FastAPI Web 服务入口

提供核心接口：
  POST /ask                                  → 完整响应（含结构化节点状态与验证结论，18.1.2 + 第 20 章持久化）
  GET  /ask/stream                           → SSE 流式响应（支持后台解耦执行与 Last-Event-ID 多点续播，20.19）
  GET  /conversations/* & /runs/*            → 会话历史、运行轨迹树、步骤统计、重连续传与主动停止（第 20 章）
  POST /repo/runs                            → 隔离 Git worktree 仓库修复闭环（18.3–18.4）
"""

import asyncio
import json
import os
import time
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, Header, HTTPException, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from coordinator.agent import (
    AskResult,
    CoordinatorAgent,
    _use_db_persistence,
    clear_session,
    last_stream_result,
)
from coordinator.results import ApprovalState, OverallStatus, VerificationState
from core.auth import require_auth
from core.config import settings
from core.kb_ingest import (
    kb_ingest_lock as _kb_reload_lock,
    save_kb_file,
    validate_kb_file,
)
from core.tracing import new_request_id
from core.validation import ValidationError, validate_session_id
from core.workspace import get_workspace
from observability.logging import logger, setup_logging
from observability.metrics import (
    CONTENT_TYPE_LATEST,
    active_requests,
    generate_latest,
    record_request,
    tool_calls_total,
)
from observability.tracing import setup_tracing
from pc_monitor import meter, series
from pc_monitor.collector import alive, router as ingest_router
from persistence.api import router as history_router
from persistence.redis_client import create_redis_client
from persistence.run_state import ActiveRunExistsError, LockServiceUnavailableError
from persistence.runtime import (
    close_persistence,
    get_run_replicator,
    init_persistence,
)
from persistence.utils import current_trace_id
from providers.types import Usage
from tools.builtin.knowledge_base import get_kb_tool


# ── 请求/响应数据格式定义 ──────────────────────────────────────────

class AskRequest(BaseModel):
    """POST /ask 的请求体格式"""
    question: str = Field(
        ...,
        min_length=1,
        max_length=32_000,
        description="用户的问题",
        examples=["Python 是什么？"],
    )
    session_id: str = Field(
        default="web-default",
        description="会话 ID，同一 session_id 的多次请求会共享对话历史",
    )
    user_id: str = Field(default="", description="可选用户标识（多租户归属校验）")
    source: str = Field(default="web", description="来源标识：web / cli / feishu / desktop")


class AskResponse(BaseModel):
    """POST /ask 的响应体格式（兼容旧字段，含 18.1.2 结构化终态与第 20 章 run_id/message_id）"""
    text: str = Field(default="", description="Agent 的回答")
    session_id: str = Field(default="", description="本次请求使用的会话 ID")
    usage: dict = Field(default_factory=dict, description="Token 用量")
    error: str | None = Field(default=None, description="失败或部分完成时的简短原因")
    request_id: str = Field(default="", description="本次请求的唯一追踪标识")
    run_id: str | None = Field(default=None, description="持久化运行记录 ID（可查 /runs/{run_id}）")
    message_id: int | None = Field(default=None, description="assistant 消息 ID（可调 /messages/{id}/feedback）")
    overall_status: OverallStatus = Field(default="completed", description="请求整体状态")
    verification: VerificationState = Field(default="not_required", description="独立验证结论")
    approval: ApprovalState = Field(default="not_required", description="人工采纳状态")
    nodes: dict = Field(default_factory=dict, description="最新计划各节点的结构化结果")
    patch_id: str | None = Field(default=None, description="关联补丁 ID（如有）")
    test_report_id: str | None = Field(default=None, description="关联独立测试报告 ID（如有）")


class ClearSessionRequest(BaseModel):
    """POST /session/clear 的请求体格式"""
    session_id: str = Field(..., min_length=1, description="要清除的会话 ID")


class RepoRunRequest(BaseModel):
    """POST /repo/runs 仓库级修复请求（18.4）"""
    repo_root: str = Field(..., min_length=1, description="获准操作的目标 Git 仓库路径")
    question: str = Field(..., min_length=1, max_length=32_000, description="缺陷描述")
    approved_paths: list[str] = Field(..., min_length=1, description="允许修改的相对路径范围")
    official_test_paths: list[str] = Field(..., min_length=1, description="受保护的独立验收测试路径")
    test_command: str = Field(..., min_length=1, description="维护者预设的独立测试命令")
    fail_to_pass: list[str] = Field(..., min_length=1, description="目标缺陷用例 nodeid 列表")
    pass_to_pass: list[str] = Field(..., min_length=1, description="既有回归用例 nodeid 列表")
    base_commit: str | None = Field(default=None, description="可选固定基线 commit")
    mode: Literal["single_agent", "dag"] = Field(default="single_agent", description="执行策略")
    max_repairs: int = Field(default=2, ge=0, le=2, description="目标与回归共享的最大追加修复轮数")
    max_budget_tokens: int = Field(default=120_000, ge=256, description="请求级最大 Token 预算")


class RepoDecisionRequest(BaseModel):
    """POST /repo/runs/{request_id}/decision 人工采纳或拒绝请求"""
    patch_id: str = Field(..., min_length=1, description="待审批补丁编号")
    action: Literal["accept", "reject"] = Field(..., description="采纳或拒绝")


def _build_ask_response(session_id: str, result: AskResult) -> AskResponse:
    usage = {
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
    }
    outcome = result.outcome
    if outcome is None:
        return AskResponse(
            text=result.text,
            session_id=session_id,
            usage=usage,
            error=None,
            request_id=result.request_id or new_request_id(),
            run_id=result.run_id,
            message_id=result.message_id,
            overall_status="completed",
            verification="not_required",
            approval="not_required",
            nodes={},
        )
    err_msg = None
    if outcome.overall_status != "completed":
        err_msg = outcome.error.message if outcome.error is not None else outcome.overall_status
    return AskResponse(
        text=result.text,
        session_id=session_id,
        usage=usage,
        error=err_msg,
        request_id=outcome.request_id or result.request_id,
        run_id=result.run_id,
        message_id=result.message_id,
        overall_status=outcome.overall_status,
        verification=outcome.verification,
        approval=outcome.approval,
        nodes={tid: node.to_dict() for tid, node in outcome.nodes.items()},
        patch_id=outcome.patch_id,
        test_report_id=outcome.test_report_id,
    )


# ── 应用生命周期（启动/关闭钩子）────────────────────────────────────

_coordinator = CoordinatorAgent()
_redis_client = create_redis_client()
_kb_warmup_task: asyncio.Task | None = None


async def _warmup_kb():
    try:
        kb = get_kb_tool()
        await kb.ensure_loaded()
        from tools.builtin.knowledge_base import get_reranker
        await asyncio.to_thread(get_reranker)
        logger.info("kb_warmup_done", doc_count=len(kb._docs), reranker="ready")
    except Exception as e:
        logger.warning("kb_warmup_failed", error=str(e))


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _kb_warmup_task

    setup_logging()
    setup_tracing(service_name="my-agent", otlp_endpoint=settings.otel_exporter_otlp_endpoint or None)

    workspace = get_workspace()
    workspace.mkdir(parents=True, exist_ok=True)

    await init_persistence()

    logger.info("server_starting")
    logger.info("workspace_ready", workspace=str(workspace))
    logger.info("api_docs_url", url="http://localhost:8002/docs")
    logger.info("stream_test_hint", hint="curl -N 'http://localhost:8002/ask/stream?question=你好'")

    _kb_warmup_task = asyncio.create_task(_warmup_kb())

    feishu_task = None
    if settings.feishu_app_id and settings.feishu_app_secret:
        from feishu.ws_manager import FeishuWSManager
        ws_manager = FeishuWSManager()
        feishu_task = asyncio.create_task(ws_manager.start())
        logger.info("feishu_ws_started")

    yield

    if _kb_warmup_task:
        _kb_warmup_task.cancel()
        try:
            await _kb_warmup_task
        except asyncio.CancelledError:
            pass

    if feishu_task:
        feishu_task.cancel()
        try:
            await feishu_task
        except asyncio.CancelledError:
            pass

    await close_persistence()
    await _redis_client.close()
    logger.info("server_shutdown")


# ── 创建 FastAPI 实例 ─────────────────────────────────────────────

app = FastAPI(
    title="PolyCoder Agent API",
    description="支持多 Provider、结构化结果契约、会话全链路持久化与多实例续播的智能编程服务。",
    version="0.4.0",
    lifespan=lifespan,
)

_raw_origins = os.getenv("ALLOWED_ORIGINS") or settings.allowed_origins
ALLOWED_ORIGINS = [o.strip() for o in _raw_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-PolyCoder-Client", "X-User-Id", "Last-Event-ID"],
)

_static_dir = Path(__file__).resolve().parent / "static"
if _static_dir.is_dir():
    app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

app.include_router(ingest_router)
app.include_router(history_router)
series.link_legacy(active_requests, tool_calls_total, alive)


@app.get("/health")
async def health_check():
    return {"status": "ok", "timestamp": int(time.time())}


@app.get("/metrics")
async def metrics():
    return Response(
        content=generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )


@app.post("/ask", response_model=AskResponse, dependencies=[Depends(require_auth)])
async def ask_endpoint(
    req: AskRequest,
    x_polycoder_client: str = Header(default=""),
    x_user_id: str = Header(default=""),
) -> AskResponse:
    try:
        safe_sid = validate_session_id(req.session_id)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not req.question.strip():
        raise HTTPException(status_code=400, detail="question 不能为空白字符串")

    uid = (x_user_id or req.user_id or "").strip()
    start = time.time()
    log = logger.bind(session_id=safe_sid)
    log.info("ask_request_received", question=req.question[:120])

    try:
        async with meter.observe("web" if x_polycoder_client == "web" else "api") as obs_report:
            req_id = str(obs_report.key)
            result = await _coordinator.run(
                req.question,
                session_id=safe_sid,
                user_id=uid,
                source=req.source,
            )
            if not result.request_id:
                result.request_id = req_id
            if not result.text.strip() and (result.outcome is None or result.outcome.overall_status == "completed"):
                meter.partial()
            resp = _build_ask_response(safe_sid, result)

        elapsed_ms = round((time.time() - start) * 1000)
        log.info(
            "ask_request_done",
            request_id=resp.request_id,
            run_id=resp.run_id,
            overall_status=resp.overall_status,
            verification=resp.verification,
            elapsed_ms=elapsed_ms,
        )
        record_request(
            provider=settings.llm_provider,
            model=settings.llm_model,
            status="success" if resp.overall_status == "completed" else resp.overall_status,
            latency=time.time() - start,
            usage=Usage(input_tokens=result.input_tokens, output_tokens=result.output_tokens),
        )
        return resp
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        elapsed_ms = round((time.time() - start) * 1000)
        log.error("ask_request_error", elapsed_ms=elapsed_ms, error=str(e))
        record_request(
            provider=settings.llm_provider,
            model=settings.llm_model,
            status="error",
            latency=time.time() - start,
        )
        return AskResponse(
            session_id=safe_sid,
            error=str(e),
            request_id=new_request_id(),
            overall_status="failed",
            verification="not_required",
        )


def _is_default_stream_method() -> bool:
    method = getattr(_coordinator, "ask_stream", None)
    return getattr(method, "__func__", None) is CoordinatorAgent.ask_stream


@app.get("/ask/stream", dependencies=[Depends(require_auth)])
async def ask_stream_endpoint(
    question: str,
    session_id: str | None = None,
    user_id: str | None = None,
    source: str = "web",
    x_polycoder_client: str = Header(default=""),
    x_user_id: str = Header(default=""),
):
    if not question or not question.strip() or len(question) > 32_000:
        raise HTTPException(status_code=400, detail="question 不能为空且长度不超过 32000")
    safe_sid: str | None = None
    if session_id is not None:
        try:
            safe_sid = validate_session_id(session_id)
        except ValidationError as e:
            raise HTTPException(status_code=400, detail=str(e))

    uid = (x_user_id or user_id or "").strip()
    replicator = get_run_replicator()

    # 当启用持久化 + 运行复制器且携带有效 session_id 时：后台生成与当前 SSE 连接解耦（20.19）
    if (
        safe_sid is not None
        and _use_db_persistence()
        and replicator is not None
        and _is_default_stream_method()
    ):
        async def _bg_runner(emit_fn, turn_handle):
            res = await _coordinator._execute_core(
                question,
                session_id=safe_sid,
                span_name="ask_stream_request",
                entry="stream",
                user_id=uid,
                source=source,
                event_emit=emit_fn,
                precreated_turn=turn_handle,
            )
            resp_model = _build_ask_response(safe_sid, res)
            return {
                "answer": res.text,
                "status": "failed" if resp_model.overall_status == "failed" else "completed",
                "usage": {"input_tokens": res.input_tokens, "output_tokens": res.output_tokens},
                "response": resp_model.model_dump(),
            }

        try:
            state = await replicator.start_background_run(
                conversation_id=safe_sid,
                user_text=question,
                runner=_bg_runner,
                user_id=uid,
                source=source,
                entry="stream",
                trace_id=current_trace_id(),
            )
        except LockServiceUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ActiveRunExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        async def decoupled_sse_generator():
            # 客户端断开仅退出本订阅协程，后台 _bg_runner 继续执行到底并落库
            async for ev in replicator.reconnect(safe_sid, user_id=uid, last_event_id=None):
                id_prefix = f"id: {ev.event_id}\n" if ev.event_id else ""
                if ev.event_type == "run.started":
                    payload = {"type": "run.started", **ev.data}
                    yield f"{id_prefix}data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                elif ev.event_type == "text.delta":
                    payload = {"type": "text_delta", "text": ev.data.get("text", "")}
                    yield f"{id_prefix}data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                elif ev.event_type == "run.end":
                    resp_dict = ev.data.get("response")
                    if isinstance(resp_dict, dict):
                        result_payload = {"type": "run.result", **resp_dict}
                    else:
                        result_payload = {
                            "type": "run.result",
                            "text": ev.data.get("answer", ""),
                            "session_id": safe_sid,
                            "run_id": state.run_id,
                            "message_id": state.assistant_message_id,
                            "overall_status": "failed"
                            if ev.data.get("status") in ("failed", "cancelled", "interrupted")
                            else "completed",
                            "error": ev.data.get("error"),
                        }
                    yield f"{id_prefix}data: {json.dumps(result_payload, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                    return

        return StreamingResponse(
            decoupled_sse_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Run-Id": state.run_id,
            },
        )

    async def event_generator():
        try:
            async with meter.observe("web" if x_polycoder_client == "web" else "api") as obs_report:
                req_id = str(obs_report.key)
                sent = False
                collected: list[str] = []
                last_stream_result.set(None)

                async with aclosing(_coordinator.ask_stream(question, session_id=safe_sid)) as chunks:
                    async for chunk in chunks:
                        if not sent and chunk.strip():
                            meter.first_result()
                            sent = True
                        collected.append(chunk)
                        data = json.dumps(
                            {"type": "text_delta", "text": chunk},
                            ensure_ascii=False,
                        )
                        yield f"data: {data}\n\n"

                final_res = last_stream_result.get()
                if final_res is None:
                    if not sent:
                        meter.partial()
                    final_res = AskResult(
                        text="".join(collected),
                        input_tokens=0,
                        output_tokens=0,
                        request_id=req_id,
                    )
                elif not final_res.request_id:
                    final_res.request_id = req_id

                resp_model = _build_ask_response(safe_sid or "", final_res)
                result_payload = {"type": "run.result", **resp_model.model_dump()}
                yield f"data: {json.dumps(result_payload, ensure_ascii=False)}\n\n"

            yield "data: [DONE]\n\n"

        except Exception as e:
            error_data = json.dumps(
                {
                    "type": "error",
                    "message": str(e),
                    "overall_status": "failed",
                },
                ensure_ascii=False,
            )
            yield f"data: {error_data}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/session/clear", dependencies=[Depends(require_auth)])
async def clear_session_endpoint(req: ClearSessionRequest) -> dict:
    try:
        safe_sid = validate_session_id(req.session_id)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await clear_session(safe_sid)
    return {"session_id": safe_sid, "cleared": True}


@app.post("/kb/reload", dependencies=[Depends(require_auth)])
async def reload_kb_endpoint() -> dict:
    if _kb_reload_lock.locked():
        return {"status": "busy", "detail": "知识库重建正在进行中，请稍后再试"}

    async with _kb_reload_lock:
        start = time.time()
        log = logger.bind()
        try:
            kb = get_kb_tool()
            await kb.reload()
            elapsed = round(time.time() - start, 1)
            log.info("kb_reload_done", elapsed_s=elapsed, doc_count=len(kb._docs))
            return {"status": "ok", "elapsed_s": elapsed, "doc_count": len(kb._docs)}
        except Exception as e:
            log.error("kb_reload_error", error=str(e))
            raise HTTPException(status_code=500, detail=f"知识库重建失败：{e}")


@app.post("/kb/upload", dependencies=[Depends(require_auth)])
async def upload_kb_doc(files: list[UploadFile] = File(...)) -> dict:
    if not files:
        raise HTTPException(status_code=400, detail="未收到任何文件")

    async with _kb_reload_lock:
        checked: list[tuple[bytes, str, bool]] = []
        try:
            for f in files:
                content = await f.read()
                safe_name, overwritten = validate_kb_file(content, f.filename or "")
                checked.append((content, safe_name, overwritten))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        for content, safe_name, _ in checked:
            save_kb_file(content, safe_name)

        kb = get_kb_tool()
        await kb.reload()

        results = [
            {"filename": name, "overwritten": overwritten, "doc_count": len(kb._docs)}
            for _, name, overwritten in checked
        ]
        return {"status": "ok", "results": results}


@app.get("/")
async def index():
    return FileResponse(str(_static_dir / "index.html"))


# ── 仓库级缺陷修复与人工采纳接口（18.4.7）─────────────────────────

@app.post("/repo/runs", dependencies=[Depends(require_auth)])
async def create_repo_run(req: RepoRunRequest) -> dict:
    from coordinator.repo_pipeline import RepoTaskRequest, get_repo_runner
    from workspace.manager import WorkspaceError

    runner = get_repo_runner()
    try:
        archived = await runner.run(
            RepoTaskRequest(
                repo_root=req.repo_root,
                question=req.question,
                approved_paths=req.approved_paths,
                official_test_paths=req.official_test_paths,
                test_command=req.test_command,
                fail_to_pass=req.fail_to_pass,
                pass_to_pass=req.pass_to_pass,
                base_commit=req.base_commit,
                mode=req.mode,
                max_repairs=req.max_repairs,
                max_budget_tokens=req.max_budget_tokens,
            )
        )
        return archived.to_dict()
    except (ValueError, WorkspaceError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/repo/runs/{request_id}", dependencies=[Depends(require_auth)])
async def get_repo_run(request_id: str) -> dict:
    from coordinator.repo_pipeline import get_repo_runner

    try:
        safe_id = validate_session_id(request_id)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    archived = get_repo_runner().get_run(safe_id)
    if archived is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    return archived.to_dict()


@app.post("/repo/runs/{request_id}/resume", dependencies=[Depends(require_auth)])
async def resume_repo_run(request_id: str) -> dict:
    from coordinator.repo_pipeline import ResumeBlockedError, get_repo_runner
    from workspace.manager import WorkspaceError

    try:
        safe_id = validate_session_id(request_id)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        archived = await get_repo_runner().resume(safe_id)
        return archived.to_dict()
    except ResumeBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (ValueError, WorkspaceError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/repo/runs/{request_id}/decision", dependencies=[Depends(require_auth)])
async def decide_repo_run(request_id: str, body: RepoDecisionRequest) -> dict:
    from coordinator.repo_pipeline import StalePatchError, get_repo_runner
    from workspace.manager import WorkspaceError

    try:
        safe_id = validate_session_id(request_id)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    runner = get_repo_runner()
    try:
        archived = runner.decide(safe_id, patch_id=body.patch_id, action=body.action)
        return archived.to_dict()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except StalePatchError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (ValueError, WorkspaceError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("APP_PORT", 8002))
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        reload=True,
    )
