"""
main.py — FastAPI Web 服务入口

提供两个接口：
  POST /ask        → 完整响应（等待全部内容）
  GET  /ask/stream → SSE 流式响应（按子任务完成顺序推送，均走 Coordinator 架构）

额外接口：
  GET /health      → 健康检查（运维用）
  GET /docs        → 自动生成的 API 文档（FastAPI 内置）
"""

import json
import time
import uuid
from contextlib import aclosing, asynccontextmanager
from pc_monitor import meter
from pc_monitor.collector import router as ingest_router, alive
from pc_monitor import series
from observability.metrics import active_requests, tool_calls_total

from fastapi import FastAPI, Header, HTTPException, Response, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel, Field

from observability.metrics import generate_latest, CONTENT_TYPE_LATEST, record_request
from providers.types import Usage

import asyncio
from persistence.redis_client import create_redis_client
from core.workspace import get_workspace

from coordinator.agent import CoordinatorAgent, clear_session
from observability.logging import logger, setup_logging
from observability.tracing import setup_tracing
from core.config import settings
from tools.builtin.knowledge_base import get_kb_tool
from core.kb_ingest import (
    kb_ingest_lock as _kb_reload_lock,   # 入库互斥锁（/kb/reload、/kb/upload、飞书入库共用）
    validate_kb_file,
    save_kb_file,
)


# ── 请求/响应数据格式定义 ──────────────────────────────────────────

class AskRequest(BaseModel):
    """POST /ask 的请求体格式"""
    question: str = Field(
        ...,                        # ... 表示必填，不能为空
        min_length=1,
        description="用户的问题",
        examples=["Python 是什么？"]
    )
    session_id: str = Field(
        default="web:default",
        description="会话 ID，同一 session_id 的多次请求会共享对话历史（第 10 章）",
    )


class AskResponse(BaseModel):
    """POST /ask 的响应体格式"""
    text: str = Field(default="", description="Agent 的回答")
    session_id: str = Field(default="", description="本次请求使用的会话 ID，回传给前端便于下一轮携带")
    usage: dict = Field(default_factory=dict, description="Token 用量")
    error: str | None = Field(default=None, description="错误信息")


class ClearSessionRequest(BaseModel):
    """POST /session/clear 的请求体格式"""
    session_id: str = Field(..., min_length=1, description="要清除的会话 ID")


# ── 应用生命周期（启动/关闭钩子）────────────────────────────────────

# 全局 Coordinator 实例（POST /ask 走这条架构：规划 → 分发 → 聚合）
_coordinator = CoordinatorAgent()

# Redis 客户端：会话持久化（SessionStore）用。Swarm 白板已随 swarm/ 模块移除（2026-09），
# 其持久化消费者一并消失，Redis 仅剩会话记忆一个用途
_redis_client = create_redis_client()

# 知识库重建互斥锁已移至 core/kb_ingest.py（kb_ingest_lock，本文件以 _kb_reload_lock
# 别名引用）：上传入库、reload、飞书文件消息共用同一把锁，"写盘+重建"整体串行

# 知识库后台预热任务（lifespan 里启动，持有引用防止 Task 被 GC 回收）
_kb_warmup_task: asyncio.Task | None = None


async def _warmup_kb():
    """启动时后台预热知识库索引：不等第一次调用，服务一起来就开始构建。

    与用户首次调用共享 KnowledgeBaseTool.ensure_loaded 的锁：预热进行中若有
    检索请求，请求会在锁上等预热完成（而不是触发第二次构建）。
    同时预加载 Cross-Encoder 重排模型（~1.1GB 权重读盘数秒），避免首次查询多等。
    失败只记日志、不影响服务启动——大不了退回懒加载语义，首次调用时再构建。
    """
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

    # 初始化统一工作目录：所有工具和子 Agent 的文件操作都限定在此目录内。
    # 用 WORKSPACE=/path uvicorn main:app 指定，不设则用当前目录。
    workspace = get_workspace()
    workspace.mkdir(parents=True, exist_ok=True)

    logger.info("server_starting")
    logger.info("workspace_ready", workspace=str(workspace))
    logger.info("api_docs_url", url="http://localhost:8002/docs")
    logger.info("stream_test_hint", hint="curl -N 'http://localhost:8002/ask/stream?question=你好'")

    # 1. 知识库后台预热：不等第一次调用就开始构建索引（扫描文档 + embedding + BM25），
    #    首次提问大概率已就绪；预热期间进来的检索请求会在 ensure_loaded 的锁上等待，
    #    不会触发重复构建。失败不影响服务（退回懒加载语义）。
    _kb_warmup_task = asyncio.create_task(_warmup_kb())

    # 2. 启动飞书 WebSocket（配置了 App ID/Secret 才启动），在后台任务里运行，不阻塞主服务
    feishu_task = None
    if settings.feishu_app_id and settings.feishu_app_secret:
        from feishu.ws_manager import FeishuWSManager
        ws_manager = FeishuWSManager()
        feishu_task = asyncio.create_task(ws_manager.start())
        logger.info("feishu_ws_started")

    yield

    # 3. 收尾：停预热、停飞书、关闭连接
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

    await _redis_client.close()
    logger.info("server_shutdown")


