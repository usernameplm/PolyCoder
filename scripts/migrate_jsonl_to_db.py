# scripts/migrate_jsonl_to_db.py
"""
把第 10 章的 sessions/*.jsonl 迁移到 MySQL 四表模型（20.16，幂等：已存在的会话直接跳过）。

用法：
  uv run python -m scripts.migrate_jsonl_to_db
  uv run python -m scripts.migrate_jsonl_to_db --sessions-dir sessions
"""
import argparse
import asyncio
import json
from pathlib import Path

from persistence.conversation_store import FinishReason
from persistence.db import Database, SQLiteDatabase
from persistence.utils import make_title, now


def _load_pairs(file_path: Path) -> list[tuple[dict, dict]]:
    rows = []
    for raw in file_path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rows.append(json.loads(raw))
        except json.JSONDecodeError:
            continue

    pairs, pending = [], None
    for r in rows:
        if r.get("role") == "user":
            pending = r
        elif r.get("role") == "assistant" and pending is not None:
            if str(r.get("content", "")).strip():
                pairs.append((pending, r))
            pending = None
    return pairs


async def migrate(sessions_dir: Path, db: Database | SQLiteDatabase) -> tuple[int, int]:
    files = sorted(sessions_dir.glob("*.jsonl")) if sessions_dir.exists() else []
    migrated = skipped = 0
    for f in files:
        conv_id = f.stem
        if await db.fetchone("SELECT 1 AS ok FROM conversations WHERE id = %s", (conv_id,)):
            skipped += 1
            continue
        pairs = _load_pairs(f)
        if not pairs:
            skipped += 1
            continue

        first_ts = float(pairs[0][0].get("ts") or now())
        last_ts = float(pairs[-1][1].get("ts") or first_ts)
        title = make_title(str(pairs[0][0].get("content", "")))

        async with db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO conversations (id, title, source, message_count, created_at, updated_at)
                VALUES (%s, %s, 'migrated_jsonl', %s, %s, %s)
                """,
                (conv_id, title, len(pairs) * 2, first_ts, last_ts),
            )
            parent_id = None
            for u, a in pairs:
                u_ts = float(u.get("ts") or first_ts)
                a_ts = float(a.get("ts") or u_ts)
                cur = await conn.execute(
                    """
                    INSERT INTO messages (conversation_id, parent_message_id, role, content, created_at, updated_at)
                    VALUES (%s, %s, 'user', %s, %s, %s)
                    """,
                    (conv_id, parent_id, str(u.get("content", "")), u_ts, u_ts),
                )
                u_id = cur.lastrowid
                cur = await conn.execute(
                    """
                    INSERT INTO messages (conversation_id, parent_message_id, role, content,
                                          finish_reason, created_at, updated_at)
                    VALUES (%s, %s, 'assistant', %s, %s, %s, %s)
                    """,
                    (conv_id, u_id, str(a.get("content", "")), FinishReason.STOP, a_ts, a_ts),
                )
                parent_id = cur.lastrowid
            await conn.execute(
                "UPDATE conversations SET last_message_id = %s WHERE id = %s",
                (parent_id, conv_id),
            )
        migrated += 1
    return migrated, skipped


async def _main() -> None:
    parser = argparse.ArgumentParser(description="将 sessions/*.jsonl 迁移到 MySQL")
    parser.add_argument("--sessions-dir", default="sessions")
    args = parser.parse_args()

    db = Database.from_settings()
    await db.open()
    try:
        migrated, skipped = await migrate(Path(args.sessions_dir), db)
        print(f"迁移完成（{db.label}）：导入 {migrated} 个会话，跳过 {skipped} 个。")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(_main())
