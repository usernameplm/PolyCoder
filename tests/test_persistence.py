# tests/test_persistence.py
"""
第 20 章（20.17）会话与运行轨迹四表持久化全量验收测试：
  - 支持连接真实 MySQL 8.4（设置了 POLYCODER_TEST_MYSQL=1 时创建并清理 polycoder_test_* 库），
    默认在无 Docker 沙箱下自动使用 SQLiteDatabase(":memory:") 完整执行所有 SQL 与事务验证；
  - 覆盖：四表轮次往返、失败/取消/空轮次不进历史、迟到 partial 不覆盖终态、
    并发子 Agent 步骤树不串父节点、Token 仅累加 plan+llm_call 不重复统计、
    with_trace_summary 历史模式、敏感参数脱敏与长文本截断、启动恢复 interrupted（含 stale_after）、
    过期步骤压缩、软删除与复活、JSONL 幂等迁移脚本、REST 查询/反馈/重命名/越权拦截 API。
"""
import asyncio
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import httpx

from agent_core.executor import ToolExecutor
from agent_core.loop import run_agent_loop
from coordinator import dispatcher
from coordinator.agent import CoordinatorAgent
from coordinator.planner import TaskSpec
from core.config import settings
from main import app
from persistence.conversation_store import ConversationStore, FinishReason
from persistence.db import Database
from persistence.run_query import RunQuery
from persistence.run_recorder import (
    RunRecorder,
    RunStatus,
    StepKind,
    bind_recorder,
)
from persistence.runtime import (
    close_persistence,
    compact_old_steps,
    init_persistence,
    recover_interrupted,
)
from persistence.utils import now
from persistence.writer import PersistenceWriter
from providers.types import (
    ProviderResponse,
    TextBlock,
    ToolDefinition,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from scripts.migrate_jsonl_to_db import migrate


@pytest.fixture
async def db():
    """若显式开启 POLYCODER_TEST_MYSQL=1 则创建独立临时 MySQL 测试库，否则使用内存兼容库。"""
    if os.getenv("POLYCODER_TEST_MYSQL") == "1":
        import aiomysql

        test_db_name = f"polycoder_test_{uuid.uuid4().hex[:8]}"
        admin = await aiomysql.connect(
            host=settings.mysql_host,
            port=settings.mysql_port,
            user=settings.mysql_user,
            password=settings.mysql_password,
            autocommit=True,
        )
        try:
            async with admin.cursor() as cur:
                await cur.execute(
                    f"CREATE DATABASE `{test_db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
                )
            inst = Database.from_settings(database=test_db_name)
            await inst.open(wait_seconds=10)
            try:
                yield inst
            finally:
                await inst.close()
                async with admin.cursor() as cur:
                    await cur.execute(f"DROP DATABASE IF EXISTS `{test_db_name}`")
        finally:
            admin.close()
    else:
        inst = Database.in_memory()
        await inst.open()
        try:
            yield inst
        finally:
            await inst.close()


@pytest.fixture
async def store_env(db):
    writer = PersistenceWriter(db, flush_interval=0.02)
    writer.start()
    store = ConversationStore(db, writer, instance_id="test-node")
    query = RunQuery(db)
    try:
        yield db, writer, store, query
    finally:
        await writer.stop()


async def test_turn_roundtrip_and_failed_turns_excluded_from_history(store_env):
    db, _writer, store, _query = store_env

    # 第 1 轮：正常完成
    t1 = await store.begin_turn("conv-1", "什么是装饰器？", user_id="alice")
    await store.finish_turn(
        t1,
        text="装饰器是接收函数并返回新函数的高阶函数。",
        finish_reason=FinishReason.STOP,
        usage=Usage(input_tokens=20, output_tokens=30),
    )

    # 第 2 轮：执行报错（不应进入下一轮上下文历史）
    t2 = await store.begin_turn("conv-1", "这轮会报错", user_id="alice")
    await store.finish_turn(
        t2,
        text="",
        finish_reason=FinishReason.ERROR,
        error="TimeoutError: upstream timeout",
    )

    # 第 3 轮：用户取消（不应进入历史）
    t3 = await store.begin_turn("conv-1", "这轮被取消", user_id="alice")
    await store.finish_turn(
        t3,
        text="半截输出",
        finish_reason=FinishReason.CANCEL,
        error="cancelled",
    )

    # 第 4 轮：正常完成
    t4 = await store.begin_turn("conv-1", "举个一行例子", user_id="alice")
    await store.finish_turn(
        t4,
        text="@cache\ndef fib(n): ...",
        finish_reason=FinishReason.STOP,
        usage=Usage(input_tokens=40, output_tokens=25),
    )

    # 第 5 轮：仍在 running 中的占位行也不应污染 load_history
    _t5 = await store.begin_turn("conv-1", "正在生成中", user_id="alice")

    history = await store.load_history("conv-1", max_turns=10)
    assert len(history) == 4  # 仅 t1 和 t4 两对 (user, assistant)
    assert history[0].role == "user" and history[0].content[0].text == "什么是装饰器？"
    assert history[1].role == "assistant" and "高阶函数" in history[1].content[0].text
    assert history[2].role == "user" and history[2].content[0].text == "举个一行例子"
    assert history[3].role == "assistant" and "@cache" in history[3].content[0].text

    conv = await store.get_conversation("conv-1")
    assert conv is not None
    assert conv["total_input_tokens"] == 60
    assert conv["total_output_tokens"] == 55
    assert conv["message_count"] == 10

    # UI 消息列表仍然保留全部审计轨迹（含 error / cancel / running）
    msg_page = await store.list_messages("conv-1", limit=20)
    assert len(msg_page["messages"]) == 10


async def test_late_partial_does_not_overwrite_finalized_message(store_env):
    _db, writer, store, _query = store_env

    turn = await store.begin_turn("conv-guard", "测试终态保护")
    store.update_partial_nowait(turn, "流式前两句")
    await writer.flush()

    await store.finish_turn(
        turn,
        text="最终完整定稿回答",
        finish_reason=FinishReason.STOP,
        usage=Usage(input_tokens=10, output_tokens=15),
    )

    # 迟到的 partial 写入受 WHERE finish_reason = 'running' 保护，不得覆盖终态定稿
    store.update_partial_nowait(turn, "迟到的脏残片")
    await writer.flush()

    msgs = (await store.list_messages("conv-guard"))["messages"]
    asst = [m for m in msgs if m["role"] == "assistant"][0]
    assert asst["finish_reason"] == FinishReason.STOP
    assert asst["content"] == "最终完整定稿回答"


class _FakeProvider:
    model_name = "mock-model"

    def __init__(self, turns: list[ProviderResponse], delay: float = 0.01):
        self._turns = list(turns)
        self._delay = delay

    async def chat(self, messages, system="", tools=None, max_tokens=1024):
        await asyncio.sleep(self._delay)
        return self._turns.pop(0)


class _FakeExecutor:
    async def execute_all(self, calls: list[ToolUseBlock]) -> list[ToolResultBlock]:
        await asyncio.sleep(0.01)
        out = []
        for tc in calls:
            is_err = tc.name == "fail_tool"
            out.append(
                ToolResultBlock(
                    tool_use_id=tc.id,
                    content="错误：执行失败" if is_err else f"ok:{tc.name}",
                    is_error=is_err,
                )
            )
        return out


async def test_concurrent_sub_agents_step_tree_and_token_accounting(store_env, monkeypatch):
    _db, writer, store, query = store_env

    def _make_sub_agent(name: str, tool_name: str, in_tok: int, out_tok: int):
        async def _run(task: str, context=None, extra_tools=None, session_id=None):
            prov = _FakeProvider(
                [
                    ProviderResponse(
                        content=[
                            ToolUseBlock(
                                id=f"call_{name}_1",
                                name=tool_name,
                                input={"path": f"{name}.py", "api_key": "sk-secret-value"},
                            )
                        ],
                        stop_reason="tool_use",
                        usage=Usage(input_tokens=in_tok, output_tokens=out_tok),
                    ),
                    ProviderResponse(
                        content=[TextBlock(text=f"{name} 完成结果")],
                        stop_reason="end_turn",
                        usage=Usage(input_tokens=in_tok, output_tokens=out_tok),
                    ),
                ]
            )
            res = await run_agent_loop(
                prompt=task,
                provider=prov,
                tools=[
                    ToolDefinition(
                        name=tool_name,
                        description="t",
                        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
                    )
                ],
                executor=_FakeExecutor(),  # type: ignore[arg-type]
                agent_name=name,
                session_id=session_id,
            )
            return res.text, res.total_usage, res.metrics

        return SimpleNamespace(run=_run)

    fake_agents = {
        "code_writer": _make_sub_agent("code_writer", "write_file", 100, 40),
        "test_writer": _make_sub_agent("test_writer", "fail_tool", 70, 30),
        "debugger": SimpleNamespace(run=lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom"))),
    }
    monkeypatch.setattr(dispatcher, "_get_agent", lambda n: fake_agents.get(n))

    turn = await store.begin_turn("conv-tree", "并发执行子任务并构建步骤树")
    rec = RunRecorder(turn.run_id, writer, started_at=turn.started_at)

    with bind_recorder(rec):
        async with rec.step(StepKind.PLAN, "make_plan", input={"q": "并发测试"}) as plan_step:
            plan_step.finish(output={"tasks": 4}, usage=Usage(input_tokens=50, output_tokens=20))
            rec.set_plan({"tasks": ["t_code", "t_test", "t_fail", "t_blocked"]})

        tasks = [
            TaskSpec(id="t_code", agent="code_writer", input="写实现"),
            TaskSpec(id="t_test", agent="test_writer", input="写测试"),
            TaskSpec(id="t_fail", agent="debugger", input="故意失败"),
            TaskSpec(id="t_blocked", agent="code_writer", input="依赖失败跳过", depends_on=["t_fail"]),
        ]
        await dispatcher.dispatch(tasks, session_id="conv-tree")
        await rec.finish_run(RunStatus.COMPLETED)

    await store.finish_turn(
        turn,
        text="汇总完成",
        finish_reason=FinishReason.STOP,
        usage=Usage(input_tokens=rec.input_tokens, output_tokens=rec.output_tokens),
    )

    detail = await query.get_run(turn.run_id)
    assert detail is not None
    run_row = detail["run"]

    # Token 只统计 plan(50/20) + code_writer 两轮(200/80) + test_writer 两轮(140/60) = 390 / 160，绝不把 sub_agent 再加一遍
    assert run_row["input_tokens"] == 50 + 200 + 140
    assert run_row["output_tokens"] == 20 + 80 + 60
    assert run_row["llm_calls"] == 1 + 2 + 2
    assert run_row["tool_calls"] == 2
    assert run_row["tool_errors"] == 1
    assert run_row["sub_agent_calls"] == 3  # t_code + t_test + t_fail（t_blocked 为 skipped）

    roots = detail["steps"]
    by_task = {r["task_id"]: r for r in roots if r["kind"] == "sub_agent"}
    assert set(by_task.keys()) == {"t_code", "t_test", "t_fail", "t_blocked"}
    assert by_task["t_blocked"]["status"] == "skipped"
    assert by_task["t_fail"]["status"] == "error"

    # 验证并发子 Agent 的子步骤严格挂在各自父节点下，绝不串树
    for tid, expected_tool in (("t_code", "write_file"), ("t_test", "fail_tool")):
        sub_node = by_task[tid]
        assert len(sub_node["children"]) == 2
        first_llm = sub_node["children"][0]
        assert first_llm["kind"] == "llm_call"
        assert len(first_llm["children"]) == 1
        tool_node = first_llm["children"][0]
        assert tool_node["kind"] == "tool_call"
        assert tool_node["name"] == expected_tool
        # 敏感字段 api_key 自动脱敏
        assert tool_node["input"]["api_key"] == "***"

    # 验证 with_trace_summary 历史回注模式
    hist_with_trace = await store.load_history("conv-tree", mode="with_trace_summary")
    assert len(hist_with_trace) == 2
    asst_text = hist_with_trace[1].content[0].text
    assert "[执行记录]" in asst_text
    assert "write_file(code_writer.py)" in asst_text
    assert "fail_tool(test_writer.py)[error]" in asst_text

    # 验证按步骤类型聚合统计
    stats = await query.step_stats(kind="tool_call", days=7)
    by_name = {s["name"]: s for s in stats}
    assert by_name["write_file"]["calls"] == 1 and by_name["write_file"]["errors"] == 0
    assert by_name["fail_tool"]["calls"] == 1 and by_name["fail_tool"]["errors"] == 1


async def test_clipping_recover_interrupted_and_compact_old_steps(store_env):
    db, writer, store, query = store_env

    # 1. 超长文本截断标记
    turn = await store.begin_turn("conv-maint", "测试超长截断与恢复")
    rec = RunRecorder(turn.run_id, writer, started_at=turn.started_at, max_field_chars=200)
    async with rec.step(StepKind.TOOL_CALL, "read_big", input={"secret_token": "tok-123"}) as st:
        st.finish(output="A" * 500)
    await writer.flush()

    detail = await query.get_run(turn.run_id)
    step_row = detail["steps"][0]
    assert step_row["truncated"] == 1
    assert "已省略" in step_row["output_text"]
    assert step_row["input"]["secret_token"] == "***"

    # 2. stale_after 保护近期活跃运行、恢复陈旧僵尸运行
    old_ts = now() - 1200
    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE agent_runs SET started_at = %s WHERE run_id = %s",
            (old_ts, turn.run_id),
        )
        await conn.execute(
            "UPDATE messages SET created_at = %s WHERE id = %s",
            (old_ts, turn.assistant_message_id),
        )
    fresh_turn = await store.begin_turn("conv-maint", "刚启动 1 秒的兄弟实例运行")

    recovered = await recover_interrupted(db, stale_after=600)
    assert recovered == 1

    old_run = await db.fetchone("SELECT status FROM agent_runs WHERE run_id = %s", (turn.run_id,))
    fresh_run = await db.fetchone("SELECT status FROM agent_runs WHERE run_id = %s", (fresh_turn.run_id,))
    assert old_run["status"] == "interrupted"
    assert fresh_run["status"] == "running"

    # 3. 过期步骤压缩：清空大字段但保留结构与统计列
    very_old = now() - 45 * 86400
    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE run_steps SET started_at = %s WHERE run_id = %s",
            (very_old, turn.run_id),
        )
    compacted = await compact_old_steps(db, retention_days=30)
    assert compacted == 1
    compacted_row = await db.fetchone(
        "SELECT kind, name, input_json, output_text FROM run_steps WHERE run_id = %s",
        (turn.run_id,),
    )
    assert compacted_row["kind"] == "tool_call"
    assert compacted_row["name"] == "read_big"
    assert compacted_row["input_json"] is None
    assert compacted_row["output_text"] is None


