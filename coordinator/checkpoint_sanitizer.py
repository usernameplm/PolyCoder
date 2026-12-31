# coordinator/checkpoint_sanitizer.py
"""
检查点敏感信息脱敏（19.2.3）。

在保存 RunCheckpoint 前移除敏感字段与常见 API Key / Token / 私钥明文，
保证敏感凭据绝不落入磁盘检查点。
"""
from __future__ import annotations

import re
from dataclasses import asdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from coordinator.run_checkpoint import RunCheckpoint


class CheckpointSanitizer:
    """在保存检查点前移除敏感字段。"""

    SENSITIVE_KEYS = {
        "api_key",
        "apikey",
        "token",
        "password",
        "secret",
        "private_key",
        "access_key",
        "auth_token",
        "bearer",
        "credential",
        "credentials",
    }

    SENSITIVE_PATTERNS = [
        re.compile(r"sk-ant-[a-zA-Z0-9_\-]{12,}"),          # Anthropic key
        re.compile(r"sk-[a-zA-Z0-9_\-]{20,}"),              # OpenAI / 兼容 key
        re.compile(r"ghp_[a-zA-Z0-9]{36}"),                 # GitHub personal token
        re.compile(r"AKIA[0-9A-Z]{16}"),                    # AWS access key
        re.compile(r"Bearer\s+[a-zA-Z0-9\-\._~\+/]+=*"),    # Bearer token
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    ]

    def sanitize(self, ckpt: "RunCheckpoint") -> "RunCheckpoint":
        """返回脱敏后的检查点副本。"""
        from coordinator.run_checkpoint import RunCheckpoint

        data = asdict(ckpt)
        data = self._sanitize_dict(data)
        return RunCheckpoint(**data)

    def _sanitize_dict(self, data: dict) -> dict:
        result = {}
        for key, value in data.items():
            if self._is_sensitive_key(key):
                result[key] = "***REDACTED***"
            elif isinstance(value, dict):
                result[key] = self._sanitize_dict(value)
            elif isinstance(value, list):
                result[key] = [self._sanitize_item(v) for v in value]
            elif isinstance(value, str):
                result[key] = self._sanitize_string(value)
            else:
                result[key] = value
        return result

    def _sanitize_item(self, item):
        if isinstance(item, dict):
            return self._sanitize_dict(item)
        if isinstance(item, str):
            return self._sanitize_string(item)
        return item

    def _is_sensitive_key(self, key: str) -> bool:
        return str(key).lower() in self.SENSITIVE_KEYS

    def _sanitize_string(self, text: str) -> str:
        for pattern in self.SENSITIVE_PATTERNS:
            text = pattern.sub("***REDACTED***", text)
        return text
