# execution/local_pytest.py
"""
本地独立子进程 Pytest 执行器（供无 Docker 守护进程的受控离线环境复验 18.1.1 / 18.4 夹具）。

特点：
  - 不依赖第三方 pytest-json-report 包，利用标准 pytest 插件钩子直接导出同构 pytest.json；
  - 报告写入工作区外的独立临时目录；
  - 独立进程组（start_new_session=True）执行，超时整组终止防止子进程泄漏；
  - 限制环境变量与代理，不宣称等同于 Linux 容器隔离边界。
"""
from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from .sandbox import SandboxResult, _MAX_STREAM_CHARS, _read_bounded_report

_INLINE_PYTEST_RUNNER = """
import json
import pathlib
import sys
import pytest

report_file = pathlib.Path(sys.argv[1])
pytest_args = sys.argv[2:]

class _JsonReportPlugin:
    def __init__(self):
        self.collectors = []
        self.tests = []
        self._outcomes = {}

    def pytest_collectreport(self, report):
        if report.failed:
            self.collectors.append({"nodeid": report.nodeid, "outcome": "failed"})

    def pytest_runtest_logreport(self, report):
        nid = report.nodeid
        if report.when == "setup":
            if report.skipped:
                self._outcomes[nid] = "skipped"
            elif report.failed:
                self._outcomes[nid] = "error"
        elif report.when == "call":
            if report.skipped:
                self._outcomes[nid] = "skipped"
            elif report.failed:
                self._outcomes[nid] = "failed"
            else:
                self._outcomes[nid] = "passed"
        elif report.when == "teardown":
            if report.failed and self._outcomes.get(nid) == "passed":
                self._outcomes[nid] = "error"
            if nid in self._outcomes:
                self.tests.append({"nodeid": nid, "outcome": self._outcomes.pop(nid)})

plugin = _JsonReportPlugin()
code = int(pytest.main(pytest_args, plugins=[plugin]))
payload = {
    "exitcode": code,
    "collectors": plugin.collectors,
    "tests": plugin.tests,
}
report_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
raise SystemExit(code)
"""


def _extract_pytest_args(command: str) -> list[str]:
    tokens = shlex.split(command)
    # 支持 "pytest ..." 或 "python -m pytest ..."
    if len(tokens) >= 3 and tokens[1] == "-m" and tokens[2] == "pytest":
        raw_args = tokens[3:]
    elif tokens and tokens[0].endswith("pytest"):
        raw_args = tokens[1:]
    else:
        raise ValueError(f"LocalPytestExecutor 仅支持 pytest 命令：{command}")

    filtered: list[str] = []
    skip_next = False
    for tok in raw_args:
        if skip_next:
            skip_next = False
            continue
        if tok == "--json-report":
            continue
        if tok == "--json-report-file":
            skip_next = True
            continue
        if tok.startswith("--json-report-file="):
            continue
        filtered.append(tok)
    return filtered


class LocalPytestExecutor:
    """与 SandboxExecutor 接口一致的受控本地子进程 pytest 执行器。"""

    def __init__(
        self,
        python_executable: str | None = None,
        timeout_seconds: int = 30,
        image: str = "local-pytest-subprocess",
    ):
        self.python_executable = python_executable or sys.executable
        self.timeout_seconds = timeout_seconds
        self.image = image

    def run(self, workspace_path: str | Path, command: str) -> SandboxResult:
        workspace = Path(workspace_path).resolve()
        pytest_args = _extract_pytest_args(command)

        with tempfile.TemporaryDirectory(prefix="pc-local-report-") as out_dir:
            report_path = Path(out_dir) / "pytest.json"
            script_path = Path(out_dir) / "run_pytest_json.py"
            script_path.write_text(_INLINE_PYTEST_RUNNER, encoding="utf-8")

            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": out_dir,
                "TMPDIR": out_dir,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": str(workspace),
                "NO_PROXY": "*",
                "http_proxy": "http://127.0.0.1:9",
                "https_proxy": "http://127.0.0.1:9",
            }

            proc = subprocess.Popen(
                [self.python_executable, "-B", str(script_path), str(report_path), *pytest_args],
                cwd=str(workspace),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                stdout, stderr = proc.communicate(timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    proc.kill()
                proc.communicate()
                return SandboxResult(
                    exit_code=-1,
                    stdout="",
                    stderr=f"命令执行超时（>{self.timeout_seconds}s）",
                    timeout=True,
                    resource_terminated=True,
                )

            report_json = _read_bounded_report(report_path)
            return SandboxResult(
                exit_code=proc.returncode,
                stdout=stdout[-_MAX_STREAM_CHARS:],
                stderr=stderr[-_MAX_STREAM_CHARS:],
                timeout=False,
                resource_terminated=proc.returncode in (-9, -11, 137, 139),
                report_json=report_json,
            )
