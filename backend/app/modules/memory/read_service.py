"""断言 HTTP 读模型（阶段 5A）：ORM 行 + 证据摘要。

只读、账号级、防枚举：

* 所有查询都带 ``user_id = ctx.user_id``；跨账号 / 不存在 / 已软删统一 404
  ``assertion_not_found``；
* 默认只返回 ``status='accepted' AND valid_to IS NULL AND deleted_at IS NULL``
  的当前有效断言（与契约 MR-2 一致）；
* ``valid_at`` 是业务时点（``valid_from``/``valid_to`` 区间），``as_of`` 是
  记录时点（``recorded_at`` 截止）；
* 额外支持 ``subject``（MR-2 口径：``subject_key`` 或 ``subject_id``）、
  ``academic_subject``（归一化后精确匹配，同时命中学科级与知识点级）、
  ``subject_type``、``knowledge_point_id``。

为什么不改进 ``facade.py``：``MemoryReadService`` 契约只暴露 AssertionView，
HTTP 需要额外的 ``academic_subject`` / ``knowledge_point_id`` / ``legacy_fact_id``
字段；把 HTTP 投影留在本文件，避免 5B 的 facade 改动与本阶段冲突。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import NotFound, Unauthorized, ValidationFailed
from app.modules.memory.cognitive_contracts import (
    AUTHORITY_RANK,
    AuthorityLevel,
    EvidenceSummary,
    OriginType,
)
from app.modules.memory.facade import SqlMemoryFacade
from app.modules.memory.models import MemoryAssertion
from app.modules.memory.subject_scope import normalize_academic_subject

#: 分页上限（与契约 MR-2 的 ``MAX_LIMIT`` 一致）。
MAX_LIMIT = 500

__all__ = ["AssertionRecord", "MAX_LIMIT", "MemoryAssertionReader"]


@dataclass(frozen=True, slots=True)
class AssertionRecord:
    """HTTP 读模型：一行 ORM 断言 + 其有效证据摘要。"""

    assertion: MemoryAssertion
    evidence_summary: EvidenceSummary


def _ensure_aware(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationFailed(
            "validation_failed",
            f"{field_name} 必须带时区（UTC）",
            details={"field": field_name, "reason": "timezone_required"},
        )
    return value.astimezone(UTC)


def _validate_page(limit: int, offset: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValidationFailed(
            "validation_failed", "limit 必须是整数", details={"max_limit": MAX_LIMIT}
        )
    if limit < 1 or limit > MAX_LIMIT:
        raise ValidationFailed(
            "validation_failed",
            f"limit 必须在 1..{MAX_LIMIT} 之间",
            details={"max_limit": MAX_LIMIT},
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValidationFailed("validation_failed", "offset 必须是非负整数")


def _require_user(ctx: RequestContext) -> UUID:
    if ctx.user_id is None:
        raise Unauthorized("user_required", "该接口需要用户身份")
    return ctx.user_id


class MemoryAssertionReader:
    """断言只读查询；无状态，按调用取短会话。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    async def _evidence_summary(
        session: AsyncSession,
        user_id: UUID,
        assertion_id: UUID,
    ) -> EvidenceSummary:
        # 复用 facade 的证据汇总口径（status='valid'、按角色/来源分组）。
        summaries = await SqlMemoryFacade._evidence_summary_map(
            session, user_id, [assertion_id]
        )
        return summaries.get(assertion_id, EvidenceSummary())

    async def list_assertions(
        self,
        ctx: RequestContext,
        *,
        status: str | None = None,
        valid_at: datetime | None = None,
        as_of: datetime | None = None,
        subject: str | None = None,
        academic_subject: str | None = None,
        subject_type: str | None = None,
        knowledge_point_id: UUID | None = None,
        predicate: str | None = None,
        fact_type: str | None = None,
        authority_min: AuthorityLevel | None = None,
        origin_type: OriginType | None = None,
        updated_since: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AssertionRecord], int]:
        user_id = _require_user(ctx)
        _validate_page(limit, offset)
        valid_at = _ensure_aware(valid_at, "valid_at")
        as_of = _ensure_aware(as_of, "as_of")
        updated_since = _ensure_aware(updated_since, "updated_since")

        conditions: list[object] = [
            MemoryAssertion.user_id == user_id,
            MemoryAssertion.deleted_at.is_(None),
        ]
        if status is None:
            conditions.append(MemoryAssertion.status == "accepted")
            if valid_at is None:
                conditions.append(MemoryAssertion.valid_to.is_(None))
        else:
            conditions.append(MemoryAssertion.status == status)

        if valid_at is not None:
            conditions.append(MemoryAssertion.valid_from <= valid_at)
            conditions.append(
                or_(
                    MemoryAssertion.valid_to.is_(None),
                    MemoryAssertion.valid_to > valid_at,
                )
            )
        if as_of is not None:
            conditions.append(MemoryAssertion.recorded_at <= as_of)
        if subject is not None:
            conditions.append(
                or_(
                    MemoryAssertion.subject_key == subject,
                    MemoryAssertion.subject_id == subject,
                )
            )
        if academic_subject is not None:
            conditions.append(
                MemoryAssertion.academic_subject
                == normalize_academic_subject(academic_subject)
            )
        if subject_type is not None:
            conditions.append(MemoryAssertion.subject_type == subject_type)
        if knowledge_point_id is not None:
            conditions.append(MemoryAssertion.subject_type == "knowledge_point")
            conditions.append(MemoryAssertion.subject_id == str(knowledge_point_id))
        if predicate is not None:
            conditions.append(MemoryAssertion.predicate == predicate)
        if fact_type is not None:
            conditions.append(MemoryAssertion.fact_type == fact_type)
        if authority_min is not None:
            allowed = [
                level.value
                for level in AuthorityLevel
                if AUTHORITY_RANK[level] <= AUTHORITY_RANK[authority_min]
            ]
            conditions.append(MemoryAssertion.authority_level.in_(allowed))
        if origin_type is not None:
            conditions.append(MemoryAssertion.origin_type == origin_type.value)
        if updated_since is not None:
            conditions.append(MemoryAssertion.updated_at >= updated_since)

        async with self._db.session() as session:
            total = (
                await session.execute(
                    select(func.count())
                    .select_from(MemoryAssertion)
                    .where(*conditions)
                )
            ).scalar_one()
            rows = list(
                (
                    await session.execute(
                        select(MemoryAssertion)
                        .where(*conditions)
                        .order_by(
                            MemoryAssertion.updated_at.desc(),
                            MemoryAssertion.id.desc(),
                        )
                        .limit(limit)
                        .offset(offset)
                    )
                )
                .scalars()
                .all()
            )
            summaries = await SqlMemoryFacade._evidence_summary_map(
                session, user_id, [row.id for row in rows]
            )

        return (
            [
                AssertionRecord(
                    assertion=row,
                    evidence_summary=summaries.get(row.id, EvidenceSummary()),
                )
                for row in rows
            ],
            int(total),
        )

    async def get_assertion(
        self,
        ctx: RequestContext,
        assertion_id: UUID,
    ) -> AssertionRecord:
        user_id = _require_user(ctx)
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(MemoryAssertion).where(
                        MemoryAssertion.id == assertion_id,
                        MemoryAssertion.user_id == user_id,
                        MemoryAssertion.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                # 不存在与不属于当前账号返回同一 404（防枚举）。
                raise NotFound(
                    "assertion_not_found",
                    "记忆断言不存在",
                    details={"entity": "assertion", "id": str(assertion_id)},
                )
            summary = await self._evidence_summary(session, user_id, assertion_id)
        return AssertionRecord(assertion=row, evidence_summary=summary)
