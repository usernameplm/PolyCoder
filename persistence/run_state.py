# persistence/run_state.py
"""
共享运行态、分布式 owner 锁、会话防重入锁与跨实例停止通知（20.19.2–20.19.6）。

Redis Key 设计：
  polycoder:conv:{<conv_id>}:lock       会话级活跃运行判重锁
  polycoder:run:{<run_id>}:meta         运行共享元数据（Hash）
  polycoder:run:{<run_id>}:lock         运行 owner 锁（String: "<instance_id>:<token>"，PX TTL）
  polycoder:run:{<run_id>}:stop         主动停止标记（String，配合 Pub/Sub 双保险）
  polycoder:instance:{<id>}:runs        该实例持有的活跃运行集合（Set）
  polycoder:runs:active                 全局活跃运行集合（Set，供任意实例看门狗巡检遗留孤儿）
  polycoder:conv:{<conv_id>}:latest     会话最近一次 run_id 指针
  polycoder:run:stop                    Pub/Sub 跨实例停止广播频道
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import Any

from .utils import now

STOP_CHANNEL = "polycoder:run:stop"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})


class LockServiceUnavailableError(RuntimeError):
    """redis 模式下锁服务不可用，执行 fail-closed 拒绝多实例冲突启动（HTTP 503）。"""


class ActiveRunExistsError(RuntimeError):
    """同一会话已有活跃运行（HTTP 409）。"""

    def __init__(self, conversation_id: str, run_id: str):
        super().__init__(f"会话 {conversation_id} 当前已有进行中的运行 {run_id}")
        self.conversation_id = conversation_id
        self.run_id = run_id


@dataclass
class RunState:
    run_id: str
    conversation_id: str
    user_id: str
    user_message_id: int
    assistant_message_id: int
    owner_instance_id: str
    status: str = "running"          # running | completed | failed | cancelled | interrupted
    error: str = ""
    seq: int = 0
    started_at: float = 0.0
    updated_at: float = 0.0
    finished_at: float = 0.0
    last_stream_id: str = "0-0"
    last_checkpoint_id: str = "0-0"
    last_checkpoint_at: float = 0.0
    partial_content: str = ""
    snapshot_version: int = 0
    trace_id: str = ""
    plan_version: int = 0
    lock_token: str = ""
    final_result: dict[str, Any] | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def to_hash(self) -> dict[str, str]:
        return {
            "run_id": self.run_id,
            "conversation_id": self.conversation_id,
            "user_id": self.user_id,
            "user_message_id": str(self.user_message_id),
            "assistant_message_id": str(self.assistant_message_id),
            "owner_instance_id": self.owner_instance_id,
            "status": self.status,
            "error": self.error,
            "seq": str(self.seq),
            "started_at": str(self.started_at),
            "updated_at": str(self.updated_at),
            "finished_at": str(self.finished_at),
            "last_stream_id": self.last_stream_id,
            "last_checkpoint_id": self.last_checkpoint_id,
            "last_checkpoint_at": str(self.last_checkpoint_at),
            "partial_content": self.partial_content,
            "snapshot_version": str(self.snapshot_version),
            "trace_id": self.trace_id,
            "plan_version": str(self.plan_version),
            "lock_token": self.lock_token,
            "final_result": json.dumps(self.final_result, ensure_ascii=False, default=str)
            if self.final_result is not None
            else "",
        }

    @classmethod
    def from_hash(cls, raw: dict[Any, Any]) -> "RunState":
        def _s(k: str, default: str = "") -> str:
            v = raw.get(k)
            if v is None:
                v = raw.get(k.encode())
            if v is None:
                return default
            return v.decode() if isinstance(v, bytes) else str(v)

        fr_raw = _s("final_result", "")
        final_result = None
        if fr_raw:
            try:
                final_result = json.loads(fr_raw)
            except (TypeError, ValueError):
                final_result = None

        return cls(
            run_id=_s("run_id"),
            conversation_id=_s("conversation_id"),
            user_id=_s("user_id"),
            user_message_id=int(_s("user_message_id", "0") or 0),
            assistant_message_id=int(_s("assistant_message_id", "0") or 0),
            owner_instance_id=_s("owner_instance_id"),
            status=_s("status", "running"),
            error=_s("error"),
            seq=int(_s("seq", "0") or 0),
            started_at=float(_s("started_at", "0") or 0.0),
            updated_at=float(_s("updated_at", "0") or 0.0),
            finished_at=float(_s("finished_at", "0") or 0.0),
            last_stream_id=_s("last_stream_id", "0-0"),
            last_checkpoint_id=_s("last_checkpoint_id", "0-0"),
            last_checkpoint_at=float(_s("last_checkpoint_at", "0") or 0.0),
            partial_content=_s("partial_content"),
            snapshot_version=int(_s("snapshot_version", "0") or 0),
            trace_id=_s("trace_id"),
            plan_version=int(_s("plan_version", "0") or 0),
            lock_token=_s("lock_token"),
            final_result=final_result,
        )


# Lua 脚本：仅当锁值匹配当前 owner token 时续期
_LUA_RENEW_LOCK = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("PEXPIRE", KEYS[1], ARGV[2])
else
    return 0
end
"""

