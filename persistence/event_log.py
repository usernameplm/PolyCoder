# persistence/event_log.py
"""
运行事件流日志（20.19.2–20.19.4）：
  - LocalEventLog：单进程多读者事件缓冲，支持 MAXLEN 裁剪、快照与开区间游标续读；
  - RedisEventLog：基于 Redis Stream（XADD MAXLEN ~ / XRANGE / XREAD，不使用 consumer group），
    支持跨实例多客户端同时回放与实时追流。
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from .utils import clip, now, redact


class CursorConflictError(ValueError):
    """游标格式非法或属于另一个 run_id（对应 HTTP 409）。"""


@dataclass(frozen=True)
class StreamRecord:
    stream_id: str          # Redis Stream 风格 ID，例如 "1700000000000-0"
    event_id: str           # 对外 SSE id: "<run_id>:<stream_id>"
    run_id: str
    seq: int
    kind: str               # "event" | "checkpoint" | "end"
    event_type: str         # 例如 "text.delta" | "step.started" | "run.snapshot" | "run.end"
    payload: dict[str, Any]
    ts: float


@dataclass(frozen=True)
class CheckpointSnapshot:
    run_id: str
    conversation_id: str
    last_stream_id: str
    partial_content: str
    status: str
    snapshot_version: int
    steps_summary: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "conversation_id": self.conversation_id,
            "last_stream_id": self.last_stream_id,
            "partial_content": self.partial_content,
            "status": self.status,
            "snapshot_version": self.snapshot_version,
            "steps_summary": self.steps_summary,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CheckpointSnapshot":
        return cls(
            run_id=str(data.get("run_id", "")),
            conversation_id=str(data.get("conversation_id", "")),
            last_stream_id=str(data.get("last_stream_id", "0-0")),
            partial_content=str(data.get("partial_content", "")),
            status=str(data.get("status", "running")),
            snapshot_version=int(data.get("snapshot_version", 0)),
            steps_summary=list(data.get("steps_summary") or []),
            updated_at=float(data.get("updated_at", 0.0)),
        )


@dataclass(frozen=True)
class CursorReadResult:
    records: list[StreamRecord]
    cursor_expired: bool = False  # 游标已被 MAXLEN 裁剪或 Stream TTL 过期


def format_event_id(run_id: str, stream_id: str) -> str:
    return f"{run_id}:{stream_id}"


def parse_stream_tuple(stream_id: str) -> tuple[int, int]:
    parts = stream_id.split("-", 1)
    if len(parts) != 2:
        raise CursorConflictError(f"非法流游标格式: {stream_id}")
    try:
        ms = int(parts[0])
        sub = int(parts[1])
    except ValueError as exc:
        raise CursorConflictError(f"非法流游标数值: {stream_id}") from exc
    if ms < 0 or sub < 0:
        raise CursorConflictError(f"流游标不能为负数: {stream_id}")
    return ms, sub


def parse_cursor_for_run(cursor: str, expected_run_id: str) -> str:
    """解析 Last-Event-ID / after 游标并校验归属 run_id，跨 run 或格式损坏抛 CursorConflictError。"""
    raw = cursor.strip()
    if not raw:
        raise CursorConflictError("空游标")
    if ":" in raw:
        prefix_run_id, stream_id = raw.split(":", 1)
        if prefix_run_id != expected_run_id:
            raise CursorConflictError(
                f"游标归属 run_id={prefix_run_id} 与目标 run_id={expected_run_id} 不一致"
            )
    else:
        stream_id = raw
    parse_stream_tuple(stream_id)
    return stream_id


def sanitize_payload(payload: dict[str, Any], max_chars: int = 20_000) -> dict[str, Any]:
    """统一复用第 20.6 节脱敏与截断规则，避免敏感参数写进 Redis Stream。"""
    redacted = redact(payload)
    out: dict[str, Any] = {}
    for k, v in redacted.items():
        if isinstance(v, str):
            out[k] = clip(v, max_chars)[0]
        else:
            out[k] = v
    return out


class LocalEventLog:
    """进程内多读者事件流（开发与单实例模式）。"""

    def __init__(self, *, maxlen: int = 2000, max_field_chars: int = 20_000):
        self.maxlen = max(1, maxlen)
        self.max_field_chars = max_field_chars
        self._streams: dict[str, list[StreamRecord]] = {}
        self._trimmed: set[str] = set()
        self._closed: set[str] = set()
        self._checkpoints: dict[str, CheckpointSnapshot] = {}
        self._counters: dict[str, int] = {}
        self._cond = asyncio.Condition()

    def _next_stream_id(self, run_id: str) -> str:
        ms = int(now() * 1000)
        idx = self._counters.get(run_id, 0) + 1
        self._counters[run_id] = idx
        return f"{ms}-{idx}"

    async def append(
        self,
        run_id: str,
        *,
        seq: int,
        kind: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> StreamRecord:
        clean = sanitize_payload(payload, self.max_field_chars)
        async with self._cond:
            stream_id = self._next_stream_id(run_id)
            rec = StreamRecord(
                stream_id=stream_id,
                event_id=format_event_id(run_id, stream_id),
                run_id=run_id,
                seq=seq,
                kind=kind,
                event_type=event_type,
                payload=clean,
                ts=now(),
            )
            buf = self._streams.setdefault(run_id, [])
            buf.append(rec)
            if len(buf) > self.maxlen:
                del buf[: len(buf) - self.maxlen]
                self._trimmed.add(run_id)
            if kind == "end":
                self._closed.add(run_id)
            self._cond.notify_all()
            return rec

    async def write_checkpoint(self, snapshot: CheckpointSnapshot) -> CheckpointSnapshot:
        clean_partial = clip(snapshot.partial_content, self.max_field_chars * 4)[0]
        stored = CheckpointSnapshot(
            run_id=snapshot.run_id,
            conversation_id=snapshot.conversation_id,
            last_stream_id=snapshot.last_stream_id,
            partial_content=clean_partial,
            status=snapshot.status,
            snapshot_version=snapshot.snapshot_version,
            steps_summary=redact(snapshot.steps_summary),
            updated_at=snapshot.updated_at or now(),
        )
        async with self._cond:
            self._checkpoints[snapshot.run_id] = stored
            self._cond.notify_all()
        return stored

    async def latest_checkpoint(self, run_id: str) -> CheckpointSnapshot | None:
        return self._checkpoints.get(run_id)

    async def read_after(
        self,
        run_id: str,
        after_stream_id: str = "0-0",
        *,
        block_ms: int = 0,
        require_cursor_present: bool = False,
    ) -> CursorReadResult:
        target_tuple = parse_stream_tuple(after_stream_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (block_ms / 1000.0) if block_ms > 0 else 0.0

        async with self._cond:
            while True:
                buf = self._streams.get(run_id)
                if not buf:
                    if require_cursor_present and after_stream_id != "0-0":
                        return CursorReadResult(records=[], cursor_expired=True)
                else:
                    first_tuple = parse_stream_tuple(buf[0].stream_id)
                    if require_cursor_present and after_stream_id != "0-0":
                        has_exact = any(r.stream_id == after_stream_id for r in buf)
                        if not has_exact and (target_tuple < first_tuple or run_id in self._trimmed):
                            if target_tuple < first_tuple:
                                return CursorReadResult(records=[], cursor_expired=True)
                            if not has_exact:
                                return CursorReadResult(records=[], cursor_expired=True)

                    matched = [
                        r for r in buf if parse_stream_tuple(r.stream_id) > target_tuple
                    ]
                    if matched or block_ms <= 0 or run_id in self._closed:
                        return CursorReadResult(records=matched, cursor_expired=False)

                if block_ms <= 0 or run_id in self._closed:
                    return CursorReadResult(records=[], cursor_expired=False)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return CursorReadResult(records=[], cursor_expired=False)
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    return CursorReadResult(records=[], cursor_expired=False)

    async def close_run(self, run_id: str, *, payload: dict[str, Any], seq: int) -> StreamRecord:
        return await self.append(run_id, seq=seq, kind="end", event_type="run.end", payload=payload)

    async def delete_run(self, run_id: str) -> None:
        async with self._cond:
            self._streams.pop(run_id, None)
            self._checkpoints.pop(run_id, None)
            self._trimmed.discard(run_id)
            self._closed.discard(run_id)
            self._counters.pop(run_id, None)
            self._cond.notify_all()


class RedisEventLog:
    """
    Redis Stream 多读者事件流：
      - Stream key:      polycoder:run:{<run_id>}:events
      - Checkpoint key:  polycoder:run:{<run_id>}:checkpoint
    直接用 XRANGE / XREAD 按游标只读重放，不使用 consumer group，支持多标签页与跨实例同时回放。
    """

    def __init__(
        self,
        redis_client,
        *,
        maxlen: int = 2000,
        stream_ttl_seconds: int = 3600,
        terminal_ttl_seconds: int = 600,
        max_field_chars: int = 20_000,
    ):
        self.redis = redis_client
        self.maxlen = max(1, maxlen)
        self.stream_ttl_seconds = stream_ttl_seconds
        self.terminal_ttl_seconds = terminal_ttl_seconds
        self.max_field_chars = max_field_chars

    @staticmethod
    def stream_key(run_id: str) -> str:
        return f"polycoder:run:{run_id}:events"

    @staticmethod
    def checkpoint_key(run_id: str) -> str:
        return f"polycoder:run:{run_id}:checkpoint"

    @staticmethod
    def _decode_record(run_id: str, raw_id: Any, fields: dict[Any, Any]) -> StreamRecord:
        stream_id = raw_id.decode() if isinstance(raw_id, bytes) else str(raw_id)

        def _get(k: str, default: str = "") -> str:
            val = fields.get(k)
            if val is None and isinstance(k, str):
                val = fields.get(k.encode())
            if val is None:
                return default
            return val.decode() if isinstance(val, bytes) else str(val)

        payload_raw = _get("payload", "{}")
        try:
            payload = json.loads(payload_raw)
        except (TypeError, ValueError):
            payload = {"raw": payload_raw}

        return StreamRecord(
            stream_id=stream_id,
            event_id=format_event_id(run_id, stream_id),
            run_id=run_id,
            seq=int(_get("seq", "0") or 0),
            kind=_get("kind", "event"),
            event_type=_get("event_type", "message"),
            payload=payload,
            ts=float(_get("ts", "0") or 0.0),
        )

    async def append(
        self,
        run_id: str,
        *,
        seq: int,
        kind: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> StreamRecord:
        clean = sanitize_payload(payload, self.max_field_chars)
        ts = now()
        key = self.stream_key(run_id)
        fields = {
            "seq": str(seq),
            "kind": kind,
            "event_type": event_type,
            "payload": json.dumps(clean, ensure_ascii=False, default=str),
            "ts": str(ts),
        }
        raw_id = await self.redis.xadd(
            key,
            fields,
            maxlen=self.maxlen,
            approximate=False,
        )
        ttl = self.terminal_ttl_seconds if kind == "end" else self.stream_ttl_seconds
        await self.redis.expire(key, ttl)
        stream_id = raw_id.decode() if isinstance(raw_id, bytes) else str(raw_id)
        return StreamRecord(
            stream_id=stream_id,
            event_id=format_event_id(run_id, stream_id),
            run_id=run_id,
            seq=seq,
            kind=kind,
            event_type=event_type,
            payload=clean,
            ts=ts,
        )

    async def write_checkpoint(self, snapshot: CheckpointSnapshot) -> CheckpointSnapshot:
        clean_partial = clip(snapshot.partial_content, self.max_field_chars * 4)[0]
        stored = CheckpointSnapshot(
            run_id=snapshot.run_id,
            conversation_id=snapshot.conversation_id,
            last_stream_id=snapshot.last_stream_id,
            partial_content=clean_partial,
            status=snapshot.status,
            snapshot_version=snapshot.snapshot_version,
            steps_summary=redact(snapshot.steps_summary),
            updated_at=snapshot.updated_at or now(),
        )
        ck_key = self.checkpoint_key(snapshot.run_id)
        await self.redis.set(
            ck_key,
            json.dumps(stored.to_dict(), ensure_ascii=False, default=str),
            ex=self.stream_ttl_seconds,
        )
        return stored

    async def latest_checkpoint(self, run_id: str) -> CheckpointSnapshot | None:
        raw = await self.redis.get(self.checkpoint_key(run_id))
        if not raw:
            return None
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        return CheckpointSnapshot.from_dict(json.loads(text))

    async def read_after(
        self,
        run_id: str,
        after_stream_id: str = "0-0",
        *,
        block_ms: int = 0,
        require_cursor_present: bool = False,
    ) -> CursorReadResult:
        parse_stream_tuple(after_stream_id)
        key = self.stream_key(run_id)

        if require_cursor_present and after_stream_id != "0-0":
            exact = await self.redis.xrange(key, min=after_stream_id, max=after_stream_id, count=1)
            if not exact:
                return CursorReadResult(records=[], cursor_expired=True)

        min_bound = "-" if after_stream_id == "0-0" else f"({after_stream_id}"
        entries = await self.redis.xrange(key, min=min_bound, max="+")
        if entries:
            return CursorReadResult(
                records=[self._decode_record(run_id, rid, flds) for rid, flds in entries],
                cursor_expired=False,
            )

        if block_ms <= 0:
            return CursorReadResult(records=[], cursor_expired=False)

        res = await self.redis.xread({key: after_stream_id}, block=block_ms)
        if not res:
            return CursorReadResult(records=[], cursor_expired=False)
        out: list[StreamRecord] = []
        for _stream_name, stream_entries in res:
            for rid, flds in stream_entries:
                out.append(self._decode_record(run_id, rid, flds))
        return CursorReadResult(records=out, cursor_expired=False)

    async def close_run(self, run_id: str, *, payload: dict[str, Any], seq: int) -> StreamRecord:
        rec = await self.append(run_id, seq=seq, kind="end", event_type="run.end", payload=payload)
        await self.redis.expire(self.checkpoint_key(run_id), self.terminal_ttl_seconds)
        return rec

    async def delete_run(self, run_id: str) -> None:
        await self.redis.delete(self.stream_key(run_id), self.checkpoint_key(run_id))
