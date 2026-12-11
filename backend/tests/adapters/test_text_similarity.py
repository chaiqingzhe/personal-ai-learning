"""``app.adapters.text_similarity`` 单元测试（字面级近重复薄封装）。

覆盖：NFKC / 空白折叠 / casefold、相同与近重复、完全不同、空串、阈值边界与
clamp、非法阈值回落默认值。全部为纯函数测试，不触库。
"""

from __future__ import annotations

import pytest

from app.adapters.text_similarity import (
    is_near_duplicate,
    normalize_text,
    similarity,
)


# ---------------------------------------------------------------- normalize
def test_normalize_applies_nfkc_whitespace_and_casefold() -> None:
    assert normalize_text("  ＡＢＣ\u3000\t１２３  ") == "abc 123"
    assert normalize_text("Straße") == "strasse"
    assert normalize_text("ﬁle") == "file"


def test_normalize_blank_input_returns_empty() -> None:
    assert normalize_text("") == ""
    assert normalize_text("   \t\n　") == ""


# --------------------------------------------------------------- similarity
def test_identical_text_scores_100() -> None:
    assert similarity("同一段文字", "同一段文字") == pytest.approx(100.0)
    # 规范化后相等也算相同：全角/空白/大小写差异不产生扣分。
    assert similarity("　Ａ B ", "a\tb") == pytest.approx(100.0)


def test_near_duplicate_is_high_but_not_exact() -> None:
    left = "abcdefghijklmnop"
    right = "abcdefghijklmnoq"
    score = similarity(left, right)
    assert 90.0 <= score < 100.0
    assert is_near_duplicate(left, right, threshold=90.0) is True
    # 默认阈值 95，不应把一字之差误判为完全重复。
    assert is_near_duplicate(left, right) is False


def test_completely_different_text_scores_low() -> None:
    score = similarity("完全不同的内容", "毫无关联的主题")
    assert score < 85.0
    assert is_near_duplicate("完全不同的内容", "毫无关联的主题") is False


# -------------------------------------------------------------------- blanks
def test_blank_input_never_raises_and_scores_zero() -> None:
    assert similarity("", "任何内容") == 0.0
    assert similarity("任何内容", "") == 0.0
    assert similarity("   ", "任何内容") == 0.0
    assert similarity("", "") == 0.0
    assert is_near_duplicate("", "") is False
    assert is_near_duplicate("   ", "任何内容") is False


# ------------------------------------------------------------- threshold edge
def test_threshold_is_inclusive_at_boundary() -> None:
    text = "同一段文字"
    assert is_near_duplicate(text, text, threshold=100.0) is True
    assert is_near_duplicate(text, text, threshold=100.5) is True  # clamp → 100


def test_threshold_is_clamped_to_valid_range() -> None:
    # 150 clamp 到 100：93.75 分的字面近似不算重复。
    assert is_near_duplicate("abcdefghijklmnop", "abcdefghijklmnoq", threshold=150) is False
    # -1 clamp 到 0：非空文本的任意分数都达到阈值。
    assert is_near_duplicate("abc", "xyz", threshold=-1) is True


def test_invalid_threshold_falls_back_to_default() -> None:
    # 默认 95：完全不同的一对（0 分）不应被判为近重复。
    assert is_near_duplicate("abc", "xyz", threshold=None) is False
    assert is_near_duplicate("abc", "xyz", threshold="not-a-number") is False
