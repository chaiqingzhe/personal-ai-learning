"""事件只读来源（临时门面）。

**为什么存在**：任务 2.1 只需要事件、不需要 planning 的任务列表，因此可以
在 CP-001 落地前先跑起来。但仓库当前**没有任何事件读取契约**：

* ``attempts/contracts.py`` 只有 ``get_state`` / ``list_states``（状态，非事件）
* ``memory`` 的 ``SourceEventView`` 是模块内部实现，不对外
* ``kernel/contracts`` 没有 ``EvidenceEventReader``

**做法**：沿用 ``memory/models.py:59-70`` 已验证的合规模式——用**独立
MetaData** 建只读 Core ``Table`` 镜像，**不 import** ``attempts`` 的任何内部
模块，只执行 ``SELECT``，永不写。

**这是临时门面**，CP-001 就绪后应替换为记忆侧 MR-1。替换时只需改本文件。

**降到最低必要**：只取 CP-001 的 14 列；``step_records``（可能含作答原文）
**不读**。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Uuid,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.db.types import JSONB
from app.modules.cognitive.features import EventView
from app.modules.cognitive.ids import decode_event_cursor, encode_event_cursor

__all__ = [
    "ATTEMPT_EVENTS_READ",
    "CAPACITY_READ",
    "EXAM_DATES_READ",
    "OPEN_TASK_STATUSES",
    "PLANNING_METADATA",
    "SqlPlanningSource",
    "TASKS_READ",
    "TaskSnapshot",
    "READ_METADATA",
    "EventPage",
    "EventSourceUnavailable",
    "SqlEventSource",
    "TEMP_FACADE_VERSION",
]

#: 临时门面版本；CP-001 落地后递增并替换实现。
TEMP_FACADE_VERSION = "temp-event-facade-v1"

#: 独立 MetaData：**不与业务 Base 共享**，避免误建/误迁。
READ_METADATA = MetaData()

#: ``attempt_events`` 的最小只读投影（14 列，见 CP-001）。
#: 刻意**不含** ``step_records``（可能含作答原文，违反最小必要原则）。
#: 列类型必须与真实 DDL 一致（``attempts/models.py:77-155``），否则 SQLite
#: 的 UUID 存储格式（32 位无连字符）与查询绑定值不匹配，会静默查空。
ATTEMPT_EVENTS_READ = Table(
    "attempt_events",
    READ_METADATA,
    Column("attempt_id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True)),
    Column("user_id", Uuid(as_uuid=True)),
    Column("question_id", Uuid(as_uuid=True)),
    Column("question_version", Integer),
    Column("client_attempt_id", Uuid(as_uuid=True)),
    Column("knowledge_point_id", Uuid(as_uuid=True)),
    Column("knowledge_point_ids", JSONB),
    Column("evidence_type", String(2)),
    Column("hint_level_used", String(2)),
    Column("viewed_solution_before_answer", Boolean),
    Column("is_correct", Boolean),
    Column("duration_ms", Integer),
    Column("is_retest", Boolean),
    Column("corrects_attempt_id", Uuid(as_uuid=True)),
    Column("evidence_weight", Float),
    Column("weight_source", String(16)),
    Column("created_at", DateTime(timezone=True)),
    Index("ix_attempt_events_user_created", "user_id", "created_at"),
)


class EventSourceUnavailable(RuntimeError):
    """事件来源不可用（表不存在 / 契约未就绪）。"""


@dataclass(frozen=True, slots=True)
class EventPage:
    """一页事件 + 下一页游标。"""

    events: tuple[EventView, ...]
    next_cursor: str | None
    facade_version: str = TEMP_FACADE_VERSION


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "t", "yes", "y"}


def _as_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _row_to_view(row) -> EventView:
    duration = row.duration_ms
    return EventView(
        event_id=row.attempt_id,
        question_id=row.question_id,
        knowledge_point_id=row.knowledge_point_id,
        evidence_type=str(row.evidence_type or "E1").upper(),
        is_correct=bool(row.is_correct),
        hint_level=str(row.hint_level_used or "L0").upper(),
        duration_ms=int(duration) if duration is not None else None,
        is_retest=bool(row.is_retest),
        created_at=_as_utc(row.created_at),
        corrects_attempt_id=row.corrects_attempt_id,
        evidence_weight=(
            float(row.evidence_weight)
            if row.evidence_weight is not None
            else None
        ),
        weight_source=row.weight_source,
    )


class SqlEventSource:
    """只读事件来源。所有查询强制按 ``user_id`` 过滤（fail-closed）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_recent_events(
        self, user_id: UUID, *, limit: int = 2000
    ) -> EventPage:
        """取该用户**最近** N 条事件（按 ``created_at`` 升序返回）。

        为什么需要它：``list_events`` 带 ``ORDER BY created_at ASC LIMIT N``，
        在「不带 ``after`` 游标」的调用下永远返回**最旧**的 N 条。重用户在
        积累超过 N 条事件后，**最新事件永远进不了证据**（"每天学习"静默冻结）。

        这里改成「先按时间倒序取 N 条，再反转成升序」，保证窗口跟随最新数据。
        代价是早于窗口的历史事件不参与本轮计算——对顺序依赖与漂移检测来说，
        近期窗口才是有效依据；需要全量时用 ``events_per_user`` 调大。
        """

        table = ATTEMPT_EVENTS_READ
        page_limit = max(1, min(int(limit), 20000))
        stmt = (
            select(table)
            .where(table.c.user_id == user_id)
            .order_by(table.c.created_at.desc(), table.c.attempt_id.desc())
            .limit(page_limit)
        )
        try:
            rows = (await self._session.execute(stmt)).all()
        except Exception as exc:  # noqa: BLE001
            raise EventSourceUnavailable(
                f"读取 attempt_events 失败（临时门面 {TEMP_FACADE_VERSION}）：{exc}"
            ) from exc

        ordered = list(reversed(rows))
        events = tuple(_row_to_view(row) for row in ordered)
        next_cursor = None
        if ordered:
            last = ordered[-1]
            next_cursor = encode_event_cursor(
                _as_utc(last.created_at), last.attempt_id
            )
        return EventPage(events=events, next_cursor=next_cursor)

    async def list_events(
        self,
        user_id: UUID,
        *,
        after: str | None = None,
        limit: int = 500,
    ) -> EventPage:
        """按写入顺序取该用户的事件（游标 = ``(created_at, attempt_id)``）。"""

        table = ATTEMPT_EVENTS_READ
        page_limit = max(1, min(int(limit), 2000))

        stmt = select(table).where(table.c.user_id == user_id)
        if after:
            try:
                after_at, after_id = decode_event_cursor(after)
            except ValueError as exc:
                raise EventSourceUnavailable(f"游标非法：{exc}") from exc
            stmt = stmt.where(
                (table.c.created_at > after_at)
                | (
                    (table.c.created_at == after_at)
                    & (table.c.attempt_id > after_id)
                )
            )
        stmt = stmt.order_by(
            table.c.created_at.asc(), table.c.attempt_id.asc()
        ).limit(page_limit)

        try:
            rows = (await self._session.execute(stmt)).all()
        except Exception as exc:  # noqa: BLE001 - 表不存在等结构性错误
            raise EventSourceUnavailable(
                f"读取 attempt_events 失败（临时门面 {TEMP_FACADE_VERSION}）：{exc}"
            ) from exc

        events = tuple(_row_to_view(row) for row in rows)
        next_cursor = None
        if events:
            last = rows[-1]
            next_cursor = encode_event_cursor(
                _as_utc(last.created_at), last.attempt_id
            )
        return EventPage(events=events, next_cursor=next_cursor)


