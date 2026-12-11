"""总记忆（账号级原始事实聚合，阶段 5B）。

纯 SQL 聚合，不调用模型、不写库：

* 只统计 ``status='accepted' AND valid_to IS NULL AND deleted_at IS NULL``，
  ``window_days>0`` 时再按 ``recorded_at`` 截断（``window_days=0`` 不限）；
* 按 ``academic_subject`` 分组，``NULL`` 落 ``unscoped``；
* ``summary`` 只取账号级 long / active 摘要；``summary_stale`` 表示同 scope
  存在 stale（可能过期）摘要；
* 空账号返回全零结构，不 404。

计数口径与 ``GET /assertions`` 默认过滤保持一致（后者无时间窗，因此对比时用
``window_days=0``）。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Unauthorized, ValidationFailed
from app.modules.memory.models import MemoryAssertion, MemorySummary

#: ``top_per_subject`` 上限。
MAX_TOP_PER_SUBJECT = 20

__all__ = [
    "MAX_TOP_PER_SUBJECT",
    "MemoryProfile",
    "MemoryProfileService",
    "ProfileGroup",
    "ProfileTopItem",
    "ProfileTotals",
]


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(slots=True)
class ProfileTopItem:
    assertion_id: UUID
    predicate: str
    content: str
    confidence: float
    valid_from: datetime
    updated_at: datetime


@dataclass(slots=True)
class ProfileGroup:
    academic_subject: str | None
    assertion_count: int = 0
    by_fact_type: dict[str, int] = field(default_factory=dict)
    top: list[ProfileTopItem] = field(default_factory=list)


@dataclass(slots=True)
class ProfileTotals:
    assertion_count: int = 0
    subject_count: int = 0


@dataclass(slots=True)
class MemoryProfile:
    window_days: int
    summary: MemorySummary | None
    summary_stale: bool
    subjects: list[ProfileGroup]
    unscoped: ProfileGroup
    totals: ProfileTotals


class MemoryProfileService:
    """无状态、只读；按调用取短会话。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def profile(
        self,
        ctx: RequestContext,
        *,
        window_days: int = 365,
        top_per_subject: int = 5,
    ) -> MemoryProfile:
        if ctx.user_id is None:
            raise Unauthorized("user_required", "该接口需要用户身份")
        if isinstance(window_days, bool) or not isinstance(window_days, int) or window_days < 0:
            raise ValidationFailed(
                "validation_failed", "window_days 必须是非负整数"
            )
        if (
            isinstance(top_per_subject, bool)
            or not isinstance(top_per_subject, int)
            or not (1 <= top_per_subject <= MAX_TOP_PER_SUBJECT)
        ):
            raise ValidationFailed(
                "validation_failed",
                f"top_per_subject 必须在 1..{MAX_TOP_PER_SUBJECT} 之间",
                details={"max": MAX_TOP_PER_SUBJECT},
            )

        user_id = ctx.user_id
        conditions: list[object] = [
            MemoryAssertion.user_id == user_id,
            MemoryAssertion.status == "accepted",
            MemoryAssertion.valid_to.is_(None),
            MemoryAssertion.deleted_at.is_(None),
        ]
        if window_days > 0:
            cutoff = datetime.now(UTC) - timedelta(days=window_days)
            conditions.append(MemoryAssertion.recorded_at >= cutoff)

        async with self._db.session() as session:
            rows = list(
                (
                    await session.execute(
                        select(MemoryAssertion)
                        .where(*conditions)
                        .order_by(
                            MemoryAssertion.updated_at.desc(),
                            MemoryAssertion.id.asc(),
                        )
                    )
                )
                .scalars()
                .all()
            )
            summary = await self._active_summary(session, user_id)
            summary_stale = await self._has_stale_summary(session, user_id)

        groups: dict[str | None, list[MemoryAssertion]] = defaultdict(list)
        for row in rows:
            groups[row.academic_subject].append(row)

        subject_groups: list[ProfileGroup] = []
        for subject in sorted(key for key in groups if key is not None):
            subject_groups.append(
                self._build_group(subject, groups[subject], top_per_subject)
            )
        unscoped_rows = groups.get(None, [])
        unscoped = ProfileGroup(
            academic_subject=None,
            assertion_count=len(unscoped_rows),
            by_fact_type=dict(
                Counter(row.fact_type or "other" for row in unscoped_rows)
            ),
            top=[],
        )

        return MemoryProfile(
            window_days=window_days,
            summary=summary,
            summary_stale=summary_stale,
            subjects=subject_groups,
            unscoped=unscoped,
            totals=ProfileTotals(
                assertion_count=len(rows),
                subject_count=len(subject_groups),
            ),
        )

    @staticmethod
    def _build_group(
        subject: str | None,
        rows: list[MemoryAssertion],
        top_n: int,
    ) -> ProfileGroup:
        return ProfileGroup(
            academic_subject=subject,
            assertion_count=len(rows),
            by_fact_type=dict(Counter(row.fact_type or "other" for row in rows)),
            top=[
                ProfileTopItem(
                    assertion_id=row.id,
                    predicate=row.predicate,
                    content=row.content,
                    confidence=float(row.confidence),
                    valid_from=_utc(row.valid_from),
                    updated_at=_utc(row.updated_at),
                )
                for row in rows[:top_n]
            ],
        )

    @staticmethod
    async def _active_summary(
        session: AsyncSession, user_id: UUID
    ) -> MemorySummary | None:
        stmt = select(MemorySummary).where(
            MemorySummary.user_id == user_id,
            MemorySummary.tier == "long",
            MemorySummary.scope_type == "user",
            MemorySummary.scope_key == f"user:{user_id}",
            MemorySummary.status == "active",
            MemorySummary.valid_to.is_(None),
            MemorySummary.deleted_at.is_(None),
        )
        return (await session.execute(stmt)).scalars().first()

    @staticmethod
    async def _has_stale_summary(session: AsyncSession, user_id: UUID) -> bool:
        count = (
            await session.execute(
                select(func.count())
                .select_from(MemorySummary)
                .where(
                    MemorySummary.user_id == user_id,
                    MemorySummary.tier == "long",
                    MemorySummary.scope_type == "user",
                    MemorySummary.scope_key == f"user:{user_id}",
                    MemorySummary.status == "stale",
                    MemorySummary.deleted_at.is_(None),
                )
            )
        ).scalar_one()
        return int(count) > 0
