# evaluation/environment.py
"""
实验运行环境记录：固定模型、依赖、镜像和日期，确保可复现（19.1.3）。
"""
from __future__ import annotations

import hashlib
import json
import platform
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path


@dataclass
class RunEnvironment:
    """一次实验的运行环境快照。"""
    # 模型信息
    model_provider: str = ""        # anthropic | openai | gemini | ollama
    model_name: str = ""            # claude-sonnet-4-6 等
    model_version: str = ""         # 提供方返回的具体版本
    temperature: float = 0.0
    max_tokens: int = 4096

    # 代码与依赖
    git_commit: str = ""
    python_version: str = ""
    requirements_hash: str = ""     # 当前 PolyCoder 使用 uv.lock，非 uv 项目才回退到 requirements.txt
    docker_image: str = ""          # 测试容器镜像
    docker_image_digest: str = ""   # 镜像 digest

    # 实验配置
    tool_set: list[str] = field(default_factory=list)
    max_turns: int = 10
    task_snapshot: str = ""         # 任务集版本或哈希

    # 时间
    recorded_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @classmethod
    def capture(
        cls,
        model_provider: str,
        model_name: str,
        docker_image: str,
        **kwargs,
    ) -> "RunEnvironment":
        """自动捕获当前环境。"""
        git_commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()

        python_version = platform.python_version()

        req_hash = ""
        req_path = Path("uv.lock") if Path("uv.lock").exists() else Path("requirements.txt")
        if req_path.exists():
            req_hash = hashlib.sha256(req_path.read_bytes()).hexdigest()

        image_digest = ""
        if docker_image:
            image_digest = subprocess.run(
                ["docker", "inspect", "--format={{.Id}}", docker_image],
                capture_output=True, text=True, check=False,
            ).stdout.strip()

        return cls(
            model_provider=model_provider,
            model_name=model_name,
            git_commit=git_commit,
            python_version=python_version,
            requirements_hash=req_hash,
            docker_image=docker_image,
            docker_image_digest=image_digest,
            **kwargs,
        )

    def save(self, path: str | Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path: str | Path) -> "RunEnvironment":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(**data)
