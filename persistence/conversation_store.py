# persistence/conversation_store.py
"""
会话与消息存储（20.8）。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from observability.logging import logger
from providers.types import Message, TextBlock, Usage
from .db import Database, SQLiteDatabase
from .utils import clip, make_title, now, parse_json
from .writer import PersistenceWriter


class FinishReason:
    RUNNING = "running"          # 生成中（占位）
    STOP = "stop"                # 正常完成 → 唯一会进入历史的状态
    ERROR = "error"              # 执行异常
    CANCEL = "cancel"            # 被取消
    INTERRUPTED = "interrupted"  # 进程崩溃，由启动恢复或看门狗标记


@dataclass(frozen=True)
class TurnHandle:
    conversation_id: str
    run_id: str
    user_message_id: int
    assistant_message_id: int
    started_at: float
    user_id: str = ""


class ConversationStore:

    def __init__(
        self,
        db: Database | SQLiteDatabase,
        writer: PersistenceWriter,
        *,
        enabled: bool = True,
        instance_id: str = "default",
    ):
        self.db = db
        self.writer = writer
        self.enabled = enabled
        self.instance_id = instance_id

    async def try_begin_turn(self, conversation_id: str, user_text: str, **kwargs) -> TurnHandle | None:
        if not self.enabled:
            return None
        try:
            return await self.begin_turn(conversation_id, user_text, **kwargs)
        except Exception as e:
            logger.error("persistence_begin_turn_failed", session_id=conversation_id, error=str(e))
            return None

    async def begin_turn(
        self,
        conversation_id: str,
        user_text: str,
        *,
        user_id: str = "",
        source: str = "web",
        entry: str = "ask",
        trace_id: str = "",
        run_id: str | None = None,
    ) -> TurnHandle:
        ts = now()
        actual_run_id = run_id or uuid.uuid4().hex
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO conversations (id, user_id, title, source, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s) AS new
                ON DUPLICATE KEY UPDATE
                    updated_at = new.updated_at,
                    status     = IF(status = 0, 1, status)
                """,
                (conversation_id, user_id, make_title(user_text), source, ts, ts),
            )
            cur = await conn.execute(
                "SELECT last_message_id, user_id FROM conversations WHERE id = %s FOR UPDATE",
                (conversation_id,),
            )
            row = cur.first()
            if row and row.get("user_id") and user_id and row["user_id"] != user_id:
                raise PermissionError("无权访问不属于当前用户的会话")
            parent_id = row["last_message_id"] if row else None

            cur = await conn.execute(
                """
                INSERT INTO messages (conversation_id, parent_message_id, role, content, run_id, created_at, updated_at)
                VALUES (%s, %s, 'user', %s, %s, %s, %s)
                """,
                (conversation_id, parent_id, user_text, actual_run_id, ts, ts),
            )
            user_msg_id = cur.lastrowid

            cur = await conn.execute(
                """
                INSERT INTO messages (conversation_id, parent_message_id, role, content, finish_reason,
                                      run_id, created_at, updated_at)
                VALUES (%s, %s, 'assistant', '', 'running', %s, %s, %s)
                """,
                (conversation_id, user_msg_id, actual_run_id, ts, ts),
            )
            assistant_msg_id = cur.lastrowid

            await conn.execute(
                """
                INSERT INTO agent_runs (run_id, conversation_id, user_message_id, assistant_message_id,
                                        user_message, entry, status, instance_id, trace_id, started_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'running', %s, %s, %s)
                """,
                (
                    actual_run_id,
                    conversation_id,
                    user_msg_id,
                    assistant_msg_id,
                    clip(user_text, 2000)[0],
                    entry,
                    self.instance_id,
                    trace_id,
                    ts,
                ),
            )

            await conn.execute(
                """
                UPDATE conversations
                SET message_count = message_count + 2, last_message_id = %s, updated_at = %s
                WHERE id = %s
                """,
                (assistant_msg_id, ts, conversation_id),
            )
        return TurnHandle(conversation_id, actual_run_id, user_msg_id, assistant_msg_id, ts, user_id=user_id)

    def update_partial_nowait(self, turn: TurnHandle | None, text: str) -> None:
        if turn is None:
            return
        self.writer.enqueue(
            "UPDATE messages SET content = %s, updated_at = %s WHERE id = %s AND finish_reason = 'running'",
            (text, now(), turn.assistant_message_id),
        )

    async def finish_turn(
        self,
        turn: TurnHandle | None,
        *,
        text: str,
        finish_reason: str,
        usage: Usage | None = None,
        error: str | None = None,
    ) -> None:
        if turn is None:
            return
        usage = usage or Usage()
        ts = now()
        try:
            await self.writer.flush()
            async with self.db.transaction() as conn:
                await conn.execute(
                    """
                    UPDATE messages
                    SET content = %s, finish_reason = %s, input_tokens = %s, output_tokens = %s,
                        latency_ms = %s, error_message = %s, updated_at = %s
                    WHERE id = %s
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
        except Exception as e:
            logger.error(
                "persistence_finish_turn_failed",
                session_id=turn.conversation_id,
                run_id=turn.run_id,
                error=str(e),
            )

    async def load_history(
        self,
        conversation_id: str,
        *,
        max_turns: int = 10,
        mode: str = "final_text",
        max_chars: int = 4000,
    ) -> list[Message]:
        if not self.enabled or max_turns <= 0:
            return []
        try:
            rows = await self.db.fetchall(
                """
                SELECT id, parent_message_id, role, content, finish_reason, run_id
                FROM messages
                WHERE conversation_id = %s AND status = 1
                ORDER BY id DESC LIMIT %s
                """,
                (conversation_id, max_turns * 2 * 3),
            )
        except Exception as e:
            logger.error("persistence_load_history_failed", session_id=conversation_id, error=str(e))
            return []
        rows.reverse()

        pairs: list[tuple[dict, dict]] = []
        pending_user: dict | None = None
        for r in rows:
            if r["role"] == "user":
                pending_user = r
                continue
            if (
                pending_user is not None
                and r["parent_message_id"] == pending_user["id"]
                and r["finish_reason"] == FinishReason.STOP
                and r["content"].strip()
            ):
                pairs.append((pending_user, r))
            pending_user = None
        pairs = pairs[-max_turns:]

        summaries: dict[str, str] = {}
        if mode == "with_trace_summary" and pairs:
            run_ids = [a["run_id"] for _, a in pairs if a["run_id"]]
            if run_ids:
                summaries = await self._trace_summaries(run_ids)

        messages: list[Message] = []
        for user_row, asst_row in pairs:
            answer = clip(asst_row["content"], max_chars)[0]
            if summary := summaries.get(asst_row["run_id"]):
                answer = f"{answer}\n\n{summary}"
            messages.append(Message(role="user", content=[TextBlock(text=user_row["content"])]))
            messages.append(Message(role="assistant", content=[TextBlock(text=answer)]))
        return messages

    async def _trace_summaries(self, run_ids: list[str]) -> dict[str, str]:
        placeholders = ",".join(["%s"] * len(run_ids))
        rows = await self.db.fetchall(
            f"""
            SELECT run_id, kind, name, agent_name, task_id, status, input_json, error
            FROM run_steps
            WHERE run_id IN ({placeholders}) AND kind IN ('sub_agent', 'tool_call')
            ORDER BY run_id, seq
            """,
            tuple(run_ids),
        )
        grouped: dict[str, dict[tuple[str, str], dict]] = {}
        for r in rows:
            agents = grouped.setdefault(r["run_id"], {})
            key = (r["agent_name"] or r["name"], r["task_id"])
            entry = agents.setdefault(key, {"status": "", "tools": [], "error": ""})
            if r["kind"] == "sub_agent":
                entry["status"] = r["status"]
                entry["error"] = r["error"] or ""
            else:
                entry["tools"].append(_tool_brief(r["name"], r["input_json"], r["status"]))

        marks = {"ok": "✓", "error": "✗", "skipped": "(跳过)", "cancelled": "(取消)"}
        out: dict[str, str] = {}
        for run_id, agents in grouped.items():
            parts = []
            for (agent, task_id), e in agents.items():
                line = f"{agent}({task_id}){marks.get(e['status'], e['status'])}"
                if e["tools"]:
                    shown = e["tools"][:8]
                    line += " 工具: " + ", ".join(shown) + (" …" if len(e["tools"]) > 8 else "")
                if e["error"]:
                    line += f" 错误: {e['error'][:80]}"
                parts.append(line)
            out[run_id] = clip("[执行记录] " + "；".join(parts), 600)[0]
        return out

    async def get_conversation(self, conversation_id: str) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM conversations WHERE id = %s AND status != 0",
            (conversation_id,),
        )

    async def check_conversation_access(self, conversation_id: str, user_id: str = "") -> dict:
        conv = await self.get_conversation(conversation_id)
        if conv is None:
            raise KeyError("会话不存在")
        owner = conv.get("user_id") or ""
        if owner and owner != user_id:
            raise PermissionError("无权访问其他用户的会话")
        return conv

    async def list_conversations(
        self,
        *,
        user_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict]:
        sql = """
            SELECT id, user_id, title, source, status, message_count,
                   total_input_tokens, total_output_tokens, created_at, updated_at
            FROM conversations WHERE status = 1
        """
        params: list = []
        if user_id:
            sql += " AND user_id = %s"
            params.append(user_id)
        sql += " ORDER BY updated_at DESC LIMIT %s OFFSET %s"
        params += [limit, offset]
        return await self.db.fetchall(sql, tuple(params))

    async def list_messages(
        self,
        conversation_id: str,
        *,
        before_id: int | None = None,
        limit: int = 50,
    ) -> dict:
        sql = """
            SELECT id, parent_message_id, role, content, finish_reason, run_id,
                   input_tokens, output_tokens, latency_ms, error_message, feedback, created_at
            FROM messages WHERE conversation_id = %s AND status = 1
        """
        params: list = [conversation_id]
        if before_id:
            sql += " AND id < %s"
            params.append(before_id)
        sql += " ORDER BY id DESC LIMIT %s"
        params.append(limit + 1)
        rows = await self.db.fetchall(sql, tuple(params))
        has_more = len(rows) > limit
        rows = rows[:limit]
        rows.reverse()
        return {"messages": rows, "has_more": has_more}

    async def rename(self, conversation_id: str, title: str) -> bool:
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                "UPDATE conversations SET title = %s, updated_at = %s WHERE id = %s AND status != 0",
                (title, now(), conversation_id),
            )
            return cur.rowcount > 0

    async def clear_history(self, conversation_id: str) -> None:
        ts = now()
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE messages SET status = 0, updated_at = %s WHERE conversation_id = %s AND status = 1",
                (ts, conversation_id),
            )
            await conn.execute(
                "UPDATE conversations SET message_count = 0, last_message_id = NULL, updated_at = %s WHERE id = %s",
                (ts, conversation_id),
            )
        logger.info("conversation_history_cleared", session_id=conversation_id)

    async def delete_conversation(self, conversation_id: str) -> list[str]:
        """软删除会话与消息，返回关联 run_id 列表以便清理 Redis 事件流与锁。"""
        ts = now()
        run_rows = await self.db.fetchall(
            "SELECT run_id FROM agent_runs WHERE conversation_id = %s",
            (conversation_id,),
        )
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE messages SET status = 0, updated_at = %s WHERE conversation_id = %s",
                (ts, conversation_id),
            )
            await conn.execute(
                "UPDATE conversations SET status = 0, last_message_id = NULL, updated_at = %s WHERE id = %s",
                (ts, conversation_id),
            )
        return [r["run_id"] for r in run_rows if r.get("run_id")]

    async def set_feedback(self, message_id: int, feedback: str) -> bool:
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                "UPDATE messages SET feedback = %s, updated_at = %s WHERE id = %s AND role = 'assistant' AND status = 1",
                (feedback, now(), message_id),
            )
            return cur.rowcount > 0


def _tool_brief(name: str, input_json: str | None, status: str) -> str:
    arg = ""
    obj = parse_json(input_json) if input_json else None
    if isinstance(obj, dict) and obj:
        arg = str(next(iter(obj.values()))).replace("\n", " ")[:40]
    mark = "" if status == "ok" else f"[{status}]"
    return f"{name}({arg}){mark}"
