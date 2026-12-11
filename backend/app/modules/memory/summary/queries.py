"""摘要重建的候选断言 / 当前摘要 / input_hash 读取口径（阶段 5B）。

* 候选断言：``status='accepted' AND valid_to IS NULL AND deleted_at IS NULL``；
  ``user`` 范围取全部，``subject`` 范围按 ``academic_subject`` 精确过滤；
  上限 :data:`MAX_SUMMARY_SOURCES`，按 ``updated_at DESC, id ASC``。
* ``input_hash`` 复用契约 A.3 的 :func:`canonical_scope_hash`，载荷包含
  ``generator_engine``，使“后接入模型”能触发一次重建。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.memory.cognitive_contracts import canonical_scope_hash
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryDerivationRun,
    MemoryEvidence,
    MemorySummary,
)

#: 单次摘要的候选断言上限；超出记 ``truncated``，不影响结果。
MAX_SUMMARY_SOURCES = 500

__all__ = [
    "MAX_SUMMARY_SOURCES",
    "compute_input_hash",
    "count_source_events",
    "get_active_summary",
    "get_run_input_hash",
    "list_summaries",
    "load_candidates",
]

#: 摘要提示词版本（参与 input_hash，提示词变更可触发重建）。
PROMPT_VERSION = "summary-v1"


async def load_candidates(
    session: AsyncSession,
    user_id: UUID,
    *,
    scope_type: str,
    academic_subject: str | None = None,
    limit: int = MAX_SUMMARY_SOURCES,
) -> tuple[list[MemoryAssertion], bool]:
    """读取候选断言；返回 ``(rows, truncated)``。"""

    conditions: list[object] = [
        MemoryAssertion.user_id == user_id,
        MemoryAssertion.status == "accepted",
        MemoryAssertion.valid_to.is_(None),
        MemoryAssertion.deleted_at.is_(None),
    ]
    if scope_type == "subject":
        conditions.append(MemoryAssertion.academic_subject == academic_subject)

    rows = list(
        (
            await session.execute(
                select(MemoryAssertion)
                .where(*conditions)
                .order_by(
                    MemoryAssertion.updated_at.desc(),
                    MemoryAssertion.id.asc(),
                )
                .limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    return rows[:limit], len(rows) > limit


async def get_active_summary(
    session: AsyncSession,
    user_id: UUID,
    *,
    tier: str,
    scope_key: str,
) -> MemorySummary | None:
    """同账号 / 同槽位的当前 active 摘要（至多 1 条）。"""

    stmt = select(MemorySummary).where(
        MemorySummary.user_id == user_id,
        MemorySummary.tier == tier,
        MemorySummary.scope_key == scope_key,
        MemorySummary.status == "active",
        MemorySummary.valid_to.is_(None),
        MemorySummary.deleted_at.is_(None),
    )
    return (await session.execute(stmt)).scalars().first()


async def get_run_input_hash(
    session: AsyncSession,
    derivation_run_id: UUID | None,
) -> str | None:
    """读取摘要对应派生运行的 ``input_hash``；历史摘要可能没有 run。"""

    if derivation_run_id is None:
        return None
    return (
        await session.execute(
            select(MemoryDerivationRun.input_hash).where(
                MemoryDerivationRun.id == derivation_run_id
            )
        )
    ).scalar_one_or_none()


def compute_input_hash(
    *,
    tier: str,
    scope_type: str,
    scope_key: str,
    assertion_ids: list[UUID],
    generator_engine: str,
    prompt_version: str = PROMPT_VERSION,
) -> str:
    """摘要输入指纹：同一逻辑输入必须得到同一 hash（与顺序无关）。"""

    return canonical_scope_hash(
        {
            "tier": tier,
            "scope_type": scope_type,
            "scope_key": scope_key,
            "assertion_ids": sorted(str(item) for item in assertion_ids),
            "prompt_version": prompt_version,
            "generator_engine": generator_engine,
        }
    )


async def count_source_events(
    session: AsyncSession,
    user_id: UUID,
    assertion_ids: list[UUID],
) -> int:
    """``COUNT(DISTINCT event_id)``：来源断言的有效证据事件去重数。"""

    if not assertion_ids:
        return 0
    total = (
        await session.execute(
            select(func.count(func.distinct(MemoryEvidence.event_id))).where(
                MemoryEvidence.user_id == user_id,
                MemoryEvidence.assertion_id.in_(assertion_ids),
                MemoryEvidence.status == "valid",
                MemoryEvidence.event_id.is_not(None),
            )
        )
    ).scalar_one()
    return int(total or 0)


async def list_summaries(
    session: AsyncSession,
    user_id: UUID,
    *,
    status: str | None = None,
    tier: str | None = None,
    scope: str | None = None,
    scope_type: str | None = None,
    generated_since: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[MemorySummary], int]:
    """账号级摘要列表（默认 active + 当前有效 + 未软删）。"""

    effective_status = status or "active"
    conditions: list[object] = [
        MemorySummary.user_id == user_id,
        MemorySummary.deleted_at.is_(None),
        MemorySummary.status == effective_status,
    ]
    if effective_status == "active":
        conditions.append(MemorySummary.valid_to.is_(None))
    if tier is not None:
        conditions.append(MemorySummary.tier == tier)
    if scope is not None:
        conditions.append(MemorySummary.scope_key == scope)
    if scope_type is not None:
        conditions.append(MemorySummary.scope_type == scope_type)
    if generated_since is not None:
        conditions.append(MemorySummary.generated_at >= generated_since)

    total = (
        await session.execute(
            select(func.count()).select_from(MemorySummary).where(*conditions)
        )
    ).scalar_one()
    rows = list(
        (
            await session.execute(
                select(MemorySummary)
                .where(*conditions)
                .order_by(MemorySummary.generated_at.desc(), MemorySummary.id.asc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return rows, int(total)
