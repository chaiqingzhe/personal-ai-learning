"""token 预算：无 tokenizer 的字数估算 + 「整条装入或整条丢弃」的截断。

``estimate_tokens`` 刻意不引入 tiktoken / jieba 之类的依赖：CJK 字符按 1
token、其余字符按 4 个向上取整 1 token 的保守估算足以驱动预算闸门，且
SQLite/PG、国内/英文环境表现一致。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注，避免运行时循环导入
    from app.modules.memory.retriever.retriever import MemorySearchHit

#: 默认单次检索注入的 token 预算。
DEFAULT_BUDGET_TOKENS = 1200
#: 预算硬上限：调用方传更大的值也只按此上限装。
MAX_BUDGET_TOKENS = 4000

#: CJK 统一表意文字区间（不含扩展区与标点）。
_CJK_FIRST = "\u4e00"
_CJK_LAST = "\u9fff"


@dataclass(frozen=True, slots=True)
class BudgetReport:
    """一次预算裁剪的可观测结果。"""

    budget_tokens: int
    used_tokens: int
    candidate_count: int
    returned_count: int
    truncated: bool
    dropped_count: int


def estimate_tokens(text: str) -> int:
    """估算一段文本的 token 数。

    CJK 字符（``\\u4e00``–``\\u9fff``）每字 1 token；其余字符每 4 个向上取整
    1 token；空串为 0。
    """

    if not text:
        return 0
    cjk = 0
    for character in text:
        if _CJK_FIRST <= character <= _CJK_LAST:
            cjk += 1
    others = len(text) - cjk
    return cjk + (others + 3) // 4


def apply_token_budget(
    candidates: Sequence[MemorySearchHit],
    *,
    budget_tokens: int = DEFAULT_BUDGET_TOKENS,
) -> tuple[list[MemorySearchHit], BudgetReport]:
    """按输入顺序贪心装入候选，整条装入或整条丢弃。

    Args:
        candidates: 已按相关性（融合分数）排好序的候选。
        budget_tokens: 预算，clamp 到 ``[1, MAX_BUDGET_TOKENS]``。

    Returns:
        ``(装入的候选, 预算报告)``。遇到第一条装不下的候选即停止（尾部
        截断），不会截断任何单条 ``content`` 文本。
    """

    effective = max(1, min(int(budget_tokens), MAX_BUDGET_TOKENS))
    accepted: list[MemorySearchHit] = []
    used = 0
    for candidate in candidates:
        tokens = max(0, int(candidate.estimated_tokens))
        if used + tokens > effective:
            break
        accepted.append(candidate)
        used += tokens

    report = BudgetReport(
        budget_tokens=effective,
        used_tokens=used,
        candidate_count=len(candidates),
        returned_count=len(accepted),
        truncated=len(accepted) < len(candidates),
        dropped_count=len(candidates) - len(accepted),
    )
    return accepted, report


__all__ = [
    "DEFAULT_BUDGET_TOKENS",
    "MAX_BUDGET_TOKENS",
    "BudgetReport",
    "apply_token_budget",
    "estimate_tokens",
]
