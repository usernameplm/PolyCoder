# persistence/run_replicator.py
"""
后台运行复制器（20.19.3–20.19.7）：
  1. 将后台生成协程与 HTTP/SSE 请求连接解耦（客户端断线不取消生成）；
  2. 有界待写事件队列确认写入 Stream 后才出队，瞬时写入失败按指数退避重试；
  3. 周期刷新展示快照（checkpoint + DB partial）、心跳（updated_at）与分布式锁续期；
  4. 支持跨实例 / 多端 reconnect 游标回放（tail / snapshot / cursor_reset / 跨 run 409 / 已终态不重跑）；
  5. 支持本地与跨实例主动停止（Pub/Sub + stop key）与孤儿运行看门狗单次 CAS 收尾。
"""
from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable

from observability.logging import logger
from providers.types import Usage
from .conversation_store import ConversationStore, FinishReason, TurnHandle
from .event_log import (
    CheckpointSnapshot,
    CursorConflictError,
    LocalEventLog,
    RedisEventLog,
    StreamRecord,
    format_event_id,
    parse_cursor_for_run,
)
from .run_recorder import RunStatus, StepStatus
from .run_state import (
    STOP_CHANNEL,
    LocalRunStateStore,
    RedisRunStateStore,
    RunState,
)
from .utils import clip, now


@dataclass(frozen=True)
class ReconnectEvent:
    event_id: str | None
    event_type: str
    data: dict[str, Any]

    def to_sse(self) -> str:
        lines: list[str] = []
        if self.event_id:
            lines.append(f"id: {self.event_id}")
        lines.append(f"event: {self.event_type}")
        lines.append(f"data: {json.dumps(self.data, ensure_ascii=False, default=str)}")
        return "\n".join(lines) + "\n\n"


class _ActiveOwnerHandle:
    """单个正在本实例后台执行的运行控制柄。"""

    def __init__(self, state: RunState, turn: TurnHandle):
        self.state = state
        self.turn = turn
        self.seq = 0
        self.partial_parts: list[str] = []
        self.steps_summary: list[dict[str, Any]] = []
        self.snapshot_version = 0
        self.last_checkpoint_seq = 0
        self.pending: deque[tuple[int, str, str, dict[str, Any]]] = deque()
        self.max_pending = 4096
        self.dropped_events = 0
        self.flush_wakeup = asyncio.Event()
        self.done_event = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.maint_task: asyncio.Task | None = None
        self.lost_ownership = False

    @property
    def partial_text(self) -> str:
        return "".join(self.partial_parts)

    def push_event(self, event_type: str, payload: dict[str, Any], *, kind: str = "event") -> int:
        self.seq += 1
        if event_type in ("text.delta", "chunk"):
            delta = str(payload.get("text") or payload.get("delta") or "")
            if delta:
                self.partial_parts.append(delta)
        elif event_type.startswith("step.") or event_type in ("plan_ready", "task_done"):
            self.steps_summary.append({"seq": self.seq, "type": event_type, **payload})
            if len(self.steps_summary) > 50:
                del self.steps_summary[: len(self.steps_summary) - 50]

        if len(self.pending) >= self.max_pending:
            self.pending.popleft()
            self.dropped_events += 1
        self.pending.append((self.seq, kind, event_type, payload))
        self.flush_wakeup.set()
        return self.seq