async def count_events(session: AsyncSession, user_id: UUID) -> int:
    """该用户的事件总数（用于选择「数据够不够跑规律」）。"""

    from sqlalchemy import func

    table = ATTEMPT_EVENTS_READ
    stmt = select(func.count()).select_from(table).where(table.c.user_id == user_id)
    return int((await session.execute(stmt)).scalar() or 0)


# ===========================================================================
# Planning 只读来源（临时门面）
# ===========================================================================
#
# 任务 2.5 需要 tasks / capacity_ledger / exam_dates 三张表的数据，但
# ``planning/contracts.py`` 目前**只有 create_task / create_retest_task，
# 零读取接口**（PP-001 已提交提案，尚无对方审核记录）。
#
# 与 ``ATTEMPT_EVENTS_READ`` 同样的合规模式：
#   * 独立 MetaData，**不 import** ``planning.models``；
#   * 只执行 SELECT，永不写；
#   * 标注为临时门面，PP-001 落地后替换。
#
# 这样 2.5 才能产出真实推断，而不是永远 abstained。

PLANNING_METADATA = MetaData()

#: 计划域开放状态（与 ``planning/domain.py`` 的 OPEN_TASK_STATUSES 对齐）。
OPEN_TASK_STATUSES: frozenset[str] = frozenset({"pending", "in_progress", "postponed"})

