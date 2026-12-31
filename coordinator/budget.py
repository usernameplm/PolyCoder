# coordinator/budget.py
"""
请求级执行预算（18.2.10–18.2.11）。

单个事件循环、单一调度者；检查与预留之间没有 await。
规划、摘要、局部重规划、各子 Agent 的每轮模型调用与修复轮次共用同一份账。
"""
from __future__ import annotations

import contextvars
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Budget:
    """单个事件循环、单一调度者。检查与预留之间没有 await。"""
    max_tokens: int
    max_tasks: int
    spent_tokens: int = 0
    spent_tasks: int = 0
    reservations: dict[str, int] = field(default_factory=dict)

    @property
    def available(self) -> int:
        return self.max_tokens - self.spent_tokens - sum(self.reservations.values())

    def start_task(self) -> None:
        if self.spent_tasks >= self.max_tasks or self.available <= 0:
            raise BudgetExceeded("不能启动新节点")
        self.spent_tasks += 1

    def reserve(self, call_id: str, input_bound: int, output_limit: int) -> None:
        if not call_id or call_id in self.reservations or input_bound < 0 or output_limit <= 0:
            raise ValueError("无效的调用编号或预留额度")
        amount = input_bound + output_limit
        if amount > self.available:
            raise BudgetExceeded("剩余预算不足")
        self.reservations[call_id] = amount

    def settle(self, call_id: str, actual: int | None) -> None:
        if actual is not None and actual < 0:
            raise ValueError("用量不能为负")
        reserved = self.reservations.pop(call_id)
        # 已发出但用量未知时保守扣除预留值，不能当成免费调用。
        self.spent_tokens += reserved if actual is None else actual
        if self.available < 0:
            raise BudgetExceeded("实耗超过预估，保留账单并停止后续调用")


current_budget: contextvars.ContextVar[Budget | None] = contextvars.ContextVar(
    "current_budget", default=None
)


@contextmanager
def bind_budget(budget: Budget | None) -> Iterator[Budget | None]:
    token = current_budget.set(budget)
    try:
        yield budget
    finally:
        current_budget.reset(token)


def reserve_model_call(
    input_bound: int,
    desired_output_limit: int,
    budget: Budget | None = None,
) -> tuple[str | None, int]:
    """在发起模型调用前预留额度，并将实际 max_tokens 限制在剩余可用额度内。"""
    active = budget if budget is not None else current_budget.get()
    if active is None:
        return None, desired_output_limit
    remaining_for_output = active.available - max(0, input_bound)
    if remaining_for_output <= 0:
        raise BudgetExceeded("剩余预算不足")
    effective_output = min(desired_output_limit, remaining_for_output)
    if effective_output <= 0:
        raise BudgetExceeded("剩余预算不足")
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    active.reserve(call_id, max(0, input_bound), effective_output)
    return call_id, effective_output


def settle_model_call(
    call_id: str | None,
    actual_tokens: int | None,
    budget: Budget | None = None,
) -> None:
    """结算一次模型调用；失败或取消导致 actual_tokens=None 时保守按预留额扣减。"""
    if call_id is None:
        return
    active = budget if budget is not None else current_budget.get()
    if active is None or call_id not in active.reservations:
        return
    active.settle(call_id, actual_tokens)
