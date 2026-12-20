"""在 DAG 依赖边上压缩过程叙述，保留每份产出、核心结论和完整代码块（14.15）。"""
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

CORE_MARK = "【核心结论】"
DETAIL_MARK = "【过程细节】"
OUTPUT_CONVENTION = f"""## 输出约定（供下游任务使用）
如果你的输出超过 30 行，请按下面的结构组织：
{CORE_MARK}
下游任务必须知道的最终结论、最终版代码和改动过的文件路径。要完整，不要省略代码。
{DETAIL_MARK}
分析过程、尝试记录和中间输出等。
输出较短时不需要使用这两个标记。"""

# 支持长围栏和未闭合的代码块；代码里的标记是字面量，不参与分节。
_CODE_BLOCK_RE = re.compile(r"(`{3,}|~{3,}).*?(?:\1|\Z)", re.S)
_MARK_RE = re.compile(f"({CORE_MARK}|{DETAIL_MARK})")
RelevanceFn = Callable[[str, list[str]], list[float]]


@dataclass
class CompactedPart:
    dep_id: str
    original_chars: int
    kept_chars: int
    truncated: bool


@dataclass
class CompactionReport:
    context: dict[str, str]
    parts: list[CompactedPart] = field(default_factory=list)

    @property
    def truncated_ids(self) -> list[str]:
        return [p.dep_id for p in self.parts if p.truncated]

    @property
    def original_chars(self) -> int:
        return sum(p.original_chars for p in self.parts)

    @property
    def kept_chars(self) -> int:
        return sum(p.kept_chars for p in self.parts)

    @property
    def saved_chars(self) -> int:
        return self.original_chars - self.kept_chars


def _segments(text: str) -> list[tuple[bool, str]]:
    """按原文顺序拆成 (是否代码块, 文本)。"""
    segments = []
    pos = 0
    for match in _CODE_BLOCK_RE.finditer(text):
        if pos < match.start():
            segments.append((False, text[pos:match.start()]))
        segments.append((True, match[0]))
        pos = match.end()
    if pos < len(text):
        segments.append((False, text[pos:]))
    return segments


def split_sections(text: str) -> tuple[str, str]:
    """返回 (核心结论, 其余内容)。没有自标注时，仍由后续步骤保护代码块。"""
    if CORE_MARK not in text:
        return "", text

    core, rest = [], []
    target = rest
    for is_code, segment in _segments(text):
        if is_code:
            target.append(segment)
            continue
        for part in _MARK_RE.split(segment):
            if part == CORE_MARK:
                target = core
            elif part == DETAIL_MARK:
                target = rest
            target.append(part)
    return "".join(core).strip(), "".join(rest)


def _placeholder(dep_id: str, omitted: int) -> str:
    return (
        f"\n…（前置任务 {dep_id} 的过程叙述已省略 {omitted} 字；"
        f'如需原文，请调用 get_prior_output(task_id="{dep_id}")）…\n'
    )


def compact_one(dep_id: str, text: str, budget: int, narrative_floor: int = 600) -> tuple[str, bool]:
    """仅截断叙述的中间部分。核心、代码和叙述保底优先于字符预算。"""
    if len(text) <= budget:
        return text, False

    core, rest = split_sections(text)
    segments = _segments(rest)
    code_chars = sum(len(s) for is_code, s in segments if is_code)
    narrative_chars = len(rest) - code_chars
    available = max(narrative_floor, budget - len(core) - code_chars)
    if narrative_chars <= available:
        return text, False

    # 在不含代码的叙述流上取首 70% 和尾 30%，跨过任意多个代码块也只提示一次。
    head = int(available * 0.7)
    tail_start = narrative_chars - (available - head)
    out = [core, "\n\n"] if core else []
    pos = 0
    for is_code, segment in segments:
        if is_code:
            out.append(segment)
            continue
        end = pos + len(segment)
        if pos < head:
            out.append(segment[:head - pos])
        if pos <= head < end:
            out.append(_placeholder(dep_id, tail_start - head))
        elif head < pos < tail_start:
            out.append("\n")  # 中间叙述被完全省略时，避免相邻代码围栏粘连
        if end > tail_start:
            out.append(segment[max(0, tail_start - pos):])
        pos = end

    compacted = "".join(out)
    # 刚刚超预算时，一行回溯提示可能比省下的正文还长。
    return (compacted, True) if len(compacted) < len(text) else (text, False)


def embedding_relevance(task: str, texts: list[str]) -> list[float]:
    """复用知识库的归一化向量，点积即 cosine；仅多份长上下文需要加载模型。"""
    from tools.builtin.knowledge_base import _embed

    query, *vectors = _embed([task[:2000]] + [text[:2000] for text in texts])
    return [max(0.0, math.sumprod(query, vector)) for vector in vectors]


def allocate_budgets(
    task: str,
    raw_context: dict[str, str],
    total_budget: int,
    min_per_dep: int,
    relevance_fn: RelevanceFn | None = None,
) -> dict[str, int]:
    """短产出只占实际长度，剩余预算按相关性分配。相关性不能取消依赖。"""
    sizes = {dep: len(text) for dep, text in raw_context.items()}
    if sum(sizes.values()) <= total_budget:
        return sizes

    weights = dict.fromkeys(sizes, 1.0)
    if relevance_fn is not None and len(sizes) > 1:
        try:
            scores = relevance_fn(task, list(raw_context.values()))
            if len(scores) == len(sizes) and all(math.isfinite(s) for s in scores):
                weights = {dep: max(0.1, score) for dep, score in zip(sizes, scores)}
        except Exception:
            # 相关性是可选优化，模型不可用时仍按等权分配。
            pass

    budgets = {}
    pool = total_budget
    while weights:
        total_weight = sum(weights.values())
        shares = {dep: int(pool * w / total_weight) for dep, w in weights.items()}
        # 先放行装得下的短产出，再给低权重的长产出保底；每次重新分配剩余份额。
        fixed = {d: sizes[d] for d, share in shares.items() if sizes[d] <= max(share, min_per_dep)}
        if not fixed:
            fixed = {d: min_per_dep for d, share in shares.items() if share < min_per_dep}
        if not fixed:
            budgets.update(shares)
            break
        budgets.update(fixed)
        pool -= sum(fixed.values())
        for dep in fixed:
            del weights[dep]
    return budgets


def compact_context(
    task: str,
    raw_context: dict[str, str],
    total_budget: int | None = None,
    min_per_dep: int | None = None,
    relevance_fn: RelevanceFn | None | Literal["auto"] = "auto",
) -> CompactionReport:
    """压缩单个下游任务的依赖副本。显式传入 relevance_fn=None 时使用等权分配。"""
    from core.config import settings

    if total_budget is None:
        total_budget = settings.context_budget_chars
    if min_per_dep is None:
        min_per_dep = settings.context_min_chars_per_dep
    if relevance_fn == "auto":
        relevance_fn = embedding_relevance if settings.context_compaction_use_relevance else None

    budgets = allocate_budgets(task, raw_context, total_budget, min_per_dep, relevance_fn)
    report = CompactionReport(context={})
    for dep, text in raw_context.items():
        kept, truncated = compact_one(dep, text, budgets[dep])
        report.context[dep] = kept
        report.parts.append(CompactedPart(dep, len(text), len(kept), truncated))
    return report
