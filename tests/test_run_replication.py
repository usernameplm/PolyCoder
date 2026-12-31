# tests/test_run_replication.py
"""
第 20.19 节多点流式续传与跨实例续播全量验收测试（20.19.8）：
  - Local 模式：客户端断流不取消后台生成、多读者同时回放互不抢事件；
  - Redis 双实例模式（共享内存 FakeSharedRedis 完整实现 Stream XADD MAXLEN / XRANGE / XREAD、
    Hash、SET NX PX TTL、Lua CAS 续期/收尾/看门狗抢占与 Pub/Sub 停止广播）：
      1. 实例 A 启动后台流，客户端中途断开，实例 B 无游标重连拿到 snapshot 并无缝追完实时流；
      2. 有效 Last-Event-ID 开区间续读：不丢事件、不重复回放游标自身及之前事件；
      3. 跨 run 或损坏游标返回 409 Conflict；
      4. 被 MAXLEN 裁剪或过期的游标返回 replay_mode="snapshot" + cursor_reset=True 并无缝切实时流；
      5. 已完成运行调用 reconnect 直接回放终态，绝不重跑模型；
      6. 同一会话并发启动第二个运行返回 409；
      7. 正常心跳续期的慢任务不被误杀；owner 强杀后看门狗并发巡检仅单次 CAS 收尾为 interrupted；
      8. 被隔离的旧 owner 恢复后无法覆盖 Redis 或数据库终态；
      9. 向实例 B 发送 DELETE .../generation 跨实例 Pub/Sub 主动停止实例 A 上的活跃生成；
     10. redis 模式锁服务不可用时 fail-closed 返回 503，同时历史只读接口保持可用；
     11. 非归属用户调用 generation / reconnect / stop 返回 403，删除会话同步清理 Redis Key。
"""
import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from main import app
from persistence.conversation_store import ConversationStore
from persistence.db import Database
from persistence.event_log import (
    CursorConflictError,
    LocalEventLog,
    RedisEventLog,
    parse_stream_tuple,
)
from persistence.run_replicator import RunReplicator
from persistence.run_state import (
    ActiveRunExistsError,
    LocalRunStateStore,
    LockServiceUnavailableError,
    RedisRunStateStore,
)
from persistence.runtime import close_persistence, init_persistence
from persistence.utils import now
from persistence.writer import PersistenceWriter


