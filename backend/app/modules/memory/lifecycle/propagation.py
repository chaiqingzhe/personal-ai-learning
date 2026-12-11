"""源事件/消息删除向记忆断言的传播（契约 A.5 / A.8 第 3 类删除）。

语义（与契约逐条对齐）：

* 只处理**当前账号**下 ``status='valid'`` 的 ``memory_evidence``；
* 命中证据统一置 ``tombstoned``（墓碑，不物理删）；
* 断言的剩余 ``supports`` 证据为 0 且仍处于 ``accepted/conflicted`` 当前有效
  时，置 ``valid_to=now`` + ``review_required=true``（**不改 status**），写修订，
  但**不写** assertion 级变更——契约 A.5 规定源删除只发布
  ``event_deleted`` / ``message_deleted``；
* ``dry_run=True`` 只计算、不写任何行；
* 幂等：没有可墓碑的有效证据时返回全 0，不写日志/变更。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import ValidationFailed
from app.modules.memory.lifecycle.service import (
    append_assertion_revision,
    assertion_snapshot,
)
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryEvidence,
)
from app.modules.memory.repository import MemoryRepository
from app.modules.memory.summary.staleness import mark_summaries_stale

#: 被源删除波及后仍会「失效」的断言状态（终态行不再改动）。
_INVALIDATABLE_STATUSES: frozenset[str] = frozenset({"accepted", "conflicted"})


@dataclass(slots=True)
class SourceDeletionResult:
    """传播结果（计数 + 被失效的断言 id）。"""

    event_count: int = 0
    message_count: int = 0
    evidence_tombstoned: int = 0
    assertions_affected: int = 0
    assertions_invalidated: int = 0
    invalidated_assertion_ids: list[UUID] = field(default_factory=list)
    dry_run: bool = False


def _normalize_ids(values: Iterable[UUID | str] | None) -> list[UUID]:
    seen: set[UUID] = set()
    result: list[UUID] = []
    for value in values or ():
        try:
            parsed = value if isinstance(value, UUID) else UUID(str(value))
        except (ValueError, TypeError, AttributeError):
            continue
        if parsed in seen:
            continue
        seen.add(parsed)
        result.append(parsed)
    return result


def _sorted_ids(values: Iterable[UUID]) -> list[UUID]:
    return sorted(set(values), key=str)


async def _support_counts(
    session: AsyncSession,
    user_id: UUID,
    assertion_ids: Sequence[UUID],
) -> dict[UUID, int]:
    if not assertion_ids:
        return {}
    rows = (
        await session.execute(
            select(MemoryEvidence.assertion_id, func.count())
            .where(
                MemoryEvidence.user_id == user_id,
                MemoryEvidence.assertion_id.in_(list(assertion_ids)),
                MemoryEvidence.status == "valid",
                MemoryEvidence.evidence_role == "supports",
            )
            .group_by(MemoryEvidence.assertion_id)
        )
    ).all()
    return {assertion_id: int(count) for assertion_id, count in rows}


async def propagate_source_deletion(
    ctx: RequestContext,
    *,
    event_ids: Sequence[UUID] | None = (),
    message_ids: Sequence[UUID] | None = (),
    dry_run: bool = False,
    db: Database | None = None,
    session: AsyncSession | None = None,
) -> SourceDeletionResult:
    """把源事件/消息删除传播到证据链与断言。

    二选一传入 ``db``（自建短会话，供 API 使用）或 ``session``（调用方已有
    工作单元，例如作业/测试）；本模块没有全局引擎，因此二者必须显式给一个。
    """

    if (db is None) == (session is None):
        raise RuntimeError("propagate_source_deletion 需要且只能传入 db 或 session 之一")

    events = _normalize_ids(event_ids)
    messages = _normalize_ids(message_ids)
    if not events and not messages:
        raise ValidationFailed(
            "validation_failed", "必须提供 event_ids 或 message_ids"
        )

    if session is not None:
        return await _propagate(
            session,
            ctx,
            events=events,
            messages=messages,
            dry_run=dry_run,
        )
    assert db is not None
    async with db.session() as owned:
        return await _propagate(
            owned,
            ctx,
            events=events,
            messages=messages,
            dry_run=dry_run,
        )


async def _propagate(
    session: AsyncSession,
    ctx: RequestContext,
    *,
    events: list[UUID],
    messages: list[UUID],
    dry_run: bool,
) -> SourceDeletionResult:
    repo = MemoryRepository(session, ctx)
    user_id = repo.user_id

    terms = []
    if events:
        terms.append(MemoryEvidence.event_id.in_(events))
    if messages:
        terms.append(MemoryEvidence.message_id.in_(messages))
    rows = list(
        (
            await session.execute(
                select(MemoryEvidence)
                .where(
                    MemoryEvidence.user_id == user_id,
                    MemoryEvidence.status == "valid",
                    or_(*terms),
                )
                .order_by(MemoryEvidence.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        # 幂等：没有可墓碑的有效证据 → 全 0，且不写任何行。
        return SourceDeletionResult(dry_run=dry_run)

    event_hits: dict[UUID, set[UUID]] = {event_id: set() for event_id in events}
    message_hits: dict[UUID, set[UUID]] = {
        message_id: set() for message_id in messages
    }
    for row in rows:
        if row.event_id is not None and row.event_id in event_hits:
            event_hits[row.event_id].add(row.assertion_id)
        if row.message_id is not None and row.message_id in message_hits:
            message_hits[row.message_id].add(row.assertion_id)

    event_count = sum(1 for hits in event_hits.values() if hits)
    message_count = sum(1 for hits in message_hits.values() if hits)

    matched_assertion_ids = {row.assertion_id for row in rows}
    assertions = list(
        (
            await session.execute(
                select(MemoryAssertion)
                .where(
                    MemoryAssertion.user_id == user_id,
                    MemoryAssertion.id.in_(list(matched_assertion_ids)),
                    MemoryAssertion.deleted_at.is_(None),
                )
                .order_by(MemoryAssertion.id.asc())
            )
        )
        .scalars()
        .all()
    )
    affected_ids = _sorted_ids(assertion.id for assertion in assertions)

    matched_support_hits: dict[UUID, int] = {}
    for row in rows:
        if row.evidence_role == "supports":
            matched_support_hits[row.assertion_id] = (
                matched_support_hits.get(row.assertion_id, 0) + 1
            )

    now = datetime.now(UTC)

    if dry_run:
        remaining = await _support_counts(session, user_id, affected_ids)
        candidate_invalidations = [
            assertion
            for assertion in assertions
            if assertion.status in _INVALIDATABLE_STATUSES
            and assertion.valid_to is None
            and remaining.get(assertion.id, 0) - matched_support_hits.get(assertion.id, 0)
            <= 0
        ]
        return SourceDeletionResult(
            event_count=event_count,
            message_count=message_count,
            evidence_tombstoned=len(rows),
            assertions_affected=len(assertions),
            assertions_invalidated=len(candidate_invalidations),
            invalidated_assertion_ids=_sorted_ids(
                assertion.id for assertion in candidate_invalidations
            ),
            dry_run=True,
        )

    for row in rows:
        row.status = "tombstoned"
    await session.flush()

    remaining = await _support_counts(session, user_id, affected_ids)
    invalidated_ids: list[UUID] = []
    for assertion in assertions:
        if (
            assertion.status in _INVALIDATABLE_STATUSES
            and assertion.valid_to is None
            and remaining.get(assertion.id, 0) == 0
        ):
            before = assertion_snapshot(assertion)
            assertion.valid_to = now
            assertion.review_required = True
            assertion.updated_by = "system"
            assertion.updated_at = now
            assertion.version = int(assertion.version) + 1
            await append_assertion_revision(
                session,
                assertion,
                "update",
                before=before,
                changed_by="system",
                actor_type="system",
                request_id=ctx.request_id,
            )
            invalidated_ids.append(assertion.id)

    invalidated_ids = _sorted_ids(invalidated_ids)
    detail: dict[str, object] = {
        "affected_assertion_ids": [str(item) for item in affected_ids],
        "invalidated_assertion_ids": [str(item) for item in invalidated_ids],
    }
    log_detail: dict[str, object] = {
        "event_count": event_count,
        "message_count": message_count,
        "evidence_tombstoned": len(rows),
        "assertions_affected": len(assertions),
        "assertions_invalidated": len(invalidated_ids),
        "affected_assertion_ids": [str(item) for item in affected_ids],
        "invalidated_assertion_ids": [str(item) for item in invalidated_ids],
        "dry_run": False,
    }

    for event_id in events:
        if not event_hits[event_id]:
            continue
        await repo.append_change(
            kind="event_deleted",
            target_type="event",
            target_id=event_id,
            detail=detail,
        )
        log = await repo.add_deletion_log(
            target_type="event",
            target_id=event_id,
            request_kind="source_deleted",
            reason="source_deleted",
            requested_by="system",
            effective_at=now,
            scope={"event_ids": [str(item) for item in events]},
            detail=log_detail,
        )
        log.propagation_status = "applied"
        log.requested_at = now

    for message_id in messages:
        if not message_hits[message_id]:
            continue
        await repo.append_change(
            kind="message_deleted",
            target_type="message",
            target_id=message_id,
            detail=detail,
        )
        log = await repo.add_deletion_log(
            target_type="message",
            target_id=message_id,
            request_kind="source_deleted",
            reason="source_deleted",
            requested_by="system",
            effective_at=now,
            scope={"message_ids": [str(item) for item in messages]},
            detail=log_detail,
        )
        log.propagation_status = "applied"
        log.requested_at = now

    # 阶段 5B：源删除使断言失效后，账号级 + 对应学科摘要置 stale。
    if invalidated_ids:
        invalidated_set = set(invalidated_ids)
        await mark_summaries_stale(session, user_id)
        subjects = {
            assertion.academic_subject
            for assertion in assertions
            if assertion.id in invalidated_set and assertion.academic_subject
        }
        for subject in sorted(subjects):
            await mark_summaries_stale(session, user_id, academic_subject=subject)

    return SourceDeletionResult(
        event_count=event_count,
        message_count=message_count,
        evidence_tombstoned=len(rows),
        assertions_affected=len(assertions),
        assertions_invalidated=len(invalidated_ids),
        invalidated_assertion_ids=invalidated_ids,
        dry_run=False,
    )


__all__ = ["SourceDeletionResult", "propagate_source_deletion"]
