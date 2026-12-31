# persistence/utils.py
"""持久化层的通用小工具：时间、截断、脱敏、JSON 序列化、trace_id、标题（20.6）。"""
import json
import time
from typing import Any

from opentelemetry import trace

_SENSITIVE_KEYS = {
    "api_key", "apikey", "password", "passwd", "secret", "token",
    "access_token", "refresh_token", "authorization", "cookie",
}
_SENSITIVE_SUFFIXES = ("_api_key", "_secret", "_password", "_token")


def now() -> float:
    """统一的时间戳：Unix 秒（浮点数）。"""
    return time.time()


def clip(text: str | None, limit: int) -> tuple[str, bool]:
    """截断长文本：保留头部 70% + 尾部 30%，中间插入省略标记。返回 (结果, 是否截断)。"""
    if text is None:
        return "", False
    if limit <= 0 or len(text) <= limit:
        return text, False
    head = int(limit * 0.7)
    tail = limit - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n…[已省略 {omitted} 字符]…\n{text[-tail:]}", True


def _is_sensitive(key: Any) -> bool:
    k = str(key).lower().replace("-", "_")
    return k in _SENSITIVE_KEYS or k.endswith(_SENSITIVE_SUFFIXES)


def redact(obj: Any) -> Any:
    """递归脱敏：敏感键名对应的值替换为 ***。只处理 dict/list，其他类型原样返回。"""
    if isinstance(obj, dict):
        return {k: ("***" if _is_sensitive(k) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def to_json(obj: Any, limit: int) -> tuple[str, bool]:
    """脱敏 → 序列化 → 截断。序列化失败时退回 str(obj)，保证一定能写进库。"""
    try:
        raw = json.dumps(redact(obj), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        raw = str(obj)
    return clip(raw, limit)


def parse_json(text: str | None) -> Any:
    """反序列化库里的 JSON 字段；被截断时不抛异常，原样返回字符串。"""
    if text is None:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def current_trace_id() -> str:
    """取当前 OpenTelemetry span 的 trace_id（32 位十六进制）。没有激活的 span 时返回空串。"""
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx and ctx.is_valid else ""


def make_title(text: str, max_len: int = 30) -> str:
    """用首条消息的第一行生成会话标题。"""
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if not first_line:
        return "新对话"
    return first_line if len(first_line) <= max_len else first_line[:max_len] + "…"