async def test_soft_delete_clear_and_migrate_jsonl_idempotent(store_env, tmp_path: Path):
    db, _writer, store, _query = store_env

    # 软清空与软删除后同 ID 重新对话可自动恢复 status = 1
    t1 = await store.begin_turn("conv-soft", "第一句")
    await store.finish_turn(t1, text="第一答", finish_reason=FinishReason.STOP)
    await store.clear_history("conv-soft")
    assert await store.load_history("conv-soft") == []
    raw_msgs = await db.fetchall("SELECT status FROM messages WHERE conversation_id = 'conv-soft'")
    assert len(raw_msgs) == 2 and all(r["status"] == 0 for r in raw_msgs)

    await store.delete_conversation("conv-soft")
    assert await store.get_conversation("conv-soft") is None

    t2 = await store.begin_turn("conv-soft", "复活后的新问题")
    await store.finish_turn(t2, text="复活后的新回答", finish_reason=FinishReason.STOP)
    revived = await store.get_conversation("conv-soft")
    assert revived is not None and revived["status"] == 1
    assert len(await store.load_history("conv-soft")) == 2

    # JSONL 历史迁移幂等性
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    (sess_dir / "legacy_chat.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"role": "user", "content": "旧版问题1", "ts": 1700000001.0}, ensure_ascii=False),
                json.dumps({"role": "assistant", "content": "旧版回答1", "ts": 1700000002.0}, ensure_ascii=False),
                json.dumps({"role": "user", "content": "旧版问题2", "ts": 1700000003.0}, ensure_ascii=False),
                json.dumps({"role": "assistant", "content": "旧版回答2", "ts": 1700000004.0}, ensure_ascii=False),
            ]
        ),
        encoding="utf-8",
    )
    (sess_dir / "empty_only_user.jsonl").write_text(
        json.dumps({"role": "user", "content": "孤立未回复"}), encoding="utf-8"
    )

    migrated_1, skipped_1 = await migrate(sess_dir, db)
    assert migrated_1 == 1 and skipped_1 == 1

    migrated_2, skipped_2 = await migrate(sess_dir, db)
    assert migrated_2 == 0 and skipped_2 == 2

    hist = await store.load_history("legacy_chat")
    assert len(hist) == 4
    assert hist[0].content[0].text == "旧版问题1"
    assert hist[3].content[0].text == "旧版回答2"


