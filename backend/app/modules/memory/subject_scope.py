"""学科范围写入口径（阶段 5A）：归一化 + 受控谓词词表。

学科不是 ``space_id``，也不是独立主体表：它是**归一化字符串**。写入学科级 /
知识点级断言时，同一份归一化值会落到
``subject_type/subject_id/subject_key`` 三元组与 ``academic_subject`` 列。
"""

from __future__ import annotations

import re
import unicodedata
from uuid import UUID

from app.kernel.errors import ValidationFailed
from app.modules.memory.models import MEMORY_FACT_TYPES

#: 允许写入的断言范围；``user`` 继续走旧 ``POST /facts``。
SCOPE_SUBJECT = "subject"
SCOPE_KNOWLEDGE_POINT = "knowledge_point"
SUBJECT_SCOPES: tuple[str, ...] = (SCOPE_SUBJECT, SCOPE_KNOWLEDGE_POINT)

#: 学科级 / 知识点级允许的谓词（按 ``fact_type`` 分组）。
#: I3 槽位是 ``(subject_key, predicate)``；学科级同一个 ``subject_key`` 下
#: 不同偏好维度必须用不同谓词，否则第二条会撞槽位（409 ``slot_occupied``）。
SUBJECT_PREDICATES: dict[str, tuple[str, ...]] = {
    "preference": (
        "preferred_learning_style",
        "preferred_example_order",
        "preferred_practice_mode",
        "preferred_session_length",
        "prefers",
    ),
    "goal": ("aims_for", "avoids"),
    "difficulty": ("difficulty_in",),
    "habit": ("has_habit",),
    "constraint": ("constrained_by",),
    "style": ("learning_style",),
    "other": ("noted",),
}

#: 谓词形态（doc §4.1）：``^[a-z][a-z0-9_]{0,119}$``。
PREDICATE_RE = re.compile(r"^[a-z][a-z0-9_]{0,119}$")

__all__ = [
    "PREDICATE_RE",
    "SCOPE_KNOWLEDGE_POINT",
    "SCOPE_SUBJECT",
    "SUBJECT_PREDICATES",
    "SUBJECT_SCOPES",
    "normalize_academic_subject",
    "validate_subject_write",
]


def normalize_academic_subject(raw: str) -> str:
    """NFKC → 折叠空白 → casefold → 长度/字符校验。

    示例：``" 数学 "`` → ``"数学"``；``"Mathematics"`` → ``"mathematics"``；
    ``"数学:代数"`` → 422 ``invalid_subject``。不做任何语义映射。
    """

    text = unicodedata.normalize("NFKC", raw)
    text = " ".join(text.split())
    text = text.casefold()
    if not (1 <= len(text) <= 64):
        raise ValidationFailed("invalid_subject", "学科长度必须在 1..64")
    if ":" in text or any(ord(ch) < 32 for ch in text):
        raise ValidationFailed("invalid_subject", "学科不能包含冒号或控制字符")
    return text


def validate_subject_write(
    *,
    scope: str,
    fact_type: str,
    predicate: str,
    knowledge_point_id: UUID | None,
) -> None:
    """校验范围 / 知识点 / 事实类型 / 谓词；失败抛 kernel ``ValidationFailed``。"""

    if scope not in SUBJECT_SCOPES:
        raise ValidationFailed(
            "validation_failed",
            "scope 只允许 subject / knowledge_point；账号级事实请使用 POST /facts",
            details={
                "scope": scope,
                "allowed": list(SUBJECT_SCOPES),
                "hint": "use POST /facts for account-level facts",
            },
        )

    if scope == SCOPE_KNOWLEDGE_POINT:
        if knowledge_point_id is None:
            raise ValidationFailed(
                "validation_failed",
                "scope=knowledge_point 必须提供 knowledge_point_id",
                details={"reason": "knowledge_point_required"},
            )
    elif knowledge_point_id is not None:
        raise ValidationFailed(
            "validation_failed",
            "scope=subject 不接受 knowledge_point_id",
            details={"reason": "unexpected_knowledge_point_id"},
        )

    if fact_type not in MEMORY_FACT_TYPES:
        raise ValidationFailed(
            "validation_failed",
            f"fact_type 必须是 {MEMORY_FACT_TYPES} 之一",
            details={"fact_type": fact_type, "allowed": list(MEMORY_FACT_TYPES)},
        )

    allowed = SUBJECT_PREDICATES.get(fact_type, ())
    if predicate not in allowed or PREDICATE_RE.match(predicate) is None:
        raise ValidationFailed(
            "predicate_not_allowed",
            "predicate 不在该事实类型允许的学科谓词词表内",
            details={
                "predicate": predicate,
                "fact_type": fact_type,
                "allowed": list(allowed),
            },
        )
