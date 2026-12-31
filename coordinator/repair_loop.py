# coordinator/repair_loop.py
"""
有界修复状态机：记录每轮 Diff、Token 和费用，防止无限修复（18.4.4）。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum


class RepairState(str, Enum):
    BASELINE_CHECK = "baseline_check"
    REPRODUCE = "reproduce"
    PATCH = "patch"
    TARGET_TEST = "target_test"
    REGRESSION_TEST = "regression_test"
    REVIEW = "review"
    READY_FOR_HUMAN = "ready_for_human"
    DEBUG = "debug"
    FAILED = "failed"
    INFRA_ERROR = "infra_error"


@dataclass
class RepairRound:
    """一轮修复的记录。"""
    round_index: int
    patch_id: str
    unified_diff: str
    tokens_used: int
    cost: float
    test_result: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RepairContext:
    state: RepairState = RepairState.BASELINE_CHECK
    repairs_started: int = 0
    max_repairs: int = 2
    best_patch_id: str = ""
    history: list[str] = field(default_factory=list)
    rounds: list[RepairRound] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return sum(r.tokens_used for r in self.rounds)

    @property
    def total_cost(self) -> float:
        return sum(r.cost for r in self.rounds)

    def record_round(
        self,
        patch_id: str,
        unified_diff: str,
        tokens_used: int,
        cost: float,
        test_result: str = "",
    ) -> None:
        """记录一轮修复的 Diff 和成本。"""
        self.rounds.append(RepairRound(
            round_index=len(self.rounds) + 1,
            patch_id=patch_id,
            unified_diff=unified_diff,
            tokens_used=tokens_used,
            cost=cost,
            test_result=test_result,
        ))

    def next(self, event: str, *, budget_available: bool = False) -> RepairState:
        """再次进入 PATCH 时，调用方必须确认 18.2.10 的请求预算仍然足够。"""
        transitions = {
            (RepairState.BASELINE_CHECK, "ok"): RepairState.REPRODUCE,
            (RepairState.BASELINE_CHECK, "infra_error"): RepairState.INFRA_ERROR,
            (RepairState.REPRODUCE, "ok"): RepairState.PATCH,
            (RepairState.REPRODUCE, "failed"): RepairState.FAILED,
            (RepairState.PATCH, "ok"): RepairState.TARGET_TEST,
            (RepairState.PATCH, "empty"): RepairState.FAILED,
            (RepairState.TARGET_TEST, "passed"): RepairState.REGRESSION_TEST,
            (RepairState.TARGET_TEST, "failed"): RepairState.DEBUG,
            (RepairState.REGRESSION_TEST, "passed"): RepairState.REVIEW,
            (RepairState.REGRESSION_TEST, "failed"): RepairState.PATCH,
            (RepairState.REVIEW, "ok"): RepairState.READY_FOR_HUMAN,
            (RepairState.REVIEW, "blocked"): RepairState.FAILED,
            (RepairState.DEBUG, "retry"): RepairState.PATCH,
            (RepairState.DEBUG, "exhausted"): RepairState.FAILED,
        }
        for stage in (RepairState.REPRODUCE, RepairState.TARGET_TEST, RepairState.REGRESSION_TEST):
            transitions[stage, "infra_error"] = RepairState.INFRA_ERROR
        key = (self.state, event)
        if key not in transitions:
            raise ValueError(f"非法状态转移: {self.state} + {event}")
        target = transitions[key]
        if target == RepairState.PATCH and self.state != RepairState.REPRODUCE:
            if not self.can_retry() or not budget_available:
                target, event = RepairState.FAILED, "exhausted"
            else:
                self.repairs_started += 1
        self.state = target
        self.history.append(f"{key[0]} --{event}--> {self.state}")
        return self.state

    def can_retry(self) -> bool:
        return self.repairs_started < self.max_repairs