class FakeSharedRedis:
    """
    高保真异步共享 Redis 模拟器（用于无 Docker 环境下的双实例 A/B 跨进程协议联调）：
    支持 Stream(XADD MAXLEN / XRANGE 开闭区间 / 阻塞 XREAD 多读者唤醒)、Hash、String(NX/PX/EX)、
    Set、TTL 过期、Lua CAS 脚本执行与 Pub/Sub 广播，并支持人为注入离线故障测试 fail-closed。
    """

    def __init__(self):
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.expires_at: dict[str, float] = {}
        self._stream_seq: dict[str, int] = {}
        self._subscribers: dict[str, list[asyncio.Queue]] = {}
        self._cond = asyncio.Condition()
        self.offline = False
        self.time_offset = 0.0

    def _now(self) -> float:
        return now() + self.time_offset

    def _check_online(self) -> None:
        if self.offline:
            raise ConnectionError("simulated redis connection refused")

    def _purge_if_expired(self, key: str) -> None:
        exp = self.expires_at.get(key)
        if exp is not None and self._now() >= exp:
            self._delete_one(key)

    def _delete_one(self, key: str) -> int:
        existed = (
            key in self.strings
            or key in self.hashes
            or key in self.sets
            or key in self.streams
        )
        self.strings.pop(key, None)
        self.hashes.pop(key, None)
        self.sets.pop(key, None)
        self.streams.pop(key, None)
        self.expires_at.pop(key, None)
        return 1 if existed else 0

    def all_keys(self) -> set[str]:
        for k in list(self.expires_at):
            self._purge_if_expired(k)
        return set(self.strings) | set(self.hashes) | set(self.sets) | set(self.streams)

    async def exists(self, key: str) -> int:
        self._check_online()
        self._purge_if_expired(key)
        return int(
            key in self.strings
            or key in self.hashes
            or key in self.sets
            or key in self.streams
        )

    async def get(self, key: str) -> str | None:
        self._check_online()
        self._purge_if_expired(key)
        return self.strings.get(key)

    async def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        px: int | None = None,
        ex: int | None = None,
    ) -> bool:
        self._check_online()
        self._purge_if_expired(key)
        if nx and key in self.strings:
            return False
        self.strings[key] = str(value)
        if px is not None:
            self.expires_at[key] = self._now() + (px / 1000.0)
        elif ex is not None:
            self.expires_at[key] = self._now() + float(ex)
        else:
            self.expires_at.pop(key, None)
        return True

    async def expire(self, key: str, seconds: int) -> int:
        self._check_online()
        if not await self.exists(key):
            return 0
        self.expires_at[key] = self._now() + float(seconds)
        return 1

    async def delete(self, *keys: str) -> int:
        self._check_online()
        n = 0
        async with self._cond:
            for k in keys:
                n += self._delete_one(k)
            self._cond.notify_all()
        return n

    async def hset(self, key: str, mapping: dict[str, Any]) -> int:
        self._check_online()
        self._purge_if_expired(key)
        bucket = self.hashes.setdefault(key, {})
        for k, v in mapping.items():
            bucket[str(k)] = str(v)
        return len(mapping)

    async def hget(self, key: str, field: str) -> str | None:
        self._check_online()
        self._purge_if_expired(key)
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key: str) -> dict[str, str]:
        self._check_online()
        self._purge_if_expired(key)
        return dict(self.hashes.get(key, {}))

    async def sadd(self, key: str, *members: str) -> int:
        self._check_online()
        self._purge_if_expired(key)
        s = self.sets.setdefault(key, set())
        before = len(s)
        for m in members:
            s.add(str(m))
        return len(s) - before

    async def srem(self, key: str, *members: str) -> int:
        self._check_online()
        self._purge_if_expired(key)
        s = self.sets.get(key)
        if not s:
            return 0
        before = len(s)
        for m in members:
            s.discard(str(m))
        return before - len(s)

    async def smembers(self, key: str) -> set[str]:
        self._check_online()
        self._purge_if_expired(key)
        return set(self.sets.get(key, set()))

    async def xadd(
        self,
        key: str,
        fields: dict[str, str],
        *,
        maxlen: int | None = None,
        approximate: bool = False,
    ) -> str:
        self._check_online()
        self._purge_if_expired(key)
        async with self._cond:
            ms = int(self._now() * 1000)
            seq = self._stream_seq.get(key, 0) + 1
            self._stream_seq[key] = seq
            sid = f"{ms}-{seq}"
            buf = self.streams.setdefault(key, [])
            buf.append((sid, {str(k): str(v) for k, v in fields.items()}))
            if maxlen is not None and len(buf) > maxlen:
                del buf[: len(buf) - maxlen]
            self._cond.notify_all()
            return sid

    async def xrange(
        self,
        key: str,
        min: str = "-",
        max: str = "+",
        count: int | None = None,
    ) -> list[tuple[str, dict[str, str]]]:
        self._check_online()
        self._purge_if_expired(key)
        buf = self.streams.get(key, [])
        if not buf:
            return []

        exclusive_min = min.startswith("(")
        min_val = None if min == "-" else parse_stream_tuple(min[1:] if exclusive_min else min)
        exclusive_max = max.startswith("(")
        max_val = None if max == "+" else parse_stream_tuple(max[1:] if exclusive_max else max)

        out: list[tuple[str, dict[str, str]]] = []
        for sid, flds in buf:
            tup = parse_stream_tuple(sid)
            if min_val is not None:
                if exclusive_min and tup <= min_val:
                    continue
                if not exclusive_min and tup < min_val:
                    continue
            if max_val is not None:
                if exclusive_max and tup >= max_val:
                    continue
                if not exclusive_max and tup > max_val:
                    continue
            out.append((sid, dict(flds)))
            if count is not None and len(out) >= count:
                break
        return out

    async def xread(
        self,
        streams: dict[str, str],
        *,
        block: int = 0,
    ) -> list[tuple[str, list[tuple[str, dict[str, str]]]]]:
        self._check_online()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (block / 1000.0) if block > 0 else 0.0

        async with self._cond:
            while True:
                result: list[tuple[str, list[tuple[str, dict[str, str]]]]] = []
                for key, after_id in streams.items():
                    self._purge_if_expired(key)
                    after_tup = parse_stream_tuple(after_id)
                    entries = [
                        (sid, dict(flds))
                        for sid, flds in self.streams.get(key, [])
                        if parse_stream_tuple(sid) > after_tup
                    ]
                    if entries:
                        result.append((key, entries))
                if result or block <= 0:
                    return result
                rem = deadline - loop.time()
                if rem <= 0:
                    return []
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=rem)
                except asyncio.TimeoutError:
                    return []

    async def eval(self, script: str, numkeys: int, *keys_and_args: str) -> int:
        self._check_online()
        keys = keys_and_args[:numkeys]
        args = keys_and_args[numkeys:]
        for k in keys:
            self._purge_if_expired(k)

        # 1. renew lock
        if "PEXPIRE" in script:
            if self.strings.get(keys[0]) == args[0]:
                self.expires_at[keys[0]] = self._now() + (int(args[1]) / 1000.0)
                return 1
            return 0

        # 2. watchdog interrupt CAS
        if '"status", "interrupted"' in script:
            meta_k, lock_k, conv_lock_k = keys[0], keys[1], keys[2]
            meta = self.hashes.get(meta_k, {})
            if meta.get("status") != "running":
                return 0
            if lock_k in self.strings:
                return 0
            meta["status"] = "interrupted"
            meta["error"] = args[0]
            meta["finished_at"] = args[1]
            meta["updated_at"] = args[1]
            if self.strings.get(conv_lock_k) == args[2]:
                self._delete_one(conv_lock_k)
            return 1

        # 3. owner finish CAS
        if '"final_result"' in script:
            meta_k, lock_k, conv_lock_k = keys[0], keys[1], keys[2]
            meta = self.hashes.get(meta_k, {})
            if meta.get("status") != "running":
                return 0
            if self.strings.get(lock_k) != args[0]:
                return 0
            meta["status"] = args[1]
            meta["error"] = args[2]
            meta["finished_at"] = args[3]
            meta["updated_at"] = args[3]
            meta["seq"] = args[4]
            meta["last_stream_id"] = args[5]
            meta["partial_content"] = args[6]
            meta["final_result"] = args[7]
            self._delete_one(lock_k)
            if self.strings.get(conv_lock_k) == args[8]:
                self._delete_one(conv_lock_k)
            return 1

        # 4. simple release lock
        if self.strings.get(keys[0]) == args[0]:
            return self._delete_one(keys[0])
        return 0

    async def publish(self, channel: str, message: str) -> int:
        self._check_online()
        queues = list(self._subscribers.get(channel, []))
        for q in queues:
            q.put_nowait({"type": "message", "channel": channel, "data": message})
        return len(queues)

    def pubsub(self):
        parent = self

        class _Sub:
            def __init__(self):
                self._q: asyncio.Queue = asyncio.Queue()
                self._channels: list[str] = []

            async def subscribe(self, channel: str) -> None:
                parent._check_online()
                self._channels.append(channel)
                parent._subscribers.setdefault(channel, []).append(self._q)

            async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float = 0.1):
                try:
                    return await asyncio.wait_for(self._q.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    return None

            async def close(self) -> None:
                for ch in self._channels:
                    subs = parent._subscribers.get(ch, [])
                    if self._q in subs:
                        subs.remove(self._q)
                self._channels.clear()

        return _Sub()


@pytest.fixture
async def dual_cluster():
    """构造共享同一数据库与 FakeSharedRedis 的两个独立实例（agent-1 与 agent-2）。"""
    db = Database.in_memory()
    await db.open()
    writer = PersistenceWriter(db, flush_interval=0.01)
    writer.start()
    redis = FakeSharedRedis()

    store_1 = ConversationStore(db, writer, instance_id="agent-1")
    store_2 = ConversationStore(db, writer, instance_id="agent-2")

    def _make_node(instance_id: str, store: ConversationStore, *, maxlen: int = 200) -> RunReplicator:
        ev = RedisEventLog(redis, maxlen=maxlen, stream_ttl_seconds=3600, terminal_ttl_seconds=600)
        st = RedisRunStateStore(redis, lock_ttl_seconds=0.6, stream_ttl_seconds=3600, terminal_meta_ttl_seconds=600)
        rep = RunReplicator(
            store=store,
            event_log=ev,
            state_store=st,
            instance_id=instance_id,
            flush_interval_ms=10,
            flush_batch_size=16,
            checkpoint_interval_ms=60,
            heartbeat_interval_seconds=0.1,
            lock_renew_interval_seconds=0.15,
            watchdog_interval_seconds=10.0,  # 测试中显式按需触发 watchdog_once 以确保确定性
            heartbeat_timeout_seconds=0.5,
            stream_maxlen=maxlen,
        )
        rep.start()
        return rep

    node_a = _make_node("agent-1", store_1)
    node_b = _make_node("agent-2", store_2)
    try:
        yield db, writer, redis, store_1, store_2, node_a, node_b
    finally:
        await node_a.stop()
        await node_b.stop()
        await writer.stop()
        await db.close()


async def test_local_disconnect_does_not_cancel_generation_and_multi_reader():
    db = Database.in_memory()
    await db.open()
    writer = PersistenceWriter(db, flush_interval=0.01)
    writer.start()
    store = ConversationStore(db, writer, instance_id="local-1")
    rep = RunReplicator(
        store=store,
        event_log=LocalEventLog(maxlen=100),
        state_store=LocalRunStateStore(lock_ttl_seconds=10.0),
        instance_id="local-1",
        flush_interval_ms=10,
        checkpoint_interval_ms=50,
    )
    rep.start()

    try:
        async def _slow_runner(emit, _turn):
            chunks = ["第一段，", "第二段，", "第三段，", "第四段完成。"]
            for ch in chunks:
                emit("text.delta", {"text": ch})
                await asyncio.sleep(0.03)
            return {"answer": "".join(chunks), "status": "completed"}

        st = await rep.start_background_run(
            conversation_id="conv-local",
            user_text="生成四段文字",
            runner=_slow_runner,
            user_id="u1",
        )

        # 读者 1 只读前 2 个事件就主动断开（aclose），验证后台任务不会随之取消
        gen1 = rep.reconnect("conv-local", user_id="u1")
        _ = await gen1.__anext__()  # snapshot
        first_live = await gen1.__anext__()
        await gen1.aclose()

        # 读者 2（带游标）与读者 3（无游标）并发订阅同一运行，互不抢消费位点
        async def _collect(cursor: str | None) -> list:
            out = []
            async for ev in rep.reconnect("conv-local", user_id="u1", last_event_id=cursor, poll_block_ms=50):
                out.append(ev)
            return out

        evs_2, evs_3 = await asyncio.gather(_collect(first_live.event_id), _collect(None))
        assert any(e.event_type == "run.end" for e in evs_2)
        assert any(e.event_type == "run.end" for e in evs_3)

        # 数据库最终完整落盘
        msgs = (await store.list_messages("conv-local"))["messages"]
        asst = [m for m in msgs if m["role"] == "assistant"][0]
        assert asst["finish_reason"] == "stop"
        assert asst["content"] == "第一段，第二段，第三段，第四段完成。"
        final_st = await rep.state_store.get_run(st.run_id)
        assert final_st is not None and final_st.status == "completed"
    finally:
        await rep.stop()
        await writer.stop()
        await db.close()


async def test_cross_instance_reconnect_snapshot_and_valid_cursor_tail(dual_cluster):
    _db, _writer, _redis, store_1, _store_2, node_a, node_b = dual_cluster

    gate = asyncio.Event()

    async def _runner(emit, _turn):
        emit("text.delta", {"text": "Alpha-"})
        emit("text.delta", {"text": "Beta-"})
        await asyncio.sleep(0.09)  # 让 node_a 完成一次 checkpoint 刷新
        await gate.wait()
        emit("text.delta", {"text": "Gamma-"})
        emit("text.delta", {"text": "Delta"})
        return {"answer": "Alpha-Beta-Gamma-Delta", "status": "completed"}

    st = await node_a.start_background_run(
        conversation_id="conv-ab",
        user_text="跨实例流式生成",
        runner=_runner,
        user_id="alice",
    )
    await asyncio.sleep(0.12)

    # 1. 客户端无游标连到实例 B：先收到 snapshot（已含 Alpha-Beta-），释放 gate 后无缝收齐 Gamma-Delta
    async def _release_soon():
        await asyncio.sleep(0.04)
        gate.set()

    asyncio.create_task(_release_soon())

    rebuilt = ""
    modes = []
    seen_event_ids: list[str] = []
    async for ev in node_b.reconnect("conv-ab", user_id="alice", last_event_id=None, poll_block_ms=50):
        if ev.event_id:
            seen_event_ids.append(ev.event_id)
        if ev.event_type == "run.snapshot":
            modes.append((ev.data["replay_mode"], ev.data["cursor_reset"]))
            rebuilt += ev.data["partial_content"]
        elif ev.event_type == "text.delta":
            rebuilt += ev.data["text"]

    assert modes == [("snapshot", False)]
    assert rebuilt == "Alpha-Beta-Gamma-Delta"

    # 2. 用中间有效游标再次向实例 B 重连：开区间续读，不重复回放游标本身
    mid_cursor = seen_event_ids[1]
    tail_events = [
        ev async for ev in node_b.reconnect("conv-ab", user_id="alice", last_event_id=mid_cursor, poll_block_ms=30)
    ]
    assert tail_events[0].event_type == "replay.meta"
    assert tail_events[0].data["replay_mode"] == "tail"
    assert tail_events[0].data["cursor_reset"] is False
    returned_ids = [e.event_id for e in tail_events if e.event_id]
    assert mid_cursor not in returned_ids

    # 3. 跨 run 游标抛 CursorConflictError
    with pytest.raises(CursorConflictError):
        gen = node_b.reconnect("conv-ab", user_id="alice", last_event_id="other_run_999:1700000000000-1")
        await gen.__anext__()

    # 4. 同一会话并发冲突检查：新建运行中再次在实例 B 发起同会话运行抛 ActiveRunExistsError
    hold = asyncio.Event()

    async def _blocking_runner(emit, _turn):
        emit("text.delta", {"text": "running"})
        await hold.wait()
        return {"answer": "running", "status": "completed"}

    _st2 = await node_a.start_background_run(
        conversation_id="conv-ab",
        user_text="第二轮进行中",
        runner=_blocking_runner,
        user_id="alice",
    )
    with pytest.raises(ActiveRunExistsError):
        await node_b.start_background_run(
            conversation_id="conv-ab",
            user_text="并发撞车请求",
            runner=_blocking_runner,
            user_id="alice",
        )
    hold.set()
    await asyncio.sleep(0.08)
    assert len(await store_1.load_history("conv-ab")) == 4


async def test_trimmed_cursor_falls_back_to_snapshot_and_completed_run_never_reruns_llm(dual_cluster):
    db, writer, redis, store_1, store_2, _node_a, _node_b = dual_cluster

    # 构造极小 MAXLEN=4 的双实例复制器，触发旧游标被裁剪
    ev_small_a = RedisEventLog(redis, maxlen=4)
    st_small_a = RedisRunStateStore(redis, lock_ttl_seconds=2.0)
    rep_a = RunReplicator(
        store=store_1,
        event_log=ev_small_a,
        state_store=st_small_a,
        instance_id="agent-1",
        flush_interval_ms=5,
        checkpoint_interval_ms=20,
        stream_maxlen=4,
    )
    ev_small_b = RedisEventLog(redis, maxlen=4)
    st_small_b = RedisRunStateStore(redis, lock_ttl_seconds=2.0)
    rep_b = RunReplicator(
        store=store_2,
        event_log=ev_small_b,
        state_store=st_small_b,
        instance_id="agent-2",
        flush_interval_ms=5,
        checkpoint_interval_ms=20,
        stream_maxlen=4,
    )
    rep_a.start()
    rep_b.start()

    llm_invocations = 0
    pause_end = asyncio.Event()

    try:
        async def _many_chunks_runner(emit, _turn):
            nonlocal llm_invocations
            llm_invocations += 1
            for i in range(10):
                emit("text.delta", {"text": f"[{i}]"})
                await asyncio.sleep(0.01)
            await pause_end.wait()
            emit("text.delta", {"text": "[END]"})
            return {"answer": "".join(f"[{i}]" for i in range(10)) + "[END]", "status": "completed"}

        st = await rep_a.start_background_run(
            conversation_id="conv-trim",
            user_text="大量流式分片裁剪测试",
            runner=_many_chunks_runner,
            user_id="u_trim",
        )
        # 记录一个极早期的游标（随后会被 MAXLEN=4 裁剪掉）
        early_cursor = f"{st.run_id}:1-1"
        await asyncio.sleep(0.18)

        async def _finish_later():
            await asyncio.sleep(0.03)
            pause_end.set()

        asyncio.create_task(_finish_later())

        rebuilt = ""
        first_snap = None
        async for ev in rep_b.reconnect("conv-trim", user_id="u_trim", last_event_id=early_cursor, poll_block_ms=40):
            if ev.event_type == "run.snapshot":
                first_snap = ev.data
                rebuilt += ev.data["partial_content"]
            elif ev.event_type == "text.delta":
                rebuilt += ev.data["text"]

        assert first_snap is not None
        assert first_snap["replay_mode"] == "snapshot"
        assert first_snap["cursor_reset"] is True
        assert rebuilt == "".join(f"[{i}]" for i in range(10)) + "[END]"
        assert llm_invocations == 1

        # 运行已完成：再次无游标重连，甚至清空 Redis 缓存模拟 TTL 过期回退查库，绝不重跑模型
        replay_done = [ev async for ev in rep_b.reconnect("conv-trim", user_id="u_trim", poll_block_ms=20)]
        assert any(e.event_type == "run.end" for e in replay_done)
        assert llm_invocations == 1

        await rep_b.cleanup_conversation("conv-trim", [st.run_id])
        db_fallback = [ev async for ev in rep_b.reconnect("conv-trim", user_id="u_trim", poll_block_ms=20)]
        assert db_fallback[-1].event_type == "run.end"
        assert db_fallback[-1].data["answer"].endswith("[END]")
        assert llm_invocations == 1
    finally:
        await rep_a.stop()
        await rep_b.stop()


async def test_watchdog_ignores_healthy_heartbeat_reclaims_crashed_owner_once_and_isolates_old_owner(
    dual_cluster,
):
    db, _writer, redis, _store_1, _store_2, node_a, node_b = dual_cluster

    hang = asyncio.Event()

    async def _long_task(emit, _turn):
        emit("text.delta", {"text": "半截重要进展..."})
        await hang.wait()
        return {"answer": "不应到达", "status": "completed"}

    st = await node_a.start_background_run(
        conversation_id="conv- crash".replace(" ", ""),
        user_text="长耗时任务崩溃演练",
        runner=_long_task,
        user_id="ops",
    )
    await asyncio.sleep(0.15)

    # 1. 正常心跳期间，看门狗绝不误杀长耗时运行
    assert await node_b.watchdog_once() == 0
    cur_state = await node_b.state_store.get_run(st.run_id)
    assert cur_state is not None and cur_state.status == "running"

    # 2. 模拟实例 A 被强杀（停止维护续期协程，但保留锁 token 用于稍后验证旧 owner 隔离）
    local_handle = node_a._local_runs[st.run_id]
    saved_token = st.lock_token
    if local_handle.maint_task:
        local_handle.maint_task.cancel()
        await asyncio.gather(local_handle.maint_task, return_exceptions=True)

    # 推进时间越过分布式锁 TTL(0.6s) 与心跳超时(0.5s)
    redis.time_offset += 2.0
    # 同步调整 meta.updated_at 为 2 秒前，模拟失联超时
    await redis.hset(
        RedisRunStateStore.meta_key(st.run_id),
        mapping={"updated_at": str(now() - 2.0)},
    )

    # 3. 两个实例同时执行看门狗巡检，Lua CAS 保证全局仅 1 次成功收尾
    r1, r2 = await asyncio.gather(node_a.watchdog_once(), node_b.watchdog_once())
    assert r1 + r2 == 1

    reclaimed_state = await node_b.state_store.get_run(st.run_id)
    assert reclaimed_state is not None
    assert reclaimed_state.status == "interrupted"

    msg_row = await db.fetchone("SELECT finish_reason, content FROM messages WHERE id = %s", (st.assistant_message_id,))
    run_row = await db.fetchone("SELECT status FROM agent_runs WHERE run_id = %s", (st.run_id,))
    assert msg_row["finish_reason"] == "interrupted"
    assert "半截重要进展" in msg_row["content"]
    assert run_row["status"] == "interrupted"

    # 4. 旧 owner 从假死恢复，试图用旧 token 把运行改写成 completed —— 必须被 CAS 与 DB WHERE 保护双双拒绝
    won = await node_a.state_store.compare_and_finish(
        st.run_id,
        owner_instance_id="agent-1",
        lock_token=saved_token,
        status="completed",
        partial_content="旧 owner 脏覆盖",
    )
    assert won is False
    await node_a._finalize_db_if_running(
        local_handle.turn,
        text="旧 owner 脏覆盖",
        finish_reason="stop",
        run_status="completed",
        usage=pytest.importorskip("providers.types").Usage(),
        error=None,
    )
    msg_after = await db.fetchone("SELECT finish_reason, content FROM messages WHERE id = %s", (st.assistant_message_id,))
    run_after = await db.fetchone("SELECT status FROM agent_runs WHERE run_id = %s", (st.run_id,))
    assert msg_after["finish_reason"] == "interrupted"
    assert msg_after["content"] != "旧 owner 脏覆盖"
    assert run_after["status"] == "interrupted"

    local_handle.lost_ownership = True
    if local_handle.task:
        local_handle.task.cancel()
        await asyncio.gather(local_handle.task, return_exceptions=True)


async def test_cross_instance_stop_generation_via_pubsub(dual_cluster):
    db, _writer, _redis, _store_1, _store_2, node_a, node_b = dual_cluster

    never = asyncio.Event()

    async def _infinite_runner(emit, _turn):
        emit("text.delta", {"text": "正在长篇输出..."})
        await never.wait()
        return {"answer": "不会完成", "status": "completed"}

    st = await node_a.start_background_run(
        conversation_id="conv-stop",
        user_text="测试跨实例主动停止",
        runner=_infinite_runner,
        user_id="alice",
    )
    await asyncio.sleep(0.08)

    # 向不持有该协程的实例 B 发起停止请求 -> Pub/Sub 通知实例 A 取消协程并收尾为 cancelled
    stop_resp = await node_b.stop_generation("conv-stop", user_id="alice")
    assert stop_resp["stopped"] is True

    for _ in range(30):
        cur = await node_b.state_store.get_run(st.run_id)
        if cur and cur.is_terminal:
            break
        await asyncio.sleep(0.03)

    final_st = await node_b.state_store.get_run(st.run_id)
    assert final_st is not None and final_st.status == "cancelled"
    run_row = await db.fetchone("SELECT status FROM agent_runs WHERE run_id = %s", (st.run_id,))
    msg_row = await db.fetchone("SELECT finish_reason FROM messages WHERE id = %s", (st.assistant_message_id,))
    assert run_row["status"] == "cancelled"
    assert msg_row["finish_reason"] == "cancel"


async def test_http_endpoints_409_403_503_fail_closed_and_cleanup(tmp_path: Path, monkeypatch):
    sqlite_file = tmp_path / "repl_http.sqlite3"
    db = Database.from_settings(sqlite_path=str(sqlite_file))
    fake_redis = FakeSharedRedis()
    await init_persistence(db=db, redis_client=fake_redis, replay_mode="redis")

    async def _fake_plan(question, session_id=None, history=None):
        from core.metrics import SessionMetrics

        return [], f"流式答复：{question}", pytest.importorskip("providers.types").Usage(input_tokens=5, output_tokens=8), SessionMetrics("s", question)

    monkeypatch.setattr("coordinator.agent.make_plan", _fake_plan)

    try:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            # 1. 发起流式问答（走解耦后台运行 + Redis Stream）
            r = await client.get(
                "/ask/stream",
                params={"question": "测试 HTTP 续播与鉴权", "session_id": "conv-http", "user_id": "alice"},
            )
            assert r.status_code == 200
            run_id = r.headers.get("X-Run-Id")
            assert run_id
            assert "流式答复：测试 HTTP 续播与鉴权" in r.text
            assert any(k.startswith(f"polycoder:run:{run_id}:") for k in fake_redis.all_keys())

            # 2. generation 状态查询与非归属用户 403 拦截
            gen_ok = await client.get("/conversations/conv-http/generation", headers={"X-User-Id": "alice"})
            assert gen_ok.status_code == 200
            assert gen_ok.json()["run_id"] == run_id

            gen_403 = await client.get("/conversations/conv-http/generation", headers={"X-User-Id": "mallory"})
            assert gen_403.status_code == 403

            rec_403 = await client.get("/conversations/conv-http/reconnect", headers={"X-User-Id": "mallory"})
            assert rec_403.status_code == 403

            stop_403 = await client.delete("/conversations/conv-http/generation", headers={"X-User-Id": "mallory"})
            assert stop_403.status_code == 403

            # 3. 跨 run 游标通过 HTTP Last-Event-ID 请求头返回真实 409 状态码
            rec_409 = await client.get(
                "/conversations/conv-http/reconnect",
                headers={"X-User-Id": "alice", "Last-Event-ID": "wrong_run_id:1700000000000-1"},
            )
            assert rec_409.status_code == 409

            # 4. 正常重连返回 SSE 快照与 run.end
            rec_200 = await client.get("/conversations/conv-http/reconnect", headers={"X-User-Id": "alice"})
            assert rec_200.status_code == 200
            assert "event: run.end" in rec_200.text

            # 5. Redis 故障时：redis 模式发起新流式运行严格 fail-closed 返回 503，而历史只读接口依然 200 可用
            fake_redis.offline = True
            fail_closed = await client.get(
                "/ask/stream",
                params={"question": "Redis 挂了不能双写冲突", "session_id": "conv-http", "user_id": "alice"},
            )
            assert fail_closed.status_code == 503

            hist_still_ok = await client.get("/conversations/conv-http/messages", headers={"X-User-Id": "alice"})
            assert hist_still_ok.status_code == 200
            assert len(hist_still_ok.json()["messages"]) == 2

            # 6. 恢复 Redis 后删除会话：同步清空关联 Redis Stream / Checkpoint / Meta / Lock 键
            fake_redis.offline = False
            del_resp = await client.delete("/conversations/conv-http", headers={"X-User-Id": "alice"})
            assert del_resp.status_code == 200
            leftover = [k for k in fake_redis.all_keys() if run_id in k or "conv-http" in k]
            assert leftover == []
    finally:
        await close_persistence()


async def test_transient_event_log_failure_retries_without_dropping_sequence(dual_cluster):
    _db, _writer, redis, _store_1, _store_2, node_a, node_b = dual_cluster

    orig_xadd = redis.xadd
    flaky_calls = 0

    async def _flaky_xadd(*args, **kwargs):
        nonlocal flaky_calls
        flaky_calls += 1
        # 第 2 次写入模拟一次瞬时网络抖动，验证待写队列确认写入后才出队并按退避重试成功
        if flaky_calls == 2:
            raise ConnectionError("transient redis jitter")
        return await orig_xadd(*args, **kwargs)

    redis.xadd = _flaky_xadd  # type: ignore[method-assign]

    async def _runner(emit, _turn):
        for part in ("一", "二", "三"):
            emit("text.delta", {"text": part})
            await asyncio.sleep(0.01)
        return {"answer": "一二三", "status": "completed"}

    await node_a.start_background_run(
        conversation_id="conv-flaky",
        user_text="瞬时抖动不丢事件",
        runner=_runner,
        user_id="u1",
    )

    rebuilt = ""
    async for ev in node_b.reconnect("conv-flaky", user_id="u1", last_event_id=None, poll_block_ms=40):
        if ev.event_type == "run.snapshot":
            rebuilt += ev.data["partial_content"]
        elif ev.event_type == "text.delta":
            rebuilt += ev.data["text"]

    assert rebuilt == "一二三"
    assert flaky_calls >= 4