async def test_history_rest_api_feedback_and_user_isolation(tmp_path: Path, monkeypatch):
    sqlite_file = tmp_path / "api_test.sqlite3"
    db = Database.from_settings(sqlite_path=str(sqlite_file))
    await init_persistence(db=db, replay_mode="local")

    async def _fake_plan(question, session_id=None, history=None):
        from core.metrics import SessionMetrics

        return [], f"回复：{question}", Usage(input_tokens=12, output_tokens=18), SessionMetrics("s", question)

    monkeypatch.setattr("coordinator.agent.make_plan", _fake_plan)

    try:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            r = await client.post(
                "/ask",
                json={"question": "请介绍异步队列", "session_id": "s-alice-1", "user_id": "alice"},
            )
            assert r.status_code == 200
            body = r.json()
            assert body["run_id"]
            assert body["message_id"]
            assert body["text"] == "回复：请介绍异步队列"

            # 会话列表与详情
            convs = (await client.get("/conversations", headers={"X-User-Id": "alice"})).json()["conversations"]
            assert any(c["id"] == "s-alice-1" for c in convs)

            # 其他用户越权读取返回 403
            forbidden = await client.get("/conversations/s-alice-1", headers={"X-User-Id": "bob"})
            assert forbidden.status_code == 403

            # 重命名与消息点赞反馈
            ren = await client.patch(
                "/conversations/s-alice-1",
                json={"title": "异步队列专题"},
                headers={"X-User-Id": "alice"},
            )
            assert ren.status_code == 200 and ren.json()["title"] == "异步队列专题"

            fb = await client.post(f"/messages/{body['message_id']}/feedback", json={"feedback": "up"})
            assert fb.status_code == 200 and fb.json()["feedback"] == "up"

            msgs = (
                await client.get("/conversations/s-alice-1/messages", headers={"X-User-Id": "alice"})
            ).json()["messages"]
            assert len(msgs) == 2
            assert msgs[1]["feedback"] == "up"

            # 运行列表与轨迹树详情
            runs = (await client.get("/runs", params={"conversation_id": "s-alice-1"})).json()
            assert runs["total"] == 1
            run_detail = (await client.get(f"/runs/{body['run_id']}")).json()
            assert run_detail["run"]["status"] == "completed"
            assert run_detail["steps"][0]["kind"] == "plan"

            # 删除会话
            dele = await client.delete("/conversations/s-alice-1", headers={"X-User-Id": "alice"})
            assert dele.status_code == 200
            assert (
                await client.get("/conversations/s-alice-1", headers={"X-User-Id": "alice"})
            ).status_code == 404

            # 开启 REQUIRE_AUTH 时未带 Token 访问历史与轨迹接口一律 401
            monkeypatch.setenv("REQUIRE_AUTH", "true")
            monkeypatch.setenv("API_TOKEN", "secret-tok-20")
            unauth = await client.get("/conversations")
            assert unauth.status_code == 401
            authed = await client.get(
                "/conversations", headers={"Authorization": "Bearer secret-tok-20"}
            )
            assert authed.status_code == 200
    finally:
        await close_persistence()


