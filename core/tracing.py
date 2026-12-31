# core/tracing.py
"""
请求级统一追踪标识：request_id / session_id / task_id / plan_version / attempt_id。

已接入 pc_monitor 时，优先复用当前 meter.current.get().key 作为 request_id，
不在同一次请求里再生成第二套请求主键。
"""
from __future__ import annotations

import contextvars
import uuid
from contextlib import contextmanager
from typing import Iterator

from opentelemetry import trace
from pc_monitor import meter

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")
session_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("session_id", default="")
task_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("task_id", default="")
plan_version_var: contextvars.ContextVar[int] = contextvars.ContextVar("plan_version", default=1)
attempt_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("attempt_id", default="")


def new_request_id() -> str:
    report = meter.current.get()
    if report is not None:
        return str(report.key)
    current = request_id_var.get()
    return current or str(uuid.uuid4())


def bind_context(
    request_id: str,
    session_id: str = "",
    task_id: str = "",
    *,
    plan_version: int | None = None,
    attempt_id: str = "",
) -> None:
    request_id_var.set(request_id)
    session_id_var.set(session_id)
    task_id_var.set(task_id)
    if plan_version is not None:
        plan_version_var.set(plan_version)
    if attempt_id:
        attempt_id_var.set(attempt_id)
    span = trace.get_current_span()
    if span is not None and span.is_recording():
        span.set_attribute("request_id", request_id)
        span.set_attribute("session_id", session_id)
        span.set_attribute("task_id", task_id)
        if plan_version is not None:
            span.set_attribute("plan_version", plan_version)
        if attempt_id:
            span.set_attribute("attempt_id", attempt_id)


@contextmanager
def scoped_context(
    *,
    request_id: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    plan_version: int | None = None,
    attempt_id: str | None = None,
) -> Iterator[str]:
    rid = request_id if request_id is not None else new_request_id()
    sid = session_id if session_id is not None else session_id_var.get()
    tid = task_id if task_id is not None else task_id_var.get()
    pv = plan_version if plan_version is not None else plan_version_var.get()
    aid = attempt_id if attempt_id is not None else attempt_id_var.get()

    tok_r = request_id_var.set(rid)
    tok_s = session_id_var.set(sid)
    tok_t = task_id_var.set(tid)
    tok_p = plan_version_var.set(pv)
    tok_a = attempt_id_var.set(aid)
    span = trace.get_current_span()
    if span is not None and span.is_recording():
        span.set_attribute("request_id", rid)
        if sid:
            span.set_attribute("session_id", sid)
        if tid:
            span.set_attribute("task_id", tid)
        span.set_attribute("plan_version", pv)
        if aid:
            span.set_attribute("attempt_id", aid)
    try:
        yield rid
    finally:
        request_id_var.reset(tok_r)
        session_id_var.reset(tok_s)
        task_id_var.reset(tok_t)
        plan_version_var.reset(tok_p)
        attempt_id_var.reset(tok_a)


def get_request_id() -> str:
    return request_id_var.get()


def get_session_id() -> str:
    return session_id_var.get()


def get_task_id() -> str:
    return task_id_var.get()


def get_plan_version() -> int:
    return plan_version_var.get()
