"""Cross-module contract of the ``questions`` module.

Other modules may import **only** this file (``app.modules.questions.contracts``)
and ask the kernel for :class:`QuestionBankService`. The concrete implementation
lives in ``service.py`` and is never imported across module boundaries.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from uuid import UUID

from app.kernel.contracts.context import RequestContext


@dataclass(frozen=True, slots=True)
class QuestionInfo:
    """Public, read-only projection of one question (version-pinned)."""

    question_id: UUID
    version: int
    stage_tag: str
    scope: str
    space_id: UUID | None
    owner_user_id: UUID | None
    quality_grade: str
    question_type: str
    difficulty: float | None
    knowledge_point_ids: tuple[UUID, ...]
    stem: str
    answer: dict
    solution_steps: list[dict]
    #: 当前行状态（public 可见性要求 published；空间题也用它做课程候选门禁）。
    status: str = "published"
    #: Wave 1 统计标定难度（IRT 等）；``None`` 表示未标定，不能替代人工难度。
    statistical_difficulty: float | None = None


class QuestionBankService(ABC):
    """Question lookup contract used by ``attempts`` / ``planning`` / ``tutor``."""

    @abstractmethod
    async def get_question(
        self,
        ctx: RequestContext,
        question_id: UUID,
    ) -> QuestionInfo:
        """可见性：public 且 stage 匹配；或 space==ctx.space_id；或 personal 且
        owner==ctx.user_id。否则 NotFound/Forbidden。"""

    @abstractmethod
    async def get_question_for_attempt(
        self,
        ctx: RequestContext,
        question_id: UUID,
    ) -> QuestionInfo:
        """作答作用域更严：public(stage 匹配)/本 space/本人 personal；
        跨 space → Forbidden(code=question_out_of_scope)。"""

    @abstractmethod
    async def list_candidates(
        self,
        ctx: RequestContext,
        *,
        stage_tag: str,
        knowledge_point_ids: tuple[UUID, ...] = (),
        limit: int = 200,
    ) -> list[QuestionInfo]:
        """Return candidate questions for planning/selection (no ranking here)."""