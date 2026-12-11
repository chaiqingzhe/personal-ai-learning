"""闭环心跳：学习 + 重算合成一个周期，以及对应的 CLI / HTTP 入口。"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

import app.modules.attempts.models  # noqa: F401  注册 attempt_events
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.modules.cognitive.cycle import CYCLE_VERSION, run_daily_cycle
from app.modules.cognitive.enums import InferenceStatus, InferenceTaskType
from app.modules.cognitive.propagation import (
    STALE_REASON_CHANGE_DETECTED,
    StalePropagator,
)
from app.modules.cognitive.repository import InferenceLedgerRepository
from app.modules.cognitive.sources import ATTEMPT_EVENTS_READ

NOW = datetime(2026, 1, 10, 20, tzinfo=UTC)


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


@pytest.mark.asyncio
async def test_cycle_runs_learning_then_recompute(db: Database) -> None:
    """一个周期内必须同时完成学习与重算，且 healthy。"""

    random.seed(31)
    user_id, space_id = uuid4(), uuid4()
    await _seed(db, user_id, space_id, 80, NOW - timedelta(hours=80))

    report = await run_daily_cycle(db, as_of=NOW)

    assert report.as_dict()["version"] == CYCLE_VERSION
    assert report.learning["patterns_written"] > 0
    assert report.learning["change_signals"] >= 1
    # 首轮没有历史 stale，重算是空跑
    assert report.recompute["failed"] == 0
    assert report.healthy is True


@pytest.mark.asyncio
async def test_cycle_closes_previous_stale(db: Database) -> None:
    """上一轮遗留的 stale 必须在同一周期内被收口。"""

    random.seed(32)
    user_id, space_id = uuid4(), uuid4()
    await _seed(db, user_id, space_id, 80, NOW - timedelta(hours=80))

    # 先跑一轮产生推断
    await run_daily_cycle(db, as_of=NOW)

    # 手工制造 stale（模拟漂移检出把规律置失效）
    ctx = RequestContext(
        user_id=user_id, space_id=space_id, role="system",
        request_id="t", trace_id="t",
    )
    stale_ids = await StalePropagator(db).mark_stale_by_user(
        ctx,
        reason=STALE_REASON_CHANGE_DETECTED,
        task_types=[InferenceTaskType.BEHAVIOR_PATTERN],
    )
    assert stale_ids

    # 再跑一个周期：重算应把 stale 全部收口
    report = await run_daily_cycle(db, as_of=NOW + timedelta(days=1))
    assert report.recompute["scanned"] >= len(stale_ids)
    assert report.recompute["failed"] == 0

    repo = InferenceLedgerRepository(db)
    page = await repo.list(ctx, status_in=(InferenceStatus.STALE,), limit=100)
    assert page.items == (), "周期结束后不得残留 stale"
    assert report.healthy is True


@pytest.mark.asyncio
async def test_cycle_dry_run_writes_nothing(db: Database) -> None:
    random.seed(33)
    user_id, space_id = uuid4(), uuid4()
    await _seed(db, user_id, space_id, 60, NOW - timedelta(hours=60))

    report = await run_daily_cycle(db, as_of=NOW, dry_run=True)
    assert report.dry_run is True
    assert report.learning["patterns_written"] == 0

    repo = InferenceLedgerRepository(db)
    ctx = RequestContext(
        user_id=user_id, space_id=space_id, role="system",
        request_id="t", trace_id="t",
    )
    page = await repo.list(ctx, limit=100)
    assert page.items == (), "dry_run 不得写任何推断"


@pytest.mark.asyncio
async def test_cycle_is_idempotent(db: Database) -> None:
    """同样输入跑两次周期，结论一致（inference_key 去重）。"""

    random.seed(34)
    user_id, space_id = uuid4(), uuid4()
    await _seed(db, user_id, space_id, 60, NOW - timedelta(hours=60))

    first = await run_daily_cycle(db, as_of=NOW)
    second = await run_daily_cycle(db, as_of=NOW)

    assert first.learning["patterns_written"] > 0
    assert second.learning["patterns_written"] == 0, "同期重跑不应新增"

    repo = InferenceLedgerRepository(db)
    ctx = RequestContext(
        user_id=user_id, space_id=space_id, role="system",
        request_id="t", trace_id="t",
    )
    page = await repo.list(ctx, status_in=(InferenceStatus.ACTIVE,), limit=100)
    series = [item.series_key for item in page.items]
    assert len(series) == len(set(series))


def test_cli_degrades_gracefully_on_empty_database(tmp_path) -> None:
    """空库（未迁移）时 CLI 必须给结构化错误 + 退出码 2，不得抛 traceback。"""

    import io
    import os
    import sys

    from app.modules.cognitive.__main__ import main

    old_url = os.environ.get("APP_DATABASE_URL")
    os.environ["APP_DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp_path}/empty.db"
    os.environ["APP_ENV"] = "dev"
    buffer = io.StringIO()
    old_stdout = sys.stdout
    sys.stdout = buffer
    try:
        code = main(["--once", "--dry-run"])
    finally:
        sys.stdout = old_stdout
        if old_url is None:
            os.environ.pop("APP_DATABASE_URL", None)
        else:
            os.environ["APP_DATABASE_URL"] = old_url

    assert code == 2
    assert "event_source_unavailable" in buffer.getvalue()


def test_cli_requires_once_flag() -> None:
    """没有 --once 时应当拒绝（避免误用为守护进程）。"""

    from app.modules.cognitive.__main__ import main

    with pytest.raises(SystemExit):
        main([])