TASKS_READ = Table(
    "tasks",
    PLANNING_METADATA,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("user_id", Uuid(as_uuid=True)),
    Column("space_id", Uuid(as_uuid=True)),
    Column("task_type", String(24)),
    Column("title", String(300)),
    Column("due_at", DateTime(timezone=True)),
    Column("status", String(16)),
    Column("completed_at", DateTime(timezone=True)),
    Column("postponed_count", Integer),
    Column("payload", JSONB),
    Column("created_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
)

CAPACITY_READ = Table(
    "capacity_ledger",
    PLANNING_METADATA,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("user_id", Uuid(as_uuid=True)),
    Column("day", Date),
    Column("daily_minutes", Integer),
    Column("used_minutes", Integer),
    Column("weighted_avg_sec", Float),
    Column("completion_factor", Float),
)

EXAM_DATES_READ = Table(
    "exam_dates",
    PLANNING_METADATA,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("user_id", Uuid(as_uuid=True)),
    Column("subject", String(64)),
    Column("exam_date", Date),
)


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    """一个计划任务的最小只读投影（2.5 的输入）。"""

    task_id: UUID
    task_type: str
    title: str
    due_at: datetime | None
    status: str
    created_at: datetime | None
    completed_at: datetime | None
    postponed_count: int
    knowledge_point_ids: tuple[str, ...] = ()
    payload: Mapping[str, Any] = field(default_factory=dict)


def _payload_kps(payload: Any) -> tuple[str, ...]:
    """从 payload 里尽力解析知识点 id（不假设键名存在）。"""

    if not isinstance(payload, Mapping):
        return ()
    raw = payload.get("knowledge_point_ids") or payload.get("knowledge_point_id")
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (raw,)
    if isinstance(raw, (list, tuple)):
        return tuple(str(item) for item in raw if item)
    return ()


class SqlPlanningSource:
    """计划域只读来源。所有查询强制按 ``user_id`` 过滤（fail-closed）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_open_tasks(
        self, user_id: UUID, *, limit: int = 200
    ) -> list[TaskSnapshot]:
        """该用户当前开放的任务（按 due_at 升序，无截止时间的排最后）。"""

        table = TASKS_READ
        stmt = (
            select(table)
            .where(
                table.c.user_id == user_id,
                table.c.status.in_(sorted(OPEN_TASK_STATUSES)),
            )
            .order_by(table.c.due_at.is_(None), table.c.due_at.asc())
            .limit(max(1, min(int(limit), 2000)))
        )
        try:
            rows = (await self._session.execute(stmt)).all()
        except Exception as exc:  # noqa: BLE001 - 表不存在等结构性错误
            raise EventSourceUnavailable(
                f"读取 planning.tasks 失败（临时门面 {TEMP_FACADE_VERSION}）：{exc}；"
                "确认已 alembic upgrade head，或等待 PP-001 落地"
            ) from exc

        out: list[TaskSnapshot] = []
        for row in rows:
            out.append(
                TaskSnapshot(
                    task_id=row.id,
                    task_type=str(row.task_type or "new"),
                    title=str(row.title or ""),
                    due_at=_as_utc(row.due_at) if row.due_at else None,
                    status=str(row.status or "pending"),
                    created_at=_as_utc(row.created_at) if row.created_at else None,
                    completed_at=(
                        _as_utc(row.completed_at) if row.completed_at else None
                    ),
                    postponed_count=int(row.postponed_count or 0),
                    knowledge_point_ids=_payload_kps(row.payload),
                    payload=dict(row.payload) if isinstance(row.payload, Mapping) else {},
                )
            )
        return out