# ── 创建 FastAPI 实例 ─────────────────────────────────────────────

app = FastAPI(
    title="My Agent API",
    description="基于 Claude 的智能对话服务，支持完整响应和流式响应。",
    version="0.2.0",
    lifespan=lifespan,
)

# 跨域中间件（允许浏览器前端直接调用，生产环境改为具体域名）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── API 接口定义 ───────────────────────────────────────────────────

app.include_router(ingest_router)
series.link_legacy(active_requests, tool_calls_total, alive)


@app.get("/health")
async def health_check():
    """
    健康检查。运维工具（Kubernetes、负载均衡器）用这个接口确认服务正常。
    返回 200 OK 即可，不需要做复杂逻辑。
    """
    return {"status": "ok", "timestamp": int(time.time())}


@app.get("/metrics")
async def metrics():
    """Prometheus 指标端点（Prometheus 服务器来拉取数据）。"""
    return Response(
        content=generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )


@app.post("/ask", response_model=AskResponse)
async def ask_endpoint(req: AskRequest, x_polycoder_client: str = Header(default="")) -> AskResponse:
    """
    完整响应接口：走 Coordinator 架构（规划 → 分发 → 聚合，第 6 章），
    支持按 session_id 记忆多轮对话（第 10 章，已接入 CoordinatorAgent）。

    请求体：{"question": "你的问题", "session_id": "可选，同一会话传相同值"}
    响应体：{"text": "回答", "session_id": "...", "usage": {...}, "error": null}
    """
    start = time.time()
    log = logger.bind(session_id=req.session_id)
    log.info("ask_request_received", question=req.question)

    try:
        async with meter.observe("web" if x_polycoder_client == "web" else "api"):
            result = await _coordinator.run(req.question, session_id=req.session_id)
            if not result.text.strip():
                meter.partial()
        elapsed_ms = round((time.time() - start) * 1000)
        log.info("ask_request_done", elapsed_ms=elapsed_ms)
        record_request(
            provider=settings.llm_provider,
            model=settings.llm_model,
            status="success",
            latency=time.time() - start,
            usage=Usage(input_tokens=result.input_tokens, output_tokens=result.output_tokens),
        )
        return AskResponse(
            text=result.text,
            session_id=req.session_id,
            usage={
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
            },
        )
    except Exception as e:
        elapsed_ms = round((time.time() - start) * 1000)
        log.error("ask_request_error", elapsed_ms=elapsed_ms, error=str(e))
        record_request(
            provider=settings.llm_provider,
            model=settings.llm_model,
            status="error",
            latency=time.time() - start,
        )
        return AskResponse(session_id=req.session_id, error=str(e))


