# persistence/run_query.py
"""运行轨迹的只读查询：列表筛选、详情树、按步骤类型统计（20.10）。"""
from __future__ import annotations

from .db import Database, SQLiteDatabase
from .utils import now, parse_json


def build_step_tree(steps: list[dict]) -> list[dict]:
    """把按 seq 排好序的扁平步骤列表，按 parent_step_id 组装成树。"""
    nodes = {s["step_id"]: {**s, "children": []} for s in steps}
    roots: list[dict] = []
    for s in steps:
        node = nodes[s["step_id"]]
        parent = nodes.get(s["parent_step_id"]) if s["parent_step_id"] else None
        (parent["children"] if parent else roots).append(node)
    return roots


class RunQuery:

    def __init__(self, db: Database | SQLiteDatabase):
        self.db = db

    async def list_runs(
        self,
        *,
        conversation_id: str | None = None,
        status: str | None = None,
        has_error: bool | None = None,
        q: str | None = None,
        start_ts: float | None = None,
        end_ts: float | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        where, params = ["1 = 1"], []
        if conversation_id:
            where.append("conversation_id = %s")
            params.append(conversation_id)
        if status:
            where.append("status = %s")
            params.append(status)
        if has_error is True:
            where.append("(status IN ('failed', 'cancelled', 'interrupted') OR tool_errors > 0)")
        elif has_error is False:
            where.append("(status = 'completed' AND tool_errors = 0)")
        if q:
            where.append("user_message LIKE %s")
            params.append(f"%{q}%")
        if start_ts:
            where.append("started_at >= %s")
            params.append(start_ts)
        if end_ts:
            where.append("started_at <= %s")
            params.append(end_ts)
        cond = " AND ".join(where)

        total_row = await self.db.fetchone(f"SELECT COUNT(*) AS n FROM agent_runs WHERE {cond}", tuple(params))
        runs = await self.db.fetchall(
            f"""
            SELECT run_id, conversation_id, user_message_id, assistant_message_id, user_message, entry,
                   status, instance_id, trace_id, llm_calls, tool_calls, tool_errors, sub_agent_calls,
                   input_tokens, output_tokens, error_message, started_at, finished_at, duration_ms
            FROM agent_runs WHERE {cond}
            ORDER BY started_at DESC LIMIT %s OFFSET %s
            """,
            (*params, limit, offset),
        )
        return {"total": total_row["n"] if total_row else 0, "runs": runs}

    async def get_run(self, run_id: str) -> dict | None:
        run = await self.db.fetchone("SELECT * FROM agent_runs WHERE run_id = %s", (run_id,))
        if run is None:
            return None
        raw_plan = run.pop("plan_json", None)
        run["plan"] = parse_json(raw_plan) if raw_plan else None

        steps = await self.db.fetchall("SELECT * FROM run_steps WHERE run_id = %s ORDER BY seq", (run_id,))
        for s in steps:
            raw_input = s.pop("input_json", None)
            raw_data = s.pop("data_json", None)
            s["input"] = parse_json(raw_input) if raw_input else None
            s["data"] = parse_json(raw_data) if raw_data else None
        return {"run": run, "steps": build_step_tree(steps)}

    async def step_stats(self, *, kind: str = "tool_call", days: int = 7) -> list[dict]:
        since = now() - days * 86400
        return await self.db.fetchall(
            """
            SELECT name,
                   COUNT(*)                                                           AS calls,
                   CAST(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS SIGNED) AS errors,
                   CAST(ROUND(AVG(duration_ms)) AS SIGNED)                            AS avg_ms,
                   MAX(duration_ms)                                                   AS max_ms,
                   CAST(SUM(input_tokens) AS SIGNED)                                  AS input_tokens,
                   CAST(SUM(output_tokens) AS SIGNED)                                 AS output_tokens
            FROM run_steps
            WHERE kind = %s AND started_at >= %s AND status != 'running'
            GROUP BY name
            ORDER BY calls DESC
            """,
            (kind, since),
        )
