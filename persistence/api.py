# persistence/api.py
"""
会话管理、轨迹查询与多点流式续播 REST / SSE 接口（20.13 + 20.19.4）。
全部端点复用 require_auth 与 user_id 归属校验。
"""
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from core.auth import require_auth
from .event_log import CursorConflictError
from .runtime import get_conversation_store, get_run_query, get_run_replicator

router = APIRouter(tags=["history"], dependencies=[Depends(require_auth)])


class RenameBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)


class FeedbackBody(BaseModel):
    feedback: Literal["up", "down", ""] = ""


def _resolve_user_id(query_user_id: str | None, header_user_id: str) -> str:
    return (header_user_id or query_user_id or "").strip()


async def _ensure_conv_access(conversation_id: str, user_id: str) -> dict:
    try:
        return await get_conversation_store().check_conversation_access(conversation_id, user_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/conversations")
async def list_conversations(
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    uid = _resolve_user_id(user_id, x_user_id)
    convs = await get_conversation_store().list_conversations(
        user_id=uid or None, limit=limit, offset=offset
    )
    return {"conversations": convs}


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
):
    uid = _resolve_user_id(user_id, x_user_id)
    return await _ensure_conv_access(conversation_id, uid)


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(
    conversation_id: str,
    before_id: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
):
    uid = _resolve_user_id(user_id, x_user_id)
    await _ensure_conv_access(conversation_id, uid)
    return await get_conversation_store().list_messages(
        conversation_id, before_id=before_id, limit=limit
    )


@router.patch("/conversations/{conversation_id}")
async def rename_conversation(
    conversation_id: str,
    body: RenameBody,
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
):
    uid = _resolve_user_id(user_id, x_user_id)
    await _ensure_conv_access(conversation_id, uid)
    if not await get_conversation_store().rename(conversation_id, body.title):
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"id": conversation_id, "title": body.title}


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
):
    uid = _resolve_user_id(user_id, x_user_id)
    await _ensure_conv_access(conversation_id, uid)
    run_ids = await get_conversation_store().delete_conversation(conversation_id)
    replicator = get_run_replicator()
    if replicator is not None:
        await replicator.cleanup_conversation(conversation_id, run_ids)
    return {"id": conversation_id, "deleted": True}


@router.post("/messages/{message_id}/feedback")
async def message_feedback(message_id: int, body: FeedbackBody):
    if not await get_conversation_store().set_feedback(message_id, body.feedback):
        raise HTTPException(status_code=404, detail="消息不存在或不是 assistant 消息")
    return {"message_id": message_id, "feedback": body.feedback}


@router.get("/runs")
async def list_runs(
    conversation_id: str | None = None,
    status: str | None = None,
    has_error: bool | None = None,
    q: str | None = None,
    start_ts: float | None = None,
    end_ts: float | None = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
):
    uid = _resolve_user_id(user_id, x_user_id)
    if conversation_id and uid:
        await _ensure_conv_access(conversation_id, uid)
    return await get_run_query().list_runs(
        conversation_id=conversation_id,
        status=status,
        has_error=has_error,
        q=q,
        start_ts=start_ts,
        end_ts=end_ts,
        limit=limit,
        offset=offset,
    )


@router.get("/runs/{run_id}")
async def get_run(
    run_id: str,
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
):
    detail = await get_run_query().get_run(run_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    uid = _resolve_user_id(user_id, x_user_id)
    if uid:
        await _ensure_conv_access(detail["run"]["conversation_id"], uid)
    return detail


@router.get("/stats/steps")
async def step_stats(
    kind: Literal["plan", "sub_agent", "llm_call", "tool_call"] = "tool_call",
    days: int = Query(7, ge=1, le=90),
):
    return {"kind": kind, "days": days, "stats": await get_run_query().step_stats(kind=kind, days=days)}


# ── 多点流式续传与主动停止接口（20.19.4）───────────────────────────

@router.get("/conversations/{conversation_id}/generation")
async def get_generation_status(
    conversation_id: str,
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
):
    replicator = get_run_replicator()
    if replicator is None:
        raise HTTPException(status_code=503, detail="流式续播未启用")
    uid = _resolve_user_id(user_id, x_user_id)
    try:
        return await replicator.get_generation_status(conversation_id, user_id=uid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/conversations/{conversation_id}/reconnect")
async def reconnect_conversation_stream(
    conversation_id: str,
    after: str | None = Query(default=None, description="可选游标，等价于 Last-Event-ID 请求头"),
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
):
    replicator = get_run_replicator()
    if replicator is None:
        raise HTTPException(status_code=503, detail="流式续播未启用")
    uid = _resolve_user_id(user_id, x_user_id)
    cursor = last_event_id if (last_event_id and last_event_id.strip()) else after

    gen = replicator.reconnect(conversation_id, user_id=uid, last_event_id=cursor)
    # 在返回 200 SSE 响应头前预先拉取首个事件，使 404 / 403 / 409 游标冲突能以精确 HTTP 状态码返回
    try:
        first_event = await gen.__anext__()
    except StopAsyncIteration:
        first_event = None
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except CursorConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    async def sse_stream():
        try:
            if first_event is not None:
                yield first_event.to_sse()
            async for ev in gen:
                yield ev.to_sse()
        finally:
            await gen.aclose()

    return StreamingResponse(
        sse_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.delete("/conversations/{conversation_id}/generation")
async def stop_generation(
    conversation_id: str,
    user_id: str | None = None,
    x_user_id: str = Header(default=""),
):
    replicator = get_run_replicator()
    if replicator is None:
        raise HTTPException(status_code=503, detail="流式续播未启用")
    uid = _resolve_user_id(user_id, x_user_id)
    try:
        return await replicator.stop_generation(conversation_id, user_id=uid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
