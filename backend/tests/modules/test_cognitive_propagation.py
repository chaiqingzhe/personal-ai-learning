"""T13 传播闭环：漂移检出 → stale → 重算 → 新旧状态正确。

两个场景必须同时成立：

* **数据未变**：重算确认原结论仍成立 → `stale` 恢复 `active`，不产生新记录
  （A.6 的 `inference_key` 不含 `as_of`，同输入必然命中同一 key）
* **数据变了**：`stale` → `superseded`，并产生新 `active`
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

import app.modules.attempts.models  # noqa: F401  注册 attempt_events
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.modules.cognitive.enums import InferenceStatus, InferenceTaskType
from app.modules.cognitive.jobs import DailyLearningJob
from app.modules.cognitive.propagation import (
    STALE_REASON_CHANGE_DETECTED,
    StalePropagator,
)
from app.modules.cognitive.recompute import RecomputeJob
from app.modules.cognitive.repository import InferenceLedgerRepository
from app.modules.cognitive.sources import ATTEMPT_EVENTS_READ

NOW = datetime(2026, 1, 10, 20, tzinfo=UTC)


def _ctx(user_id: UUID) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=uuid4(),
        role="system",
        request_id="test",
        trace_id="test",
    )


async def _seed(db: Database, user_id: UUID, space_id: UUID, count: int, start: datetime) -> None:
    async with db.session() as session:
        for index in range(count):
            moment = start + timedelta(minutes=index * 37)
            rate = 0.95 if moment.hour >= 18 else 0.15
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
                    is_correct=random.random() < rate,
                    duration_ms=90_000,
                    is_retest=False,
                    evidence_weight=1.0,
                    weight_source="v1_prior",
                    created_at=moment,
                )
            )


async def _statuses(repo: InferenceLedgerRepository, user_id: UUID) -> dict[str, int]:
    ctx = _ctx(user_id)
    counts: dict[str, int] = {}
    for status in (
        InferenceStatus.ACTIVE,
        InferenceStatus.STALE,
        InferenceStatus.SUPERSEDED,
    ):
        page = await repo.list(ctx, status_in=(status,), limit=100)
        counts[status.value] = len(page.items)
    return counts


@pytest.mark.asyncio
async def test_stale_propagated_and_restored_when_evidence_unchanged(
    db: Database,
) -> None:
    """数据未变：stale 必须恢复 active，且不产生重复记录。"""

    random.seed(21)
    user_id, space_id = uuid4(), uuid4()
    await _seed(db, user_id, space_id, 60, NOW - timedelta(hours=60))

    job = DailyLearningJob(db)
    await job.run(as_of=NOW, user_ids=[user_id])

    repo = InferenceLedgerRepository(db)
    before = await repo.list(_ctx(user_id), status_in=(InferenceStatus.ACTIVE,), limit=100)
    old_ids = {item.inference_id for item in before.items}
    assert old_ids, "第 1 轮应产出 active 推断"

    propagator = StalePropagator(db)
    stale_ids = await propagator.mark_stale_by_user(
        _ctx(user_id),
        reason=STALE_REASON_CHANGE_DETECTED,
        task_types=[InferenceTaskType.BEHAVIOR_PATTERN],
    )
    assert stale_ids, "应把行为规律置 stale"

    after_stale = await _statuses(repo, user_id)
    assert after_stale[InferenceStatus.STALE.value] > 0

    report = await RecomputeJob(db).run(as_of=NOW)
    assert report.failed == 0

    after = await _statuses(repo, user_id)
    # stale 必须全部退出（不允许永久卡住）
    assert after[InferenceStatus.STALE.value] == 0
    # 数据未变 -> 恢复而不是产生新记录
    assert report.restored > 0
    assert report.superseded == 0

    active_after = await repo.list(
        _ctx(user_id), status_in=(InferenceStatus.ACTIVE,), limit=100
    )
    assert {item.inference_id for item in active_after.items} == old_ids


@pytest.mark.asyncio
async def test_stale_superseded_when_evidence_changed(db: Database) -> None:
    """数据变了：stale → superseded，并产生新 active。"""

    random.seed(22)
    user_id, space_id = uuid4(), uuid4()
    await _seed(db, user_id, space_id, 60, NOW - timedelta(hours=60))

    job = DailyLearningJob(db)
    await job.run(as_of=NOW, user_ids=[user_id])

    repo = InferenceLedgerRepository(db)
    before = await repo.list(_ctx(user_id), status_in=(InferenceStatus.ACTIVE,), limit=100)
    old_ids = {item.inference_id for item in before.items}

    propagator = StalePropagator(db)
    await propagator.mark_stale_by_user(
        _ctx(user_id),
        reason=STALE_REASON_CHANGE_DETECTED,
        task_types=[InferenceTaskType.BEHAVIOR_PATTERN],
    )

    # 关键：追加新事件 -> evidence_scope_hash 变化 -> inference_key 变化
    await _seed(db, user_id, space_id, 30, NOW + timedelta(hours=1))

    report = await RecomputeJob(db).run(as_of=NOW + timedelta(days=1))
    assert report.failed == 0
    assert report.superseded > 0, "数据变了必须 supersede 旧记录"

    after = await _statuses(repo, user_id)
    assert after[InferenceStatus.STALE.value] == 0
    assert after[InferenceStatus.SUPERSEDED.value] > 0

    active_after = await repo.list(
        _ctx(user_id), status_in=(InferenceStatus.ACTIVE,), limit=100
    )
    new_ids = {item.inference_id for item in active_after.items}
    assert new_ids - old_ids, "应产生新 active 记录"
    # 同序列仍然至多一条 active
    series = [item.series_key for item in active_after.items]
    assert len(series) == len(set(series))


@pytest.mark.asyncio
async def test_recompute_dry_run_changes_nothing(db: Database) -> None:
    """dry_run 只统计，不改任何状态。"""

    random.seed(23)
    user_id, space_id = uuid4(), uuid4()
    await _seed(db, user_id, space_id, 60, NOW - timedelta(hours=60))
    await DailyLearningJob(db).run(as_of=NOW, user_ids=[user_id])

    repo = InferenceLedgerRepository(db)
    await StalePropagator(db).mark_stale_by_user(
        _ctx(user_id),
        reason=STALE_REASON_CHANGE_DETECTED,
        task_types=[InferenceTaskType.BEHAVIOR_PATTERN],
    )
    before = await _statuses(repo, user_id)

    report = await RecomputeJob(db).run(as_of=NOW, dry_run=True)
    assert report.dry_run is True

    after = await _statuses(repo, user_id)
    assert after == before, "dry_run 不得改动任何状态"


@pytest.mark.asyncio
async def test_stale_only_from_active_and_never_to_active_by_guess(
    db: Database,
) -> None:
    """状态机：终态不得复活；stale→active 只由重算确认触发。"""

    from app.modules.cognitive.enums import allowed_transition

    assert allowed_transition("stale", "active") is True
    # 终态一律禁止复活
    assert allowed_transition("revoked", "active") is False
    assert allowed_transition("superseded", "active") is False
    assert allowed_transition("expired", "active") is False


@pytest.mark.asyncio
async def test_propagation_is_user_scoped(db: Database) -> None:
    """传播必须按账号隔离：A 的 stale 不得影响 B。"""

    random.seed(24)
    user_a, user_b = uuid4(), uuid4()
    space = uuid4()
    await _seed(db, user_a, space, 60, NOW - timedelta(hours=60))
    await _seed(db, user_b, space, 60, NOW - timedelta(hours=60))

    job = DailyLearningJob(db)
    await job.run(as_of=NOW, user_ids=[user_a, user_b])

    repo = InferenceLedgerRepository(db)
    b_before = await _statuses(repo, user_b)

    await StalePropagator(db).mark_stale_by_user(
        _ctx(user_a),
        reason=STALE_REASON_CHANGE_DETECTED,
        task_types=[InferenceTaskType.BEHAVIOR_PATTERN],
    )

    b_after = await _statuses(repo, user_b)
    assert b_after == b_before, "另一个账号的状态不得被改动"
