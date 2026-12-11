"""阶段 4：记忆作业台账（``enqueue`` 幂等 + 清理 dry-run）测试。

DP-4 未确认：``run_cleanup(dry_run=False)`` 必须 422 且不写任何行。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.errors import ValidationFailed
from app.modules.memory.lifecycle.jobs import (
    enqueue,
    run_cleanup,
    run_cleanup_dry_run,
)
from app.modules.memory.models import MemoryAssertion, MemoryJob

NOW = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)


def _deleted_assertion(
    user_id: UUID,
    *,
    subject_key: str,
    deleted_at: datetime | None,
) -> MemoryAssertion:
    return MemoryAssertion(
        id=uuid4(),
        user_id=user_id,
        assertion_type="preference",
        origin_type="user_stated",
        authority_level="self_report",
        subject_type="user",
        subject_id=str(user_id),
        subject_key=subject_key,
        predicate="prefers",
        object_value="x",
        object_type="text",
        content=f"断言 {subject_key}",
        confidence=0.8,
        status="accepted",
        valid_from=NOW - timedelta(days=60),
        recorded_at=NOW - timedelta(days=60),
        updated_at=NOW - timedelta(days=60),
        version=2,
        created_by="user",
        deleted_at=deleted_at,
        deleted_by="user" if deleted_at is not None else None,
        delete_reason="user_request" if deleted_at is not None else None,
    )


async def _count(session: AsyncSession, model: type) -> int:
    return int(
        (await session.execute(select(func.count()).select_from(model))).scalar_one()
    )


# ------------------------------------------------------------------ enqueue
async def test_enqueue_dedupes_non_terminal_jobs(db) -> None:  # noqa: ANN001
    async with db.session() as session:
        first = await enqueue(
            session,
            job_type="cleanup",
            user_id=uuid4(),
            dedupe_key="cleanup:user",
            payload={"a": 1},
        )
        second = await enqueue(
            session,
            job_type="cleanup",
            user_id=uuid4(),
            dedupe_key="cleanup:user",
            payload={"a": 2},
        )
        assert first.id == second.id
        assert first.payload == {"a": 1}
        assert first.status == "pending"

    async with db.session() as session:
        assert await _count(session, MemoryJob) == 1


async def test_enqueue_creates_new_row_after_terminal(db) -> None:  # noqa: ANN001
    async with db.session() as session:
        first = await enqueue(session, job_type="decay", dedupe_key="decay:user")
        first_id = first.id

    async with db.session() as session:
        job = await session.get(MemoryJob, first_id)
        assert job is not None
        job.status = "succeeded"
        await session.flush()

    async with db.session() as session:
        second = await enqueue(session, job_type="decay", dedupe_key="decay:user")
        assert second.id != first_id

    async with db.session() as session:
        assert await _count(session, MemoryJob) == 2


async def test_enqueue_rejects_unknown_job_type(db) -> None:  # noqa: ANN001
    async with db.session() as session:
        with pytest.raises(ValidationFailed) as excinfo:
            await enqueue(session, job_type="explode")
        assert excinfo.value.code == "invalid_job_type"
        assert excinfo.value.status_code == 422


# --------------------------------------------------------------- dry-run
async def test_cleanup_dry_run_counts_without_deleting_rows(db) -> None:  # noqa: ANN001
    user, other = uuid4(), uuid4()
    old = _deleted_assertion(user, subject_key="old", deleted_at=NOW - timedelta(days=31))
    recent = _deleted_assertion(
        user, subject_key="recent", deleted_at=NOW - timedelta(days=10)
    )
    foreign = _deleted_assertion(
        other, subject_key="foreign", deleted_at=NOW - timedelta(days=31)
    )
    alive = _deleted_assertion(user, subject_key="alive", deleted_at=None)

    async with db.session() as session:
        session.add_all([old, recent, foreign, alive])
        await session.flush()

    async with db.session() as session:
        plan = await run_cleanup_dry_run(
            session, user_id=user, retention_days=30, now=NOW
        )

    assert plan.candidate_count == 1
    assert plan.candidate_ids == [old.id]
    assert plan.retention_days == 30
    assert plan.cutoff == NOW - timedelta(days=30)

    async with db.session() as session:
        # 业务行仍在：dry-run 只统计，绝不 DELETE/UPDATE。
        assert await _count(session, MemoryAssertion) == 4
        job = (await session.execute(select(MemoryJob))).scalars().one()
        assert job.id == plan.job_id
        assert job.job_type == "cleanup"
        assert job.status == "dry_run"
        assert job.user_id == user
        assert job.payload == {"retention_days": 30, "dry_run": True}
        assert job.attempts == 1
        assert job.started_at is not None
        assert job.finished_at is not None
        assert job.last_error is None


async def test_run_cleanup_dry_run_true_matches_dry_run(db) -> None:  # noqa: ANN001
    user = uuid4()
    row = _deleted_assertion(user, subject_key="old", deleted_at=NOW - timedelta(days=31))

    async with db.session() as session:
        session.add(row)
        await session.flush()

    async with db.session() as session:
        plan = await run_cleanup(session, dry_run=True, user_id=user, now=NOW)

    assert plan.candidate_count == 1
    assert plan.candidate_ids == [row.id]


async def test_physical_cleanup_is_disabled(db) -> None:  # noqa: ANN001
    async with db.session() as session:
        with pytest.raises(ValidationFailed) as excinfo:
            await run_cleanup(session, dry_run=False)
        assert excinfo.value.code == "physical_cleanup_disabled"
        assert excinfo.value.status_code == 422

    async with db.session() as session:
        # 不写任何行（连作业台账都没有）。
        assert await _count(session, MemoryJob) == 0
