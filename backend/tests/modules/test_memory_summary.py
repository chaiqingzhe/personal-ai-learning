"""摘要生成 / 重建 / stale 联动（阶段 5B，SQLite，无模型）。

覆盖：
* 无模型 → 规则摘要 + ``+rule`` + ``degraded``，``derivation_run.model_name`` 为空；
* 空账号仍生成“暂无已确认记忆”摘要；
* ``force=False`` 输入未变不新增行，``force=True`` 旧 active 变 superseded；
* 创建 / 归档 / 软删 / 源删除失效后摘要 stale；
* 同 scope 最多 1 条 active（唯一索引 + 并发回读）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

import app.modules.memory.summary.generator as generator_module
import app.modules.memory.summary.queries as summary_queries
from app.kernel.contracts.context import RequestContext
from app.modules.memory.lifecycle.propagation import propagate_source_deletion
from app.modules.memory.lifecycle.service import MemoryLifecycleService
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryChangeFeed,
    MemoryDerivationRun,
    MemoryEvidence,
    MemorySummary,
)
from app.modules.memory.service import SqlMemoryService
from app.modules.memory.summary.generator import MemorySummaryService


def _ctx(user_id: UUID) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=uuid4(),
        role="student",
        request_id="summary-test",
        trace_id="summary-test",
    )


async def _add_assertion(
    db,
    user_id: UUID,
    *,
    subject: str | None = None,
    fact_type: str = "preference",
    predicate: str | None = None,
    content: str = "偏好先看例题再练习",
    status: str = "accepted",
    valid_to: datetime | None = None,
    deleted_at: datetime | None = None,
    recorded_at: datetime | None = None,
) -> UUID:
    row = MemoryAssertion(
        user_id=user_id,
        space_id=None,
        assertion_type="preference" if fact_type == "preference" else "fact",
        origin_type="user_stated",
        authority_level="self_report",
        subject_type="subject" if subject else "user",
        subject_id=subject or str(user_id),
        academic_subject=subject,
        subject_key=f"subject:{subject}" if subject else f"user:{user_id}",
        predicate=predicate or {"preference": "prefers", "goal": "aims_for"}.get(
            fact_type, "noted"
        ),
        object_value=content,
        object_type="text",
        content=content,
        fact_type=fact_type,
        confidence=0.6,
        status=status,
        version=1,
        created_by="user",
        valid_to=valid_to,
        deleted_at=deleted_at,
    )
    if recorded_at is not None:
        row.recorded_at = recorded_at
    async with db.session() as session:
        session.add(row)
    return row.id


async def _add_event(db, user_id: UUID) -> UUID:
    from app.modules.attempts.models import AttemptEvent

    event = AttemptEvent(
        attempt_id=uuid4(),
        space_id=uuid4(),
        user_id=user_id,
        question_id=uuid4(),
        question_version=1,
        evidence_type="E1",
        hint_level_used="L0",
        is_correct=True,
        evidence_weight=1.0,
        client_attempt_id=uuid4(),
        knowledge_point_id=uuid4(),
        created_at=datetime.now(UTC),
    )
    async with db.session() as session:
        session.add(event)
    return event.attempt_id


async def _add_evidence(
    db, user_id: UUID, assertion_id: UUID, event_id: UUID
) -> None:
    async with db.session() as session:
        session.add(
            MemoryEvidence(
                assertion_id=assertion_id,
                user_id=user_id,
                source_kind="attempt_event",
                event_id=event_id,
                evidence_role="supports",
                position=0,
                status="valid",
            )
        )


async def _summary(db, summary_id: UUID) -> MemorySummary:
    async with db.session() as session:
        return await session.get(MemorySummary, summary_id)


async def _count(db, model) -> int:
    async with db.session() as session:
        return int(
            (await session.execute(select(func.count()).select_from(model))).scalar_one()
        )


async def _active_summary(db, user_id: UUID, scope_key: str) -> MemorySummary | None:
    async with db.session() as session:
        return (
            await session.execute(
                select(MemorySummary).where(
                    MemorySummary.user_id == user_id,
                    MemorySummary.scope_key == scope_key,
                    MemorySummary.status == "active",
                )
            )
        ).scalars().first()


# --------------------------------------------------------------------- rebuild
async def test_rule_rebuild_without_llm(db) -> None:
    user_id = uuid4()
    assertion_id = await _add_assertion(db, user_id, subject="数学")
    event_id = await _add_event(db, user_id)
    await _add_evidence(db, user_id, assertion_id, event_id)

    result = await MemorySummaryService(db).rebuild(
        _ctx(user_id), scope_type="user", tier="long"
    )

    assert result.created is True
    assert result.degraded is True
    summary = result.summary
    assert summary.generator_version.startswith("memory-summary/v1")
    assert summary.generator_version.endswith("+rule")
    assert summary.source_assertion_ids == [str(assertion_id)]
    assert summary.source_event_count == 1
    assert "偏好先看例题再练习" in summary.content

    async with db.session() as session:
        run = await session.get(MemoryDerivationRun, result.derivation_run_id)
        assert run is not None
        assert run.run_type == "summary"
        assert run.trigger_kind == "user"
        assert run.status == "succeeded"
        assert run.model_name is None
        assert run.algorithm_version == "rule-v1"
        change = (
            await session.execute(
                select(MemoryChangeFeed).where(
                    MemoryChangeFeed.kind == "summary_rebuilt",
                    MemoryChangeFeed.target_id == summary.id,
                )
            )
        ).scalars().one()
        assert change.target_type == "summary"


async def test_empty_account_still_generates_summary(db) -> None:
    user_id = uuid4()

    result = await MemorySummaryService(db).rebuild(
        _ctx(user_id), scope_type="user", tier="long"
    )

    assert result.created is True
    assert result.summary.source_assertion_ids == []
    assert result.summary.source_event_count == 0
    assert "暂无已确认记忆" in result.summary.content


async def test_subject_rebuild_only_uses_that_subject(db) -> None:
    user_id = uuid4()
    await _add_assertion(db, user_id, subject="数学", content="数学偏好")
    await _add_assertion(db, user_id, subject="物理", content="物理偏好")

    result = await MemorySummaryService(db).rebuild(
        _ctx(user_id), scope_type="subject", academic_subject="数学", tier="mid"
    )

    assert result.summary.scope_key == "subject:数学"
    assert len(result.summary.source_assertion_ids) == 1
    assert "数学偏好" in result.summary.content
    assert "物理偏好" not in result.summary.content


async def test_force_false_reuses_unchanged_input(db) -> None:
    user_id = uuid4()
    await _add_assertion(db, user_id)
    service = MemorySummaryService(db)

    first = await service.rebuild(_ctx(user_id), scope_type="user", tier="long")
    second = await service.rebuild(_ctx(user_id), scope_type="user", tier="long")

    assert second.created is False
    assert second.summary.id == first.summary.id
    assert await _count(db, MemorySummary) == 1
    assert await _count(db, MemoryDerivationRun) == 1


async def test_force_true_supersedes_old_active(db) -> None:
    user_id = uuid4()
    await _add_assertion(db, user_id)
    service = MemorySummaryService(db)

    first = await service.rebuild(_ctx(user_id), scope_type="user", tier="long")
    second = await service.rebuild(
        _ctx(user_id), scope_type="user", tier="long", force=True
    )

    assert second.created is True
    assert second.summary.id != first.summary.id
    old = await _summary(db, first.summary.id)
    assert old.status == "superseded"
    assert old.valid_to is not None
    assert await _count(db, MemorySummary) == 2
    assert await _count(db, MemoryDerivationRun) == 2
    scope_key = f"user:{user_id}"
    assert await _active_summary(db, user_id, scope_key) is not None


async def test_integrity_error_falls_back_to_existing_active(db, monkeypatch) -> None:
    user_id = uuid4()
    service = MemorySummaryService(db)
    first = await service.rebuild(_ctx(user_id), scope_type="user", tier="long")

    calls = {"n": 0}
    real_get_active = summary_queries.get_active_summary

    async def _first_miss(session, user_id_, *, tier, scope_key):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return await real_get_active(
            session, user_id_, tier=tier, scope_key=scope_key
        )

    monkeypatch.setattr(summary_queries, "get_active_summary", _first_miss)

    real_update = generator_module.update

    def _noop_update(model):  # noqa: ANN001
        # 模拟并发事务：supersede 命中 0 行，active 槽位仍被占用。
        return real_update(model).where(MemorySummary.id.is_(None))

    monkeypatch.setattr(generator_module, "update", _noop_update)

    second = await service.rebuild(
        _ctx(user_id), scope_type="user", tier="long", force=True
    )

    assert second.created is False
    assert second.summary.id == first.summary.id
    assert await _count(db, MemorySummary) == 1
    assert await _count(db, MemoryDerivationRun) == 1


async def test_active_slot_unique_index(db) -> None:
    user_id = uuid4()
    scope_key = f"user:{user_id}"
    first = MemorySummary(
        user_id=user_id,
        tier="long",
        scope_type="user",
        scope_key=scope_key,
        content="旧摘要",
        generator_version="memory-summary/v1+rule",
        status="active",
    )
    async with db.session() as session:
        session.add(first)

    with pytest.raises(IntegrityError):
        async with db.session() as session:
            session.add(
                MemorySummary(
                    user_id=user_id,
                    tier="long",
                    scope_type="user",
                    scope_key=scope_key,
                    content="并发摘要",
                    generator_version="memory-summary/v1+rule",
                    status="active",
                )
            )
            await session.flush()


# ----------------------------------------------------------------------- stale
async def test_create_fact_marks_account_summary_stale(db) -> None:
    user_id = uuid4()
    ctx = _ctx(user_id)
    built = await MemorySummaryService(db).rebuild(
        ctx, scope_type="user", tier="long"
    )
    event_id = await _add_event(db, user_id)

    await SqlMemoryService(db).create_fact(
        ctx,
        fact_type="preference",
        content="新的账号偏好",
        confidence=0.6,
        source_event_ids=[event_id],
    )

    summary = await _summary(db, built.summary.id)
    assert summary.status == "stale"
    assert summary.valid_to is None
    assert summary.source_assertion_ids == []


async def test_create_assertion_marks_subject_and_account_stale(db) -> None:
    user_id = uuid4()
    ctx = _ctx(user_id)
    service = MemorySummaryService(db)
    account = await service.rebuild(ctx, scope_type="user", tier="long")
    math = await service.rebuild(
        ctx, scope_type="subject", academic_subject="数学", tier="mid"
    )
    physics = await service.rebuild(
        ctx, scope_type="subject", academic_subject="物理", tier="mid"
    )
    event_id = await _add_event(db, user_id)

    await SqlMemoryService(db).create_assertion(
        ctx,
        scope="subject",
        academic_subject="数学",
        fact_type="preference",
        predicate="preferred_example_order",
        content="数学偏好先看例题",
        confidence=0.6,
        source_event_ids=[event_id],
    )

    assert (await _summary(db, account.summary.id)).status == "stale"
    assert (await _summary(db, math.summary.id)).status == "stale"
    assert (await _summary(db, physics.summary.id)).status == "active"


async def test_archive_fact_marks_summary_stale(db) -> None:
    user_id = uuid4()
    ctx = _ctx(user_id)
    event_id = await _add_event(db, user_id)
    fact, _ = await SqlMemoryService(db).create_fact(
        ctx,
        fact_type="preference",
        content="待归档偏好",
        confidence=0.6,
        source_event_ids=[event_id],
    )
    built = await MemorySummaryService(db).rebuild(
        ctx, scope_type="user", tier="long"
    )

    await SqlMemoryService(db).archive_fact(ctx, fact.id)

    assert (await _summary(db, built.summary.id)).status == "stale"


async def test_soft_delete_marks_summary_stale_without_valid_to(db) -> None:
    user_id = uuid4()
    ctx = _ctx(user_id)
    assertion_id = await _add_assertion(db, user_id, subject="数学")
    built = await MemorySummaryService(db).rebuild(
        ctx, scope_type="subject", academic_subject="数学", tier="mid"
    )

    await MemoryLifecycleService(db).soft_delete(
        ctx, assertion_id, expected_version=1, reason="user_request"
    )

    summary = await _summary(db, built.summary.id)
    assert summary.status == "stale"
    assert summary.valid_to is None
    # stale 不改来源断言集合（需要 rebuild 才会重算）。
    assert summary.source_assertion_ids == [str(assertion_id)]


async def test_source_deletion_marks_summary_stale(db) -> None:
    user_id = uuid4()
    ctx = _ctx(user_id)
    event_id = await _add_event(db, user_id)
    assertion_id = await _add_assertion(db, user_id, subject="数学")
    await _add_evidence(db, user_id, assertion_id, event_id)
    built = await MemorySummaryService(db).rebuild(
        ctx, scope_type="subject", academic_subject="数学", tier="mid"
    )

    result = await propagate_source_deletion(
        ctx, event_ids=[event_id], db=db
    )

    assert result.assertions_invalidated == 1
    async with db.session() as session:
        row = await session.get(MemoryAssertion, assertion_id)
        assert row.valid_to is not None
    assert (await _summary(db, built.summary.id)).status == "stale"