# Lua 脚本：仅当锁值匹配当前 owner token 时释放锁
_LUA_RELEASE_LOCK = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""

# Lua 脚本：owner 原子收尾 CAS（校验 meta.status == 'running' 且 owner 锁仍由自己持有）
_LUA_OWNER_FINISH = """
local status = redis.call("HGET", KEYS[1], "status")
if status ~= "running" then
    return 0
end
local cur_lock = redis.call("GET", KEYS[2])
if cur_lock ~= ARGV[1] then
    return 0
end
redis.call("HSET", KEYS[1],
    "status", ARGV[2],
    "error", ARGV[3],
    "finished_at", ARGV[4],
    "updated_at", ARGV[4],
    "seq", ARGV[5],
    "last_stream_id", ARGV[6],
    "partial_content", ARGV[7],
    "final_result", ARGV[8]
)
redis.call("DEL", KEYS[2])
if redis.call("GET", KEYS[3]) == ARGV[9] then
    redis.call("DEL", KEYS[3])
end
return 1
"""

# Lua 脚本：看门狗原子接管孤儿运行 CAS（要求 meta.status == 'running' 且 owner 锁已过期不存在）
_LUA_WATCHDOG_INTERRUPT = """
local status = redis.call("HGET", KEYS[1], "status")
if status ~= "running" then
    return 0
end
if redis.call("EXISTS", KEYS[2]) == 1 then
    return 0
end
redis.call("HSET", KEYS[1],
    "status", "interrupted",
    "error", ARGV[1],
    "finished_at", ARGV[2],
    "updated_at", ARGV[2]
)
if redis.call("GET", KEYS[3]) == ARGV[3] then
    redis.call("DEL", KEYS[3])
end
return 1
"""