@app.get("/ask/stream")
async def ask_stream_endpoint(question: str, session_id: str | None = None,
                              x_polycoder_client: str = Header(default="")):
    """
    SSE 流式响应接口：走 Coordinator 架构（跟 /ask 一致，规划→分发→聚合），
    按子任务完成顺序推送——不需要子 Agent 时整块推送回复，需要多个子 Agent 时
    哪个先跑完就先推送哪个，不等全部任务聚合完（不是逐 token，规划阶段要拿到
    完整 JSON 才能解析出任务列表，没法边生成边流）。

    URL 参数：?question=你的问题&session_id=可选，同一会话传相同值
    响应：text/event-stream 格式，逐块推送 JSON 数据

    测试方法：
      curl -N "http://localhost:8002/ask/stream?question=请写一首短诗"
    """

    async def event_generator():
        """
        SSE 事件生成器。
        每次 yield 一条 SSE 格式的消息（'data: {...}\\n\\n'）。
        """
        try:
            async with meter.observe("web" if x_polycoder_client == "web" else "api"):
                sent = False
                async with aclosing(_coordinator.ask_stream(question, session_id=session_id)) as chunks:
                    async for chunk in chunks:
                        if not sent and chunk.strip():
                            meter.first_result()
                            sent = True
                        # 把文本片段包装成 SSE 格式
                        data = json.dumps(
                            {"type": "text_delta", "text": chunk},
                            ensure_ascii=False
                        )
                        yield f"data: {data}\n\n"
                if not sent:
                    meter.partial()

            # 流结束标记
            yield "data: [DONE]\n\n"

        except Exception as e:
            # 出错时发送错误事件，让客户端知道出了问题
            error_data = json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False)
            yield f"data: {error_data}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",          # 不缓存，保证实时性
            "X-Accel-Buffering": "no",            # 禁用 Nginx 缓冲（如果用了 Nginx 反代）
        },
    )


@app.post("/session/clear")
async def clear_session_endpoint(req: ClearSessionRequest) -> dict:
    """
    清除一个会话的历史（JSONL 文件 + Redis 缓存）。

    请求体：{"session_id": "..."}
    """
    await clear_session(req.session_id)
    return {"session_id": req.session_id, "cleared": True}


@app.post("/kb/reload")
async def reload_kb_endpoint() -> dict:
    """
    重建知识库索引（热更新，不重启服务）：重新扫描 knowledge_base/ 目录 →
    重载文档 → 重建 Qdrant 向量索引 + BM25 稀疏索引。

    使用场景：往 knowledge_base/ 目录增删改文档后调用。Docker 部署下该目录
    已挂载到主机（docker-compose.yml 的 agent volumes），改完文件调这个端点
    即可生效，无需重新 build 镜像。

    注意：重建耗时与文档量成正比（PDF 解析 + 全量 embedding），期间并发检索
    拿到的可能是旧索引；重建中重复调用会直接返回 busy，不会排队重复重建。

    测试：curl -X POST http://localhost:8002/kb/reload
    """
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


@app.post("/kb/upload")
async def upload_kb_doc(files: list[UploadFile] = File(...)) -> dict:
    """
    上传文档到知识库（multipart/form-data，支持一次多选），入库后自动重建索引。

    请求：form-data，字段名 files（可重复多个）
    响应：{"status": "ok", "results": [{"filename", "overwritten", "doc_count"}, ...]}

    处理流程：全部文件先校验（扩展名白名单/大小），任何文件不合法整批拒收；
    全部通过后写盘，最后只触发一次全量重建（与 /kb/reload、飞书文件消息
    共享入库互斥锁，串行化避免漏文件竞态）。重建耗时与文档量成正比
    （含 PDF 解析与图片视觉描述）。
    """
    if not files:
        raise HTTPException(status_code=400, detail="未收到任何文件")

    async with _kb_reload_lock:
        # 1. 先整批校验（不写盘）：任何一个文件不合法，整批拒收，目录保持原状
        checked: list[tuple[bytes, str, bool]] = []
        try:
            for f in files:
                content = await f.read()
                safe_name, overwritten = validate_kb_file(content, f.filename or "")
                checked.append((content, safe_name, overwritten))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # 2. 全部写盘
        for content, safe_name, _ in checked:
            save_kb_file(content, safe_name)

        # 3. 只重建一次（覆盖本批全部新文件）
        kb = get_kb_tool()
        await kb.reload()

        results = [{"filename": name, "overwritten": overwritten,
                    "doc_count": len(kb._docs)}
                   for _, name, overwritten in checked]
        return {"status": "ok", "results": results}


@app.get("/")
async def index():
    """返回前端测试页面"""
    return FileResponse("static/index.html")


# ── 直接运行的入口 ────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    import os

    port = int(os.environ.get("APP_PORT", 8002))
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        reload=True,    # 开发模式：代码改动自动重启
    )