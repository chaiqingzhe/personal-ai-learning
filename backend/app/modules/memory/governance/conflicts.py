"""记忆治理 · 冲突/重复检测（阶段 3B，只检测 + 记录，不裁决）。

设计约束（DP-3 未确认）：

* 只做「检测 + 记录待裁决」，**不自动改断言状态、不自动选 winner、不静默覆盖**；
* 冲突裁决语义留空（``winner_assertion_id`` / ``resolution`` 全为 ``None``），
  由后续治理规则或用户确认补上；
* 比较口径是字面级（经 ``app.adapters.text_similarity``），不是语义级。

三档分类与模糊地带（``85 <= similarity < 95``）的处理：模糊地带一律判
``"distinct"`` 并不产生任何动作，避免把「改写程度中等」的断言误判为重复或冲突。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.text_similarity import similarity
from app.kernel.contracts.context import RequestContext
from app.kernel.errors import Unauthorized
from app.modules.memory.models import MemoryAssertion, MemoryConflict

#: 字面相似度达到该值视为「同一条记忆的重复提交」。
DUPLICATE_THRESHOLD = 95.0
#: 低于该值视为「同一槽位的不同取值」，即潜在冲突。
CONFLICT_THRESHOLD = 85.0
#: 本阶段只产出 ``fixed`` 型冲突（时间可变型留待后续）。
CONFLICT_KIND_FIXED = "fixed"

#: 可复用的冲突状态：已检测/冲突中，尚未裁决。
_REUSABLE_CONFLICT_STATUSES: tuple[str, ...] = ("detected", "conflicting")

#: 排序优先级：conflict → duplicate → distinct。
_SIGNAL_ORDER: dict[str, int] = {"conflict": 0, "duplicate": 1, "distinct": 2}


def _clamp_threshold(value: object, default: float) -> float:
    """Clamp a threshold to ``[0, 100]``; invalid values fall back to ``default``."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    number = float(value)
    if math.isnan(number):
        return default
    return max(0.0, min(100.0, number))


def _classify(
    score: float,
    duplicate_threshold: float,
    conflict_threshold: float,
) -> str:
    if score >= duplicate_threshold:
        return "duplicate"
    if score < conflict_threshold:
        return "conflict"
    return "distinct"


@dataclass(frozen=True, slots=True)
class ConflictSignal:
    """一条现有断言与候选断言的比较结果。"""

    kind: str
    similarity: float
    existing_assertion_id: UUID


@dataclass(frozen=True, slots=True)
class ConflictDetection:
    """检测结果；``detect_and_record`` 记录后 ``conflict_id`` 非空。"""

    signals: tuple[ConflictSignal, ...]
    conflict_id: UUID | None
    action: str


def classify_pair(
    existing_text: str,
    candidate_text: str,
    *,
    duplicate_threshold: float = DUPLICATE_THRESHOLD,
    conflict_threshold: float = CONFLICT_THRESHOLD,
) -> str:
    """Classify one pair as ``"duplicate"`` / ``"conflict"`` / ``"distinct"``.

    模糊地带（``conflict_threshold <= similarity < duplicate_threshold``）返回
    ``"distinct"``：证据不足以动作，保持现状。
    """

    return _classify(
        similarity(existing_text, candidate_text),
        _clamp_threshold(duplicate_threshold, DUPLICATE_THRESHOLD),
        _clamp_threshold(conflict_threshold, CONFLICT_THRESHOLD),
    )


def _signal_sort_key(signal: ConflictSignal) -> tuple[int, float, str]:
    return (
        _SIGNAL_ORDER.get(signal.kind, len(_SIGNAL_ORDER)),
        -signal.similarity,
        str(signal.existing_assertion_id),
    )


