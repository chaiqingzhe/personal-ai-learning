"""MR-0/2/3/4/5/6 只读契约门面（SQL 实现）。

覆盖：

* **MR-0** :class:`~app.modules.memory.cognitive_contracts.ContractCapabilities`
  —— 能力自述，永不因能力缺失而失败；
* **MR-2/3/4** :class:`~app.modules.memory.cognitive_contracts.MemoryReadService`
  —— 断言、断言证据、摘要读取；
* **MR-5/6** :class:`~app.modules.memory.cognitive_contracts.SourceChangeFeed`
  —— 变更流与引用反查。

统一语义：

* 账号级：只按 ``ctx.user_id`` 过滤；``space_id`` 不参与权限判断（DP-1）。
* 默认只返回 ``status=accepted AND valid_to IS NULL AND deleted_at IS NULL``
  的断言（摘要对应 ``status=active``）；跨用户按 id 读取一律 404。
* ``valid_at`` 是业务时点（按 ``valid_from``/``valid_to`` 区间），``as_of`` 是
  记录时点（按 ``recorded_at`` 截止），两者正交。
* 不支持的能力抛 ``capability_unsupported``，**绝不以空结果冒充**。

能力如实标注：MR-4（摘要）为 ``degraded`` —— 读路径可用，但当前系统尚未接入
摘要生成器与历史回填，``memory_summary`` 可能长期为空；空结果是「确实没有」，
不是「能力缺失」。MR-5 只支持账号级（或 job 显式指定 ``user_id``）读取；job
不指定用户的全量读取抛 ``capability_unsupported``。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.db.database import Database
from app.modules.memory.cognitive_contracts import (
    AUTHORITY_RANK,
    CONTRACT_VERSION,
    ActorType,
    AssertionPage,
    AssertionStatus,
    AssertionType,
    AssertionView,
    AuthorityLevel,
    CapabilityReport,
    CapabilityStatus,
    CapabilityUnsupportedError,
    ChangeKind,
    ChangePage,
    ChangeRecord,
    ContractContext,
    ContractValidationFailed,
    EvidenceLink,
    EvidenceRole,
    EvidenceSummary,
    MemoryInterface,
    OriginType,
    ResourceNotFound,
    SourceKind,
    SummaryPage,
    SummaryStatus,
    SummaryTier,
    SummaryView,
    UserRequiredError,
    decode_change_cursor,
    encode_change_cursor,
)
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryChangeFeed,
    MemoryEvidence,
    MemorySummary,
)

MAX_LIMIT = 500
#: 与 ``events.py`` 的 ``PROJECTION_VERSION`` 保持一致（避免循环 import）。
EVENT_PAYLOAD_WHITELIST_VERSION = "pp-v1"

#: MR-0 公布的能力矩阵（逐项如实）。
INTERFACE_STATUS: dict[MemoryInterface, CapabilityStatus] = {
    MemoryInterface.MR_0: CapabilityStatus.SUPPORTED,
    MemoryInterface.MR_1: CapabilityStatus.SUPPORTED,
    MemoryInterface.MR_2: CapabilityStatus.SUPPORTED,
    MemoryInterface.MR_3: CapabilityStatus.SUPPORTED,
    # 读路径完整，但当前无摘要生成器/历史回填，表可能为空。
    MemoryInterface.MR_4: CapabilityStatus.DEGRADED,
    MemoryInterface.MR_5: CapabilityStatus.SUPPORTED,
    MemoryInterface.MR_6: CapabilityStatus.SUPPORTED,
}


def _utc(value: datetime) -> datetime:
    """SQLite 读回的时间会丢失 tzinfo；统一按 UTC 补齐。"""

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _ensure_aware(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ContractValidationFailed(
            f"{field_name} 必须带时区（UTC）",
            details={"field": field_name},
        )
    return value.astimezone(timezone.utc)


def _validate_page(limit: int, offset: int) -> None:
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ContractValidationFailed("limit 必须是整数", details={"max_limit": MAX_LIMIT})
    if limit < 1 or limit > MAX_LIMIT:
        raise ContractValidationFailed(
            f"limit 必须在 1..{MAX_LIMIT} 之间",
            details={"max_limit": MAX_LIMIT},
        )
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ContractValidationFailed("offset 必须是非负整数")


def _require_user(ctx: ContractContext) -> UUID:
    if ctx.user_id is None:
        raise UserRequiredError("该接口需要用户身份")
    return ctx.user_id


class SqlMemoryFacade:
    """MR-0/2/3/4/5/6 的 SQL 只读实现；无状态，按调用取短会话。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------ MR-0
    async def get(self, ctx: ContractContext) -> CapabilityReport:
        """能力自述；即使某能力未实现也正常返回（MR-0 永不失败）。"""

        return CapabilityReport(
            contract_version=CONTRACT_VERSION,
            interfaces=dict(INTERFACE_STATUS),
            event_payload_whitelist_version=EVENT_PAYLOAD_WHITELIST_VERSION,
            change_feed_available=(
                INTERFACE_STATUS[MemoryInterface.MR_5]
                is not CapabilityStatus.UNSUPPORTED
            ),
        )

    # ------------------------------------------------------------- helpers
    @staticmethod
    async def _load_owned_assertion(
        session: AsyncSession,
        user_id: UUID,
        assertion_id: UUID,
    ) -> MemoryAssertion:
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
            raise ResourceNotFound("assertion", assertion_id)
        return row

    @staticmethod
    async def _evidence_summary_map(
        session: AsyncSession,
        user_id: UUID,
        assertion_ids: list[UUID],
    ) -> dict[UUID, EvidenceSummary]:
        if not assertion_ids:
            return {}
        rows = (
            await session.execute(
                select(
                    MemoryEvidence.assertion_id,
                    MemoryEvidence.evidence_role,
                    MemoryEvidence.source_kind,
                    func.count(),
                )
                .where(
                    MemoryEvidence.user_id == user_id,
                    MemoryEvidence.assertion_id.in_(assertion_ids),
                    # 已撤回/墓碑证据不计入支撑摘要。
                    MemoryEvidence.status == "valid",
                )
                .group_by(
                    MemoryEvidence.assertion_id,
                    MemoryEvidence.evidence_role,
                    MemoryEvidence.source_kind,
                )
            )
        ).all()

        grouped: dict[UUID, dict[str, Any]] = {}
        for assertion_id, role, source_kind, count in rows:
            bucket = grouped.setdefault(
                assertion_id, {"count": 0, "roles": {}, "kinds": set()}
            )
            bucket["count"] += int(count)
            enumerated_role = EvidenceRole(role)
            bucket["roles"][enumerated_role] = (
                bucket["roles"].get(enumerated_role, 0) + int(count)
            )
            bucket["kinds"].add(SourceKind(source_kind))

        return {
            assertion_id: EvidenceSummary(
                count=bucket["count"],
                roles=bucket["roles"],
                source_kinds=sorted(bucket["kinds"], key=lambda item: item.value),
            )
            for assertion_id, bucket in grouped.items()
        }

    @staticmethod
    def _to_assertion_view(
        row: MemoryAssertion,
        evidence_summary: EvidenceSummary,
    ) -> AssertionView:
        return AssertionView(
            assertion_id=row.id,
            subject_type=row.subject_type,
            # ``subject_id`` 可空；缺失时回退到归一化主体键（不臆造新主体）。
            subject_id=row.subject_id or row.subject_key,
            predicate=row.predicate,
            object_value=row.object_value,
            object_type=row.object_type or "",
            assertion_type=AssertionType(row.assertion_type),
            origin_type=OriginType(row.origin_type),
            source_kinds=list(evidence_summary.source_kinds),
            authority_level=AuthorityLevel(row.authority_level),
            confidence=float(row.confidence),
            confidence_calibrated=bool(row.confidence_calibrated),
            status=AssertionStatus(row.status),
            valid_from=_utc(row.valid_from),
            valid_to=_utc(row.valid_to) if row.valid_to is not None else None,
            recorded_at=_utc(row.recorded_at),
            updated_at=_utc(row.updated_at),
            version=int(row.version),
            supersedes_id=row.supersedes_id,
            conflict_group_id=row.conflict_group_id,
            content=row.content,
            evidence_summary=evidence_summary,
            review_required=bool(row.review_required),
            derivation_run_id=row.derivation_run_id,
            schema_version=str(row.schema_version),
        )

    @staticmethod
    def _to_summary_view(row: MemorySummary) -> SummaryView:
        return SummaryView(
            summary_id=row.id,
            tier=SummaryTier(row.tier),
            # ``SummaryView`` 只有一个 ``scope`` 字符串；用 ``scope_key`` 精确对应
            # ``list_summaries(scope=...)`` 的过滤口径，不拼接未在契约声明的类型。
            scope=row.scope_key,
            content=row.content,
            source_assertion_ids=[
                UUID(str(value)) for value in (row.source_assertion_ids or ())
            ],
            source_event_count=int(row.source_event_count),
            generated_at=_utc(row.generated_at),
            generator_version=row.generator_version,
            status=SummaryStatus(row.status),
        )

    @staticmethod
    def _to_change_record(row: MemoryChangeFeed) -> ChangeRecord:
        return ChangeRecord(
            change_seq=int(row.change_seq),
            change_id=row.id,
            user_id=row.user_id,
            kind=ChangeKind(row.kind),
            target_type=row.target_type,
            target_id=row.target_id,
            target_version=row.target_version,
            effective_at=_utc(row.effective_at),
            recorded_at=_utc(row.recorded_at),
            detail=dict(row.detail or {}),
        )

    # ------------------------------------------------------------- MR-2/3/4
    async def list_assertions(
        self,
        ctx: ContractContext,
        *,
        status: AssertionStatus | None = None,
        valid_at: datetime | None = None,
        as_of: datetime | None = None,
        subject: str | None = None,
        predicate: str | None = None,
        authority_min: AuthorityLevel | None = None,
        origin_type: OriginType | None = None,
        updated_since: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> AssertionPage:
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
            conditions.append(MemoryAssertion.status == AssertionStatus.ACCEPTED.value)
            if valid_at is None:
                # 默认「当前有效」；给了 ``valid_at`` 时由有效区间决定。
                conditions.append(MemoryAssertion.valid_to.is_(None))
        else:
            conditions.append(MemoryAssertion.status == status.value)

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
        if predicate is not None:
            conditions.append(MemoryAssertion.predicate == predicate)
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
            summaries = await self._evidence_summary_map(
                session, user_id, [row.id for row in rows]
            )

        items = [
            self._to_assertion_view(row, summaries.get(row.id, EvidenceSummary()))
            for row in rows
        ]
        return AssertionPage(
            items=items, total=int(total), limit=limit, offset=offset
        )

    async def get_assertion(
        self,
        ctx: ContractContext,
        assertion_id: UUID,
    ) -> AssertionView:
        user_id = _require_user(ctx)
        async with self._db.session() as session:
            row = await self._load_owned_assertion(session, user_id, assertion_id)
            summaries = await self._evidence_summary_map(
                session, user_id, [assertion_id]
            )
        return self._to_assertion_view(
            row, summaries.get(assertion_id, EvidenceSummary())
        )

    async def get_assertion_evidence(
        self,
        ctx: ContractContext,
        assertion_id: UUID,
    ) -> list[EvidenceLink]:
        user_id = _require_user(ctx)
        async with self._db.session() as session:
            await self._load_owned_assertion(session, user_id, assertion_id)
            rows = (
                (
                    await session.execute(
                        select(MemoryEvidence)
                        .where(
                            MemoryEvidence.assertion_id == assertion_id,
                            MemoryEvidence.user_id == user_id,
                            MemoryEvidence.status == "valid",
                        )
                        .order_by(
                            MemoryEvidence.position.asc().nulls_last(),
                            MemoryEvidence.created_at.asc(),
                            MemoryEvidence.id.asc(),
                        )
                    )
                )
                .scalars()
                .all()
            )
        return [
            EvidenceLink(
                source_kind=SourceKind(row.source_kind),
                event_id=row.event_id,
                message_id=row.message_id,
                session_id=(
                    str(row.session_id) if row.session_id is not None else None
                ),
                utterance_hash=row.utterance_hash,
                evidence_role=EvidenceRole(row.evidence_role),
                quote=row.quote,
                relevance_score=(
                    float(row.relevance_score)
                    if row.relevance_score is not None
                    else None
                ),
            )
            for row in rows
        ]

    async def list_summaries(
        self,
        ctx: ContractContext,
        *,
        tier: SummaryTier | None = None,
        scope: str | None = None,
        generated_since: datetime | None = None,
        status: SummaryStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SummaryPage:
        user_id = _require_user(ctx)
        _validate_page(limit, offset)
        generated_since = _ensure_aware(generated_since, "generated_since")

        conditions: list[object] = [
            MemorySummary.user_id == user_id,
            MemorySummary.deleted_at.is_(None),
        ]
        if status is None:
            conditions.append(MemorySummary.status == SummaryStatus.ACTIVE.value)
            conditions.append(MemorySummary.valid_to.is_(None))
        else:
            conditions.append(MemorySummary.status == status.value)
        if tier is not None:
            conditions.append(MemorySummary.tier == tier.value)
        if scope is not None:
            conditions.append(MemorySummary.scope_key == scope)
        if generated_since is not None:
            conditions.append(MemorySummary.generated_at >= generated_since)

        async with self._db.session() as session:
            total = (
                await session.execute(
                    select(func.count())
                    .select_from(MemorySummary)
                    .where(*conditions)
                )
            ).scalar_one()
            rows = list(
                (
                    await session.execute(
                        select(MemorySummary)
                        .where(*conditions)
                        .order_by(
                            MemorySummary.generated_at.desc(),
                            MemorySummary.id.desc(),
                        )
                        .limit(limit)
                        .offset(offset)
                    )
                )
                .scalars()
                .all()
            )
        return SummaryPage(
            items=[self._to_summary_view(row) for row in rows],
            total=int(total),
            limit=limit,
            offset=offset,
        )

    # ------------------------------------------------------------- MR-5/6
    async def get_changes(
        self,
        ctx: ContractContext,
        *,
        after: str | None = None,
        limit: int = 100,
        kinds: list[ChangeKind] | None = None,
        user_id: UUID | None = None,
    ) -> ChangePage:
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise ContractValidationFailed(
                "limit 必须是整数", details={"max_limit": MAX_LIMIT}
            )
        if limit < 1 or limit > MAX_LIMIT:
            raise ContractValidationFailed(
                f"limit 必须在 1..{MAX_LIMIT} 之间",
                details={"max_limit": MAX_LIMIT},
            )

        if ctx.actor_type is ActorType.JOB:
            if user_id is None:
                # 跨用户全量变更流 V1 未实现：显式拒绝，不返回空冒充。
                raise CapabilityUnsupportedError(
                    "跨用户全量变更流未实现（actor_type=job 且 user_id 为空）",
                    details={"unsupported": {"interfaces": ["MR-5"]}},
                )
            target_user = user_id
        else:
            target_user = _require_user(ctx)
            if user_id is not None and user_id != target_user:
                raise CapabilityUnsupportedError(
                    "user_id 参数仅 actor_type=job 可用",
                    details={"unsupported": {"params": ["user_id"]}},
                )

        position = decode_change_cursor(after) if after is not None else None
        conditions: list[object] = [
            MemoryChangeFeed.user_id == target_user,
            # 契约 ChangeRecord.target_id 必填；历史 NULL 行不投递。
            MemoryChangeFeed.target_id.is_not(None),
        ]
        if position is not None:
            conditions.append(MemoryChangeFeed.change_seq > position.change_seq)
        if kinds:
            conditions.append(
                MemoryChangeFeed.kind.in_([kind.value for kind in kinds])
            )

        async with self._db.session() as session:
            rows = list(
                (
                    await session.execute(
                        select(MemoryChangeFeed)
                        .where(*conditions)
                        .order_by(MemoryChangeFeed.change_seq.asc())
                        .limit(limit + 1)
                    )
                )
                .scalars()
                .all()
            )
            watermark = (
                await session.execute(
                    select(func.max(MemoryChangeFeed.change_seq)).where(
                        MemoryChangeFeed.user_id == target_user
                    )
                )
            ).scalar_one_or_none()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_cursor = None
        if has_more and page_rows:
            next_cursor = encode_change_cursor(int(page_rows[-1].change_seq))
        return ChangePage(
            items=[self._to_change_record(row) for row in page_rows],
            next_cursor=next_cursor,
            feed_watermark=int(watermark) if watermark is not None else None,
        )

    async def find_references(
        self,
        ctx: ContractContext,
        *,
        event_ids: list[UUID] | None = None,
        message_ids: list[UUID] | None = None,
    ) -> list[UUID]:
        user_id = _require_user(ctx)
        event_set = set(event_ids or ())
        message_set = set(message_ids or ())
        if not event_set and not message_set:
            # 没有查询条件不是错误：确实没有可反查的引用。
            return []

        terms = []
        if event_set:
            terms.append(MemoryEvidence.event_id.in_(event_set))
        if message_set:
            terms.append(MemoryEvidence.message_id.in_(message_set))

        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(MemoryEvidence.assertion_id)
                    .join(
                        MemoryAssertion,
                        MemoryAssertion.id == MemoryEvidence.assertion_id,
                    )
                    .where(
                        MemoryEvidence.user_id == user_id,
                        MemoryEvidence.status == "valid",
                        MemoryAssertion.user_id == user_id,
                        MemoryAssertion.deleted_at.is_(None),
                        or_(*terms),
                    )
                    .distinct()
                    .order_by(MemoryEvidence.assertion_id.asc())
                )
            ).scalars()
            return list(rows)


__all__ = [
    "EVENT_PAYLOAD_WHITELIST_VERSION",
    "INTERFACE_STATUS",
    "MAX_LIMIT",
    "SqlMemoryFacade",
]
