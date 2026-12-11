"""``memory`` 阶段 3B 规则式抽取器测试。

只覆盖纯函数 :class:`RuleBasedExtractor`：正例句式、英文正例、归一化、
长度闸门、去重、截断、确定性与 span 一致性。抽取结果只是候选，
必须经用户确认后才能进入 accepted 治理流程（本测试不涉及治理写入）。
"""

from __future__ import annotations

import unicodedata

from app.modules.memory.extractor import ExtractedCandidate, RuleBasedExtractor
from app.modules.memory.models import MEMORY_FACT_TYPES

_PUNCTUATION = "。！？!?.;；,，"


def _extractor(**overrides: int) -> RuleBasedExtractor:
    return RuleBasedExtractor(**overrides)


def _normalized_slice(text: str, span: tuple[int, int]) -> str:
    """按抽取器口径归一化原文切片，用于校验 span 与 content 一致。"""

    raw = text[span[0] : span[1]]
    collapsed = " ".join(unicodedata.normalize("NFKC", raw).split())
    return collapsed.rstrip(_PUNCTUATION).strip()


def _single(text: str) -> ExtractedCandidate:
    candidates = _extractor().extract(text)
    assert len(candidates) == 1
    return candidates[0]


# ------------------------------------------------- 1. 中文各规则正例
def test_preference_zh() -> None:
    candidate = _single("我喜欢通过视频学习")
    assert candidate.fact_type == "preference"
    assert candidate.content == "通过视频学习"
    assert candidate.pattern == "rule.preference.zh"
    assert candidate.confidence == 0.6


def test_goal_zh() -> None:
    candidate = _single("我的目标是三个月内通过考试。")
    assert candidate.fact_type == "goal"
    assert candidate.content == "三个月内通过考试"
    assert candidate.pattern == "rule.goal.zh"
    assert candidate.confidence == 0.6


def test_constraint_zh() -> None:
    candidate = _single("我不能熬夜学习")
    assert candidate.fact_type == "constraint"
    assert candidate.content == "熬夜学习"
    assert candidate.pattern == "rule.constraint.zh"
    assert candidate.confidence == 0.5


def test_difficulty_zh() -> None:
    candidate = _single("我对数学很困难")
    assert candidate.fact_type == "difficulty"
    assert candidate.content == "数学"
    assert candidate.pattern == "rule.difficulty.zh"
    assert candidate.confidence == 0.5


def test_habit_zh() -> None:
    candidate = _single("我习惯早上背单词")
    assert candidate.fact_type == "habit"
    assert candidate.content == "早上背单词"
    assert candidate.pattern == "rule.habit.zh"
    assert candidate.confidence == 0.5


def test_style_zh() -> None:
    candidate = _single("我倾向于用思维导图整理知识")
    assert candidate.fact_type == "style"
    assert candidate.content == "思维导图整理知识"
    assert candidate.pattern == "rule.style.zh"
    assert candidate.confidence == 0.6


# ------------------------------------------------------- 2. 英文基本正例
def test_preference_en() -> None:
    candidate = _single("I really like learning through projects.")
    assert candidate.fact_type == "preference"
    assert candidate.content == "learning through projects"
    assert candidate.pattern == "rule.preference.en"


def test_goal_en() -> None:
    candidate = _single("My goal is to pass the exam.")
    assert candidate.fact_type == "goal"
    assert candidate.content == "to pass the exam"
    assert candidate.pattern == "rule.goal.en"


def test_constraint_en() -> None:
    candidate = _single("I cannot focus at night.")
    assert candidate.fact_type == "constraint"
    assert candidate.content == "focus at night"
    assert candidate.pattern == "rule.constraint.en"


def test_difficulty_en() -> None:
    struggle = _single("I struggle with time management.")
    assert struggle.fact_type == "difficulty"
    assert struggle.content == "time management"
    assert struggle.pattern == "rule.difficulty.en.struggle"

    find = _single("I find grammar difficult.")
    assert find.fact_type == "difficulty"
    assert find.content == "grammar"
    assert find.pattern == "rule.difficulty.en.find"


def test_habit_en() -> None:
    candidate = _single("I usually study in the morning.")
    assert candidate.fact_type == "habit"
    assert candidate.content == "study in the morning"
    assert candidate.pattern == "rule.habit.en"


def test_no_match_and_blank_inputs_return_empty() -> None:
    extractor = _extractor()
    assert extractor.extract("今天天气不错。") == []
    assert extractor.extract("") == []
    assert extractor.extract("   \n\t  ") == []


# ------------------------------------------- 3. 标点/空白归一化 + 长度闸门
def test_normalization_of_punctuation_and_whitespace() -> None:
    candidate = _single("我喜欢  ＶＩＳＵＡＬ   学习！")
    assert candidate.content == "VISUAL 学习"
    assert candidate.content == _normalized_slice(
        "我喜欢  ＶＩＳＵＡＬ   学习！", candidate.span
    )


def test_too_short_content_is_dropped() -> None:
    # 捕获组只有 1 个字符，低于默认 min_chars=2。
    assert _extractor().extract("我喜欢a") == []


def test_too_long_content_is_dropped() -> None:
    assert _extractor().extract("我喜欢" + "长" * 201) == []


# --------------------------------------------------- 4. 去重与数量截断
def test_duplicate_candidates_are_deduplicated() -> None:
    candidates = _extractor().extract("我喜欢跑步\n我喜欢跑步")
    assert len(candidates) == 1
    assert candidates[0].content == "跑步"


def test_max_candidates_truncates_results() -> None:
    candidates = _extractor(max_candidates=2).extract(
        "我喜欢跑步\n我喜欢游泳\n我喜欢爬山"
    )
    assert [candidate.content for candidate in candidates] == ["跑步", "游泳"]


# --------------------------------------- 5. 确定性 + span 一致性 + 类型受控
_MULTILINE_TEXT = (
    "我喜欢通过视频学习。\n"
    "我的目标是三个月内通过考试。\n"
    "我不能熬夜学习。\n"
    "我对数学很困难。\n"
    "我习惯早上背单词。\n"
    "我倾向于用思维导图整理知识。\n"
    "I usually study in the morning."
)


def test_extraction_is_deterministic() -> None:
    extractor = _extractor()
    assert extractor.extract(_MULTILINE_TEXT) == extractor.extract(_MULTILINE_TEXT)


def test_every_span_matches_its_content() -> None:
    for candidate in _extractor().extract(_MULTILINE_TEXT):
        assert _normalized_slice(_MULTILINE_TEXT, candidate.span) == candidate.content


def test_fact_types_are_within_controlled_enum() -> None:
    candidates = _extractor().extract(_MULTILINE_TEXT)
    assert candidates
    assert {candidate.fact_type for candidate in candidates} <= set(MEMORY_FACT_TYPES)


def test_results_are_sorted_by_position() -> None:
    candidates = _extractor().extract(_MULTILINE_TEXT)
    positions = [(candidate.span[0], candidate.fact_type) for candidate in candidates]
    assert positions == sorted(positions)
