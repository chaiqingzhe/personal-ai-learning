"""每日学习闭环：用户每天产生数据 → 模型每天学习 → 台账滚动更新。

这是「用户使用时自然产生数据」的核心验证：

1. 第 1 天只有少量事件 → 不跑规律（低于阈值）；
2. 第 2 天事件够了 → 产出规律并落台账（active）；
3. 第 3 天来了新事件 → 旧记录 `superseded`，新记录 `active`；
4. `dry_run` 不落库；
5. 同一天重复跑 → 幂等，不产生重复记录。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

import app.modules.attempts.models  # noqa: F401  注册 attempt_events（测试 fixture 需要）
from app.kernel.db.database import Database
from app.modules.cognitive.enums import InferenceStatus
from app.modules.cognitive.jobs import (
    CONSUMER_NAME,
    MIN_EVENTS_FOR_PATTERN,
    DailyLearningJob,
)
from app.modules.cognitive.repository import InferenceLedgerRepository

DAY1 = datetime(2026, 1, 10, 20, tzinfo=UTC)


async def _seed_events(
    db: Database,
    user_id: UUID,
    *,
    count: int,
    start: datetime,
    space_id: UUID,
) -> None:
    """直接向 ``attempt_events`` 插入事实行（测试 fixture）。

    走 Core INSERT 而不是 ``EvidenceEventStore``：后者需要 identity/question
    的跨模块校验，属于 attempts 的写路径测试；这里只关心认知侧能否**读到**
    并学习。
    """

    # 用 Core Table.insert 而不是 raw SQL：raw SQL 会把 UUID 写成带连字符的
    # 36 字符，而 SQLite 下 ``Uuid(as_uuid=True)`` 的存储格式是 32 位无连字符，
    # 两者不匹配会导致后续查询静默查空。
    from app.modules.cognitive.sources import ATTEMPT_EVENTS_READ

    async with db.session() as session:
        for index in range(count):
            moment = start + timedelta(minutes=index * 37)
            hour = moment.hour
            # 制造真实的时段差异：晚上正确率高、白天低
            correct = hour >= 18
            await session.execute(
                ATTEMPT_EVENTS_READ.insert().values(
                    attempt_id=uuid4(),
                    space_id=space_id,
                    user_id=user_id,
                    question_id=uuid4(),
                    question_version=1,
                    client_attempt_id=uuid4(),
                    knowledge_point_id=uuid4(),
                    evidence_type="E1",
                    hint_level_used="L0",
                    viewed_solution_before_answer=False,
                    is_correct=correct,
                    duration_ms=60_000,
                    is_retest=False,
                    evidence_weight=1.0,
                    weight_source="v1_prior",
                    created_at=moment,
                )
            )


@pytest.mark.asyncio
async def test_daily_learning_produces_and_rolls_forward(db: Database) -> None:
    """核心闭环：数据每天增长，台账每天滚动。"""

    user_id = uuid4()
    space_id = uuid4()
    job = DailyLearningJob(db)
    repo = InferenceLedgerRepository(db)

    # ---- 第 1 天：事件不足阈值 → 不学习 ----
    await _seed_events(
        db, user_id, count=MIN_EVENTS_FOR_PATTERN - 5, start=DAY1, space_id=space_id
    )
    report1 = await job.run(as_of=DAY1, user_ids=[user_id])
    assert report1.users_scanned == 1
    assert report1.patterns_written == 0
    assert report1.events_consumed == MIN_EVENTS_FOR_PATTERN - 5

    # ---- 第 2 天：补足事件 → 产出规律并落库 ----
    await _seed_events(db, user_id, count=30, start=DAY1 + timedelta(days=1), space_id=space_id)
    report2 = await job.run(as_of=DAY1 + timedelta(days=1), user_ids=[user_id])
    assert report2.patterns_written > 0, report2.as_dict()
    assert report2.failures == 0

    ctx = _ctx(user_id)
    page_after_day2 = await repo.list(
        ctx, status_in=(InferenceStatus.ACTIVE,), limit=50
    )
    active_day2 = {item.inference_id for item in page_after_day2.items}
    assert active_day2, "第 2 天应有 active 记录"

    # ---- 第 3 天：再来新事件 → 旧记录 superseded、新记录 active ----
    await _seed_events(db, user_id, count=25, start=DAY1 + timedelta(days=2), space_id=space_id)
    report3 = await job.run(as_of=DAY1 + timedelta(days=2), user_ids=[user_id])
    assert report3.patterns_written > 0
    assert report3.superseded > 0, report3.as_dict()

    page_after_day3 = await repo.list(
        ctx, status_in=(InferenceStatus.ACTIVE,), limit=50
    )
    active_day3 = {item.inference_id for item in page_after_day3.items}

    # 新 active 与第 2 天的不同（滚动更新）
    assert active_day3 != active_day2
    # 同 series 仍只有一条 active
    series = [item.series_key for item in page_after_day3.items]
    assert len(series) == len(set(series))

    # 旧记录仍在库里（superseded，不物理删）
    superseded = await repo.list(
        ctx, status_in=(InferenceStatus.SUPERSEDED,), limit=50
    )
    assert len(superseded.items) >= len(active_day2)


@pytest.mark.asyncio
async def test_dry_run_writes_nothing(db: Database) -> None:
    """`dry_run` 只计算不落库。"""

    user_id = uuid4()
    await _seed_events(
        db, user_id, count=30, start=DAY1, space_id=uuid4()
    )
    job = DailyLearningJob(db)
    report = await job.run(as_of=DAY1, dry_run=True, user_ids=[user_id])

    assert report.dry_run is True
    assert report.events_consumed == 30
    assert report.patterns_written == 0
    assert report.superseded > 0  # 有可写条数，但没写

    repo = InferenceLedgerRepository(db)
    page = await repo.list(_ctx(user_id), limit=50)
    assert page.items == ()


@pytest.mark.asyncio
async def test_same_day_rerun_is_idempotent(db: Database) -> None:
    """同一天重复跑不产生重复记录（`inference_key` 幂等）。"""

    user_id = uuid4()
    await _seed_events(db, user_id, count=30, start=DAY1, space_id=uuid4())
    job = DailyLearningJob(db)

    first = await job.run(as_of=DAY1, user_ids=[user_id])
    second = await job.run(as_of=DAY1, user_ids=[user_id])

    assert first.patterns_written > 0
    assert second.patterns_written == 0, "同日重跑不应新增记录"

    repo = InferenceLedgerRepository(db)
    page = await repo.list(_ctx(user_id), limit=50)
    series = [item.series_key for item in page.items]
    assert len(series) == len(set(series))


@pytest.mark.asyncio
async def test_consumer_state_tracks_cursor(db: Database) -> None:
    """消费者高水位被记录（供下次增量与观测）。"""

    user_id = uuid4()
    await _seed_events(db, user_id, count=20, start=DAY1, space_id=uuid4())
    job = DailyLearningJob(db)
    await job.run(as_of=DAY1, user_ids=[user_id])

    from app.modules.cognitive.models import CognitiveConsumerState

    async with db.session() as session:
        row = (
            await session.execute(
                select(CognitiveConsumerState).where(
                    CognitiveConsumerState.user_id == user_id
                )
            )
        ).scalar_one_or_none()

    assert row is not None
    assert row.consumer_name == CONSUMER_NAME
    assert row.cursor, "游标应被写入"
    assert row.processed_count > 0


def _ctx(user_id: UUID):
    from app.kernel.contracts.context import RequestContext

    return RequestContext(
        user_id=user_id,
        space_id=None,
        role="system",
        request_id="test",
        trace_id="test",
    )
