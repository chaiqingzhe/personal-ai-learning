"""推断台账仓储（幂等写入、状态机、软删、反查、游标分页）。

四条硬约束：

1. **幂等由 DB 唯一约束保证**（A.7）：``inference_key`` 冲突后重查，不做
   应用层内存比较（报告已记录现有实现依赖 Python 比较属缺陷）。
2. **同序列至多一条 active**：``series_key`` 部分唯一索引兜底；新写入
   ``active`` 前先把同序列旧 ``active`` 置 ``superseded``（同一事务）。
3. **状态只追加事件**：``transition`` 同时写 ``inference_status_events``。
4. **软删与状态正交**：``deleted_at`` 非空即对一切读取不可见，不改
   ``status``；软删时把反查连接置 ``active=False``。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import and_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.context import ModuleContext
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Conflict, NotFound
from app.modules.cognitive.contracts import (
    CalibrationInfo,
    EvidenceRefModel,
    EvidenceSufficiency,
    InferencePage,
    InferenceRecord,
    InferenceRecordCreate,
    InferenceSubject,
    InferenceUncertainty,
    ModelIdentity,
    ScopeSpec,
    ValueUnion,
)
from app.modules.cognitive.enums import (
    InferenceStatus,
    InferenceTaskType,
    OutputMode,
    RecomputeState,
)
from app.modules.cognitive.ids import (
    CursorError,
    decode_event_cursor,
    encode_event_cursor,
)
from app.modules.cognitive.models import (
    InferenceEvidenceLink,
    InferenceLedger,
    InferenceStatusEvent,
)

__all__ = ["InferenceLedgerRepository", "to_record"]

_ACTIVE = InferenceStatus.ACTIVE.value


def _utc(value: datetime | None) -> datetime | None:
    """把 DB 读出的时间归一为 aware UTC。

    SQLite 的 ``DateTime(timezone=True)`` 不保留偏移，读回来是 naive；写入时
    我们一律用 UTC，所以 naive 按 UTC 解释是正确的。PostgreSQL 返回 aware，
    这里只是幂等转换。
    """

    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _now() -> datetime:
    return datetime.now(UTC)


def _require_user(ctx: RequestContext) -> UUID:
    """身份只来自 ctx；缺失即 401 语义。"""

    if ctx.user_id is None:
        raise NotFound("inference_not_found", "推断不存在")
    return ctx.user_id


def to_record(row: InferenceLedger) -> InferenceRecord:
    """行 → 读模型（含 ``value`` 判别联合反序列化）。"""

    value = None
    if row.value_json is not None:
        value = _parse_value(row.value_json)

    return InferenceRecord(
        inference_id=row.inference_id,
        user_id=row.user_id,
        task_type=InferenceTaskType(row.task_type),
        subject=InferenceSubject(type=row.subject_type, id=row.subject_id),
        scope=ScopeSpec.model_validate(row.scope_json or {}),
        output_mode=OutputMode(row.output_mode),
        evidence_stage=row.evidence_stage,
        abstain_reason=row.abstain_reason,
        value=value,
        uncertainty=InferenceUncertainty(
            calibration=CalibrationInfo(
                status=row.calibration_status,
                method=row.calibration_method,
                ece=row.calibration_ece,
            ),
            coverage_note=row.coverage_note,
            method_note=row.method_note,
        ),
        evidence_sufficiency=EvidenceSufficiency(
            n=row.evidence_n,
            effective_n=row.evidence_effective_n,
            min_required=row.evidence_min_required,
            sufficient=row.evidence_sufficient,
        ),
        evidence_ref=EvidenceRefModel(
            kind=row.evidence_kind,
            event_ids=tuple(row.evidence_event_ids or ()),
            utterance_refs=tuple(row.evidence_utterance_refs or ()),
            query=row.evidence_query,
            count=_evidence_count(row),
            scope_hash=row.evidence_scope_hash,
            memory_refs=tuple(row.evidence_memory_refs or ()),
            planning_refs=tuple(row.evidence_planning_refs or ()),
            source_of_truth=tuple(row.evidence_source_of_truth or ()),
        ),
        model=ModelIdentity(
            model_name=row.model_name,
            model_version=row.model_version,
            feature_version=row.feature_version,
            algorithm_version=row.algorithm_version,
            schema_version=row.schema_version,
        ),
        as_of=_utc(row.as_of),
        computed_at=_utc(row.computed_at),
        status=row.status,
        status_reason=row.status_reason,
        supersedes_id=row.supersedes_id,
        recompute_state=row.recompute_state,
        recompute_reason=row.recompute_reason,
        last_recomputed_at=_utc(row.last_recomputed_at),
        caveats=tuple(row.caveats or ()),
        inference_key=row.inference_key,
        series_key=row.series_key,
        recorded_at=row.created_at,
        updated_at=_utc(row.updated_at),
        deleted_at=_utc(row.deleted_at),
        deleted_by=row.deleted_by,
        delete_reason=row.delete_reason,
    )


def _evidence_count(row: InferenceLedger) -> int:
    """证据条数：``event_query`` 取查询里的命中数，其余取显式列表长度。"""

    explicit = len(row.evidence_event_ids or ()) + len(
        row.evidence_utterance_refs or ()
    )
    if row.evidence_kind == "event_query":
        query = row.evidence_query or {}
        for key in ("support_n", "count", "matched"):
            try:
                value = int(query.get(key))
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
        return max(1, explicit)
    return explicit


def _parse_value(payload: dict) -> object:
    """按 ``result_kind`` 反序列化判别联合。"""

    from app.modules.cognitive.contracts import (
        ChangeDetection,
        DurationPrediction,
        PatternFinding,
        ProbabilityPrediction,
    )

    kind = payload.get("result_kind")
    mapping = {
        "probability_prediction": ProbabilityPrediction,
        "duration_prediction": DurationPrediction,
        "pattern_finding": PatternFinding,
        "change_detection": ChangeDetection,
    }
    model = mapping.get(kind)
    if model is None:
        raise ValueError(f"未知 result_kind: {kind!r}")
    return model.model_validate(payload)


class InferenceLedgerRepository:
    """台账仓储。所有方法都强制按 ``ctx.user_id`` 过滤（fail-closed）。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ---------------------------------------------------------------- 写入
    async def insert(
        self,
        ctx: RequestContext,
        record: InferenceRecordCreate,
    ) -> tuple[InferenceRecord, bool]:
        """幂等写入；返回 ``(record, created)``。

        ``created=False`` 表示命中已有 ``inference_key``（重复提交），此时
        原记录原样返回，**不覆盖**任何字段。
        """

        user_id = _require_user(ctx)
        async with self._db.session() as session:
            existing = await self._by_key(session, user_id, record.inference_key)
            if existing is not None:
                return to_record(existing), False

            await self._supersede_active(session, user_id, record.series_key)

            row = self._to_row(user_id, record)
            session.add(row)
            try:
                await session.flush()
            except IntegrityError:
                await session.rollback()
                async with self._db.session() as retry:
                    hit = await self._by_key(retry, user_id, record.inference_key)
                    if hit is None:
                        raise Conflict(
                            "idempotency_conflict",
                            "并发写入冲突且无法定位原记录，请重试",
                        )
                    return to_record(hit), False

            await self._link_events(session, user_id, row, record)
            await self._append_event(
                session,
                user_id=user_id,
                inference_id=row.inference_id,
                from_status=InferenceStatus.SUPERSEDED.value,
                to_status=InferenceStatus.ACTIVE.value,
                reason="created",
                actor_type="system",
            )
            await session.flush()
            return to_record(row), True

    async def _by_key(
        self,
        session: AsyncSession,
        user_id: UUID,
        key: str,
    ) -> InferenceLedger | None:
        stmt = select(InferenceLedger).where(
            InferenceLedger.user_id == user_id,
            InferenceLedger.inference_key == key,
            InferenceLedger.deleted_at.is_(None),
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def _supersede_active(
        self,
        session: AsyncSession,
        user_id: UUID,
        series: str,
    ) -> None:
        """把同序列旧 ``active`` 置 ``superseded``（同事务，避免唯一索引冲突）。"""

        stmt = (
            select(InferenceLedger)
            .where(
                InferenceLedger.user_id == user_id,
                InferenceLedger.series_key == series,
                InferenceLedger.status == _ACTIVE,
                InferenceLedger.deleted_at.is_(None),
            )
        )
        for row in (await session.execute(stmt)).scalars().all():
            row.status = InferenceStatus.SUPERSEDED.value
            row.status_reason = "superseded_by_newer_inference"
            await self._append_event(
                session,
                user_id=user_id,
                inference_id=row.inference_id,
                from_status=InferenceStatus.ACTIVE.value,
                to_status=InferenceStatus.SUPERSEDED.value,
                reason="superseded_by_newer_inference",
                actor_type="system",
            )

    def _to_row(self, user_id: UUID, record: InferenceRecordCreate) -> InferenceLedger:
        value = record.value
        uncertainty = record.uncertainty
        sufficiency = record.evidence_sufficiency
        evidence = record.evidence_ref
        model = record.model

        return InferenceLedger(
            inference_id=uuid4(),
            user_id=user_id,
            is_inference=True,
            task_type=record.task_type.value,
            subject_type=record.subject.type,
            subject_id=record.subject.id,
            scope_hash=record.scope_hash,
            scope_json=record.scope.model_dump(mode="json"),
            output_mode=record.output_mode.value,
            evidence_stage=record.evidence_stage.value,
            abstain_reason=(
                record.abstain_reason.value if record.abstain_reason else None
            ),
            result_kind=(value.result_kind.value if value is not None else None),
            value_json=(value.model_dump(mode="json") if value is not None else None),
            calibration_status=uncertainty.calibration.status.value,
            calibration_method=uncertainty.calibration.method,
            calibration_ece=uncertainty.calibration.ece,
            coverage_note=uncertainty.coverage_note,
            method_note=uncertainty.method_note,
            evidence_n=sufficiency.n,
            evidence_effective_n=sufficiency.effective_n,
            evidence_min_required=sufficiency.min_required,
            evidence_sufficient=sufficiency.sufficient,
            evidence_kind=evidence.kind,
            evidence_scope_hash=record.evidence_scope_hash,
            evidence_event_ids=list(evidence.event_ids),
            evidence_utterance_refs=[dict(item) for item in evidence.utterance_refs],
            evidence_query=dict(evidence.query) if evidence.query else None,
            evidence_memory_refs=[dict(item) for item in evidence.memory_refs],
            evidence_planning_refs=[dict(item) for item in evidence.planning_refs],
            evidence_source_of_truth=list(evidence.source_of_truth),
            model_name=model.model_name,
            model_version=model.model_version,
            feature_version=model.feature_version,
            algorithm_version=model.algorithm_version,
            schema_version=model.schema_version,
            as_of=record.as_of,
            computed_at=record.computed_at,
            status=InferenceStatus.ACTIVE.value,
            status_reason=record.status_reason,
            supersedes_id=None,
            recompute_state=RecomputeState.NONE.value,
            recompute_reason=None,
            last_recomputed_at=None,
            caveats=list(record.caveats),
            inference_key=record.inference_key,
            series_key=record.series_key,
        )

    async def _link_events(
        self,
        session: AsyncSession,
        user_id: UUID,
        row: InferenceLedger,
        record: InferenceRecordCreate,
    ) -> None:
        """建反查连接（只对可解析为 UUID 的事件 id）。"""

        seen: set[UUID] = set()
        for raw in record.evidence_ref.event_ids:
            try:
                event_id = UUID(str(raw))
            except (TypeError, ValueError):
                continue
            if event_id in seen:
                continue
            seen.add(event_id)
            session.add(
                InferenceEvidenceLink(
                    link_id=uuid4(),
                    inference_id=row.inference_id,
                    user_id=user_id,
                    event_id=event_id,
                    active=True,
                )
            )

    async def _append_event(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        inference_id: UUID,
        from_status: str,
        to_status: str,
        reason: str | None,
        actor_type: str,
    ) -> None:
        session.add(
            InferenceStatusEvent(
                event_id=uuid4(),
                inference_id=inference_id,
                user_id=user_id,
                from_status=from_status,
                to_status=to_status,
                reason=reason,
                actor_type=actor_type,
                recorded_at=_now(),
            )
        )

    # ---------------------------------------------------------------- 读取
    async def get(
        self,
        ctx: RequestContext,
        inference_id: UUID,
    ) -> InferenceRecord | None:
        """按 id 读；非本人或已软删返回 ``None``（不泄露存在性）。"""

        user_id = _require_user(ctx)
        async with self._db.session() as session:
            row = await self._load(session, user_id, inference_id)
            return to_record(row) if row is not None else None

    async def _load(
        self,
        session: AsyncSession,
        user_id: UUID,
        inference_id: UUID,
    ) -> InferenceLedger | None:
        stmt = select(InferenceLedger).where(
            InferenceLedger.user_id == user_id,
            InferenceLedger.inference_id == inference_id,
            InferenceLedger.deleted_at.is_(None),
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def list(
        self,
        ctx: RequestContext,
        *,
        task_type: InferenceTaskType | None = None,
        subject_type: str | None = None,
        subject_id: str | None = None,
        status_in: Sequence[InferenceStatus] = (InferenceStatus.ACTIVE,),
        computed_after: datetime | None = None,
        computed_before: datetime | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> InferencePage:
        """按条件列出；游标为 ``(computed_at, inference_id)`` 的不透明编码。"""

        user_id = _require_user(ctx)
        page_limit = max(1, min(int(limit), 200))

        stmt = select(InferenceLedger).where(
            InferenceLedger.user_id == user_id,
            InferenceLedger.deleted_at.is_(None),
        )
        if status_in:
            stmt = stmt.where(
                InferenceLedger.status.in_([item.value for item in status_in])
            )
        if task_type is not None:
            stmt = stmt.where(InferenceLedger.task_type == task_type.value)
        if subject_type is not None:
            stmt = stmt.where(InferenceLedger.subject_type == subject_type)
        if subject_id is not None:
            stmt = stmt.where(InferenceLedger.subject_id == subject_id)
        if computed_after is not None:
            stmt = stmt.where(InferenceLedger.computed_at >= computed_after)
        if computed_before is not None:
            stmt = stmt.where(InferenceLedger.computed_at <= computed_before)
        if cursor:
            try:
                after_at, after_id = decode_event_cursor(cursor)
            except CursorError as exc:
                raise Conflict("invalid_cursor", str(exc)) from exc
            stmt = stmt.where(
                (InferenceLedger.computed_at > after_at)
                | and_(
                    InferenceLedger.computed_at == after_at,
                    InferenceLedger.inference_id > after_id,
                )
            )

        stmt = stmt.order_by(
            InferenceLedger.computed_at.asc(),
            InferenceLedger.inference_id.asc(),
        ).limit(page_limit + 1)

        async with self._db.session() as session:
            rows = list((await session.execute(stmt)).scalars().all())

        has_more = len(rows) > page_limit
        page_rows = rows[:page_limit]
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = encode_event_cursor(
                _utc(last.computed_at) or last.computed_at,
                last.inference_id,
            )
        return InferencePage(
            items=tuple(to_record(row) for row in page_rows),
            next_cursor=next_cursor,
        )

    async def find_by_events(
        self,
        ctx: RequestContext,
        event_ids: Sequence[UUID],
    ) -> tuple[InferenceRecord, ...]:
        """反查引用了这些事件的推断（仅返回未软删）。"""

        user_id = _require_user(ctx)
        wanted = [item for item in event_ids if item is not None]
        if not wanted:
            return ()
        async with self._db.session() as session:
            stmt = (
                select(InferenceLedger)
                .join(
                    InferenceEvidenceLink,
                    InferenceEvidenceLink.inference_id
                    == InferenceLedger.inference_id,
                )
                .where(
                    InferenceEvidenceLink.user_id == user_id,
                    InferenceEvidenceLink.active.is_(True),
                    InferenceEvidenceLink.event_id.in_(wanted),
                    InferenceLedger.deleted_at.is_(None),
                )
                .distinct()
            )
            rows = list((await session.execute(stmt)).scalars().all())
        return tuple(to_record(row) for row in rows)

    # ------------------------------------------------------------ 状态机
    async def transition(
        self,
        ctx: RequestContext,
        inference_id: UUID,
        *,
        to_status: InferenceStatus,
        reason: str | None,
        actor_type: str = "system",
    ) -> InferenceRecord:
        """状态迁移；非法迁移抛 ``Conflict``，同时追加状态事件。"""

        user_id = _require_user(ctx)
        async with self._db.session() as session:
            row = await self._load(session, user_id, inference_id)
            if row is None:
                raise NotFound("inference_not_found", "推断不存在")
            current = InferenceStatus(row.status)
            if not _transition_allowed(current, to_status):
                raise Conflict(
                    "invalid_transition",
                    f"不允许的状态迁移：{current.value} -> {to_status.value}",
                )
            previous = row.status
            row.status = to_status.value
            row.status_reason = reason
            await self._append_event(
                session,
                user_id=user_id,
                inference_id=inference_id,
                from_status=previous,
                to_status=to_status.value,
                reason=reason,
                actor_type=actor_type,
            )
            await session.flush()
            await session.refresh(row)
            return to_record(row)

    # -------------------------------------------------------------- 软删
    async def soft_delete(
        self,
        ctx: RequestContext,
        inference_id: UUID,
        *,
        deleted_by: str,
        reason: str,
    ) -> InferenceRecord:
        """软删：置 ``deleted_at/deleted_by/delete_reason``，**不改 status**。"""

        user_id = _require_user(ctx)
        async with self._db.session() as session:
            row = await self._load(session, user_id, inference_id)
            if row is None:
                raise NotFound("inference_not_found", "推断不存在")
            row.deleted_at = _now()
            row.deleted_by = deleted_by
            row.delete_reason = reason
            await session.execute(
                update(InferenceEvidenceLink)
                .where(InferenceEvidenceLink.inference_id == inference_id)
                .values(active=False)
            )
            await session.flush()
            await session.refresh(row)
            return to_record(row)

    # ------------------------------------------------------------ 重算标记
    async def set_recompute(
        self,
        ctx: RequestContext,
        inference_id: UUID,
        *,
        state: RecomputeState,
        reason: str | None,
    ) -> InferenceRecord:
        user_id = _require_user(ctx)
        async with self._db.session() as session:
            row = await self._load(session, user_id, inference_id)
            if row is None:
                raise NotFound("inference_not_found", "推断不存在")
            row.recompute_state = state.value
            row.recompute_reason = reason
            if state is RecomputeState.NONE:
                row.last_recomputed_at = _now()
            await session.flush()
            await session.refresh(row)
            return to_record(row)


def _transition_allowed(
    current: InferenceStatus,
    target: InferenceStatus,
) -> bool:
    from app.modules.cognitive.enums import allowed_transition

    return allowed_transition(current.value, target.value)