class ConflictDetector:
    """账号级冲突/重复检测器；同一实例绑定一个 session 与请求上下文。

    ``detect`` 只读；``detect_and_record`` 仅在存在 ``conflict`` 信号时写入一条
    :class:`MemoryConflict`（状态 ``detected``，无 winner），并把候选断言的
    ``conflict_group_id`` 指向它。**不修改候选断言的状态**。
    """

    def __init__(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        *,
        duplicate_threshold: float = DUPLICATE_THRESHOLD,
        conflict_threshold: float = CONFLICT_THRESHOLD,
    ) -> None:
        self._session = session
        self._ctx = ctx
        self._duplicate_threshold = _clamp_threshold(
            duplicate_threshold, DUPLICATE_THRESHOLD
        )
        self._conflict_threshold = _clamp_threshold(
            conflict_threshold, CONFLICT_THRESHOLD
        )

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _text_of(assertion: MemoryAssertion) -> str:
        """Compare on ``object_value`` first, falling back to ``content``."""

        return assertion.object_value or assertion.content or ""

    def _require_owner(self, candidate: MemoryAssertion) -> UUID:
        user_id = self._ctx.user_id
        if user_id is None:
            raise Unauthorized("user_required", "冲突检测需要用户身份")
        if candidate.user_id != user_id:
            raise Unauthorized("assertion_forbidden", "不能检测他人记忆断言")
        return user_id

    async def _find_reusable_conflict(
        self,
        user_id: UUID,
        candidate: MemoryAssertion,
        member_ids: tuple[str, ...],
    ) -> MemoryConflict | None:
        stmt = (
            select(MemoryConflict)
            .where(
                MemoryConflict.user_id == user_id,
                MemoryConflict.subject_key == candidate.subject_key,
                MemoryConflict.predicate == candidate.predicate,
                MemoryConflict.status.in_(_REUSABLE_CONFLICT_STATUSES),
            )
            .order_by(MemoryConflict.detected_at, MemoryConflict.id)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        target = set(member_ids)
        for row in rows:
            if set(row.assertion_ids or ()) == target:
                return row
        return None

    # ----------------------------------------------------------- detection
    async def detect(self, candidate: MemoryAssertion) -> ConflictDetection:
        """只读检测；不写库、不改候选断言。"""

        user_id = self._require_owner(candidate)

        stmt = select(MemoryAssertion).where(
            MemoryAssertion.user_id == user_id,
            MemoryAssertion.subject_key == candidate.subject_key,
            MemoryAssertion.predicate == candidate.predicate,
            MemoryAssertion.status == "accepted",
            MemoryAssertion.valid_to.is_(None),
            MemoryAssertion.deleted_at.is_(None),
        )
        if candidate.id is not None:
            stmt = stmt.where(MemoryAssertion.id != candidate.id)
        if candidate.supersedes_id is not None:
            stmt = stmt.where(MemoryAssertion.id != candidate.supersedes_id)

        rows = (await self._session.execute(stmt)).scalars().all()
        candidate_text = self._text_of(candidate)
        signals: list[ConflictSignal] = []
        for row in rows:
            score = similarity(candidate_text, self._text_of(row))
            signals.append(
                ConflictSignal(
                    kind=_classify(
                        score,
                        self._duplicate_threshold,
                        self._conflict_threshold,
                    ),
                    similarity=score,
                    existing_assertion_id=row.id,
                )
            )
        signals.sort(key=_signal_sort_key)
        return ConflictDetection(
            signals=tuple(signals),
            conflict_id=None,
            action="none",
        )

    async def detect_and_record(
        self, candidate: MemoryAssertion
    ) -> ConflictDetection:
        """检测并在存在 ``conflict`` 信号时记录一条待裁决冲突。"""

        detection = await self.detect(candidate)
        conflicting = [
            signal for signal in detection.signals if signal.kind == "conflict"
        ]
        if not conflicting:
            return detection

        user_id = self._ctx.user_id
        if user_id is None:  # detect() 已校验，这里只做类型收窄
            raise Unauthorized("user_required", "冲突检测需要用户身份")

        members = {str(signal.existing_assertion_id) for signal in conflicting}
        if candidate.id is not None:
            members.add(str(candidate.id))
        member_ids = tuple(sorted(members))

        reusable = await self._find_reusable_conflict(
            user_id, candidate, member_ids
        )
        if reusable is not None:
            if candidate.conflict_group_id != reusable.id:
                candidate.conflict_group_id = reusable.id
                await self._session.flush()
            return ConflictDetection(
                signals=detection.signals,
                conflict_id=reusable.id,
                action="idempotent",
            )

        conflict = MemoryConflict(
            user_id=user_id,
            kind=CONFLICT_KIND_FIXED,
            status="detected",
            subject_key=candidate.subject_key,
            predicate=candidate.predicate,
            assertion_ids=list(member_ids),
            winner_assertion_id=None,
            resolution=None,
            resolved_by=None,
            resolution_reason=None,
        )
        self._session.add(conflict)
        await self._session.flush()

        # 只挂冲突组，不改候选状态（DP-3 未确认），也不写变更流。
        candidate.conflict_group_id = conflict.id
        await self._session.flush()

        return ConflictDetection(
            signals=detection.signals,
            conflict_id=conflict.id,
            action="recorded",
        )


__all__ = [
    "CONFLICT_KIND_FIXED",
    "CONFLICT_THRESHOLD",
    "DUPLICATE_THRESHOLD",
    "ConflictDetection",
    "ConflictDetector",
    "ConflictSignal",
    "classify_pair",
]
