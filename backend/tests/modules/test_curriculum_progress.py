"""「从这里开始」判定规则的纯函数测试（B3 验收 1 的口径）。"""

from __future__ import annotations

import pytest

from app.modules.curriculum import progress
from app.modules.curriculum.progress import first_unmastered, is_mastered
from app.modules.planning.scheduler import DEFAULT_PREREQ_FLOOR


def test_threshold_matches_planning_prereq_floor():
    """课程起点与排程的先修门槛必须是同一个数值，否则两个功能会互相打脸。"""

    assert progress.MASTERED_MIN_PROB == pytest.approx(DEFAULT_PREREQ_FLOOR)


def test_threshold_matches_planning_independent_evidence_rule():
    """``scheduler._worst_prereq_gap`` 用 ``independent < 2`` 挡证据不足。"""

    assert progress.MASTERED_MIN_INDEPENDENT == 2


def test_mastered_needs_both_probability_and_evidence():
    assert is_mastered(0.80, 2) is True
    assert is_mastered(0.80, 1) is False
    assert is_mastered(0.34, 9) is False
    assert is_mastered(None, 9) is False
    assert is_mastered(0.80, None) is False


def test_boundary_values_are_inclusive():
    assert is_mastered(progress.MASTERED_MIN_PROB, progress.MASTERED_MIN_INDEPENDENT)


def test_first_unmastered_returns_first_gap():
    assert first_unmastered(["a", "b", "c"], {"a": True, "b": False, "c": False}) == "b"


def test_first_unmastered_returns_none_when_all_mastered():
    assert first_unmastered(["a", "b"], {"a": True, "b": True}) is None


def test_first_unmastered_treats_missing_as_unmastered():
    assert first_unmastered(["a", "b"], {"a": True}) == "b"


def test_first_unmastered_handles_empty_path():
    assert first_unmastered([], {}) is None