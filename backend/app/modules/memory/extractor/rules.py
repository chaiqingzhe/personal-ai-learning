"""规则式记忆候选抽取（阶段 3B）：确定性、无第三方依赖、只产出候选。

契约要求 ``ai_extraction`` **不得单独支撑** ``accepted``，``user_utterance``
亦需用户确认。因此本模块产出的 :class:`ExtractedCandidate` **只是候选**，
必须经用户确认后才可进入 accepted 治理流程；本模块不做 LLM、不接网关、
不写库、不做 HTTP，也不做语义理解——只识别少量明确句式。

``fact_type`` 严格取自 :data:`app.modules.memory.models.MEMORY_FACT_TYPES`；
``confidence`` 是每条规则固定的启发值（未校准），仅用于观测与排序提示，
不可直接当作可靠性。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Final

from app.modules.memory.models import MEMORY_FACT_TYPES

#: 内容归一化时要剥掉的结尾标点（NFKC 之后仍保留的字符）。
_TRAILING_PUNCTUATION: Final = "。！？!?.;；,，"

#: 固定启发值：显式偏好/目标/风格更高，约束/困难/习惯稍低；均未校准。
_CONFIDENCE_HIGH: Final = 0.6
_CONFIDENCE_MEDIUM: Final = 0.5


@dataclass(frozen=True, slots=True)
class ExtractedCandidate:
    """一条规则抽出的记忆候选（未确认、未校准、未落库）。

    Attributes:
        fact_type: 受控事实类型，必为 ``MEMORY_FACT_TYPES`` 之一。
        content: NFKC + 折叠空白 + 去首尾空白与结尾标点后的候选内容。
        pattern: 规则 id（稳定，便于观测与回归）。
        confidence: 该规则的固定启发值，未校准。
        span: 捕获片段在原文中的字符区间 ``[start, end)``，可直接切片回原文。
    """

    fact_type: str
    content: str
    pattern: str
    confidence: float
    span: tuple[int, int]


@dataclass(frozen=True, slots=True)
class _Rule:
    """内部规则描述：规则 id + 事实类型 + 固定置信度 + 已编译正则。"""

    pattern: str
    fact_type: str
    confidence: float
    regex: re.Pattern[str]


def _compile(expression: str, *, ignore_case: bool = False) -> re.Pattern[str]:
    """编译规则正则；英文规则忽略大小写，不跨行匹配（逐行可重复命中）。"""

    flags = re.IGNORECASE if ignore_case else 0
    return re.compile(expression, flags)


#: 规则清单；顺序即「同 span 时的次要排序」之前的收集顺序，最终仍按 span 排序。
#: 每条正则都恰好含 1 个捕获组，``span`` 指向该组。
_RULES: Final[tuple[_Rule, ...]] = (
    _Rule(
        pattern="rule.preference.zh",
        fact_type="preference",
        confidence=_CONFIDENCE_HIGH,
        regex=_compile(r"我(?:更|最|很)?喜欢(?:学习|做|用|看)?(.+)"),
    ),
    _Rule(
        pattern="rule.preference.en",
        fact_type="preference",
        confidence=_CONFIDENCE_HIGH,
        regex=_compile(r"I (?:really )?like (.+)", ignore_case=True),
    ),
    _Rule(
        pattern="rule.goal.zh",
        fact_type="goal",
        confidence=_CONFIDENCE_HIGH,
        regex=_compile(r"我的?(?:学习)?目标(?:是|为)(.+)"),
    ),
    _Rule(
        pattern="rule.goal.en",
        fact_type="goal",
        confidence=_CONFIDENCE_HIGH,
        regex=_compile(r"my goal is (.+)", ignore_case=True),
    ),
    _Rule(
        pattern="rule.constraint.zh",
        fact_type="constraint",
        confidence=_CONFIDENCE_MEDIUM,
        regex=_compile(r"我(?:不能|无法|没办法|没有时间)(.+)"),
    ),
    _Rule(
        pattern="rule.constraint.en",
        fact_type="constraint",
        confidence=_CONFIDENCE_MEDIUM,
        regex=_compile(
            r"I (?:can't|cannot|don't have time to) (.+)", ignore_case=True
        ),
    ),
    _Rule(
        pattern="rule.difficulty.zh",
        fact_type="difficulty",
        confidence=_CONFIDENCE_MEDIUM,
        regex=_compile(r"我(?:在|对)?(.+?)(?:感到|觉得)?(?:很)?(?:困难|吃力|不会|学不懂)"),
    ),
    _Rule(
        pattern="rule.difficulty.en.struggle",
        fact_type="difficulty",
        confidence=_CONFIDENCE_MEDIUM,
        regex=_compile(r"I struggle with (.+)", ignore_case=True),
    ),
    _Rule(
        pattern="rule.difficulty.en.find",
        fact_type="difficulty",
        confidence=_CONFIDENCE_MEDIUM,
        regex=_compile(r"I find (.+) difficult", ignore_case=True),
    ),
    _Rule(
        pattern="rule.habit.zh",
        fact_type="habit",
        confidence=_CONFIDENCE_MEDIUM,
        regex=_compile(r"我(?:习惯|经常|总是)(.+)"),
    ),
    _Rule(
        pattern="rule.habit.en",
        fact_type="habit",
        confidence=_CONFIDENCE_MEDIUM,
        regex=_compile(r"I usually (.+)", ignore_case=True),
    ),
    _Rule(
        pattern="rule.style.zh",
        fact_type="style",
        confidence=_CONFIDENCE_HIGH,
        regex=_compile(r"我(?:倾向于|更喜欢)(?:用|通过)?(.+)"),
    ),
)

#: 导入期自检：任何规则的事实类型越界都属于编码错误，直接失败。
assert {rule.fact_type for rule in _RULES} <= set(MEMORY_FACT_TYPES)


def _normalize(raw: str) -> str:
    """内容归一化：NFKC → 折叠所有空白 → 去首尾空白与结尾标点。

    Args:
        raw: 原文中捕获到的片段。

    Returns:
        可读的候选内容；可能为空串（由调用方按长度丢弃）。
    """

    normalized = unicodedata.normalize("NFKC", raw)
    collapsed = " ".join(normalized.split())
    stripped = collapsed.rstrip(_TRAILING_PUNCTUATION)
    return stripped.strip()


class RuleBasedExtractor:
    """确定性规则抽取器：只做句式匹配，不理解语义、不写库。

    抽取结果是 ``ai_extraction`` 来源的 **candidate**，必须经用户确认后才可
    进入 accepted 治理流程。
    """

    def __init__(
        self,
        *,
        min_chars: int = 2,
        max_chars: int = 200,
        max_candidates: int = 10,
    ) -> None:
        """配置内容长度区间与候选数量上限。

        Args:
            min_chars: 归一化内容的最小字符数，小于则丢弃。
            max_chars: 归一化内容的最大字符数，大于则丢弃。
            max_candidates: 单次抽取最多返回的候选数。
        """

        self._min_chars = max(1, int(min_chars))
        self._max_chars = max(self._min_chars, int(max_chars))
        self._max_candidates = max(1, int(max_candidates))

    def extract(self, text: str) -> list[ExtractedCandidate]:
        """从一段用户文本中抽取候选，按原文位置排序。

        Args:
            text: 用户原文；空串或纯空白返回 ``[]``。

        Returns:
            去重（同 ``(fact_type, content)`` 保留最靠前者）、按
            ``(span[0], fact_type)`` 排序、并截断到 ``max_candidates`` 的候选列表。
            无匹配时返回 ``[]``，任何情况下都不抛异常。
        """

        if not text or not text.strip():
            return []

        collected: list[ExtractedCandidate] = []
        for rule in _RULES:
            # ``finditer`` 不跨行：多行文本中同一句式可多次命中，供去重/截断。
            for match in rule.regex.finditer(text):
                start, end = match.span(1)
                if start < 0 or end <= start:
                    continue
                content = _normalize(text[start:end])
                if not (self._min_chars <= len(content) <= self._max_chars):
                    continue
                collected.append(
                    ExtractedCandidate(
                        fact_type=rule.fact_type,
                        content=content,
                        pattern=rule.pattern,
                        confidence=rule.confidence,
                        span=(start, end),
                    )
                )

        collected.sort(key=lambda candidate: (candidate.span[0], candidate.fact_type))

        deduplicated: list[ExtractedCandidate] = []
        seen: set[tuple[str, str]] = set()
        for candidate in collected:
            key = (candidate.fact_type, candidate.content)
            if key in seen:
                continue
            seen.add(key)
            deduplicated.append(candidate)
            if len(deduplicated) >= self._max_candidates:
                break
        return deduplicated


__all__ = ["ExtractedCandidate", "RuleBasedExtractor"]
