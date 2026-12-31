# execution/sandbox.py
"""
隔离执行器：在一次性 Docker 容器中运行不可信代码（18.4.2）。

安全与资源限制：
  - 默认禁网（--network none）、非 root（宿主机当前 uid:gid）、根文件系统只读（--read-only）；
  - 工作区只读挂载（/workspace:ro），报告单独写到临时目录（/reports:rw）；
  - 限制内存、CPU、PIDs 数量（--pids-limit 128）与墙钟超时；
  - 采集阶段限制标准输出与报告体积，拒绝符号链接报告文件。
"""
from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

_MAX_STREAM_CHARS = 10_000
_MAX_REPORT_BYTES = 2 * 1024 * 1024


@dataclass
class SandboxResult:
    exit_code: int
    stdout: str
    stderr: str
    timeout: bool
    resource_terminated: bool
    report_json: str | None = None


def _read_bounded_report(report_path: Path) -> str | None:
    if not report_path.is_file() or report_path.is_symlink():
        return None
    size = report_path.stat().st_size
    if size > _MAX_REPORT_BYTES:
        raise ValueError(f"测试报告体积超过上限（{size} > {_MAX_REPORT_BYTES} bytes）")
    return report_path.read_text(encoding="utf-8")


class SandboxExecutor:
    """一次性容器执行器。"""

    def __init__(
        self,
        image: str,
        memory_limit: str = "512m",
        cpu_limit: str = "1.0",
        timeout_seconds: int = 120,
        network_disabled: bool = True,
        cache_dir: str | Path | None = None,
    ):
        self.image = image
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.timeout_seconds = timeout_seconds
        self.network_disabled = network_disabled
        self.cache_dir = Path(cache_dir).resolve() if cache_dir else None

    def build_docker_cmd(
        self,
        container_name: str,
        workspace: Path,
        argv: list[str],
        output: Path,
    ) -> list[str]:
        if os.getuid() == 0:
            raise RuntimeError("此执行器要求以非 root 用户启动")
        cmd = [
            "docker", "run",
            "--name", container_name,
            "--rm",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--read-only", "--tmpfs", "/tmp:rw,size=128m",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "--memory", self.memory_limit,
            "--cpus", self.cpu_limit,
            "--pids-limit", "128",
            "-v", f"{workspace}:/workspace:ro",
            "-v", f"{output}:/reports:rw",
            "-w", "/workspace",
        ]
        if self.cache_dir:
            cmd.extend(["-v", f"{self.cache_dir}:/cache:ro"])
        if self.network_disabled:
            cmd.extend(["--network", "none"])
        cmd.extend([self.image, *argv])
        return cmd

    def run(
        self,
        workspace_path: str | Path,
        command: str,
    ) -> SandboxResult:
        """只接收 18.3.7 校验过的预设命令。"""
        if os.getuid() == 0:
            raise RuntimeError("此示例要求以非 root 用户启动执行器")
        with tempfile.TemporaryDirectory(prefix="pc-report-") as output:
            return self._run(Path(workspace_path).resolve(), shlex.split(command), Path(output))

    def _run(self, workspace: Path, argv: list[str], output: Path) -> SandboxResult:
        container_name = f"polycoder_sandbox_{uuid.uuid4().hex[:12]}"
        cmd = self.build_docker_cmd(container_name, workspace, argv, output)

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
            report = output / "pytest.json"
            try:
                report_json = _read_bounded_report(report)
            except ValueError as exc:
                return SandboxResult(
                    exit_code=proc.returncode or -1,
                    stdout=proc.stdout[-_MAX_STREAM_CHARS:],
                    stderr=(proc.stderr + f"\n{exc}")[-_MAX_STREAM_CHARS:],
                    timeout=False,
                    resource_terminated=True,
                    report_json=None,
                )
            return SandboxResult(
                exit_code=proc.returncode,
                stdout=proc.stdout[-_MAX_STREAM_CHARS:],
                stderr=proc.stderr[-_MAX_STREAM_CHARS:],
                timeout=False,
                resource_terminated=proc.returncode in (137, 139),
                report_json=report_json,
            )
        except subprocess.TimeoutExpired:
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                capture_output=True,
                check=False,
            )
            return SandboxResult(
                exit_code=-1,
                stdout="",
                stderr=f"命令执行超时（>{self.timeout_seconds}s）",
                timeout=True,
                resource_terminated=True,
            )
