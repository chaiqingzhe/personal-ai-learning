"""Question selection contract (project book 5.1 / 5.2)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from app.kernel.contracts.context import RequestContext


@dataclass(frozen=True, slots=True)
class QuestionCandidate:
    question_id: UUID
    difficulty: float
    knowledge_point_ids: tuple[UUID, ...] = ()
    stage_tag: str | None = None
    quality_grade: str | None = None
    #: Wave 1 统计标定难度（IRT 等）；选择器在开关开启时才消费。
    statistical_difficulty: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SelectionLimits:
    count: int = 10
    difficulty_range: tuple[float, float] = (0.0, 1.0)
    max_per_knowledge_point: int | None = None
    exclude_question_ids: frozenset[UUID] = frozenset()
    require_stage_match: bool = True
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SelectedQuestion:
    question_id: UUID
    score: float
    reason: str
    metadata: dict[str, Any] = field(default_factory=dict)


class QuestionSelector(ABC):
    """Selects from an already authorized candidate set; cannot widen it."""

    @abstractmethod
    async def select(
        self,
        ctx: RequestContext,
        candidates: list[QuestionCandidate],
        *,
        limits: SelectionLimits,
    ) -> list[SelectedQuestion]:
        """Return at most ``limits.count`` deterministically ranked questions."""