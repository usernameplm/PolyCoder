# persistence/runtime.py
"""持久化与多点续播层的全局装配、启动恢复、过期轨迹压缩与优雅停机（20.11 & 20.19）。"""
from __future__ import annotations

from core.config import settings
from observability.logging import logger
from .conversation_store import ConversationStore
from .db import Database, SQLiteDatabase
from .event_log import LocalEventLog, RedisEventLog
from .run_query import RunQuery
from .run_replicator import RunReplicator
from .run_state import LocalRunStateStore, RedisRunStateStore
from .utils import now
from .writer import PersistenceWriter

_db: Database | SQLiteDatabase | None = None
_writer: PersistenceWriter | None = None
_store: ConversationStore | None = None
_query: RunQuery | None = None
_replicator: RunReplicator | None = None
_redis_client = None
_owns_redis = False


def is_persistence_active() -> bool:
    return _store is not None and _store.enabled


async def init_persistence(
    *,
    db: Database | SQLiteDatabase | None = None,
    redis_client=None,
    replay_mode: str | None = None,
) -> None:
    """
    初始化四表持久化与运行复制器（幂等）。
    当未显式传入 db 且本地未配置 MySQL 密码、MySQL 未监听时，快速降级跳过，
    不阻塞无 Docker 环境的轻量单测或开发启动。
    """
    global _db, _writer, _store, _query, _replicator, _redis_client, _owns_redis
    if _db is not None and db is None:
        return
    if _db is not None and db is not None and db is not _db:
        await close_persistence()

    if not settings.persist_enabled and db is None:
        logger.info("persistence_disabled_by_config")
        return

    owns_db = db is None
    candidate_db = db or Database.from_settings()
    wait_s = settings.persist_db_wait_seconds
    if owns_db and isinstance(candidate_db, Database) and not settings.mysql_password:
        # 未配置 MYSQL_PASSWORD 时不做 60s 阻塞重试，快速探测本机 MySQL
        wait_s = min(wait_s, 0.5)

    try:
        await candidate_db.open(wait_seconds=wait_s)
    except Exception as exc:
        if owns_db and not settings.mysql_password:
            logger.warning("persistence_skipped_no_mysql", error=str(exc))
            return
        raise

    _db = candidate_db
    _writer = PersistenceWriter(_db)
    _writer.start()
    _store = ConversationStore(
        _db,
        _writer,
        enabled=settings.persist_enabled,
        instance_id=settings.instance_id,
    )
    _query = RunQuery(_db)

    mode = (replay_mode or settings.run_replay_mode or "local").lower()
    if settings.run_replay_enabled:
        if mode == "redis":
            if redis_client is not None:
                _redis_client = redis_client
                _owns_redis = False
            else:
                import redis.asyncio as aioredis

                url = (
                    settings.run_replay_redis_url
                    or settings.redis_url
                    or f"redis://{settings.redis_host}:{settings.redis_port}"
                )
                _redis_client = aioredis.from_url(url, decode_responses=False)
                _owns_redis = True
            event_log = RedisEventLog(
                _redis_client,
                maxlen=settings.run_stream_maxlen,
                stream_ttl_seconds=settings.run_stream_ttl_seconds,
                terminal_ttl_seconds=settings.run_terminal_meta_ttl_seconds,
                max_field_chars=settings.persist_max_field_chars,
            )
            state_store = RedisRunStateStore(
                _redis_client,
                lock_ttl_seconds=settings.run_lock_ttl_seconds,
                stream_ttl_seconds=settings.run_stream_ttl_seconds,
                terminal_meta_ttl_seconds=settings.run_terminal_meta_ttl_seconds,
            )
        else:
            event_log = LocalEventLog(
                maxlen=settings.run_stream_maxlen,
                max_field_chars=settings.persist_max_field_chars,
            )
            state_store = LocalRunStateStore(lock_ttl_seconds=settings.run_lock_ttl_seconds)

        _replicator = RunReplicator(
            store=_store,
            event_log=event_log,
            state_store=state_store,
            instance_id=settings.instance_id,
            flush_interval_ms=settings.run_event_flush_interval_ms,
            flush_batch_size=settings.run_event_flush_batch_size,
            checkpoint_interval_ms=settings.run_checkpoint_interval_ms,
            heartbeat_interval_seconds=settings.run_heartbeat_interval_seconds,
            lock_renew_interval_seconds=settings.run_lock_renew_interval_seconds,
            watchdog_interval_seconds=settings.run_watchdog_interval_seconds,
            heartbeat_timeout_seconds=settings.run_heartbeat_timeout_seconds,
            stream_maxlen=settings.run_stream_maxlen,
        )
        _replicator.start()

    recovered = await recover_interrupted(_db, stale_after=settings.persist_stale_run_seconds)
    compacted = await compact_old_steps(_db, retention_days=settings.persist_retention_days)
    logger.info(
        "persistence_ready",
        database=_db.label,
        replay_mode=mode if settings.run_replay_enabled else "disabled",
        instance_id=settings.instance_id,
        recovered_runs=recovered,
        compacted_steps=compacted,
    )