class RunReplicator:

    def __init__(
        self,
        *,
        store: ConversationStore,
        event_log: LocalEventLog | RedisEventLog,
        state_store: LocalRunStateStore | RedisRunStateStore,
        instance_id: str = "default",
        flush_interval_ms: int = 50,
        flush_batch_size: int = 32,
        checkpoint_interval_ms: int = 1000,
        heartbeat_interval_seconds: float = 5.0,
        lock_renew_interval_seconds: float = 10.0,
        watchdog_interval_seconds: float = 10.0,
        heartbeat_timeout_seconds: float = 35.0,
        stream_maxlen: int = 2000,
    ):
        self.store = store
        self.event_log = event_log
        self.state_store = state_store
        self.instance_id = instance_id
        self.flush_interval_s = max(0.005, flush_interval_ms / 1000.0)
        self.flush_batch_size = max(1, flush_batch_size)
        self.checkpoint_interval_s = max(0.05, checkpoint_interval_ms / 1000.0)
        self.heartbeat_interval_s = max(0.05, heartbeat_interval_seconds)
        self.lock_renew_interval_s = max(0.05, lock_renew_interval_seconds)
        self.watchdog_interval_s = max(0.05, watchdog_interval_seconds)
        self.heartbeat_timeout_s = max(0.1, heartbeat_timeout_seconds)
        self.stream_maxlen = max(1, stream_maxlen)

        self._local_runs: dict[str, _ActiveOwnerHandle] = {}
        self._watchdog_task: asyncio.Task | None = None
        self._pubsub_task: asyncio.Task | None = None
        self._closed = False

        if isinstance(self.state_store, LocalRunStateStore):
            self.state_store.register_stop_listener(self._cancel_local_run)

    def start(self) -> None:
        self._closed = False
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(
                self._watchdog_loop(), name=f"run-watchdog-{self.instance_id}"
            )
        if isinstance(self.state_store, RedisRunStateStore) and (
            self._pubsub_task is None or self._pubsub_task.done()
        ):
            self._pubsub_task = asyncio.create_task(
                self._stop_pubsub_loop(), name=f"run-stop-sub-{self.instance_id}"
            )

    async def stop(self, *, drain_timeout: float = 5.0) -> None:
        self._closed = True
        for task in (self._watchdog_task, self._pubsub_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._watchdog_task = None
        self._pubsub_task = None

        active = [h.task for h in self._local_runs.values() if h.task and not h.task.done()]
        if active:
            done, pending = await asyncio.wait(active, timeout=drain_timeout)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def _cancel_local_run(self, run_id: str) -> None:
        handle = self._local_runs.get(run_id)
        if handle and handle.task and not handle.task.done():
            handle.task.cancel()

    async def _stop_pubsub_loop(self) -> None:
        assert isinstance(self.state_store, RedisRunStateStore)
        try:
            pubsub = self.state_store.redis.pubsub()
            await pubsub.subscribe(STOP_CHANNEL)
            try:
                while not self._closed:
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if msg and msg.get("data"):
                        raw = msg["data"]
                        text = raw.decode() if isinstance(raw, bytes) else str(raw)
                        try:
                            data = json.loads(text)
                            rid = str(data.get("run_id", ""))
                            if rid:
                                await self._cancel_local_run(rid)
                        except (TypeError, ValueError):
                            pass
                    else:
                        await asyncio.sleep(0.05)
            finally:
                await pubsub.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("run_stop_pubsub_unavailable", instance_id=self.instance_id, error=str(exc))

    async def start_background_run(
        self,
        *,
        conversation_id: str,
        user_text: str,
        runner: Callable[[Callable[[str, dict[str, Any]], None], TurnHandle], Awaitable[dict[str, Any]]],
        user_id: str = "",
        source: str = "web",
        entry: str = "stream",
        trace_id: str = "",
    ) -> RunState:
        """
        原子创建数据库会话轮次 + 申请运行分布式锁 + 启动与 HTTP 连接解耦的后台生成任务。
        若 Redis 锁服务不可用（redis 模式），先抛出 LockServiceUnavailableError（fail-closed）。
        """
        # 先预分配 run_id 并抢占会话/运行锁，保证多实例互斥在写 DB 前就拦截重入或锁故障
        provisional = RunState(
            run_id=self._new_run_id(),
            conversation_id=conversation_id,
            user_id=user_id,
            user_message_id=0,
            assistant_message_id=0,
            owner_instance_id=self.instance_id,
            status="running",
            trace_id=trace_id,
        )
        # 若已有会话归属其他用户，先做鉴权拦截
        existing_conv = await self.store.get_conversation(conversation_id)
        if existing_conv and existing_conv.get("user_id") and existing_conv["user_id"] != user_id:
            raise PermissionError("无权操作其他用户的会话")

        state = await self.state_store.acquire_and_create(provisional)
        try:
            turn = await self.store.begin_turn(
                conversation_id,
                user_text,
                user_id=user_id,
                source=source,
                entry=entry,
                trace_id=trace_id,
                run_id=state.run_id,
            )
        except BaseException as exc:
            await self.state_store.compare_and_finish(
                state.run_id,
                owner_instance_id=self.instance_id,
                lock_token=state.lock_token,
                status="failed",
                error=str(exc),
            )
            raise

        state.user_message_id = turn.user_message_id
        state.assistant_message_id = turn.assistant_message_id
        if isinstance(self.state_store, RedisRunStateStore):
            await self.state_store.redis.hset(
                self.state_store.meta_key(state.run_id),
                mapping={
                    "user_message_id": str(turn.user_message_id),
                    "assistant_message_id": str(turn.assistant_message_id),
                },
            )

        handle = _ActiveOwnerHandle(state=state, turn=turn)
        self._local_runs[state.run_id] = handle

        # 写入初始空快照，确保任意时刻无游标重连都有合法基准
        await self.event_log.write_checkpoint(
            CheckpointSnapshot(
                run_id=state.run_id,
                conversation_id=conversation_id,
                last_stream_id="0-0",
                partial_content="",
                status="running",
                snapshot_version=0,
                updated_at=now(),
            )
        )
        handle.push_event(
            "run.started",
            {
                "run_id": state.run_id,
                "conversation_id": conversation_id,
                "user_message_id": turn.user_message_id,
                "assistant_message_id": turn.assistant_message_id,
                "owner_instance_id": self.instance_id,
            },
        )
        await self._flush_pending(handle)

        handle.maint_task = asyncio.create_task(
            self._maintenance_loop(handle), name=f"run-maint-{state.run_id[:8]}"
        )
        handle.task = asyncio.create_task(
            self._execute_background(handle, runner), name=f"run-exec-{state.run_id[:8]}"
        )
        return state

    @staticmethod
    def _new_run_id() -> str:
        import uuid

        return uuid.uuid4().hex

    async def _flush_pending(self, handle: _ActiveOwnerHandle) -> None:
        """确认写入成功后才移出待写队列；瞬时写入失败有限次指数退避重试。"""
        st = handle.state
        count = 0
        while handle.pending and count < self.flush_batch_size and not handle.lost_ownership:
            seq, kind, event_type, payload = handle.pending[0]
            rec: StreamRecord | None = None
            for attempt in range(3):
                try:
                    rec = await self.event_log.append(
                        st.run_id,
                        seq=seq,
                        kind=kind,
                        event_type=event_type,
                        payload=payload,
                    )
                    break
                except Exception as exc:
                    if attempt == 2:
                        logger.error(
                            "run_event_append_failed",
                            run_id=st.run_id,
                            seq=seq,
                            error=str(exc),
                        )
                        handle.pending.popleft()
                        handle.dropped_events += 1
                    else:
                        await asyncio.sleep(0.02 * (2**attempt))
            if rec is not None:
                handle.pending.popleft()
                st.last_stream_id = rec.stream_id
                st.seq = seq
                count += 1
                # 当距离上次快照的事件数接近 MAXLEN 一半时，主动写一次新快照，防止 MAXLEN 裁剪超越快照游标
                if seq - handle.last_checkpoint_seq >= max(1, self.stream_maxlen // 2):
                    await self._write_display_checkpoint(handle)

    async def _write_display_checkpoint(self, handle: _ActiveOwnerHandle) -> None:
        if handle.lost_ownership:
            return
        st = handle.state
        handle.snapshot_version += 1
        handle.last_checkpoint_seq = st.seq
        partial = handle.partial_text
        snap = await self.event_log.write_checkpoint(
            CheckpointSnapshot(
                run_id=st.run_id,
                conversation_id=st.conversation_id,
                last_stream_id=st.last_stream_id,
                partial_content=partial,
                status=st.status,
                snapshot_version=handle.snapshot_version,
                steps_summary=list(handle.steps_summary),
                updated_at=now(),
            )
        )
        self.store.update_partial_nowait(handle.turn, partial)
        ok = await self.state_store.renew_and_heartbeat(
            st.run_id,
            owner_instance_id=self.instance_id,
            lock_token=st.lock_token,
            seq=st.seq,
            last_stream_id=st.last_stream_id,
            partial_content=clip(partial, 20_000)[0],
            snapshot_version=snap.snapshot_version,
            last_checkpoint_id=snap.last_stream_id,
        )
        if not ok:
            handle.lost_ownership = True
            if handle.task and not handle.task.done():
                handle.task.cancel()

    async def _maintenance_loop(self, handle: _ActiveOwnerHandle) -> None:
        st = handle.state
        loop = asyncio.get_running_loop()
        next_ck = loop.time() + self.checkpoint_interval_s
        next_hb = loop.time() + min(self.heartbeat_interval_s, self.lock_renew_interval_s)
        try:
            while not handle.done_event.is_set() and not handle.lost_ownership:
                try:
                    await asyncio.wait_for(handle.flush_wakeup.wait(), timeout=self.flush_interval_s)
                except asyncio.TimeoutError:
                    pass
                handle.flush_wakeup.clear()

                while handle.pending and not handle.lost_ownership:
                    await self._flush_pending(handle)

                if await self.state_store.is_stop_requested(st.run_id):
                    if handle.task and not handle.task.done():
                        handle.task.cancel()
                    break

                t = loop.time()
                if t >= next_ck:
                    await self._write_display_checkpoint(handle)
                    next_ck = t + self.checkpoint_interval_s
                    next_hb = t + min(self.heartbeat_interval_s, self.lock_renew_interval_s)
                elif t >= next_hb:
                    ok = await self.state_store.renew_and_heartbeat(
                        st.run_id,
                        owner_instance_id=self.instance_id,
                        lock_token=st.lock_token,
                        seq=st.seq,
                        last_stream_id=st.last_stream_id,
                    )
                    if not ok:
                        handle.lost_ownership = True
                        if handle.task and not handle.task.done():
                            handle.task.cancel()
                        break
                    next_hb = t + min(self.heartbeat_interval_s, self.lock_renew_interval_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("run_maintenance_error", run_id=st.run_id, error=str(exc))

    async def _execute_background(
        self,
        handle: _ActiveOwnerHandle,
        runner: Callable[[Callable[[str, dict[str, Any]], None], TurnHandle], Awaitable[dict[str, Any]]],
    ) -> None:
        st = handle.state

        def emit(event_type: str, payload: dict[str, Any]) -> None:
            if not handle.lost_ownership:
                handle.push_event(event_type, payload)

        final_status = "completed"
        finish_reason = FinishReason.STOP
        error_msg = ""
        final_text = ""
        usage = Usage()
        result_payload: dict[str, Any] = {}

        try:
            res = await runner(emit, handle.turn)
            final_text = str(res.get("answer") or handle.partial_text)
            raw_usage = res.get("usage")
            if isinstance(raw_usage, Usage):
                usage = raw_usage
            elif isinstance(raw_usage, dict):
                usage = Usage(
                    input_tokens=int(raw_usage.get("input_tokens", 0)),
                    output_tokens=int(raw_usage.get("output_tokens", 0)),
                )
            result_payload = {
                "run_id": st.run_id,
                "message_id": handle.turn.assistant_message_id,
                "answer": final_text,
                "status": res.get("status", "completed"),
                "usage": {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens},
                **{k: v for k, v in res.items() if k not in ("answer", "usage")},
            }
            if res.get("status") == "failed":
                final_status = "failed"
                finish_reason = FinishReason.ERROR
                error_msg = str(res.get("error") or "run failed")
        except asyncio.CancelledError:
            final_status = "cancelled"
            finish_reason = FinishReason.CANCEL
            error_msg = "cancelled"
            final_text = handle.partial_text
            result_payload = {
                "run_id": st.run_id,
                "message_id": handle.turn.assistant_message_id,
                "answer": final_text,
                "status": "cancelled",
                "error": error_msg,
            }
        except Exception as exc:
            final_status = "failed"
            finish_reason = FinishReason.ERROR
            error_msg = f"{type(exc).__name__}: {exc}"
            final_text = handle.partial_text
            result_payload = {
                "run_id": st.run_id,
                "message_id": handle.turn.assistant_message_id,
                "answer": final_text,
                "status": "failed",
                "error": error_msg,
            }
        finally:
            handle.done_event.set()
            if handle.maint_task is not None:
                handle.maint_task.cancel()
                try:
                    await handle.maint_task
                except asyncio.CancelledError:
                    pass

            if not handle.lost_ownership:
                while handle.pending and not handle.lost_ownership:
                    await self._flush_pending(handle)

                # 先确认仍持有有效 owner 锁，再先提交数据库终态、后发布 Redis 终态与 run.end 哨兵，
                # 保证任意实例上的客户端一旦收到 run.end，立即查库必定能读到已提交的最终完整消息（read-your-writes）。
                still_owner = await self.state_store.renew_and_heartbeat(
                    st.run_id,
                    owner_instance_id=self.instance_id,
                    lock_token=st.lock_token,
                    seq=st.seq,
                    last_stream_id=st.last_stream_id,
                )
                if still_owner:
                    await self._finalize_db_if_running(
                        handle.turn,
                        text=final_text,
                        finish_reason=finish_reason,
                        run_status=final_status,
                        usage=usage,
                        error=error_msg or None,
                    )
                    won_cas = await self.state_store.compare_and_finish(
                        st.run_id,
                        owner_instance_id=self.instance_id,
                        lock_token=st.lock_token,
                        status=final_status,
                        error=error_msg,
                        seq=st.seq + 1,
                        last_stream_id=st.last_stream_id,
                        partial_content=clip(final_text, 20_000)[0],
                        final_result=result_payload,
                    )
                else:
                    won_cas = False

                if won_cas:
                    st.status = final_status
                    end_rec = await self.event_log.close_run(
                        st.run_id,
                        seq=st.seq + 1,
                        payload=result_payload,
                    )
                    await self.event_log.write_checkpoint(
                        CheckpointSnapshot(
                            run_id=st.run_id,
                            conversation_id=st.conversation_id,
                            last_stream_id=end_rec.stream_id,
                            partial_content=final_text,
                            status=final_status,
                            snapshot_version=handle.snapshot_version + 1,
                            steps_summary=list(handle.steps_summary),
                            updated_at=now(),
                        )
                    )
                else:
                    logger.warning(
                        "run_owner_cas_rejected",
                        run_id=st.run_id,
                        instance_id=self.instance_id,
                        attempted_status=final_status,
                    )
            self._local_runs.pop(st.run_id, None)

    async def _finalize_db_if_running(
        self,
        turn: TurnHandle,
        *,
        text: str,
        finish_reason: str,
        run_status: str,
        usage: Usage,
        error: str | None,
    ) -> None:
        """带 WHERE status/finish_reason = 'running' 保护的数据库收尾，杜绝旧 owner 覆盖终态。"""
        ts = now()
        await self.store.writer.flush()
        async with self.store.db.transaction() as conn:
            msg_cur = await conn.execute(
                """
                UPDATE messages
                SET content = %s, finish_reason = %s, input_tokens = %s, output_tokens = %s,
                    latency_ms = %s, error_message = %s, updated_at = %s
                WHERE id = %s AND finish_reason = 'running'
                """,
                (
                    text,
                    finish_reason,
                    usage.input_tokens,
                    usage.output_tokens,
                    int((ts - turn.started_at) * 1000),
                    error,
                    ts,
                    turn.assistant_message_id,
                ),
            )
            if msg_cur.rowcount > 0:
                await conn.execute(
                    """
                    UPDATE conversations
                    SET total_input_tokens = total_input_tokens + %s,
                        total_output_tokens = total_output_tokens + %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (usage.input_tokens, usage.output_tokens, ts, turn.conversation_id),
                )
            await conn.execute(
                """
                UPDATE agent_runs
                SET status = %s,
                    error_message = COALESCE(%s, error_message),
                    finished_at = COALESCE(finished_at, %s),
                    duration_ms = CASE WHEN duration_ms = 0 THEN %s ELSE duration_ms END
                WHERE run_id = %s AND status = 'running'
                """,
                (
                    run_status,
                    clip(error, 2000)[0] if error else None,
                    ts,
                    int((ts - turn.started_at) * 1000),
                    turn.run_id,
                ),
            )
            if run_status in (RunStatus.CANCELLED, RunStatus.INTERRUPTED):
                step_st = StepStatus.CANCELLED if run_status == RunStatus.CANCELLED else StepStatus.INTERRUPTED
                await conn.execute(
                    """
                    UPDATE run_steps
                    SET status = %s, error = COALESCE(error, %s), finished_at = %s
                    WHERE run_id = %s AND status = 'running'
                    """,
                    (step_st, error or step_st, ts, turn.run_id),
                )

    async def get_generation_status(self, conversation_id: str, *, user_id: str = "") -> dict[str, Any]:
        """查询会话当前活跃或最近一次生成状态（GET /conversations/{id}/generation）。"""
        await self.store.check_conversation_access(conversation_id, user_id)
        st = await self.state_store.get_conversation_run(conversation_id)
        if st is not None:
            ck = await self.event_log.latest_checkpoint(st.run_id)
            return {
                "conversation_id": conversation_id,
                "active": not st.is_terminal,
                "run_id": st.run_id,
                "status": st.status,
                "owner_instance_id": st.owner_instance_id,
                "assistant_message_id": st.assistant_message_id,
                "last_stream_id": st.last_stream_id,
                "last_event_id": format_event_id(st.run_id, st.last_stream_id)
                if st.last_stream_id != "0-0"
                else None,
                "partial_content": ck.partial_content if ck else st.partial_content,
                "updated_at": st.updated_at,
                "error": st.error or None,
            }

        # Redis TTL 已过期时从 MySQL/DB 回查最近一次运行
        row = await self.store.db.fetchone(
            """
            SELECT r.run_id, r.status, r.instance_id, r.assistant_message_id, r.error_message,
                   r.started_at, r.finished_at, m.content
            FROM agent_runs r
            LEFT JOIN messages m ON m.id = r.assistant_message_id
            WHERE r.conversation_id = %s
            ORDER BY r.started_at DESC LIMIT 1
            """,
            (conversation_id,),
        )
        if row is None:
            return {"conversation_id": conversation_id, "active": False, "run_id": None, "status": "idle"}
        return {
            "conversation_id": conversation_id,
            "active": row["status"] == "running",
            "run_id": row["run_id"],
            "status": row["status"],
            "owner_instance_id": row["instance_id"],
            "assistant_message_id": row["assistant_message_id"],
            "last_stream_id": None,
            "last_event_id": None,
            "partial_content": row["content"] or "",
            "updated_at": row["finished_at"] or row["started_at"],
            "error": row["error_message"],
        }

    async def stop_generation(self, conversation_id: str, *, user_id: str = "") -> dict[str, Any]:
        """请求主动停止当前会话的后台生成（DELETE /conversations/{id}/generation）。"""
        await self.store.check_conversation_access(conversation_id, user_id)
        st = await self.state_store.get_conversation_run(conversation_id)
        if st is None or st.is_terminal:
            return {
                "conversation_id": conversation_id,
                "stopped": False,
                "run_id": st.run_id if st else None,
                "status": st.status if st else "idle",
            }
        accepted = await self.state_store.request_stop(st.run_id, requested_by=user_id or "api")
        if st.owner_instance_id == self.instance_id:
            await self._cancel_local_run(st.run_id)
        return {
            "conversation_id": conversation_id,
            "stopped": accepted,
            "run_id": st.run_id,
            "status": "cancelling" if accepted else st.status,
        }

    async def reconnect(
        self,
        conversation_id: str,
        *,
        user_id: str = "",
        last_event_id: str | None = None,
        poll_block_ms: int = 250,
    ) -> AsyncIterator[ReconnectEvent]:
        """
        多点续传与跨实例续播核心协议（20.19.4）：
          - 校验会话存在（KeyError -> 404）与 user_id 归属（PermissionError -> 403）；
          - 跨 run 游标或非法格式抛 CursorConflictError（-> 409）；
          - 若 DB / RunState 已终态，直接回放最终结果并结束，绝不重跑模型；
          - 有效游标：replay_mode="tail"，按开区间返回后续事件并无缝追实时流；
          - 无游标：replay_mode="snapshot", cursor_reset=False；
          - 过期或被 MAXLEN 裁剪的游标：replay_mode="snapshot", cursor_reset=True，从快照 last_stream_id 无缝切实时流。
        """
        await self.store.check_conversation_access(conversation_id, user_id)
        st = await self.state_store.get_conversation_run(conversation_id)

        db_run = await self.store.db.fetchone(
            """
            SELECT r.run_id, r.status, r.assistant_message_id, r.error_message,
                   m.content, m.finish_reason, m.input_tokens, m.output_tokens
            FROM agent_runs r
            LEFT JOIN messages m ON m.id = r.assistant_message_id
            WHERE r.conversation_id = %s
            ORDER BY r.started_at DESC LIMIT 1
            """,
            (conversation_id,),
        )
        if st is None and db_run is None:
            raise KeyError("该会话尚无任何生成记录")

        target_run_id = st.run_id if st is not None else str(db_run["run_id"])
        cursor_stream_id: str | None = None
        if last_event_id is not None and last_event_id.strip():
            cursor_stream_id = parse_cursor_for_run(last_event_id, target_run_id)

        # 若 Redis 状态已过期、仅剩数据库终态记录：直接返回终态快照 + end，不重跑模型
        if st is None and db_run is not None:
            yield self._build_db_terminal_events(conversation_id, db_run, has_cursor=bool(cursor_stream_id))[0]
            yield self._build_db_terminal_events(conversation_id, db_run, has_cursor=bool(cursor_stream_id))[1]
            return

        assert st is not None
        # 若运行已是终态：若带有效游标可追齐尾部增量，若游标过期或无游标则直接回放终态
        if st.is_terminal:
            if cursor_stream_id:
                res = await self.event_log.read_after(
                    st.run_id, cursor_stream_id, block_ms=0, require_cursor_present=True
                )
                if not res.cursor_expired:
                    yield ReconnectEvent(
                        event_id=None,
                        event_type="replay.meta",
                        data={
                            "run_id": st.run_id,
                            "replay_mode": "tail",
                            "cursor_reset": False,
                            "status": st.status,
                        },
                    )
                    saw_end = False
                    for rec in res.records:
                        if rec.kind == "end":
                            saw_end = True
                        yield ReconnectEvent(rec.event_id, rec.event_type, rec.payload)
                    if not saw_end:
                        yield ReconnectEvent(
                            event_id=format_event_id(st.run_id, st.last_stream_id),
                            event_type="run.end",
                            data=st.final_result
                            or {
                                "run_id": st.run_id,
                                "message_id": st.assistant_message_id,
                                "answer": st.partial_content,
                                "status": st.status,
                                "error": st.error or None,
                            },
                        )
                    return

            # 无游标或游标已过期：回放终态快照 + run.end
            ck = await self.event_log.latest_checkpoint(st.run_id)
            answer_text = (
                (st.final_result or {}).get("answer")
                or (ck.partial_content if ck else "")
                or st.partial_content
                or (db_run["content"] if db_run else "")
            )
            snap_sid = (ck.last_stream_id if ck else st.last_stream_id) or "0-0"
            yield ReconnectEvent(
                event_id=format_event_id(st.run_id, snap_sid) if snap_sid != "0-0" else None,
                event_type="run.snapshot",
                data={
                    "run_id": st.run_id,
                    "conversation_id": conversation_id,
                    "replay_mode": "snapshot",
                    "cursor_reset": bool(cursor_stream_id),
                    "status": st.status,
                    "partial_content": answer_text,
                    "last_stream_id": snap_sid,
                },
            )
            yield ReconnectEvent(
                event_id=format_event_id(st.run_id, st.last_stream_id)
                if st.last_stream_id != "0-0"
                else None,
                event_type="run.end",
                data=st.final_result
                or {
                    "run_id": st.run_id,
                    "message_id": st.assistant_message_id,
                    "answer": answer_text,
                    "status": st.status,
                    "error": st.error or None,
                },
            )
            return

        # 活跃运行：尝试游标精确续读，否则降级快照并在快照 last_stream_id 处原子衔接实时流
        tail_from = "0-0"
        if cursor_stream_id:
            probe = await self.event_log.read_after(
                st.run_id, cursor_stream_id, block_ms=0, require_cursor_present=True
            )
            if not probe.cursor_expired:
                yield ReconnectEvent(
                    event_id=None,
                    event_type="replay.meta",
                    data={
                        "run_id": st.run_id,
                        "replay_mode": "tail",
                        "cursor_reset": False,
                        "status": st.status,
                    },
                )
                tail_from = cursor_stream_id
                for rec in probe.records:
                    tail_from = rec.stream_id
                    yield ReconnectEvent(rec.event_id, rec.event_type, rec.payload)
                    if rec.kind == "end":
                        return
            else:
                tail_from = await self._emit_snapshot_and_get_cursor(
                    st, conversation_id, cursor_reset=True
                )
                ck = await self.event_log.latest_checkpoint(st.run_id)
                yield ReconnectEvent(
                    event_id=format_event_id(st.run_id, tail_from) if tail_from != "0-0" else None,
                    event_type="run.snapshot",
                    data={
                        "run_id": st.run_id,
                        "conversation_id": conversation_id,
                        "replay_mode": "snapshot",
                        "cursor_reset": True,
                        "status": st.status,
                        "partial_content": ck.partial_content if ck else st.partial_content,
                        "steps_summary": ck.steps_summary if ck else [],
                        "last_stream_id": tail_from,
                    },
                )
        else:
            tail_from = await self._emit_snapshot_and_get_cursor(
                st, conversation_id, cursor_reset=False
            )
            ck = await self.event_log.latest_checkpoint(st.run_id)
            yield ReconnectEvent(
                event_id=format_event_id(st.run_id, tail_from) if tail_from != "0-0" else None,
                event_type="run.snapshot",
                data={
                    "run_id": st.run_id,
                    "conversation_id": conversation_id,
                    "replay_mode": "snapshot",
                    "cursor_reset": False,
                    "status": st.status,
                    "partial_content": ck.partial_content if ck else st.partial_content,
                    "steps_summary": ck.steps_summary if ck else [],
                    "last_stream_id": tail_from,
                },
            )

        # 实时追流循环（开区间 tail_from -> end 哨兵）
        while True:
            batch = await self.event_log.read_after(
                st.run_id, tail_from, block_ms=poll_block_ms, require_cursor_present=False
            )
            for rec in batch.records:
                tail_from = rec.stream_id
                yield ReconnectEvent(rec.event_id, rec.event_type, rec.payload)
                if rec.kind == "end":
                    return

            refreshed = await self.state_store.get_run(st.run_id)
            if refreshed is None or refreshed.is_terminal:
                # 再读一次确保不漏掉刚写入的 end 哨兵
                drain = await self.event_log.read_after(
                    st.run_id, tail_from, block_ms=0, require_cursor_present=False
                )
                saw_end = False
                for rec in drain.records:
                    tail_from = rec.stream_id
                    if rec.kind == "end":
                        saw_end = True
                    yield ReconnectEvent(rec.event_id, rec.event_type, rec.payload)
                if not saw_end and refreshed is not None:
                    yield ReconnectEvent(
                        event_id=format_event_id(st.run_id, refreshed.last_stream_id)
                        if refreshed.last_stream_id != "0-0"
                        else None,
                        event_type="run.end",
                        data=refreshed.final_result
                        or {
                            "run_id": st.run_id,
                            "message_id": refreshed.assistant_message_id,
                            "answer": refreshed.partial_content,
                            "status": refreshed.status,
                            "error": refreshed.error or None,
                        },
                    )
                return

    async def _emit_snapshot_and_get_cursor(
        self, st: RunState, conversation_id: str, *, cursor_reset: bool
    ) -> str:
        ck = await self.event_log.latest_checkpoint(st.run_id)
        return ck.last_stream_id if ck is not None else "0-0"

    @staticmethod
    def _build_db_terminal_events(
        conversation_id: str, db_run: dict[str, Any], *, has_cursor: bool
    ) -> tuple[ReconnectEvent, ReconnectEvent]:
        rid = str(db_run["run_id"])
        content = str(db_run.get("content") or "")
        status = str(db_run.get("status") or "completed")
        snap = ReconnectEvent(
            event_id=None,
            event_type="run.snapshot",
            data={
                "run_id": rid,
                "conversation_id": conversation_id,
                "replay_mode": "snapshot",
                "cursor_reset": has_cursor,
                "status": status,
                "partial_content": content,
                "last_stream_id": "0-0",
            },
        )
        end = ReconnectEvent(
            event_id=None,
            event_type="run.end",
            data={
                "run_id": rid,
                "message_id": db_run.get("assistant_message_id"),
                "answer": content,
                "status": status,
                "error": db_run.get("error_message"),
            },
        )
        return snap, end

    async def watchdog_once(self) -> int:
        """
        扫描全局活跃运行，对同时满足“心跳超时 + owner 分布式锁已过期”的孤儿运行执行单次 CAS 收尾：
          1. RunState CAS -> interrupted；
          2. 同一事务更新 messages / agent_runs / run_steps 为 interrupted；
          3. 向事件流写入 end(status=interrupted) 哨兵唤醒所有等待中的重连客户端。
        返回本次成功收尾的孤儿运行数。
        """
        active_ids = await self.state_store.list_active_run_ids()
        if not active_ids:
            return 0

        reclaimed = 0
        ts = now()
        reason = "owner heartbeat expired; recovered by watchdog"
        for run_id in active_ids:
            st = await self.state_store.get_run(run_id)
            if st is None or st.is_terminal:
                continue
            if ts - st.updated_at < self.heartbeat_timeout_s:
                continue
            if await self.state_store.is_lock_held(run_id):
                continue

            claimed = await self.state_store.claim_zombie_for_interrupt(run_id, reason=reason)
            if claimed is None:
                continue

            turn = TurnHandle(
                conversation_id=claimed.conversation_id,
                run_id=claimed.run_id,
                user_message_id=claimed.user_message_id,
                assistant_message_id=claimed.assistant_message_id,
                started_at=claimed.started_at or ts,
                user_id=claimed.user_id,
            )
            ck = await self.event_log.latest_checkpoint(run_id)
            partial = ck.partial_content if ck else claimed.partial_content
            await self._finalize_db_if_running(
                turn,
                text=partial,
                finish_reason=FinishReason.INTERRUPTED,
                run_status=RunStatus.INTERRUPTED,
                usage=Usage(),
                error=reason,
            )
            await self.event_log.close_run(
                run_id,
                seq=claimed.seq + 1,
                payload={
                    "run_id": run_id,
                    "message_id": claimed.assistant_message_id,
                    "answer": partial,
                    "status": "interrupted",
                    "error": reason,
                },
            )
            reclaimed += 1
            logger.warning(
                "run_watchdog_reclaimed",
                run_id=run_id,
                conversation_id=claimed.conversation_id,
                previous_owner=claimed.owner_instance_id,
                reclaimed_by=self.instance_id,
            )
        return reclaimed

    async def _watchdog_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self.watchdog_interval_s)
                try:
                    await self.watchdog_once()
                except Exception as exc:
                    logger.error("run_watchdog_failed", instance_id=self.instance_id, error=str(exc))
        except asyncio.CancelledError:
            raise

    async def cleanup_conversation(self, conversation_id: str, run_ids: list[str]) -> None:
        """删除会话时同步清理活跃运行、Redis Stream、Checkpoint 与锁键。"""
        st = await self.state_store.get_conversation_run(conversation_id)
        all_ids = list(dict.fromkeys([*run_ids, *([st.run_id] if st else [])]))
        if st and not st.is_terminal:
            await self.state_store.request_stop(st.run_id, requested_by="conversation_deleted")
            await self._cancel_local_run(st.run_id)
        for rid in all_ids:
            await self.event_log.delete_run(rid)
        await self.state_store.delete_conversation_keys(conversation_id, all_ids)