class LocalRunStateStore:
    """单进程内存运行态与锁存储（local 模式）。"""

    def __init__(self, *, lock_ttl_seconds: float = 30.0):
        self.lock_ttl_seconds = lock_ttl_seconds
        self._runs: dict[str, RunState] = {}
        self._locks: dict[str, tuple[str, float]] = {}  # run_id -> (lock_val, expires_at)
        self._conv_active: dict[str, str] = {}          # conv_id -> active run_id
        self._conv_latest: dict[str, str] = {}          # conv_id -> latest run_id
        self._stop_flags: set[str] = set()
        self._stop_callbacks: list = []
        self._mu = asyncio.Lock()

    def _lock_alive(self, run_id: str, ts: float | None = None) -> tuple[bool, str]:
        entry = self._locks.get(run_id)
        if entry is None:
            return False, ""
        val, exp = entry
        if (ts or now()) >= exp:
            self._locks.pop(run_id, None)
            return False, ""
        return True, val

    async def acquire_and_create(self, state: RunState) -> RunState:
        async with self._mu:
            ts = now()
            existing_rid = self._conv_active.get(state.conversation_id)
            if existing_rid:
                existing = self._runs.get(existing_rid)
                alive, _ = self._lock_alive(existing_rid, ts)
                if existing and not existing.is_terminal and alive:
                    raise ActiveRunExistsError(state.conversation_id, existing_rid)
                self._conv_active.pop(state.conversation_id, None)

            token = state.lock_token or uuid.uuid4().hex
            lock_val = f"{state.owner_instance_id}:{token}"
            state.lock_token = token
            state.started_at = state.started_at or ts
            state.updated_at = ts
            self._runs[state.run_id] = state
            self._locks[state.run_id] = (lock_val, ts + self.lock_ttl_seconds)
            self._conv_active[state.conversation_id] = state.run_id
            self._conv_latest[state.conversation_id] = state.run_id
            return state

    async def get_run(self, run_id: str) -> RunState | None:
        st = self._runs.get(run_id)
        return RunState.from_hash(st.to_hash()) if st else None

    async def get_conversation_run(self, conversation_id: str) -> RunState | None:
        rid = self._conv_active.get(conversation_id) or self._conv_latest.get(conversation_id)
        if not rid:
            return None
        return await self.get_run(rid)

    async def renew_and_heartbeat(
        self,
        run_id: str,
        *,
        owner_instance_id: str,
        lock_token: str,
        seq: int | None = None,
        last_stream_id: str | None = None,
        partial_content: str | None = None,
        snapshot_version: int | None = None,
        last_checkpoint_id: str | None = None,
    ) -> bool:
        async with self._mu:
            ts = now()
            st = self._runs.get(run_id)
            if st is None or st.status != "running":
                return False
            alive, cur_val = self._lock_alive(run_id, ts)
            expected = f"{owner_instance_id}:{lock_token}"
            if not alive or cur_val != expected:
                return False
            self._locks[run_id] = (expected, ts + self.lock_ttl_seconds)
            st.updated_at = ts
            if seq is not None:
                st.seq = seq
            if last_stream_id is not None:
                st.last_stream_id = last_stream_id
            if partial_content is not None:
                st.partial_content = partial_content
            if snapshot_version is not None:
                st.snapshot_version = snapshot_version
            if last_checkpoint_id is not None:
                st.last_checkpoint_id = last_checkpoint_id
                st.last_checkpoint_at = ts
            if self._conv_active.get(st.conversation_id) == run_id:
                pass
            return True

    async def compare_and_finish(
        self,
        run_id: str,
        *,
        owner_instance_id: str,
        lock_token: str,
        status: str,
        error: str = "",
        seq: int = 0,
        last_stream_id: str = "0-0",
        partial_content: str = "",
        final_result: dict[str, Any] | None = None,
    ) -> bool:
        async with self._mu:
            ts = now()
            st = self._runs.get(run_id)
            if st is None or st.status != "running":
                return False
            alive, cur_val = self._lock_alive(run_id, ts)
            expected = f"{owner_instance_id}:{lock_token}"
            if not alive or cur_val != expected:
                return False
            st.status = status
            st.error = error
            st.finished_at = ts
            st.updated_at = ts
            st.seq = max(st.seq, seq)
            if last_stream_id != "0-0":
                st.last_stream_id = last_stream_id
            st.partial_content = partial_content
            st.final_result = final_result
            self._locks.pop(run_id, None)
            if self._conv_active.get(st.conversation_id) == run_id:
                self._conv_active.pop(st.conversation_id, None)
            self._stop_flags.discard(run_id)
            return True

    async def list_active_run_ids(self) -> list[str]:
        async with self._mu:
            return [rid for rid, st in self._runs.items() if st.status == "running"]

    async def is_lock_held(self, run_id: str) -> bool:
        async with self._mu:
            alive, _ = self._lock_alive(run_id)
            return alive

    async def claim_zombie_for_interrupt(self, run_id: str, *, reason: str) -> RunState | None:
        async with self._mu:
            ts = now()
            st = self._runs.get(run_id)
            if st is None or st.status != "running":
                return None
            alive, _ = self._lock_alive(run_id, ts)
            if alive:
                return None
            st.status = "interrupted"
            st.error = reason
            st.finished_at = ts
            st.updated_at = ts
            if self._conv_active.get(st.conversation_id) == run_id:
                self._conv_active.pop(st.conversation_id, None)
            return RunState.from_hash(st.to_hash())

    async def request_stop(self, run_id: str, *, requested_by: str = "") -> bool:
        st = await self.get_run(run_id)
        if st is None or st.is_terminal:
            return False
        self._stop_flags.add(run_id)
        for cb in list(self._stop_callbacks):
            res = cb(run_id)
            if asyncio.iscoroutine(res):
                await res
        return True

    async def is_stop_requested(self, run_id: str) -> bool:
        return run_id in self._stop_flags

    def register_stop_listener(self, callback) -> None:
        self._stop_callbacks.append(callback)

    async def delete_conversation_keys(self, conversation_id: str, run_ids: list[str]) -> None:
        async with self._mu:
            active_rid = self._conv_active.pop(conversation_id, None)
            latest_rid = self._conv_latest.pop(conversation_id, None)
            all_ids = set(run_ids)
            if active_rid:
                all_ids.add(active_rid)
            if latest_rid:
                all_ids.add(latest_rid)
            for rid in all_ids:
                self._runs.pop(rid, None)
                self._locks.pop(rid, None)
                self._stop_flags.discard(rid)


