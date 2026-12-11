"""MR-1 事件读取门面：对 ``attempts.attempt_events`` 的账号级只读透传。

设计约束（CP-001 与契约 A.5 / DP-1 / DP-7）：

* **账号级**：只按 ``ctx.user_id`` 过滤，**不使用 ``space_id`` 作权限边界**；
  ``EventFilters.space_id`` 只是可选来源过滤。
* **只读镜像**：用独立 :class:`~sqlalchemy.MetaData` 声明 ``attempt_events`` 的
  Core 镜像，不参与 ``create_all``、不写库；不 import ``attempts`` 内部实现。
* **游标**：复用 ``cognitive_contracts.encode_event_cursor/decode_event_cursor``，
  排序键为写入顺序 ``(created_at, attempt_id)``；非法游标抛 ``InvalidCursor``。
* **投影**：``payload_projection`` 严格按 CP-001 ``pp-v1`` 白名单输出，每个键标
  ``parsed`` / ``fallback`` / ``absent``；白名单外的键**完全不出现在投影里**，
  不逐列臆造。

``payload_hash`` 是**派生值（derived_projection）**，不是源行哈希：源表没有
``payload_hash`` 列（CP-001 G-02）。门面按
``sha256(canonical_json({projection_version, event_id, payload_projection,
source_columns}))`` 计算，带 ``"sha256:"`` 前缀；同一投影版本下稳定，跨版本不可比。
MR-0 通过 ``event_payload_whitelist_version="pp-v1"`` 公布该口径。
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Uuid,
    and_,
    func,
    or_,
    select,
)
from app.kernel.contracts.evidence import EvidenceType
from app.kernel.db.database import Database
from app.kernel.db.types import JSONB
from app.modules.memory.cognitive_contracts import (
    ActorType,
    CapabilityUnsupportedError,
    ContractContext,
    ContractValidationFailed,
    EventFilters,
    EventPage,
    EventView,
    PayloadProjectionField,
    PayloadProvenance,
    TimeRange,
    UserRequiredError,
    canonical_scope_hash,
    decode_event_cursor,
    encode_event_cursor,
)

#: CP-001 载荷白名单版本；MR-0 必须一并公布。
PROJECTION_VERSION = "pp-v1"
#: 源表无 ``event_schema_version`` 列（CP-001 G-03），以常量声明。
EVENT_SCHEMA_VERSION = "attempt_events.v1"
#: 单页与批量读取上限（CP-001 §5.1）。
MAX_LIMIT = 500
MAX_EVENT_IDS = 500

#: 独立 MetaData ⇒ 不参与建表，只用于 SELECT；与 attempts 权威表同名列。
EVENTS_METADATA = MetaData()
ATTEMPT_EVENTS_READ = Table(
    "attempt_events",
    EVENTS_METADATA,
    Column("attempt_id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True)),
    Column("user_id", Uuid(as_uuid=True)),
    Column("question_id", Uuid(as_uuid=True)),
    Column("question_version", Integer),
    Column("stage_tag", String(32)),
    Column("evidence_type", String(2)),
    Column("hint_level_used", String(2)),
    Column("viewed_solution_before_answer", Boolean),
    Column("is_correct", Boolean),
    Column("duration_ms", Integer),
    Column("error_type", String(64)),
    Column("step_records", JSONB),
    Column("is_retest", Boolean),
    Column("parent_attempt_id", Uuid(as_uuid=True)),
    Column("corrects_attempt_id", Uuid(as_uuid=True)),
    Column("knowledge_point_id", Uuid(as_uuid=True)),
    Column("knowledge_point_ids", JSONB),
    Column("created_at", DateTime(timezone=True)),
)

#: ``payload_hash`` 覆盖的投影来源列（白名单读取的列名快照）。
_SOURCE_COLUMNS: tuple[str, ...] = (
    "corrects_attempt_id",
    "created_at",
    "duration_ms",
    "hint_level_used",
    "is_retest",
    "knowledge_point_id",
    "knowledge_point_ids",
    "parent_attempt_id",
    "question_version",
    "stage_tag",
    "step_records",
    "viewed_solution_before_answer",
)

#: ``step_records`` 白名单：键 → 允许的 Python 类型。
_STEP_RECORD_FIELDS: dict[str, type] = {
    "expected_duration_ms": int,
    "task_id": str,
    "tutor_session_id": str,
    "variant_type": str,
    "is_variant": bool,
    "objective": bool,
    "auto_graded": bool,
}


def _ensure_aware(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ContractValidationFailed(
            f"{field_name} 必须带时区（UTC）",
            details={"field": field_name},
        )
    return value.astimezone(timezone.utc)


def _to_utc(value: datetime) -> datetime:
    """数据库读回的时间统一补成 UTC-aware（SQLite 会丢掉 tzinfo）。"""

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _validate_limit(limit: int) -> None:
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ContractValidationFailed("limit 必须是整数", details={"max_limit": MAX_LIMIT})
    if limit < 1 or limit > MAX_LIMIT:
        raise ContractValidationFailed(
            f"limit 必须在 1..{MAX_LIMIT} 之间",
            details={"max_limit": MAX_LIMIT},
        )


def _require_user(ctx: ContractContext) -> UUID:
    if ctx.actor_type is ActorType.JOB and ctx.user_id is None:
        # CP-001 §5.1：job 全用户事件读取 V1 不实现，必须显式拒绝。
        raise CapabilityUnsupportedError(
            "跨用户全量事件读取未实现（actor_type=job 且 user_id 为空）",
            details={"unsupported": {"interfaces": ["MR-1"]}},
        )
    if ctx.user_id is None:
        raise UserRequiredError("该接口需要用户身份")
    return ctx.user_id


def _step_field(
    step_records: object,
    key: str,
    expected: type,
) -> PayloadProjectionField:
    if not isinstance(step_records, dict) or key not in step_records:
        return PayloadProjectionField(
            value=None, provenance=PayloadProvenance.ABSENT
        )
    value = step_records[key]
    if expected is bool:
        valid = isinstance(value, bool)
    elif expected is int:
        valid = isinstance(value, int) and not isinstance(value, bool)
    else:
        valid = isinstance(value, str)
    if not valid:
        # 类型不合法与缺失同样标 ``absent``（不臆造、不填默认值）。
        return PayloadProjectionField(
            value=None, provenance=PayloadProvenance.ABSENT
        )
    return PayloadProjectionField(value=value, provenance=PayloadProvenance.PARSED)


def _knowledge_point_ids(row: object) -> PayloadProjectionField:
    raw = row.knowledge_point_ids
    if isinstance(raw, (list, tuple)) and raw:
        try:
            parsed = [UUID(str(item)) for item in raw]
        except (ValueError, TypeError, AttributeError):
            parsed = []
        if parsed:
            return PayloadProjectionField(
                value=parsed, provenance=PayloadProvenance.PARSED
            )
    if row.knowledge_point_id is not None:
        # CP-001 §5.3：多考点快照缺失时回退为单元素列表。
        return PayloadProjectionField(
            value=[row.knowledge_point_id],
            provenance=PayloadProvenance.FALLBACK,
        )
    return PayloadProjectionField(value=None, provenance=PayloadProvenance.ABSENT)


def _projection(row: object) -> dict[str, PayloadProjectionField]:
    """按 ``pp-v1`` 白名单生成键级投影；未列出的键不出现。"""

    duration = row.duration_ms
    if duration is None:
        duration_field = PayloadProjectionField(
            value=None, provenance=PayloadProvenance.ABSENT
        )
    else:
        duration_field = PayloadProjectionField(
            value=int(duration), provenance=PayloadProvenance.PARSED
        )

    parent = row.parent_attempt_id
    parent_field = (
        PayloadProjectionField(value=parent, provenance=PayloadProvenance.PARSED)
        if parent is not None
        else PayloadProjectionField(
            value=None, provenance=PayloadProvenance.ABSENT
        )
    )

    stage = row.stage_tag
    stage_field = (
        PayloadProjectionField(value=stage, provenance=PayloadProvenance.PARSED)
        if stage
        else PayloadProjectionField(
            value=None, provenance=PayloadProvenance.ABSENT
        )
    )

    corrects = row.corrects_attempt_id
    corrects_field = (
        PayloadProjectionField(value=corrects, provenance=PayloadProvenance.PARSED)
        if corrects is not None
        else PayloadProjectionField(
            value=None, provenance=PayloadProvenance.ABSENT
        )
    )

    step_records = row.step_records
    projection: dict[str, PayloadProjectionField] = {
        "duration_ms": duration_field,
        "hint_level_used": PayloadProjectionField(
            value=row.hint_level_used, provenance=PayloadProvenance.PARSED
        ),
        "viewed_solution_before_answer": PayloadProjectionField(
            value=bool(row.viewed_solution_before_answer),
            provenance=PayloadProvenance.PARSED,
        ),
        "is_retest": PayloadProjectionField(
            value=bool(row.is_retest), provenance=PayloadProvenance.PARSED
        ),
        "parent_attempt_id": parent_field,
        "question_version": PayloadProjectionField(
            value=int(row.question_version),
            provenance=PayloadProvenance.PARSED,
        ),
        "stage_tag": stage_field,
        "knowledge_point_ids": _knowledge_point_ids(row),
        "corrects_event_id": corrects_field,
        # 源表无业务发生时间列（CP-001 G-01），只能以 created_at 兜底并标注。
        "occurred_at": PayloadProjectionField(
            value=_to_utc(row.created_at),
            provenance=PayloadProvenance.FALLBACK,
        ),
    }
    for key, expected in _STEP_RECORD_FIELDS.items():
        projection[f"step_records.{key}"] = _step_field(step_records, key, expected)
    return projection


def _payload_hash(
    event_id: UUID,
    projection: dict[str, PayloadProjectionField],
) -> str:
    """**派生值**：``sha256`` 覆盖投影版本、事件 id、投影与来源列集合。

    不是源行哈希（源表无该列）；仅用于同一 ``pp-v1`` 下的完整性/幂等核对。
    """

    payload = {
        "projection_version": PROJECTION_VERSION,
        "event_id": str(event_id),
        "payload_projection": {
            key: {
                "value": item.value,
                "provenance": item.provenance.value,
            }
            for key, item in sorted(projection.items())
        },
        "source_columns": list(_SOURCE_COLUMNS),
    }
    return "sha256:" + canonical_scope_hash(payload)


def _to_view(row: object) -> EventView:
    projection = _projection(row)
    occurred_at = _to_utc(row.created_at)
    return EventView(
        event_id=row.attempt_id,
        user_id=row.user_id,
        space_id=row.space_id,
        question_id=row.question_id,
        knowledge_point_id=row.knowledge_point_id,
        evidence_type=EvidenceType(row.evidence_type),
        is_correct=None if row.is_correct is None else bool(row.is_correct),
        occurred_at=occurred_at,
        recorded_at=occurred_at,
        payload_hash=_payload_hash(row.attempt_id, projection),
        corrects_event_id=row.corrects_attempt_id,
        event_schema_version=EVENT_SCHEMA_VERSION,
        payload_projection=projection,
    )


class SqlEvidenceEventReader:
    """``EvidenceEventReader``（MR-1）的 SQL 实现；无状态，按调用取会话。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    def _base_conditions(
        user_id: UUID,
        *,
        time_range: TimeRange | None,
        filters: EventFilters | None,
        as_of: datetime | None,
    ) -> list[object]:
        table = ATTEMPT_EVENTS_READ
        conditions: list[object] = [table.c.user_id == user_id]
        if time_range is not None:
            start = _ensure_aware(time_range.start, "time_range.start")
            end = _ensure_aware(time_range.end, "time_range.end")
            if start is not None and end is not None and start > end:
                raise ContractValidationFailed("time_range.start 不能晚于 end")
            if start is not None:
                conditions.append(table.c.created_at >= start)
            if end is not None:
                conditions.append(table.c.created_at < end)
        if as_of is not None:
            conditions.append(table.c.created_at <= as_of)
        if filters is not None:
            if filters.knowledge_point_ids:
                # 只匹配主考点列；多考点快照见 ``payload_projection``，不在此处
                # 做跨方言 JSON 包含判断，避免语义含糊。
                conditions.append(
                    table.c.knowledge_point_id.in_(filters.knowledge_point_ids)
                )
            if filters.question_ids:
                conditions.append(table.c.question_id.in_(filters.question_ids))
            if filters.evidence_type is not None:
                conditions.append(
                    table.c.evidence_type == filters.evidence_type.value
                )
            # ``space_id`` 只作来源过滤，绝不是权限边界（DP-1）。
            if filters.space_id is not None:
                conditions.append(table.c.space_id == filters.space_id)
        return conditions

    async def list_events(
        self,
        ctx: ContractContext,
        *,
        time_range: TimeRange | None = None,
        after: str | None = None,
        limit: int = 50,
        filters: EventFilters | None = None,
        as_of: datetime | None = None,
    ) -> EventPage:
        user_id = _require_user(ctx)
        _validate_limit(limit)
        as_of = _ensure_aware(as_of, "as_of")
        position = decode_event_cursor(after) if after is not None else None

        table = ATTEMPT_EVENTS_READ
        conditions = self._base_conditions(
            user_id, time_range=time_range, filters=filters, as_of=as_of
        )
        if position is not None:
            conditions.append(
                or_(
                    table.c.created_at > position.recorded_at,
                    and_(
                        table.c.created_at == position.recorded_at,
                        table.c.attempt_id > position.event_id,
                    ),
                )
            )

        async with self._db.session() as session:
            rows = list(
                (
                    await session.execute(
                        select(table)
                        .where(*conditions)
                        .order_by(table.c.created_at.asc(), table.c.attempt_id.asc())
                        .limit(limit + 1)
                    )
                ).all()
            )
            watermark_row = (
                await session.execute(
                    select(func.max(table.c.created_at)).where(
                        table.c.user_id == user_id,
                        *(
                            [table.c.created_at <= as_of]
                            if as_of is not None
                            else []
                        ),
                    )
                )
            ).scalar_one_or_none()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        items = [_to_view(row) for row in page_rows]
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = encode_event_cursor(
                _to_utc(last.created_at), last.attempt_id
            )
        watermark = _to_utc(watermark_row) if watermark_row is not None else None
        return EventPage(items=items, next_cursor=next_cursor, watermark=watermark)

    async def get_events(
        self,
        ctx: ContractContext,
        event_ids: list[UUID] | tuple[UUID, ...],
    ) -> list[EventView]:
        user_id = _require_user(ctx)
        unique_ids: list[UUID] = []
        seen: set[UUID] = set()
        for event_id in event_ids:
            if event_id in seen:
                continue
            seen.add(event_id)
            unique_ids.append(event_id)
        if not unique_ids:
            return []
        if len(unique_ids) > MAX_EVENT_IDS:
            raise ContractValidationFailed(
                f"event_ids 最多 {MAX_EVENT_IDS} 个",
                details={"max_event_ids": MAX_EVENT_IDS},
            )

        table = ATTEMPT_EVENTS_READ
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(table).where(
                        table.c.user_id == user_id,
                        table.c.attempt_id.in_(unique_ids),
                    )
                )
            ).all()
        by_id = {row.attempt_id: _to_view(row) for row in rows}
        # 不存在或不属于当前账号的 id 一律视为不存在（防枚举）。
        return [by_id[event_id] for event_id in unique_ids if event_id in by_id]


__all__ = [
    "ATTEMPT_EVENTS_READ",
    "EVENTS_METADATA",
    "EVENT_SCHEMA_VERSION",
    "MAX_EVENT_IDS",
    "MAX_LIMIT",
    "PROJECTION_VERSION",
    "SqlEvidenceEventReader",
]
