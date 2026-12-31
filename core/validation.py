# core/validation.py
"""
服务端输入规范化与边界校验。

所有来自 HTTP 请求、飞书消息、知识库上传的字符串，在拼进文件路径或作为任务标识之前，
都必须先过这里的校验。宁可误拒，不可误放。
"""
from __future__ import annotations

import re
from pathlib import Path


class ValidationError(ValueError):
    """输入校验失败。"""


# 允许的标识符字符：字母、数字、下划线、短横线、点
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_\-\.]{1,128}$")


def _has_control_char(text: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def validate_session_id(session_id: str) -> str:
    """校验 session_id，返回规范化后的字符串。"""
    if not session_id or not isinstance(session_id, str):
        raise ValidationError("session_id 不能为空")
    if _has_control_char(session_id):
        raise ValidationError("session_id 包含非法控制字符")
    session_id = session_id.strip()
    if not _SAFE_ID_RE.match(session_id):
        raise ValidationError(
            "session_id 只能包含字母、数字、下划线、短横线和点，长度 1-128"
        )
    return session_id


def validate_relative_path(path: str, max_length: int = 512) -> Path:
    """校验相对路径，拒绝绝对路径和路径穿越。"""
    if not path or not isinstance(path, str):
        raise ValidationError("路径不能为空")
    if _has_control_char(path):
        raise ValidationError("路径包含非法控制字符")
    path = path.strip()
    if not path:
        raise ValidationError("路径不能为空")
    if len(path) > max_length:
        raise ValidationError(f"路径长度不能超过 {max_length}")
    if "\\" in path:
        raise ValidationError("路径中不允许反斜杠")
    p = Path(path)
    if p.is_absolute():
        raise ValidationError("不允许绝对路径")
    if not p.parts or ".." in p.parts:
        raise ValidationError("不允许路径穿越片段 '..'")
    return p


def validate_upload_name(name: str) -> str:
    """校验知识库上传文件名。"""
    if not name or not isinstance(name, str):
        raise ValidationError("文件名不能为空")
    if _has_control_char(name):
        raise ValidationError("文件名包含非法字符")
    name = name.strip()
    if not name or name in {".", ".."}:
        raise ValidationError("文件名不能为空或特殊目录名")
    if len(name) > 255:
        raise ValidationError("文件名过长")
    # 允许中文、字母、数字、常见符号，但禁止路径分隔符和控制字符
    if any(c in name for c in "/\\\x00"):
        raise ValidationError("文件名包含非法字符")
    return name