class RedisRunStateStore:
    """
    跨实例 Redis 运行态与分布式锁存储（redis 模式）。
    当锁服务连接失败时严格抛出 LockServiceUnavailableError（fail-closed）。
    """

    def __init__(
        self,
        redis_client,
        *,
        lock_ttl_seconds: float = 30.0,
        stream_ttl_seconds: int = 3600,
        terminal_meta_ttl_seconds: int = 600,
    ):
        self.redis = redis_client
        self.lock_ttl_seconds = lock_ttl_seconds
        self.lock_ttl_ms = max(100, int(lock_ttl_seconds * 1000))
        self.stream_ttl_seconds = stream_ttl_seconds
        self.terminal_meta_ttl_seconds = terminal_meta_ttl_seconds

    @staticmethod
    def meta_key(run_id: str) -> str:
        return f"polycoder:run:{run_id}:meta"

    @staticmethod
    def lock_key(run_id: str) -> str:
        return f"polycoder:run:{run_id}:lock"

    @staticmethod
    def stop_key(run_id: str) -> str:
        return f"polycoder:run:{run_id}:stop"

    @staticmethod
    def conv_lock_key(conv_id: str) -> str:
        return f"polycoder:conv:{conv_id}:lock"

    @staticmethod
    def conv_latest_key(conv_id: str) -> str:
        return f"polycoder:conv:{conv_id}:latest"

    @staticmethod
    def instance_set_key(instance_id: str) -> str:
        return f"polycoder:instance:{instance_id}:runs"

    @staticmethod
    def active_set_key() -> str:
        return "polycoder:runs:active"

    @staticmethod
    def _decode(val: Any) -> str:
        if val is None:
            return ""
        return val.decode() if isinstance(val, bytes) else str(val)

    async def acquire_and_create(self, state: RunState) -> RunState:
        ts = now()
        token = state.lock_token or uuid.uuid4().hex
        state.lock_token = token
        state.started_at = state.started_at or ts
        state.updated_at = ts
        lock_val = f"{state.owner_instance_id}:{token}"
        conv_lock = self.conv_lock_key(state.conversation_id)

        try:
            got_conv = await self.redis.set(
                conv_lock,
                state.run_id,
                nx=True,
                px=max(self.lock_ttl_ms * 4, self.stream_ttl_seconds * 1000),
            )
            if not got_conv:
                cur_rid = self._decode(await self.redis.get(conv_lock))
                if cur_rid:
                    existing = await self.get_run(cur_rid)
                    lock_exists = await self.redis.exists(self.lock_key(cur_rid))
                    if existing and not existing.is_terminal and lock_exists:
                        raise ActiveRunExistsError(state.conversation_id, cur_rid)
                # 旧会话锁对应的 run 已终态或 owner 锁已过期，安全抢占更新
                await self.redis.set(
                    conv_lock,
                    state.run_id,
                    px=max(self.lock_ttl_ms * 4, self.stream_ttl_seconds * 1000),
                )

            got_run = await self.redis.set(
                self.lock_key(state.run_id),
                lock_val,
                nx=True,
                px=self.lock_ttl_ms,
            )
            if not got_run:
                raise ActiveRunExistsError(state.conversation_id, state.run_id)

            meta_k = self.meta_key(state.run_id)
            await self.redis.hset(meta_k, mapping=state.to_hash())
            await self.redis.expire(meta_k, self.stream_ttl_seconds)
            await self.redis.set(
                self.conv_latest_key(state.conversation_id),
                state.run_id,
                ex=self.stream_ttl_seconds,
            )
            await self.redis.sadd(self.instance_set_key(state.owner_instance_id), state.run_id)
            await self.redis.sadd(self.active_set_key(), state.run_id)
            return state
        except ActiveRunExistsError:
            raise
        except Exception as exc:
            raise LockServiceUnavailableError(f"Redis 分布式运行锁不可用: {exc}") from exc

    async def get_run(self, run_id: str) -> RunState | None:
        raw = await self.redis.hgetall(self.meta_key(run_id))
        if not raw:
            return None
        return RunState.from_hash(raw)

    async def get_conversation_run(self, conversation_id: str) -> RunState | None:
        rid = self._decode(await self.redis.get(self.conv_lock_key(conversation_id)))
        if not rid:
            rid = self._decode(await self.redis.get(self.conv_latest_key(conversation_id)))
        if not rid:
            return None
        return await self.get_run(rid)

    async def renew_and_heartbeat(
        self,
        run_id: str,
        *,
        owner_instance_id: str,
        lock_token: str,
        seq: int | None = None,
        last_stream_id: str | None = None,
        partial_content: str | None = None,
        snapshot_version: int | None = None,
        last_checkpoint_id: str | None = None,
    ) -> bool:
        expected = f"{owner_instance_id}:{lock_token}"
        renewed = await self.redis.eval(
            _LUA_RENEW_LOCK,
            1,
            self.lock_key(run_id),
            expected,
            str(self.lock_ttl_ms),
        )
        if int(renewed or 0) != 1:
            return False

        cur_status = self._decode(await self.redis.hget(self.meta_key(run_id), "status"))
        if cur_status != "running":
            return False

        ts = now()
        updates: dict[str, str] = {"updated_at": str(ts)}
        if seq is not None:
            updates["seq"] = str(seq)
        if last_stream_id is not None:
            updates["last_stream_id"] = last_stream_id
        if partial_content is not None:
            updates["partial_content"] = partial_content
        if snapshot_version is not None:
            updates["snapshot_version"] = str(snapshot_version)
        if last_checkpoint_id is not None:
            updates["last_checkpoint_id"] = last_checkpoint_id
            updates["last_checkpoint_at"] = str(ts)

        await self.redis.hset(self.meta_key(run_id), mapping=updates)
        await self.redis.expire(self.meta_key(run_id), self.stream_ttl_seconds)
        return True

    async def compare_and_finish(
        self,
        run_id: str,
        *,
        owner_instance_id: str,
        lock_token: str,
        status: str,
        error: str = "",
        seq: int = 0,
        last_stream_id: str = "0-0",
        partial_content: str = "",
        final_result: dict[str, Any] | None = None,
    ) -> bool:
        st = await self.get_run(run_id)
        if st is None:
            return False
        expected = f"{owner_instance_id}:{lock_token}"
        ts = str(now())
        fr_json = (
            json.dumps(final_result, ensure_ascii=False, default=str)
            if final_result is not None
            else ""
        )
        ok = await self.redis.eval(
            _LUA_OWNER_FINISH,
            3,
            self.meta_key(run_id),
            self.lock_key(run_id),
            self.conv_lock_key(st.conversation_id),
            expected,
            status,
            error,
            ts,
            str(max(st.seq, seq)),
            last_stream_id if last_stream_id != "0-0" else st.last_stream_id,
            partial_content,
            fr_json,
            run_id,
        )
        if int(ok or 0) != 1:
            return False

        await self.redis.srem(self.instance_set_key(owner_instance_id), run_id)
        await self.redis.srem(self.active_set_key(), run_id)
        await self.redis.delete(self.stop_key(run_id))
        await self.redis.expire(self.meta_key(run_id), self.terminal_meta_ttl_seconds)
        await self.redis.expire(self.conv_latest_key(st.conversation_id), self.terminal_meta_ttl_seconds)
        return True

    async def list_active_run_ids(self) -> list[str]:
        raw = await self.redis.smembers(self.active_set_key())
        return [self._decode(x) for x in raw if x]

    async def is_lock_held(self, run_id: str) -> bool:
        return bool(await self.redis.exists(self.lock_key(run_id)))

    async def claim_zombie_for_interrupt(self, run_id: str, *, reason: str) -> RunState | None:
        st = await self.get_run(run_id)
        if st is None or st.status != "running":
            await self.redis.srem(self.active_set_key(), run_id)
            return None
        ts = str(now())
        ok = await self.redis.eval(
            _LUA_WATCHDOG_INTERRUPT,
            3,
            self.meta_key(run_id),
            self.lock_key(run_id),
            self.conv_lock_key(st.conversation_id),
            reason,
            ts,
            run_id,
        )
        if int(ok or 0) != 1:
            return None
        await self.redis.srem(self.instance_set_key(st.owner_instance_id), run_id)
        await self.redis.srem(self.active_set_key(), run_id)
        await self.redis.delete(self.stop_key(run_id))
        await self.redis.expire(self.meta_key(run_id), self.terminal_meta_ttl_seconds)
        return await self.get_run(run_id)

    async def request_stop(self, run_id: str, *, requested_by: str = "") -> bool:
        st = await self.get_run(run_id)
        if st is None or st.is_terminal:
            return False
        await self.redis.set(self.stop_key(run_id), requested_by or "stop", ex=300)
        msg = json.dumps({"run_id": run_id, "requested_by": requested_by, "ts": now()})
        await self.redis.publish(STOP_CHANNEL, msg)
        return True

    async def is_stop_requested(self, run_id: str) -> bool:
        return bool(await self.redis.exists(self.stop_key(run_id)))

    async def delete_conversation_keys(self, conversation_id: str, run_ids: list[str]) -> None:
        conv_lock = self.conv_lock_key(conversation_id)
        conv_latest = self.conv_latest_key(conversation_id)
        active_rid = self._decode(await self.redis.get(conv_lock))
        latest_rid = self._decode(await self.redis.get(conv_latest))
        all_ids = set(run_ids)
        if active_rid:
            all_ids.add(active_rid)
        if latest_rid:
            all_ids.add(latest_rid)
        keys_to_del = [conv_lock, conv_latest]
        for rid in all_ids:
            st = await self.get_run(rid)
            if st and st.owner_instance_id:
                await self.redis.srem(self.instance_set_key(st.owner_instance_id), rid)
            await self.redis.srem(self.active_set_key(), rid)
            keys_to_del.extend([self.meta_key(rid), self.lock_key(rid), self.stop_key(rid)])
        if keys_to_del:
            await self.redis.delete(*keys_to_del)
