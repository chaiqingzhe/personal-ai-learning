"""学科归一化与受控谓词词表（阶段 5A）。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.kernel.errors import ValidationFailed
from app.modules.memory.subject_scope import (
    SCOPE_KNOWLEDGE_POINT,
    SCOPE_SUBJECT,
    normalize_academic_subject,
    validate_subject_write,
)


def _code(exc: pytest.ExceptionInfo[ValidationFailed]) -> str:
    return exc.value.code


# ------------------------------------------------------------------ 归一化
def test_normalize_chinese_keeps_text_and_strips() -> None:
    assert normalize_academic_subject(" 数学 ") == "数学"
    assert normalize_academic_subject("数学\t 代数") == "数学 代数"


def test_normalize_collapses_whitespace() -> None:
    assert normalize_academic_subject("  Mathematics   Advanced  ") == (
        "mathematics advanced"
    )


def test_normalize_casefolds_ascii_but_not_chinese() -> None:
    assert normalize_academic_subject("Mathematics") == "mathematics"
    assert normalize_academic_subject("数学") == "数学"


def test_normalize_applies_nfkc() -> None:
    # 全角拉丁字母 → ASCII；全角冒号 → ASCII 冒号（随后被拒绝）。
    assert normalize_academic_subject("Ｍａｔｈ") == "math"
    with pytest.raises(ValidationFailed) as exc:
        normalize_academic_subject("数学：代数")
    assert _code(exc) == "invalid_subject"


@pytest.mark.parametrize("raw", ["数学:代数", "math:algebra", "数学\x00"])
def test_normalize_rejects_colon_and_control_chars(raw: str) -> None:
    with pytest.raises(ValidationFailed) as exc:
        normalize_academic_subject(raw)
    assert _code(exc) == "invalid_subject"
    assert "冒号或控制字符" in exc.value.message


@pytest.mark.parametrize("raw", ["", "   "])
def test_normalize_rejects_empty(raw: str) -> None:
    with pytest.raises(ValidationFailed) as exc:
        normalize_academic_subject(raw)
    assert _code(exc) == "invalid_subject"


def test_normalize_length_boundary() -> None:
    assert normalize_academic_subject("a" * 64) == "a" * 64
    with pytest.raises(ValidationFailed) as exc:
        normalize_academic_subject("a" * 65)
    assert _code(exc) == "invalid_subject"


# -------------------------------------------------------------- 写入口径
def test_validate_accepts_subject_and_kp_scopes() -> None:
    validate_subject_write(
        scope=SCOPE_SUBJECT,
        fact_type="preference",
        predicate="preferred_example_order",
        knowledge_point_id=None,
    )
    validate_subject_write(
        scope=SCOPE_KNOWLEDGE_POINT,
        fact_type="difficulty",
        predicate="difficulty_in",
        knowledge_point_id=uuid4(),
    )


def test_validate_rejects_user_scope_with_hint() -> None:
    with pytest.raises(ValidationFailed) as exc:
        validate_subject_write(
            scope="user",
            fact_type="preference",
            predicate="prefers",
            knowledge_point_id=None,
        )
    assert _code(exc) == "validation_failed"
    assert exc.value.details is not None
    assert "POST /facts" in exc.value.details["hint"]


def test_validate_requires_kp_for_kp_scope_and_rejects_it_for_subject() -> None:
    with pytest.raises(ValidationFailed) as exc:
        validate_subject_write(
            scope=SCOPE_KNOWLEDGE_POINT,
            fact_type="preference",
            predicate="prefers",
            knowledge_point_id=None,
        )
    assert _code(exc) == "validation_failed"
    assert exc.value.details == {"reason": "knowledge_point_required"}

    with pytest.raises(ValidationFailed) as exc:
        validate_subject_write(
            scope=SCOPE_SUBJECT,
            fact_type="preference",
            predicate="prefers",
            knowledge_point_id=uuid4(),
        )
    assert _code(exc) == "validation_failed"
    assert exc.value.details == {"reason": "unexpected_knowledge_point_id"}


def test_validate_rejects_unknown_fact_type() -> None:
    with pytest.raises(ValidationFailed) as exc:
        validate_subject_write(
            scope=SCOPE_SUBJECT,
            fact_type="not_a_type",
            predicate="prefers",
            knowledge_point_id=None,
        )
    assert _code(exc) == "validation_failed"
    assert exc.value.details["allowed"]


def test_validate_rejects_predicate_not_allowed() -> None:
    with pytest.raises(ValidationFailed) as exc:
        validate_subject_write(
            scope=SCOPE_SUBJECT,
            fact_type="preference",
            predicate="difficulty_in",
            knowledge_point_id=None,
        )
    assert _code(exc) == "predicate_not_allowed"
    assert exc.value.details["allowed"] == [
        "preferred_learning_style",
        "preferred_example_order",
        "preferred_practice_mode",
        "preferred_session_length",
        "prefers",
    ]

    with pytest.raises(ValidationFailed) as exc:
        validate_subject_write(
            scope=SCOPE_SUBJECT,
            fact_type="preference",
            predicate="Bad Predicate",
            knowledge_point_id=None,
        )
    assert _code(exc) == "predicate_not_allowed"