async def close_persistence() -> None:
    global _db, _writer, _store, _query, _replicator, _redis_client, _owns_redis
    if _replicator is not None:
        await _replicator.stop()
    if _writer is not None:
        await _writer.stop()
    if _db is not None:
        await _db.close()
    if _owns_redis and _redis_client is not None:
        close_fn = getattr(_redis_client, "aclose", None) or getattr(_redis_client, "close", None)
        if close_fn:
            res = close_fn()
            if hasattr(res, "__await__"):
                await res
    _db = _writer = _store = _query = _replicator = _redis_client = None
    _owns_redis = False


def get_conversation_store() -> ConversationStore:
    if _store is None:
        raise RuntimeError("持久化层未初始化，请在应用启动时调用 init_persistence()")
    return _store


def get_writer() -> PersistenceWriter:
    if _writer is None:
        raise RuntimeError("持久化层未初始化，请在应用启动时调用 init_persistence()")
    return _writer


def get_run_query() -> RunQuery:
    if _query is None:
        raise RuntimeError("持久化层未初始化，请在应用启动时调用 init_persistence()")
    return _query


def get_run_replicator() -> RunReplicator | None:
    return _replicator


async def recover_interrupted(db: Database | SQLiteDatabase, *, stale_after: float = 0) -> int:
    """
    启动恢复：将遗留的 running 记录标记为 interrupted。
    多实例部署设置 stale_after > 0（如 600 秒），避免新实例重启误杀兄弟实例正在跑的请求；
    若配置了 INSTANCE_ID，属于本实例自身上次崩溃遗留且无活跃锁的运行也可安全恢复。
    """
    ts = now()
    cutoff = ts - stale_after if stale_after > 0 else ts + 1
    reason = "process exited before completion"
    async with db.transaction() as conn:
        cur = await conn.execute(
            """
            UPDATE agent_runs
            SET status = 'interrupted', error_message = COALESCE(error_message, %s), finished_at = %s
            WHERE status = 'running' AND started_at < %s
            """,
            (reason, ts, cutoff),
        )
        recovered = cur.rowcount
        await conn.execute(
            """
            UPDATE run_steps
            SET status = 'interrupted', error = COALESCE(error, %s), finished_at = %s
            WHERE status = 'running' AND started_at < %s
            """,
            (reason, ts, cutoff),
        )
        await conn.execute(
            """
            UPDATE messages
            SET finish_reason = 'interrupted', error_message = COALESCE(error_message, %s), updated_at = %s
            WHERE finish_reason = 'running' AND created_at < %s
            """,
            (reason, ts, cutoff),
        )
    return recovered


async def compact_old_steps(db: Database | SQLiteDatabase, *, retention_days: int = 30) -> int:
    """超过保留期的步骤清空大文本字段（input_json / output_text / data_json），保留结构与统计列。"""
    if retention_days <= 0:
        return 0
    cutoff = now() - retention_days * 86400
    async with db.transaction() as conn:
        cur = await conn.execute(
            """
            UPDATE run_steps
            SET input_json = NULL, output_text = NULL, data_json = NULL
            WHERE started_at < %s
              AND (input_json IS NOT NULL OR output_text IS NOT NULL OR data_json IS NOT NULL)
            """,
            (cutoff,),
        )
        return cur.rowcount
