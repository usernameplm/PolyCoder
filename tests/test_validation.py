# tests/test_validation.py
import pytest
from core.validation import (
    ValidationError,
    validate_relative_path,
    validate_session_id,
    validate_upload_name,
)


# ── session_id 正常场景 ───────────────────────────────────────────────
@pytest.mark.parametrize("value", [
    "abc",
    "session_123",
    "user-001",
    "a.b.c",
    "A" * 128,
])
def test_session_id_accepts_valid(value):
    assert validate_session_id(value) == value


# ── session_id 异常场景 ───────────────────────────────────────────────
@pytest.mark.parametrize("value", [
    "",
    "   ",
    None,
    123,
])
def test_session_id_rejects_empty_or_non_string(value):
    with pytest.raises(ValidationError):
        validate_session_id(value)


@pytest.mark.parametrize("value", [
    "A" * 129,
    "a" * 256,
    "../../etc/passwd",
    "session/id",
    "session\\id",
    "session id",
    "session\x00id",
    "session\nid",
    "session\tid",
    "会话ID",
])
def test_session_id_rejects_invalid(value):
    with pytest.raises(ValidationError):
        validate_session_id(value)


# ── relative_path 正常场景 ────────────────────────────────────────────
@pytest.mark.parametrize("value", [
    "src/main.py",
    "a/b/c/d.txt",
    ".hidden/file",
    "file_with_underscore.py",
])
def test_relative_path_accepts_valid(value):
    assert str(validate_relative_path(value)) == value


# ── relative_path 异常场景 ────────────────────────────────────────────
@pytest.mark.parametrize("value", [
    "/etc/passwd",
    "/absolute/path",
    "../outside.txt",
    "a/../../outside.txt",
    "..",
    "a/..",
])
def test_relative_path_rejects_traversal_or_absolute(value):
    with pytest.raises(ValidationError):
        validate_relative_path(value)


def test_relative_path_rejects_overlong():
    with pytest.raises(ValidationError):
        validate_relative_path("a" * 513)


def test_relative_path_rejects_empty():
    with pytest.raises(ValidationError):
        validate_relative_path("")


# ── upload_name 正常场景 ──────────────────────────────────────────────
@pytest.mark.parametrize("value", [
    "report.pdf",
    "设计文档.docx",
    "API 规范-v1.2.md",
    "file(1).txt",
])
def test_upload_name_accepts_valid(value):
    assert validate_upload_name(value) == value


# ── upload_name 异常场景 ──────────────────────────────────────────────
@pytest.mark.parametrize("value", [
    "a/b.txt",
    "a\\b.txt",
    "a\x00b.txt",
    "a\nb.txt",
    "a\rb.txt",
])
def test_upload_name_rejects_illegal_chars(value):
    with pytest.raises(ValidationError):
        validate_upload_name(value)


def test_upload_name_rejects_overlong():
    with pytest.raises(ValidationError):
        validate_upload_name("a" * 256)


def test_upload_name_rejects_empty():
    with pytest.raises(ValidationError):
        validate_upload_name("")
