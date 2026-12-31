# tests/test_repo_context.py
"""18.2.1–18.2.2 & 18.2.12：无文件名仓库定位、工具输出 Token 估算、极小窗口分段续读与成对压缩测试。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.context import (
    ContextExhaustedError,
    compress_messages,
    estimate_tokens,
    has_orphan_tool_blocks,
)
from agent_core.executor import ToolExecutor
from agent_core.loop import STOP_CONTEXT_EXHAUSTED, run_agent_loop
from coordinator.repo_context import build_repo_context
from providers.types import (
    Message,
    ProviderResponse,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from tests.fixtures.repo_cases import build_pagination_defect_repo
from tools.builtin.read_file import ReadFileTool
from tools.registry import ToolRegistry


def test_pagination_repo_locates_impl_callers_and_tests_without_filenames(tmp_path):
    """18.2.12 第一项：不提供文件名，也能定位分页实现、两个调用方与关联测试，且只读不写盘。"""
    spec = build_pagination_defect_repo(tmp_path)
    before_files = {
        p.relative_to(spec.repo_root).as_posix(): p.read_bytes()
        for p in spec.repo_root.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }

    ctx = build_repo_context(
        spec.repo_root,
        spec.prompt,
        base_commit=spec.base_commit,
        excluded_paths=spec.official_test_paths,
    )
    assert ctx.intent == "modify"
    hit_by_path = {h.path: h for h in ctx.hits}

    # 必须覆盖公共分页实现、列表入口、导出入口与开发者已有测试，且不包含被隔离的官方验收目录
    assert "catalog/pager.py" in hit_by_path
    assert "catalog/listing.py" in hit_by_path
    assert "catalog/exporter.py" in hit_by_path
    assert "tests/test_catalog_basic.py" in hit_by_path
    assert all(not p.startswith("tests/acceptance") for p in hit_by_path)
    assert all(h.reason and len(h.version) == 64 for h in ctx.hits)
    assert ctx.candidate_commands

    after_files = {
        p.relative_to(spec.repo_root).as_posix(): p.read_bytes()
        for p in spec.repo_root.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }
    assert before_files == after_files  # 只读探索绝不写盘


def test_tool_result_token_estimate_grows_with_size():
    """18.2.12 第二项：工具返回从 10 字符增至 100,000 字符时，Token 估算随之线性增长。"""
    small = [Message(role="user", content=[ToolResultBlock(tool_use_id="t1", content="x" * 10)])]
    large = [Message(role="user", content=[ToolResultBlock(tool_use_id="t1", content="x" * 100_000)])]
    t_small = estimate_tokens(small)
    t_large = estimate_tokens(large)
    assert t_small < 100
    assert t_large > 70_000
    assert t_large > t_small * 500


async def test_small_window_ranged_read_preserves_first_failure_and_pair_integrity(tmp_path):
    """极小窗口下按行分段续读、保留首个失败用例，且压缩后不产生孤立工具块；装不下时返回 context_exhausted。"""
    target = tmp_path / "long_mod.py"
    target.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 101)) + "\n", encoding="utf-8")
    reader = ReadFileTool(workspace=tmp_path)

    # 分段读取第 1-20 行，返回继续读取提示和 version
    page1 = await reader.execute({"path": "long_mod.py", "start_line": 1, "max_lines": 20})
    assert "第 1–20 行 / 共 100 行" in page1
    assert "start_line=21" in page1 and "version=" in page1

    # 构造多轮带工具调用和长失败日志的历史，在较小窗口（context_window=900）下触发压缩与裁剪
    long_test_log = (
        "collecting ...\n"
        "tests/test_pager.py::test_limit_51 FAILED\n"
        "AssertionError: expected 50 got 51\n"
        + ("verbose output line ...\n" * 120)
        + "1 failed, 10 passed in 0.12s"
    )
    history: list[Message] = [
        Message(role="user", content=[TextBlock(text="修复分页上限")]),
    ]
    for idx in range(10):
        cid = f"call_{idx}"
        history.append(Message(
            role="assistant",
            content=[ToolUseBlock(id=cid, name="read_file", input={"path": "long_mod.py", "start_line": idx * 10 + 1, "max_lines": 10})],
        ))
        out = long_test_log if idx == 9 else f"chunk {idx}"
        history.append(Message(
            role="user",
            content=[ToolResultBlock(tool_use_id=cid, content=out, is_error=(idx == 9))],
        ))

    tiny_provider = SimpleNamespace(
        model_name="_local",
        context_window=1200,
        chat=AsyncMock(return_value=ProviderResponse(
            content=[TextBlock(text="已读完前几段并定位 test_limit_51 失败")],
            stop_reason="end_turn",
            usage=Usage(input_tokens=100, output_tokens=20),
        )),
    )
    compressed = await compress_messages(history, tiny_provider, keep_recent_turns=3, output_reserve=128)
    assert not has_orphan_tool_blocks(compressed)
    # 首个失败用例必须被保留在裁剪后的最近工具结果里
    joined = "\n".join(
        b.content if isinstance(b, ToolResultBlock) else (b.text if isinstance(b, TextBlock) else "")
        for m in compressed for b in m.content
    )
    assert "test_limit_51 FAILED" in joined

    # 极端超小窗口且输入本身无法容纳时，返回 context_exhausted 而不向模型发送超窗请求
    impossible_provider = SimpleNamespace(
        model_name="_local",
        context_window=80,
        chat=AsyncMock(),
    )
    reg = ToolRegistry().register(reader)
    res = await run_agent_loop(
        "任务描述" * 200,
        impossible_provider,
        system="系统提示" * 100,
        tools=reg.get_all_definitions(),
        executor=ToolExecutor(reg),
        max_tokens=64,
    )
    assert res.stop_reason == STOP_CONTEXT_EXHAUSTED
    impossible_provider.chat.assert_not_awaited()
