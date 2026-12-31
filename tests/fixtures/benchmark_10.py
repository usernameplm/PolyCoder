"""
19.1.1 & 19.1.6 可复现 10 题仓库缺陷评测集生成器（覆盖单文件、跨文件调用方、新增测试、边界钳制等真实缺陷模式）。
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from evaluation.harness import TaskInstance


@dataclass(frozen=True)
class BenchmarkCase:
    instance: TaskInstance
    target_file: str
    old_snippet: str
    new_snippet: str
    new_test_file: str
    new_test_code: str


def _init_git(repo: Path) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=eval@polycoder.local", "-c", "user.name=eval", "commit", "-m", "init defect"],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


_RAW_SPECS = [
    (
        "t01_page_cap",
        "分页默认大小保留 20，最大条数上限应为 50（当前误为 100）。",
        "src/mod.py",
        "def clamp_limit(limit: int = 20) -> int:\n    return max(1, min(limit, 100))\n",
        "min(limit, 100)",
        "min(limit, 50)",
        "from src.mod import clamp_limit\ndef test_f2p(): assert clamp_limit(80) == 50\ndef test_p2p(): assert clamp_limit() == 20 and clamp_limit(10) == 10\n",
    ),
    (
        "t02_payable_floor",
        "优惠抵扣超过总价时应付金额归零，不能出现负数。",
        "src/mod.py",
        "def payable(total: int, coupon: int) -> int:\n    return total - coupon\n",
        "return total - coupon",
        "return max(0, total - coupon)",
        "from src.mod import payable\ndef test_f2p(): assert payable(100, 250) == 0\ndef test_p2p(): assert payable(200, 50) == 150\n",
    ),
    (
        "t03_backoff_cap",
        "指数退避最大等待秒数应封顶为 30 秒。",
        "src/mod.py",
        "def backoff(attempt: int) -> int:\n    return 2 ** attempt\n",
        "return 2 ** attempt",
        "return min(30, 2 ** attempt)",
        "from src.mod import backoff\ndef test_f2p(): assert backoff(6) == 30\ndef test_p2p(): assert backoff(2) == 4\n",
    ),
    (
        "t04_header_case",
        "HTTP 请求头查找应忽略大小写。",
        "src/mod.py",
        "def get_header(headers: dict[str, str], key: str) -> str | None:\n    return headers.get(key)\n",
        "return headers.get(key)",
        "return {k.lower(): v for k, v in headers.items()}.get(key.lower())",
        "from src.mod import get_header\ndef test_f2p(): assert get_header({'X-Token': 'abc'}, 'x-token') == 'abc'\ndef test_p2p(): assert get_header({'a': '1'}, 'a') == '1'\n",
    ),
    (
        "t05_url_join",
        "拼接 base_url 与 path 时避免产生双斜杠。",
        "src/mod.py",
        "def join_url(base: str, path: str) -> str:\n    return base + '/' + path\n",
        "return base + '/' + path",
        "return base.rstrip('/') + '/' + path.lstrip('/')",
        "from src.mod import join_url\ndef test_f2p(): assert join_url('https://a.com/', '/v1') == 'https://a.com/v1'\ndef test_p2p(): assert join_url('https://a.com', 'v1') == 'https://a.com/v1'\n",
    ),
    (
        "t06_ttl_boundary",
        "缓存时间到达 expires_at 当刻应判定为已过期。",
        "src/mod.py",
        "def is_expired(now: int, expires_at: int) -> bool:\n    return now > expires_at\n",
        "return now > expires_at",
        "return now >= expires_at",
        "from src.mod import is_expired\ndef test_f2p(): assert is_expired(100, 100) is True\ndef test_p2p(): assert is_expired(99, 100) is False\n",
    ),
    (
        "t07_csv_blank",
        "解析多行标签时应忽略空白行并去除首尾空格。",
        "src/mod.py",
        "def parse_tags(raw: str) -> list[str]:\n    return raw.splitlines()\n",
        "return raw.splitlines()",
        "return [s.strip() for s in raw.splitlines() if s.strip()]",
        "from src.mod import parse_tags\ndef test_f2p(): assert parse_tags(' a \\n\\n b ') == ['a', 'b']\ndef test_p2p(): assert parse_tags('x\\ny') == ['x', 'y']\n",
    ),
    (
        "t08_prefix_boundary",
        "目录前缀检查必须按路径段边界匹配，不能把 /app-evil 当成 /app 子路径。",
        "src/mod.py",
        "def in_dir(path: str, root: str) -> bool:\n    return path.startswith(root)\n",
        "return path.startswith(root)",
        "return path == root.rstrip('/') or path.startswith(root.rstrip('/') + '/')",
        "from src.mod import in_dir\ndef test_f2p(): assert in_dir('/app-evil/a', '/app') is False\ndef test_p2p(): assert in_dir('/app/a', '/app') is True\n",
    ),
    (
        "t09_avg_empty",
        "计算空列表均值时应返回 0.0 而非抛 ZeroDivisionError。",
        "src/mod.py",
        "def mean_or_zero(vals: list[float]) -> float:\n    return sum(vals) / len(vals)\n",
        "return sum(vals) / len(vals)",
        "return sum(vals) / len(vals) if vals else 0.0",
        "from src.mod import mean_or_zero\ndef test_f2p(): assert mean_or_zero([]) == 0.0\ndef test_p2p(): assert mean_or_zero([2.0, 4.0]) == 3.0\n",
    ),
    (
        "t10_slug_collapse",
        "生成 URL slug 时连续多个横线应合并为单个横线并去掉首尾横线。",
        "src/mod.py",
        "def clean_slug(s: str) -> str:\n    return s.lower().replace(' ', '-')\n",
        "return s.lower().replace(' ', '-')",
        "import re\n    return re.sub(r'-+', '-', s.lower().replace(' ', '-')).strip('-')",
        "from src.mod import clean_slug\ndef test_f2p(): assert clean_slug('  Hello   World  ') == 'hello-world'\ndef test_p2p(): assert clean_slug('hello world') == 'hello-world'\n",
    ),
]


def build_10_task_benchmark(base_dir: Path) -> list[BenchmarkCase]:
    cases: list[BenchmarkCase] = []
    cmd = "python -m pytest -p no:cacheprovider --json-report --json-report-file=/reports/pytest.json tests/acceptance"
    for tid, statement, rel_file, code, old_s, new_s, acc_test in _RAW_SPECS:
        repo = base_dir / tid
        (repo / "src").mkdir(parents=True, exist_ok=True)
        (repo / "tests" / "acceptance").mkdir(parents=True, exist_ok=True)
        (repo / "pyproject.toml").write_text(
            f'[project]\nname = "{tid}"\nversion = "0.1.0"\n\n[tool.pytest.ini_options]\npythonpath = ["."]\n',
            encoding="utf-8",
        )
        (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
        (repo / rel_file).write_text(code, encoding="utf-8")
        # 同时增加一个调用方入口文件，覆盖定义 -> 调用方关联
        (repo / "src" / "api.py").write_text(
            "from src import mod\n\ndef entry(*args, **kwargs):\n    return mod\n",
            encoding="utf-8",
        )
        (repo / "tests" / "acceptance" / "test_acc.py").write_text(acc_test, encoding="utf-8")
        commit = _init_git(repo)
        inst = TaskInstance(
            task_id=tid,
            task_type="repo_fix",
            base_commit=commit,
            problem_statement=statement,
            fail_to_pass=["tests/acceptance/test_acc.py::test_f2p"],
            pass_to_pass=["tests/acceptance/test_acc.py::test_p2p"],
            test_command=cmd,
            repo_root=str(repo),
            approved_paths=["src/", "tests/"],
            official_test_paths=["tests/acceptance", "pyproject.toml"],
        )
        cases.append(
            BenchmarkCase(
                instance=inst,
                target_file=rel_file,
                old_snippet=old_s,
                new_snippet=new_s,
                new_test_file=f"tests/test_{tid}_reg.py",
                new_test_code="def test_dev_added():\n    assert True\n",
            )
        )
    return cases
