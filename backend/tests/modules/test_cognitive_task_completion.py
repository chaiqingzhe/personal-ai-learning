"""任务 2.5 端到端：从 planning 只读门面取任务 → 产出完成概率 / 正确 abstain。"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

import app.modules.attempts.models  # noqa: F401
import app.modules.planning.models  # noqa: F401
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.modules.cognitive.enums import (
    AbstainReason,
    CalibrationStatus,
    InferenceStatus,
    InferenceTaskType,
    OutputMode,
)
from app.modules.cognitive.jobs import DailyLearningJob
from app.modules.cognitive.repository import InferenceLedgerRepository
from app.modules.cognitive.sources import ATTEMPT_EVENTS_READ
from app.modules.planning.models import Task

NOW = datetime(2026, 1, 10, 20, tzinfo=UTC)


def _ctx(user_id: UUID, space_id: UUID) -> RequestContext:
    return RequestContext(
        user_id=user_id, space_id=space_id, role="system",
        request_id="t", trace_id="t",
    )


async def _seed_events(db: Database, user_id: UUID, space_id: UUID, kp: UUID, n: int) -> None:
    random.seed(41)
    async with db.session() as session:
        for index in range(n):
            moment = NOW - timedelta(hours=n - index)
            rate = 0.95 if moment.hour >= 18 else 0.2
            await session.execute(
                ATTEMPT_EVENTS_READ.insert().values(
                    attempt_id=uuid4(), space_id=space_id, user_id=user_id,
                    question_id=uuid4(), question_version=1,
                    client_attempt_id=uuid4(), knowledge_point_id=kp,
                    evidence_type="E1", hint_level_used="L0",
                    viewed_solution_before_answer=False,
                    is_correct=random.random() < rate,
                    duration_ms=90_000, is_retest=False, evidence_weight=1.0,
                    weight_source="v1_prior", created_at=moment,
                )
            )


async def _seed_task(
    db: Database, user_id: UUID, space_id: UUID, *,
    title: str, due_at: datetime | None, status: str = "pending",
) -> UUID:
    task_id = uuid4()
    async with db.session() as session:
        session.add(
            Task(
                id=task_id, user_id=user_id, space_id=space_id, task_type="new",
                title=title, due_at=due_at, status=status, completed_at=None,
                postponed_count=0, payload={},
                scheduler_algorithm="fixed_interval", scheduler_version="v1",
                schema_version=1,
            )
        )
    return task_id


async def _task_inferences(db: Database, user_id: UUID, space_id: UUID):
    repo = InferenceLedgerRepository(db)
    page = await repo.list(_ctx(user_id, space_id), status_in=(InferenceStatus.ACTIVE,), limit=100)
    return [
        item for item in page.items
        if item.task_type is InferenceTaskType.TASK_COMPLETION_PROBABILITY
    ]


@pytest.mark.asyncio
async def test_due_at_present_produces_probability(db: Database) -> None:
    """有 due_at -> 产出概率区间；冷启动未校准时降级为 ``interval_only``。

    **断言为何收紧（因 T8 降级矩阵而变，不是放宽断言）**：改动前这里接受
    ``point_with_interval`` 或 ``interval_only`` 二者之一；改动后台账里还没有
    任何「已完成 / 逾期」的任务，``CalibrationMonitor`` 判 ``insufficient_data``，
    输出侧降级为 ``uncalibrated``（jobs 的「自锁陷阱」注释），因此**必须**是
    ``interval_only``，且 ``calibration.status`` 必须是 ``uncalibrated``——
    系统不得在没验证过的情况下声称已校准，也不得在这种状态下给点估计语义。
    """

    user_id, space_id, kp = uuid4(), uuid4(), uuid4()
    await _seed_events(db, user_id, space_id, kp, 40)
    task_id = await _seed_task(
        db, user_id, space_id, title="有截止", due_at=NOW + timedelta(hours=12)
    )

    await DailyLearningJob(db).run(as_of=NOW, user_ids=[user_id])

    records = await _task_inferences(db, user_id, space_id)
    assert len(records) == 1
    record = records[0]
    assert record.subject.id == str(task_id)
    assert record.output_mode is OutputMode.INTERVAL_ONLY
    assert record.uncertainty.calibration.status is CalibrationStatus.UNCALIBRATED
    assert record.value is not None
    interval = record.value.interval
    assert interval.lower <= record.value.p_done <= interval.upper
    assert 0.0 <= record.value.p_done <= 1.0


@pytest.mark.asyncio
async def test_missing_due_at_abstains_with_censoring_reason(db: Database) -> None:
    """无 due_at -> 必须 abstained(censoring_unavailable)，**不得用默认值冒充**。"""

    user_id, space_id, kp = uuid4(), uuid4(), uuid4()
    await _seed_events(db, user_id, space_id, kp, 40)
    await _seed_task(db, user_id, space_id, title="无截止", due_at=None, status="in_progress")

    await DailyLearningJob(db).run(as_of=NOW, user_ids=[user_id])

    records = await _task_inferences(db, user_id, space_id)
    assert len(records) == 1
    record = records[0]
    assert record.output_mode is OutputMode.ABSTAINED
    assert record.abstain_reason is AbstainReason.CENSORING_UNAVAILABLE
    assert record.value is None


@pytest.mark.asyncio
async def test_only_open_tasks_are_scored(db: Database) -> None:
    """已取消/已完成的任务不得被评分。"""

    user_id, space_id, kp = uuid4(), uuid4(), uuid4()
    await _seed_events(db, user_id, space_id, kp, 40)
    await _seed_task(db, user_id, space_id, title="开放", due_at=NOW + timedelta(hours=5))
    await _seed_task(
        db, user_id, space_id, title="已取消",
        due_at=NOW + timedelta(hours=5), status="cancelled",
    )
    await _seed_task(
        db, user_id, space_id, title="已完成",
        due_at=NOW + timedelta(hours=5), status="done",
    )

    await DailyLearningJob(db).run(as_of=NOW, user_ids=[user_id])

    records = await _task_inferences(db, user_id, space_id)
    assert len(records) == 1, "只应给开放任务评分"


@pytest.mark.asyncio
async def test_task_completion_is_idempotent(db: Database) -> None:
    """同一天重跑不产生重复任务推断。"""

    user_id, space_id, kp = uuid4(), uuid4(), uuid4()
    await _seed_events(db, user_id, space_id, kp, 40)
    await _seed_task(db, user_id, space_id, title="任务", due_at=NOW + timedelta(hours=8))

    job = DailyLearningJob(db)
    first = await job.run(as_of=NOW, user_ids=[user_id])
    second = await job.run(as_of=NOW, user_ids=[user_id])

    assert first.tasks_scored == 1
    assert second.tasks_scored == 0
    assert len(await _task_inferences(db, user_id, space_id)) == 1


@pytest.mark.asyncio
async def test_knowledge_point_scoping(db: Database) -> None:
    """任务带知识点标签时，只用该知识点的事件。

    这里让任务指向一个**没有事件**的知识点，结果应为 abstain（证据不足），
    而不是拿无关事件硬算。
    """

    user_id, space_id, kp = uuid4(), uuid4(), uuid4()
    await _seed_events(db, user_id, space_id, kp, 40)
    other_kp = uuid4()

    task_id = uuid4()
    async with db.session() as session:
        session.add(
            Task(
                id=task_id, user_id=user_id, space_id=space_id, task_type="new",
                title="另一知识点", due_at=NOW + timedelta(hours=6), status="pending",
                completed_at=None, postponed_count=0,
                payload={"knowledge_point_id": str(other_kp)},
                scheduler_algorithm="fixed_interval", scheduler_version="v1",
                schema_version=1,
            )
        )

    await DailyLearningJob(db).run(as_of=NOW, user_ids=[user_id])

    records = await _task_inferences(db, user_id, space_id)
    assert len(records) == 1
    record = records[0]
    assert record.output_mode is OutputMode.ABSTAINED
    assert record.abstain_reason is AbstainReason.INSUFFICIENT_DATA


@pytest.mark.asyncio
async def test_dry_run_scores_nothing(db: Database) -> None:
    user_id, space_id, kp = uuid4(), uuid4(), uuid4()
    await _seed_events(db, user_id, space_id, kp, 40)
    await _seed_task(db, user_id, space_id, title="任务", due_at=NOW + timedelta(hours=6))

    report = await DailyLearningJob(db).run(as_of=NOW, dry_run=True, user_ids=[user_id])
    assert report.tasks_scored == 1  # 计数了，但未写库
    assert await _task_inferences(db, user_id, space_id) == []
