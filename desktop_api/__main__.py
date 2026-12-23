"""Local launcher. A demo always uses a disposable project and never enables a provider."""

import argparse
import os
import secrets
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn

from .server import create_app


def demo_project(folder: Path) -> Path:
    root = folder / "pagination-service"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src/page.py").write_bytes(
        '''"""分页服务的结果切片。"""

from collections.abc import Sequence

DEFAULT_LIMIT = 20


def page(items: Sequence, limit: int = DEFAULT_LIMIT):
    """返回第一页数据。"""
    return items[:limit]
'''.encode()
    )
    (root / "src/README.md").write_bytes(
        "# 分页服务\n\n每页至少返回 1 条，最多返回 100 条。默认每页 20 条。\n".encode()
    )
    (root / "tests/test_page.py").write_bytes(
        b"from src.page import page\n\n\ndef test_default_limit():\n"
        b"    assert len(page(list(range(120)))) == 20\n"
    )
    return root


def main():
    parser = argparse.ArgumentParser(description="PolyCoder 本机桌面服务")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--demo", action="store_true", help="使用临时的分页服务项目")
    target.add_argument("--root", type=Path, help="仅授权此目录下的 src 和 tests")
    parser.add_argument("--live", action="store_true", help="允许用户逐次确认后调用配置的模型")
    args = parser.parse_args()
    if args.demo and args.live:
        parser.error("离线练习不能连接真实模型")

    with ExitStack() as stack:
        if args.demo:
            root = demo_project(Path(stack.enter_context(TemporaryDirectory(prefix="pc-demo-"))))
            mode = "mock"
        else:
            root = args.root or os.getenv("PC_DESKTOP_ROOT")
            if not root:
                parser.error("请指定 --root、PC_DESKTOP_ROOT 或 --demo")
            root = Path(root)
            mode = "live" if args.live else os.getenv("PC_DESKTOP_MODE", "mock")

        token = os.getenv("PC_DESKTOP_TOKEN")
        if not token:
            if not sys.stdout.isatty():
                parser.error("非交互启动请先设置 PC_DESKTOP_TOKEN")
            token = secrets.token_urlsafe(32)
            print(f"\n本次本机配对码（仅在私有终端显示）：\n{token}\n", flush=True)
        print(f"工作区：{root} · {'离线演示' if mode == 'mock' else '真实模型'}", flush=True)
        uvicorn.run(create_app(root, token, mode), host="127.0.0.1", port=8016, access_log=False)


if __name__ == "__main__":
    main()