async def test_writer_batch_fallback_and_coordinator_multi_turn_integration(tmp_path: Path, monkeypatch):
    sqlite_file = tmp_path / "coord_e2e.sqlite3"
    db = Database.from_settings(sqlite_path=str(sqlite_file))
    await init_persistence(db=db, replay_mode="local")

    seen_histories: list[int] = []

    async def _fake_plan(question, session_id=None, history=None):
        from core.metrics import SessionMetrics

        seen_histories.append(len(history or []))
        if "触发崩溃" in question:
            raise RuntimeError("planner upstream 502")
        return [], f"回答({len(history or [])}): {question}", Usage(input_tokens=15, output_tokens=25), SessionMetrics("s", question)

    monkeypatch.setattr("coordinator.agent.make_plan", _fake_plan)

    try:
        from persistence.runtime import get_run_query, get_writer

        # 1. PersistenceWriter 整批失败时自动逐条回退重试，合法语句不丢失
        writer = get_writer()
        ts = now()
        writer.enqueue(
            "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (%s, %s, %s, %s)",
            ("conv-batch-ok-1", "好语句1", ts, ts),
        )
        writer.enqueue("INSERT INTO non_existent_table VALUES (%s)", ("bad",))
        writer.enqueue(
            "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (%s, %s, %s, %s)",
            ("conv-batch-ok-2", "好语句2", ts, ts),
        )
        await writer.flush()
        assert await db.fetchone("SELECT id FROM conversations WHERE id = %s", ("conv-batch-ok-1",)) is not None
        assert await db.fetchone("SELECT id FROM conversations WHERE id = %s", ("conv-batch-ok-2",)) is not None

        # 2. CoordinatorAgent 多轮持久化联动（正常轮 -> 异常轮不污染历史 -> 流式轮读取干净历史）
        coord = CoordinatorAgent()
        r1 = await coord.run("第一轮问题", session_id="s-coord")
        assert r1.run_id and r1.message_id

        with pytest.raises(RuntimeError, match="planner upstream 502"):
            await coord.run("第二轮触发崩溃", session_id="s-coord")

        chunks = [ch async for ch in coord.ask_stream("第三轮流式问题", session_id="s-coord")]
        assert "回答(2): 第三轮流式问题" in "".join(chunks)
        # 第1轮历史 0 条；第2轮（崩溃轮）历史 2 条；第3轮（跳过崩溃轮）历史仍为 2 条！
        assert seen_histories == [0, 2, 2]

        failed_runs = await get_run_query().list_runs(conversation_id="s-coord", status="failed")
        assert failed_runs["total"] == 1
    finally:
        await close_persistence()
