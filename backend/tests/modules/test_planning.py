"""Unit + API tests for the ``planning`` module.

Pure algorithms (fixed intervals, capacity ledger, AQSE) are tested directly;
DB-backed services use the shared isolated SQLite ``db`` fixture. Contracts of
parallel modules (questions/knowledge/attempts) are faked here; the one real
cross-module shape check is guarded by ``pytest.importorskip``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.dialects import postgresql

from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.scheduler import DailyCapacity, ReviewCandidate
from app.kernel.contracts.selector import QuestionCandidate, SelectionLimits
from app.kernel.errors import Conflict, NotFound, ValidationFailed
from app.kernel.events import EventBus, Events
from app.modules.knowledge.models import (
    KnowledgeEdge,
    KnowledgeNode,
    SpaceGraphOverride,
)
from app.modules.knowledge.service import SqlKnowledgeGraphService
from app.modules.planning.auto_schedule import (
    AttemptScheduler,
    review_event_for_attempt,
)
from app.modules.planning.capacity import (
    compute_completion_factor,
    compute_quota,
    compute_raw_capacity,
    exam_prep_ratio,
    plan_allocation,
    weighted_average_seconds,
)
from app.modules.planning.intervals import (
    effective_interval_days,
    fixed_interval_due,
    step_after_event,
)
from app.modules.planning.models import CapacityLedger, Task
from app.modules.planning.scheduler import (
    FixedIntervalReviewScheduler,
    PlanningScheduler,
)
from app.modules.planning.selector import AqseQuestionSelector
from app.modules.planning.state_sync import ScheduledState
from app.modules.planning.tasks import PlanningService, _payload_knowledge_point

NOW = datetime(2026, 3, 6, 12, 0, tzinfo=UTC)  # Friday


# --------------------------------------------------------------------- fakes
@dataclass(frozen=True, slots=True)
class FakeState:
    knowledge_point_id: UUID
    mastery_prob: float
    independent_sample_count: int
    uncertainty: float = 0.2
    mastery_level: str = "basic"
    as_of: datetime = NOW
    provisional: bool = False


class FakeStates:
    def __init__(self, mapping: dict[UUID, FakeState] | None = None) -> None:
        self.mapping = mapping or {}

    async def get_state(
        self, ctx: RequestContext, user_id: UUID, knowledge_point_id: UUID
    ) -> FakeState | None:
        return self.mapping.get(knowledge_point_id)

    async def list_states(
        self,
        ctx: RequestContext,
        user_id: UUID,
        *,
        knowledge_point_ids: tuple[UUID, ...] = (),
    ) -> list[FakeState]:
        if not knowledge_point_ids:
            return list(self.mapping.values())
        return [
            self.mapping[item]
            for item in knowledge_point_ids
            if item in self.mapping
        ]


class FakeGraph:
    def __init__(self, mapping: dict[UUID, list[UUID]] | None = None) -> None:
        self.mapping = mapping or {}

    async def prerequisite_ids(
        self, ctx: RequestContext, node_id: UUID, *, max_depth: int = 3
    ) -> list[UUID]:
        return list(self.mapping.get(node_id, ()))


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def config() -> ConfigRegistry:
    return ConfigRegistry()


@pytest.fixture
def space_id() -> UUID:
    return uuid4()


@pytest.fixture
def user_id() -> UUID:
    return uuid4()


@pytest.fixture
def ctx(space_id: UUID, user_id: UUID) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=space_id,
        role="member",
        request_id="test-request",
        trace_id="test-trace",
    )


@pytest.fixture
def scheduler(db: Any, config: ConfigRegistry) -> PlanningScheduler:
    return PlanningScheduler(config=config, db=db)


@pytest.fixture
def service(
    db: Any, config: ConfigRegistry, scheduler: PlanningScheduler
) -> PlanningService:
    return PlanningService(db=db, config=config, scheduler=scheduler)


# ------------------------------------------------------------------- helpers
def make_candidate(
    knowledge_point_id: UUID,
    *,
    user_id: UUID | None = None,
    due_at: datetime | None = None,
    priority: float = 0.0,
    category: str | None = None,
) -> ReviewCandidate:
    metadata: dict[str, Any] = {}
    if category:
        metadata["category"] = category
    return ReviewCandidate(
        user_id=user_id or uuid4(),
        knowledge_point_id=knowledge_point_id,
        due_at=due_at,
        priority=priority,
        metadata=metadata,
    )


async def add_task(
    db: Any,
    *,
    space_id: UUID,
    user_id: UUID,
    task_type: str = "review",
    title: str = "task",
    due_at: datetime | None = None,
    status: str = "pending",
    payload: dict | None = None,
    defer_reason: str | None = None,
    created_at: datetime | None = None,
    cancelled: bool = False,
) -> Task:
    task = Task(
        id=uuid4(),
        space_id=space_id,
        user_id=user_id,
        task_type=task_type,
        title=title,
        due_at=due_at,
        status="cancelled" if cancelled else status,
        payload=payload or {},
        defer_reason=defer_reason,
    )
    if created_at is not None:
        task.created_at = created_at
    async with db.session() as session:
        session.add(task)
        await session.flush()
    return task


# ------------------------------------------------------- 1. fixed intervals
@pytest.mark.asyncio
async def test_fixed_interval_step_zero_is_one_day(
    scheduler: PlanningScheduler, ctx: RequestContext
) -> None:
    due = await scheduler.fixed_interval_due(ctx, step=0, base=NOW)
    assert due == NOW + timedelta(days=1)
    assert due.tzinfo is not None


@pytest.mark.asyncio
async def test_fixed_interval_applies_interval_scale(
    scheduler: PlanningScheduler, ctx: RequestContext
) -> None:
    # default scale 0.8: [1,3,7,14,30,60] -> [1,2,6,11,24,48]
    assert await scheduler.fixed_interval_due(ctx, step=1, base=NOW) == NOW + timedelta(days=2)
    assert await scheduler.fixed_interval_due(ctx, step=2, base=NOW) == NOW + timedelta(days=6)
    assert await scheduler.fixed_interval_due(ctx, step=3, base=NOW) == NOW + timedelta(days=11)


@pytest.mark.asyncio
async def test_fixed_interval_out_of_range_step_uses_last_entry(
    scheduler: PlanningScheduler, ctx: RequestContext
) -> None:
    due = await scheduler.fixed_interval_due(ctx, step=99, base=NOW)
    assert due == NOW + timedelta(days=48)  # round(60 * 0.8)


@pytest.mark.asyncio
async def test_fixed_interval_negative_step_falls_back_to_zero(
    scheduler: PlanningScheduler, ctx: RequestContext
) -> None:
    due = await scheduler.fixed_interval_due(ctx, step=-3, base=NOW)
    assert due == NOW + timedelta(days=1)


@pytest.mark.asyncio
async def test_fixed_interval_reads_space_config(
    scheduler: PlanningScheduler, ctx: RequestContext, config: ConfigRegistry, space_id: UUID
) -> None:
    config.set_override(
        space_id,
        "scheduler",
        {"intervals_days": [2, 5, 9], "interval_scale": 1.0},
    )
    assert await scheduler.fixed_interval_due(ctx, step=0, base=NOW) == NOW + timedelta(days=2)
    assert await scheduler.fixed_interval_due(ctx, step=99, base=NOW) == NOW + timedelta(days=9)


def test_step_transition_table_6_2_1() -> None:
    assert step_after_event(3, "first_contact") == 0
    assert step_after_event(3, "E3") == 0
    assert step_after_event(2, "pass") == 3
    assert step_after_event(5, "pass") == 5
    assert step_after_event(4, "E5") == 5
    assert step_after_event(3, "pass_slow") == 3
    assert step_after_event(3, "E2") == 3
    assert step_after_event(3, "fail") == 1
    assert step_after_event(1, "fail") == 0
    assert step_after_event(3, "overdue_pass") == 3
    with pytest.raises(ValidationFailed):
        step_after_event(1, "unknown_event")


@pytest.mark.asyncio
async def test_schedule_applies_step_event_then_interval(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    review = FixedIntervalReviewScheduler(scheduler, db=db)
    schedule = await review.schedule(
        ctx,
        user_id=user_id,
        knowledge_point_id=uuid4(),
        now=NOW,
        step=1,
        event="pass",
    )
    assert schedule.step == 2
    assert schedule.next_review_at == NOW + timedelta(days=6)  # eff(2) = round(7*0.8)


def test_effective_interval_pure_function() -> None:
    assert effective_interval_days(0, (1, 3, 7), 1.0) == 1
    assert effective_interval_days(1, (1, 3, 7), 0.5) == 2  # half-up 1.5 -> 2
    assert effective_interval_days(2, (1, 3, 7), 0.1) == 1  # never below 1
    assert effective_interval_days(10, (1, 3, 7), 1.0) == 7
    assert fixed_interval_due(0, base=NOW, intervals=(4,), scale=1.0) == NOW + timedelta(days=4)


# --------------------------------------------------------- 2. prerequisite gap
@pytest.mark.asyncio
async def test_prereq_gap_requires_two_independent_samples(
    config: ConfigRegistry, db: Any, ctx: RequestContext, user_id: UUID
) -> None:
    point = uuid4()
    graph = FakeGraph({uuid4(): []})
    states = FakeStates(
        {point: FakeState(point, mastery_prob=0.05, independent_sample_count=1)}
    )
    scheduler = PlanningScheduler(
        config=config, db=db, knowledge_graph=graph, knowledge_states=states
    )
    downstream = uuid4()
    graph.mapping[downstream] = [point]
    assert await scheduler.prereq_gap(
        ctx, user_id=user_id, knowledge_point_id=downstream
    ) is None


@pytest.mark.asyncio
async def test_prereq_gap_returns_mastery_shortfall(
    config: ConfigRegistry, db: Any, ctx: RequestContext, user_id: UUID
) -> None:
    weak = uuid4()
    downstream = uuid4()
    graph = FakeGraph({downstream: [weak]})
    states = FakeStates(
        {weak: FakeState(weak, mastery_prob=0.20, independent_sample_count=3)}
    )
    scheduler = PlanningScheduler(
        config=config, db=db, knowledge_graph=graph, knowledge_states=states
    )
    gap = await scheduler.prereq_gap(
        ctx, user_id=user_id, knowledge_point_id=downstream
    )
    assert gap is not None
    assert gap == pytest.approx(0.35 - 0.20)


@pytest.mark.asyncio
async def test_prereq_gap_does_not_cascade_to_unrelated_nodes(
    config: ConfigRegistry, db: Any, ctx: RequestContext, user_id: UUID
) -> None:
    collapsed = uuid4()
    blocked = uuid4()
    unrelated = uuid4()
    graph = FakeGraph({blocked: [collapsed], unrelated: []})
    states = FakeStates(
        {collapsed: FakeState(collapsed, mastery_prob=0.1, independent_sample_count=5)}
    )
    scheduler = PlanningScheduler(
        config=config, db=db, knowledge_graph=graph, knowledge_states=states
    )
    assert await scheduler.prereq_gap(
        ctx, user_id=user_id, knowledge_point_id=blocked
    ) is not None
    # The collapsed base node is never expanded into "all descendants forgotten".
    assert await scheduler.prereq_gap(
        ctx, user_id=user_id, knowledge_point_id=unrelated
    ) is None
    assert await scheduler.prereq_gap(
        ctx, user_id=user_id, knowledge_point_id=collapsed
    ) is None


@pytest.mark.asyncio
async def test_prereq_gap_without_collaborators_is_none(
    config: ConfigRegistry, db: Any, ctx: RequestContext, user_id: UUID
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    assert await scheduler.prereq_gap(
        ctx, user_id=user_id, knowledge_point_id=uuid4()
    ) is None


# --------------------------------------------------------- 3. capacity ledger
@pytest.mark.asyncio
async def test_capacity_ledger_is_unique_per_account_day(
    db: Any, config: ConfigRegistry, user_id: UUID, space_id: UUID
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    capacity = DailyCapacity(daily_new_max=5, daily_review_max=10, daily_other_max=5)
    space_a = RequestContext(user_id, space_id, "member", "r", "t")
    space_b = RequestContext(user_id, uuid4(), "member", "r", "t")

    first = await scheduler.allocate_with_report(
        space_a,
        [make_candidate(uuid4(), category="due_recent") for _ in range(3)],
        capacity=capacity,
        now=NOW,
    )
    second = await scheduler.allocate_with_report(
        space_b,
        [make_candidate(uuid4(), category="due_recent") for _ in range(3)],
        capacity=capacity,
        now=NOW,
    )
    assert first.entry.total == 3
    assert second.entry.total == 6
    assert second.entry.allocated_review == 6

    async with db.session() as session:
        rows = list(
            await session.scalars(
                select(CapacityLedger).where(CapacityLedger.user_id == user_id)
            )
        )
    assert len(rows) == 1
    assert rows[0].day == NOW.date()
    assert rows[0].allocated_review == 6


@pytest.mark.asyncio
async def test_capacity_caps_and_quota_are_never_exceeded(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    capacity = DailyCapacity(
        daily_new_max=5,
        daily_review_max=6,
        daily_other_max=4,
        ability_min_per_week=2,
        exam_prep_max_ratio=0.4,
    )
    candidates = []
    for category, n in (
        ("overdue", 10),
        ("due_recent", 10),
        ("e3_retest", 5),
        ("exam_prep", 5),
        ("new", 10),
        ("ability", 5),
    ):
        candidates.extend(make_candidate(uuid4(), category=category) for _ in range(n))
    report = await scheduler.allocate_with_report(
        ctx, candidates, capacity=capacity, now=NOW
    )
    groups = report.outcome.group_counts
    assert sum(groups.values()) <= report.outcome.quota
    assert groups["review"] <= 6
    assert groups["new"] <= 5
    assert groups["other"] <= 4
    assert len(report.outcome.allocated) == sum(groups.values())


@pytest.mark.asyncio
async def test_ability_reserve_prevents_starvation(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    capacity = DailyCapacity(
        daily_new_max=10,
        daily_review_max=10,
        daily_other_max=10,
        ability_min_per_week=2,
    )
    candidates = [
        make_candidate(uuid4(), category="overdue") for _ in range(30)
    ] + [make_candidate(uuid4(), category="ability") for _ in range(3)]
    report = await scheduler.allocate_with_report(
        ctx, candidates, capacity=capacity, now=NOW
    )
    assert report.outcome.ability_reserve >= 1
    assert report.outcome.counts["ability"] >= 1
    assert report.weekly_ability_count == 0


@pytest.mark.asyncio
async def test_exam_prep_ratio_cap(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    capacity = DailyCapacity(
        daily_new_max=40,
        daily_review_max=40,
        daily_other_max=40,
        exam_prep_max_ratio=0.2,
    )
    candidates = [make_candidate(uuid4(), category="exam_prep") for _ in range(40)]
    # 600 分钟可用时长 → raw_capacity 160，cap 之和 120 → quota 120；
    # 比例 0.2、无提比例窗口 → 24 条（与 6.2.3 公式手算一致）。
    report = await scheduler.allocate_with_report(
        ctx,
        candidates,
        capacity=capacity,
        now=NOW,
        daily_minutes=600,
        exam_date=NOW.date() + timedelta(days=10),
        exam_prep_boost_days=1,
    )
    assert report.outcome.quota == 120
    assert report.outcome.counts["exam_prep"] == 24
    assert len(report.outcome.deferred) == 16


@pytest.mark.asyncio
async def test_overflow_is_deferred_not_an_error(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    capacity = DailyCapacity(daily_new_max=5, daily_review_max=5, daily_other_max=5)
    candidates = [make_candidate(uuid4(), category="due_recent") for _ in range(100)]
    report = await scheduler.allocate_with_report(
        ctx, candidates, capacity=capacity, now=NOW
    )
    assert len(report.outcome.allocated) == 5
    assert len(report.outcome.deferred) == 95
    assert report.entry.total == 5


@pytest.mark.asyncio
async def test_repeated_allocation_same_day_respects_ledger(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    capacity = DailyCapacity(daily_new_max=4, daily_review_max=4, daily_other_max=4)
    first = await scheduler.allocate_with_report(
        ctx,
        [make_candidate(uuid4(), category="new") for _ in range(4)],
        capacity=capacity,
        now=NOW,
    )
    second = await scheduler.allocate_with_report(
        ctx,
        [make_candidate(uuid4(), category="new") for _ in range(4)],
        capacity=capacity,
        now=NOW,
    )
    assert first.entry.total == 4
    assert second.entry.total == 4  # daily_new_max=4 reached, nothing added
    assert len(second.outcome.allocated) == 0


def test_allocation_order_is_deterministic() -> None:
    capacity = DailyCapacity(daily_new_max=5, daily_review_max=5, daily_other_max=5)
    candidates = [
        make_candidate(uuid4(), due_at=NOW + timedelta(hours=offset), category="due_recent")
        for offset in (5, 1, 3, 2, 4)
    ]
    first = plan_allocation(candidates, capacity=capacity, now=NOW)
    second = plan_allocation(list(candidates), capacity=capacity, now=NOW)
    assert [str(item.knowledge_point_id) for item in first.allocated] == [
        str(item.knowledge_point_id) for item in second.allocated
    ]
    due_order = [item.due_at for item in first.allocated]
    assert due_order == sorted(due_order)


# -------------------------------------------------------- 4. tasks & deferral
@pytest.mark.asyncio
async def test_postpone_within_two_days_moves_to_next_day(
    db: Any,
    config: ConfigRegistry,
    ctx: RequestContext,
    service: PlanningService,
    space_id: UUID,
    user_id: UUID,
) -> None:
    task = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=datetime(2026, 3, 5, 9, 0, tzinfo=UTC),
    )
    info, renegotiate = await service.postpone_task(ctx, task.id, now=NOW)
    assert info.due_at == datetime(2026, 3, 7, 9, 0, tzinfo=UTC)
    assert info.status == "postponed"
    assert info.payload["postponed_branch"] == "next_day"
    assert info.payload["postponed_count"] == 1
    assert renegotiate is False


@pytest.mark.asyncio
async def test_postpone_over_two_days_skips_to_next_study_day(
    db: Any,
    config: ConfigRegistry,
    ctx: RequestContext,
    service: PlanningService,
    space_id: UUID,
    user_id: UUID,
) -> None:
    config.set_override(space_id, "scheduler", {"study_weekdays": [1, 2, 3, 4, 5]})
    task = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=datetime(2026, 3, 1, 9, 0, tzinfo=UTC),
    )
    info, renegotiate = await service.postpone_task(ctx, task.id, now=NOW)
    # Friday 2026-03-06 + weekend -> Monday 2026-03-09
    assert info.due_at == datetime(2026, 3, 9, 9, 0, tzinfo=UTC)
    assert info.payload["postponed_branch"] == "next_study_day"
    assert renegotiate is False


@pytest.mark.asyncio
async def test_postpone_counts_and_renegotiation_threshold(
    db: Any,
    config: ConfigRegistry,
    ctx: RequestContext,
    service: PlanningService,
    space_id: UUID,
    user_id: UUID,
) -> None:
    task = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=datetime(2026, 3, 5, 9, 0, tzinfo=UTC),
    )
    # One postponement per day, as a real learner would experience it.
    first, _ = await service.postpone_task(ctx, task.id, now=NOW)
    second, _ = await service.postpone_task(
        ctx, task.id, now=NOW + timedelta(days=1)
    )
    third, needs_renegotiation = await service.postpone_task(
        ctx, task.id, now=NOW + timedelta(days=2)
    )
    assert (first.payload["postponed_count"], second.payload["postponed_count"]) == (1, 2)
    assert third.payload["postponed_count"] == 3
    assert needs_renegotiation is True


@pytest.mark.asyncio
async def test_postpone_rejects_future_task(
    db: Any,
    ctx: RequestContext,
    service: PlanningService,
    space_id: UUID,
    user_id: UUID,
) -> None:
    task = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=datetime(2026, 3, 10, 9, 0, tzinfo=UTC),
    )
    with pytest.raises(Conflict):
        await service.postpone_task(ctx, task.id, now=NOW)


@pytest.mark.asyncio
async def test_complete_task_marks_done_and_records_minutes(
    db: Any,
    config: ConfigRegistry,
    ctx: RequestContext,
    service: PlanningService,
    space_id: UUID,
    user_id: UUID,
) -> None:
    task = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=NOW,
        payload={"duration_minutes": 12},
    )
    info = await service.complete_task(ctx, task.id, now=NOW)
    assert info.status == "done"
    async with db.session() as session:
        row = await session.scalar(
            select(CapacityLedger).where(CapacityLedger.user_id == user_id)
        )
    assert row is not None
    assert row.used_minutes == 12


@pytest.mark.asyncio
async def test_create_retest_task_is_idempotent(
    service: PlanningService, ctx: RequestContext, user_id: UUID
) -> None:
    point = uuid4()
    due = datetime(2026, 3, 7, 9, 0, tzinfo=UTC)
    first = await service.create_retest_task(
        ctx, user_id=user_id, knowledge_point_id=point, due_at=due
    )
    second = await service.create_retest_task(
        ctx, user_id=user_id, knowledge_point_id=point, due_at=due
    )
    assert first.task_id == second.task_id
    assert first.task_type == "retest"
    assert first.payload["knowledge_point_id"] == str(point)
    other = await service.create_retest_task(
        ctx,
        user_id=user_id,
        knowledge_point_id=point,
        due_at=due + timedelta(days=1),
    )
    assert other.task_id != first.task_id


@pytest.mark.asyncio
async def test_create_retest_task_default_due_is_idempotent(
    service: PlanningService, ctx: RequestContext, user_id: UUID
) -> None:
    point = uuid4()
    first = await service.create_retest_task(
        ctx, user_id=user_id, knowledge_point_id=point
    )
    second = await service.create_retest_task(
        ctx, user_id=user_id, knowledge_point_id=point
    )
    assert first.task_id == second.task_id
    assert first.due_at is not None
    assert first.payload["source_event"] == "E3"


@pytest.mark.asyncio
async def test_create_retest_task_carries_question_and_degraded(
    service: PlanningService, ctx: RequestContext, user_id: UUID
) -> None:
    """E3 复测任务必须带题；只有原题（无变式）时标 ``retest_degraded``。"""

    point, question = uuid4(), uuid4()
    due = datetime(2026, 3, 7, 9, 0, tzinfo=UTC)
    degraded = await service.create_retest_task(
        ctx,
        user_id=user_id,
        knowledge_point_id=point,
        question_id=question,
        due_at=due,
    )
    assert degraded.task_type == "retest"
    assert degraded.payload["question_id"] == str(question)
    assert degraded.payload["is_retest"] is True
    assert degraded.payload["retest_degraded"] is True
    assert "variant_type" not in degraded.payload

    # 调用方经 /questions/{id}/variant-for-retest 选到变式后回填同一任务：
    # 幂等（task_id 不变）+ payload 指向变式题且不再降权。
    variant = uuid4()
    upgraded = await service.create_retest_task(
        ctx,
        user_id=user_id,
        knowledge_point_id=point,
        question_id=variant,
        variant_type="transfer",
        due_at=due,
    )
    assert upgraded.task_id == degraded.task_id
    assert upgraded.payload["question_id"] == str(variant)
    assert upgraded.payload["variant_type"] == "transfer"
    assert upgraded.payload["retest_degraded"] is False
    assert upgraded.payload["knowledge_point_id"] == str(point)

    # 再次重复调用不会产生第二条 open 任务。
    again = await service.create_retest_task(
        ctx,
        user_id=user_id,
        knowledge_point_id=point,
        question_id=variant,
        variant_type="transfer",
        due_at=due,
    )
    assert again.task_id == degraded.task_id


@pytest.mark.asyncio
async def test_create_retest_task_with_variant_is_not_degraded(
    service: PlanningService, ctx: RequestContext, user_id: UUID
) -> None:
    variant = uuid4()
    info = await service.create_retest_task(
        ctx,
        user_id=user_id,
        knowledge_point_id=uuid4(),
        question_id=variant,
        variant_type="same_concept",
    )
    assert info.payload["question_id"] == str(variant)
    assert info.payload["variant_type"] == "same_concept"
    assert info.payload["retest_degraded"] is False

    # 向后兼容：不传新参数的历史调用仍可建任务（无变式 → 降级）。
    legacy = await service.create_retest_task(
        ctx, user_id=user_id, knowledge_point_id=uuid4()
    )
    assert "question_id" not in legacy.payload
    assert "variant_type" not in legacy.payload
    assert legacy.payload["retest_degraded"] is True


@pytest.mark.asyncio
async def test_create_task_validates_type(service: PlanningService, ctx: RequestContext) -> None:
    from app.kernel.errors import Conflict, ValidationFailed

    with pytest.raises(ValidationFailed):
        await service.create_task(
            ctx, user_id=uuid4(), title="x", task_type="not_a_type"
        )


@pytest.mark.asyncio
async def test_tasks_today_does_not_recount_overdue_tasks(
    db: Any,
    ctx: RequestContext,
    service: PlanningService,
    space_id: UUID,
    user_id: UUID,
) -> None:
    yesterday = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=datetime(2026, 3, 5, 9, 0, tzinfo=UTC),
    )
    today = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=datetime(2026, 3, 6, 18, 0, tzinfo=UTC),
    )
    await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=datetime(2026, 3, 6, 19, 0, tzinfo=UTC),
        cancelled=True,
    )
    tasks = await service.tasks_today(ctx, now=NOW)
    ids = {task.task_id for task in tasks}
    assert today.id in ids
    assert yesterday.id not in ids
    assert len(ids) == 1


@pytest.mark.asyncio
async def test_due_tasks_only_returns_past_review_tasks(
    db: Any,
    ctx: RequestContext,
    service: PlanningService,
    space_id: UUID,
    user_id: UUID,
) -> None:
    overdue = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=NOW - timedelta(days=1),
        payload={"knowledge_point_id": str(uuid4())},
    )
    await add_task(db, space_id=space_id, user_id=user_id, due_at=NOW + timedelta(days=1))
    await add_task(
        db, space_id=space_id, user_id=user_id, task_type="new", due_at=NOW - timedelta(days=1)
    )
    due = await service.due_tasks(ctx, limit=10, now=NOW)
    assert [task.task_id for task in due] == [overdue.id]


@pytest.mark.asyncio
async def test_capacity_candidates_include_overdue_once(
    db: Any,
    config: ConfigRegistry,
    ctx: RequestContext,
    service: PlanningService,
    space_id: UUID,
    user_id: UUID,
) -> None:
    point = uuid4()
    task = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=NOW - timedelta(days=1),
        payload={"knowledge_point_id": str(point)},
        defer_reason="capacity",
    )
    candidates = await service.capacity_candidates(ctx, now=NOW)
    matches = [item for item in candidates if item.knowledge_point_id == point]
    assert len(matches) == 1
    assert matches[0].metadata["task_id"] == str(task.id)
    assert matches[0].priority >= 1.0  # passive deferral lifts one priority tier
    assert matches[0].metadata["category"] == "due_recent"


# ------------------------------------------------------- 5. review scheduling
@pytest.mark.asyncio
async def test_review_schedule_publishes_event(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    bus = EventBus()
    received: list[Any] = []

    async def handler(payload: Any) -> None:
        received.append(payload)

    bus.subscribe(Events.REVIEW_SCHEDULED, handler)
    scheduler = PlanningScheduler(config=config, db=db)
    review = FixedIntervalReviewScheduler(scheduler, db=db, events=bus)
    point = uuid4()
    schedule = await review.schedule(
        ctx, user_id=user_id, knowledge_point_id=point, now=NOW, step=1
    )
    assert schedule.next_review_at == NOW + timedelta(days=2)
    assert schedule.algorithm == "fixed_interval"
    assert schedule.version == "v1"
    assert len(received) == 1
    assert received[0]["knowledge_point_id"] == str(point)
    assert received[0]["step"] == 1


@pytest.mark.asyncio
async def test_next_due_reads_pending_review_task(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID, space_id: UUID
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    review = FixedIntervalReviewScheduler(scheduler, db=db)
    point = uuid4()
    assert (
        await review.next_due(ctx, user_id=user_id, knowledge_point_id=point) is None
    )
    due = NOW + timedelta(days=2)
    await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        due_at=due,
        payload={"knowledge_point_id": str(point)},
    )
    assert await review.next_due(
        ctx, user_id=user_id, knowledge_point_id=point
    ) == due


@pytest.mark.asyncio
async def test_scheduler_poc_must_stay_disabled(
    scheduler: PlanningScheduler, ctx: RequestContext
) -> None:
    assert scheduler.poc_enabled(ctx) is False


@pytest.mark.asyncio
async def test_poc_flag_blocks_production_scheduling(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    config.set_override(ctx.space_id, "scheduler_poc", {"enabled": True})
    scheduler = PlanningScheduler(config=config, db=db)
    with pytest.raises(ValidationFailed):
        await scheduler.fixed_interval_due(ctx, step=0, base=NOW)


def test_planning_implements_every_kernel_contract(db: Any, config: ConfigRegistry) -> None:
    from app.kernel.contracts.scheduler import ReviewScheduler, SchedulerKernel
    from app.kernel.contracts.selector import QuestionSelector
    from app.modules.planning.contracts import LearningTaskService

    scheduler = PlanningScheduler(config=config, db=db)
    review = FixedIntervalReviewScheduler(scheduler, db=db)
    selector = AqseQuestionSelector(config=config)
    service = PlanningService(db=db, config=config, scheduler=scheduler)
    assert isinstance(scheduler, SchedulerKernel)
    assert isinstance(review, ReviewScheduler)
    assert isinstance(selector, QuestionSelector)
    assert isinstance(service, LearningTaskService)


# ------------------------------------------------------------- 6. AQSE select
def make_question(
    *,
    question_id: UUID | None = None,
    difficulty: float = 0.5,
    quality_grade: str = "A",
    stage_tag: str | None = None,
    point_ids: tuple[UUID, ...] = (),
    seen: int = 0,
    statistical_difficulty: float | None = None,
) -> QuestionCandidate:
    return QuestionCandidate(
        question_id=question_id or uuid4(),
        difficulty=difficulty,
        knowledge_point_ids=point_ids,
        stage_tag=stage_tag or "middle",
        quality_grade=quality_grade,
        statistical_difficulty=statistical_difficulty,
        metadata={"seen_count": seen},
    )


@pytest.fixture
def selector(config: ConfigRegistry) -> AqseQuestionSelector:
    return AqseQuestionSelector(config=config)


@pytest.mark.asyncio
async def test_aqse_excludes_stage_mismatch(
    selector: AqseQuestionSelector, ctx: RequestContext
) -> None:
    good = make_question(stage_tag="middle")
    bad = make_question(stage_tag="college")
    selected = await selector.select(
        ctx, [good, bad], limits=SelectionLimits(count=10)
    )
    assert [item.question_id for item in selected] == [good.question_id]


@pytest.mark.asyncio
async def test_aqse_formal_assessment_excludes_quality_c(
    selector: AqseQuestionSelector, ctx: RequestContext
) -> None:
    grade_a = make_question(quality_grade="A")
    grade_b = make_question(quality_grade="B")
    grade_c = make_question(quality_grade="C")
    limits = SelectionLimits(count=10, extra={"task_type": "exam"})
    selected = await selector.select(ctx, [grade_a, grade_b, grade_c], limits=limits)
    ids = {item.question_id for item in selected}
    assert ids == {grade_a.question_id, grade_b.question_id}
    # A non-formal task keeps C-grade practice items eligible.
    practice = await selector.select(
        ctx,
        [grade_c],
        limits=SelectionLimits(count=10, extra={"task_type": "review"}),
    )
    assert [item.question_id for item in practice] == [grade_c.question_id]


@pytest.mark.asyncio
async def test_aqse_difficulty_range_comes_from_config(
    selector: AqseQuestionSelector, ctx: RequestContext
) -> None:
    # default middle range is [0.2, 0.7]
    inside = make_question(difficulty=0.6)
    too_hard = make_question(difficulty=0.95)
    selected = await selector.select(
        ctx, [inside, too_hard], limits=SelectionLimits(count=10)
    )
    assert [item.question_id for item in selected] == [inside.question_id]
    narrow = make_question(difficulty=0.25)
    selected_narrow = await selector.select(
        ctx,
        [inside, narrow],
        limits=SelectionLimits(count=10, difficulty_range=(0.3, 0.7)),
    )
    assert [item.question_id for item in selected_narrow] == [inside.question_id]


@pytest.mark.asyncio
async def test_aqse_calibration_off_ignores_statistical_difficulty(
    config: ConfigRegistry, ctx: RequestContext
) -> None:
    point = uuid4()
    plain = [
        make_question(question_id=UUID(int=1), difficulty=0.5, point_ids=(point,)),
        make_question(question_id=UUID(int=2), difficulty=0.6, point_ids=(point,)),
    ]
    calibrated = [
        make_question(
            question_id=UUID(int=1),
            difficulty=0.5,
            point_ids=(point,),
            statistical_difficulty=2.0,
        ),
        make_question(
            question_id=UUID(int=2),
            difficulty=0.6,
            point_ids=(point,),
            statistical_difficulty=-2.0,
        ),
    ]
    selector = AqseQuestionSelector(config=config)
    before = await selector.select(
        ctx, plain, limits=SelectionLimits(count=2, max_per_knowledge_point=2)
    )
    after = await selector.select(
        ctx, calibrated, limits=SelectionLimits(count=2, max_per_knowledge_point=2)
    )
    assert [item.question_id for item in after] == [
        item.question_id for item in before
    ]
    assert [item.metadata["difficulty"] for item in after] == [
        item.metadata["difficulty"] for item in before
    ]


@pytest.mark.asyncio
async def test_aqse_calibration_on_maps_logit_to_difficulty(
    config: ConfigRegistry, ctx: RequestContext
) -> None:
    config.set_override(ctx.space_id, "aqse", {"difficulty_range": [0.8, 0.95]})
    selector = AqseQuestionSelector(config=config, calibration_enabled=True)
    candidate = make_question(
        question_id=UUID(int=1),
        difficulty=0.3,
        statistical_difficulty=2.0,
    )
    selected = await selector.select(
        ctx, [candidate], limits=SelectionLimits(count=1)
    )
    assert [item.question_id for item in selected] == [candidate.question_id]
    assert selected[0].metadata["difficulty"] == pytest.approx(
        0.880797, abs=1e-5
    )


@pytest.mark.asyncio
async def test_aqse_calibration_falls_back_to_manual_difficulty(
    config: ConfigRegistry, ctx: RequestContext
) -> None:
    selector = AqseQuestionSelector(config=config, calibration_enabled=True)
    missing = make_question(
        question_id=UUID(int=1), difficulty=0.5, statistical_difficulty=None
    )
    outlier = make_question(
        question_id=UUID(int=2), difficulty=0.5, statistical_difficulty=7.0
    )
    selected = await selector.select(
        ctx,
        [missing, outlier],
        limits=SelectionLimits(count=2, max_per_knowledge_point=2),
    )
    assert len(selected) == 2
    assert [item.metadata["difficulty"] for item in selected] == [0.5, 0.5]


@pytest.mark.asyncio
async def test_aqse_calibration_selection_is_deterministic(
    config: ConfigRegistry, ctx: RequestContext
) -> None:
    config.set_override(ctx.space_id, "aqse", {"difficulty_range": [0.0, 1.0]})
    selector = AqseQuestionSelector(config=config, calibration_enabled=True)
    point = uuid4()
    candidates = [
        make_question(
            question_id=UUID(int=index + 1),
            difficulty=0.5,
            point_ids=(point,),
            statistical_difficulty=2.0 if index % 2 == 0 else 0.0,
        )
        for index in range(4)
    ]
    limits = SelectionLimits(count=4, max_per_knowledge_point=4)
    first = await selector.select(ctx, list(candidates), limits=limits)
    second = await selector.select(ctx, list(candidates), limits=limits)
    assert [item.question_id for item in first] == [
        item.question_id for item in second
    ]
    assert [item.score for item in first] == [item.score for item in second]


@pytest.mark.asyncio
async def test_aqse_respects_max_per_knowledge_point(
    config: ConfigRegistry, ctx: RequestContext
) -> None:
    config.set_override(ctx.space_id, "aqse", {"max_per_knowledge_point": 2})
    selector = AqseQuestionSelector(config=config)
    point = uuid4()
    candidates = [make_question(point_ids=(point,)) for _ in range(5)]
    selected = await selector.select(ctx, candidates, limits=SelectionLimits(count=10))
    assert len(selected) == 2
    assert {str(item.question_id) for item in selected} <= {
        str(item.question_id) for item in candidates
    }


@pytest.mark.asyncio
async def test_aqse_ordering_is_deterministic(
    selector: AqseQuestionSelector, ctx: RequestContext
) -> None:
    point = uuid4()
    candidates = [make_question(point_ids=(point,)) for _ in range(6)]
    first = await selector.select(
        ctx, list(candidates), limits=SelectionLimits(count=6, max_per_knowledge_point=6)
    )
    second = await selector.select(
        ctx, list(candidates), limits=SelectionLimits(count=6, max_per_knowledge_point=6)
    )
    assert [str(item.question_id) for item in first] == [
        str(item.question_id) for item in second
    ]
    expected = sorted(str(item.question_id) for item in candidates)
    assert [str(item.question_id) for item in first] == expected


@pytest.mark.asyncio
async def test_aqse_calls_the_single_prereq_gap_implementation(
    config: ConfigRegistry, ctx: RequestContext
) -> None:
    calls: list[UUID] = []
    blocked_point = uuid4()
    open_point = uuid4()

    async def fake_gap(
        ctx_: RequestContext, *, user_id: UUID, knowledge_point_id: UUID
    ) -> float | None:
        calls.append(knowledge_point_id)
        return 0.2 if knowledge_point_id == blocked_point else None

    selector = AqseQuestionSelector(config=config, prereq_gap=fake_gap)
    blocked = make_question(point_ids=(blocked_point,))
    allowed = make_question(point_ids=(open_point,))
    selected = await selector.select(
        ctx,
        [blocked, allowed],
        limits=SelectionLimits(count=10),
    )
    assert [item.question_id for item in selected] == [allowed.question_id]
    assert calls == [blocked_point, open_point]


@pytest.mark.asyncio
async def test_aqse_never_widens_the_candidate_set(
    selector: AqseQuestionSelector, ctx: RequestContext
) -> None:
    candidates = [make_question() for _ in range(3)]
    selected = await selector.select(
        ctx, candidates, limits=SelectionLimits(count=99)
    )
    assert {str(item.question_id) for item in selected} <= {
        str(item.question_id) for item in candidates
    }
    assert len(selected) == 3


# --------------------------------------------------------------- 7. HTTP layer
def test_planning_http_goal_and_task_flow(client: Any) -> None:
    headers = {"X-User-Id": str(uuid4()), "X-Space-Id": str(uuid4())}
    created = client.post(
        "/api/v1/planning/goals",
        headers=headers,
        json={"title": "期末数学", "goal_type": "stage", "priority": 1},
    )
    assert created.status_code == 201, created.text
    goal = created.json()
    assert goal["title"] == "期末数学"
    assert goal["status"] == "active"

    listed = client.get("/api/v1/planning/goals", headers=headers)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [goal["id"]]

    patched = client.patch(
        f"/api/v1/planning/goals/{goal['id']}",
        headers=headers,
        json={"priority": 2},
    )
    assert patched.status_code == 200
    assert patched.json()["priority"] == 2

    archived = client.post(
        f"/api/v1/planning/goals/{goal['id']}/archive", headers=headers
    )
    assert archived.status_code == 200
    assert archived.json()["status"] == "archived"

    due = datetime.now(UTC).replace(microsecond=0).isoformat()
    task = client.post(
        "/api/v1/planning/tasks",
        headers=headers,
        json={"title": "复习函数", "task_type": "review", "due_at": due},
    )
    assert task.status_code == 201, task.text
    task_id = task.json()["task_id"]

    today = client.get("/api/v1/planning/tasks/today", headers=headers)
    assert today.status_code == 200
    assert task_id in [item["task_id"] for item in today.json()]

    postponed = client.post(
        f"/api/v1/planning/tasks/{task_id}/postpone", headers=headers
    )
    assert postponed.status_code == 200
    assert postponed.json()["postponed_count"] == 1

    completed = client.post(
        f"/api/v1/planning/tasks/{task_id}/complete", headers=headers
    )
    assert completed.status_code == 200
    assert completed.json()["status"] == "done"


def test_planning_http_plan_flow(client: Any) -> None:
    headers = {"X-User-Id": str(uuid4()), "X-Space-Id": str(uuid4())}
    goal = client.post(
        "/api/v1/planning/goals", headers=headers, json={"title": "学期目标"}
    ).json()
    created = client.post(
        "/api/v1/planning/plans",
        headers=headers,
        json={"title": "三月计划", "goal_id": goal["id"], "start_date": "2026-03-01"},
    )
    assert created.status_code == 201, created.text
    plan = created.json()
    assert plan["goal_id"] == goal["id"]

    listed = client.get("/api/v1/planning/plans", headers=headers)
    assert [item["id"] for item in listed.json()] == [plan["id"]]

    patched = client.patch(
        f"/api/v1/planning/plans/{plan['id']}",
        headers=headers,
        json={"end_date": "2026-03-31"},
    )
    assert patched.status_code == 200
    assert patched.json()["end_date"] == "2026-03-31"

    archived = client.post(
        f"/api/v1/planning/plans/{plan['id']}/archive", headers=headers
    )
    assert archived.status_code == 200
    assert archived.json()["status"] == "archived"


def test_planning_http_config_and_capacity(client: Any) -> None:
    headers = {"X-User-Id": str(uuid4()), "X-Space-Id": str(uuid4())}
    capacity = client.get("/api/v1/planning/capacity/today", headers=headers)
    assert capacity.status_code == 200, capacity.text
    body = capacity.json()
    assert body["total"] == 0
    # 6.2.3 时间账本：60 分钟 × 60 / 180 秒 × 0.8 = 16 条（上限和 65 不是配额）。
    assert body["quota"] == 16
    assert body["daily_minutes"] == 60
    assert body["weighted_avg_sec"] == 180.0
    assert body["completion_factor"] == pytest.approx(0.8)
    assert body["raw_capacity"] == 16
    assert body["caps"]["daily_new_max"] == 15

    allocated = client.post(
        "/api/v1/planning/capacity/allocate",
        headers=headers,
        json={
            "candidates": [
                {"knowledge_point_id": str(uuid4()), "category": "new"}
                for _ in range(3)
            ]
        },
    )
    assert allocated.status_code == 200, allocated.text
    assert len(allocated.json()["allocated"]) == 3

    scheduler_config = client.get("/api/v1/planning/scheduler/config", headers=headers)
    assert scheduler_config.status_code == 200
    sched = scheduler_config.json()
    assert sched["intervals_days"] == [1, 3, 7, 14, 30, 60]
    assert sched["interval_scale"] == 0.8
    assert sched["scheduler_poc_enabled"] is False

    aqse_config = client.get("/api/v1/planning/aqse/config", headers=headers)
    assert aqse_config.status_code == 200
    aqse = aqse_config.json()
    assert aqse["difficulty_range"] == [0.2, 0.7]
    assert aqse["max_per_knowledge_point"] == 3

    schedule = client.post(
        "/api/v1/planning/schedule/review",
        headers=headers,
        json={"knowledge_point_id": str(uuid4()), "step": 0},
    )
    assert schedule.status_code == 200
    assert schedule.json()["algorithm"] == "fixed_interval"


# -------------------------------------------------- 8. guarded module contract
def test_bundle_resolves_real_question_bank_contract(db: Any, config: ConfigRegistry) -> None:
    """Only runs once the questions module exposes its real ABC."""

    contracts = pytest.importorskip("app.modules.questions.contracts")

    class StubQuestionBank(contracts.QuestionBankService):
        async def get_question(self, ctx, question_id):
            raise NotImplementedError

        async def get_question_for_attempt(self, ctx, question_id):
            raise NotImplementedError

        async def list_candidates(
            self, ctx, *, stage_tag, knowledge_point_ids=(), limit=200
        ):
            return []

    from app.kernel.context import ModuleContext, ServiceRegistry
    from app.kernel.config.settings import Settings
    from app.modules.planning import container

    services = ServiceRegistry()
    stub = StubQuestionBank()
    services.register(contracts.QuestionBankService, stub, owner="questions")
    module_ctx = ModuleContext(
        settings=Settings(env="test", jwt_secret="x" * 40),
        db=db,
        config=config,
        events=EventBus(),
        services=services,
        module_name="planning",
    )
    bundle = container.build_bundle(module_ctx)
    assert bundle.question_bank is stub
    # AQSE must reuse the scheduler's single prereq_gap implementation.
    assert bundle.selector._prereq_gap is not None
    assert bundle.selector._prereq_gap.__self__ is bundle.scheduler
    assert bundle.scheduler.poc_enabled(
        RequestContext(uuid4(), uuid4(), "member", "r", "t")
    ) is False


# =============================================================================
# 9. 6.2.3 时间账本（容量不再是题数账本）
# =============================================================================
def test_time_ledger_formula_matches_hand_calculation() -> None:
    # raw_capacity = floor(daily_minutes*60 / weighted_avg_sec * completion_factor)
    assert compute_raw_capacity(60, 180, 0.8) == 16
    assert compute_raw_capacity(30, 180, 0.8) == 8
    assert compute_raw_capacity(120, 600, 0.5) == 6
    assert compute_raw_capacity(0, 180, 1.0) == 0
    # daily_quota = min(raw_capacity, 三类 cap 之和)
    quota, weighted = compute_quota(
        daily_minutes=60,
        avg_sec_by_kind={"review": 180, "new": 180, "ability": 180, "exam": 180},
        shares={},
        completion_factor=0.8,
        cap_sum=65,
    )
    assert weighted == 180.0
    assert quota == 16
    capped, _ = compute_quota(
        daily_minutes=600,
        avg_sec_by_kind={"review": 180, "new": 180, "ability": 180, "exam": 180},
        shares={},
        completion_factor=0.8,
        cap_sum=65,
    )
    assert capped == 65  # cap 之和只是上限，不是配额


def test_weighted_average_seconds_uses_seven_day_shares() -> None:
    avg = {"review": 120, "new": 240, "ability": 600, "exam": 1800}
    assert weighted_average_seconds(avg, {}) == 690.0
    assert weighted_average_seconds(avg, {"review": 1.0}) == 120.0
    assert weighted_average_seconds(avg, {"review": 1.0, "new": 1.0}) == 180.0


def test_completion_factor_defaults_clamps_and_ema() -> None:
    assert compute_completion_factor(0, 0) == 0.8
    assert compute_completion_factor(3, 10) == 0.5
    assert compute_completion_factor(10, 10) == 1.0
    assert compute_completion_factor(
        5, 10, previous=0.9, alpha=0.2
    ) == pytest.approx(0.82)


@pytest.mark.asyncio
async def test_capacity_quota_reads_time_ledger(
    db: Any, config: ConfigRegistry, ctx: RequestContext, space_id: UUID
) -> None:
    config.set_override(
        space_id,
        "capacity",
        {
            "daily_minutes": 600,
            "daily_new_max": 40,
            "daily_review_max": 40,
            "daily_other_max": 40,
        },
    )
    scheduler = PlanningScheduler(config=config, db=db)
    report = await scheduler.allocate_with_report(
        ctx,
        [make_candidate(uuid4(), category="due_recent") for _ in range(5)],
        capacity=DailyCapacity(
            daily_new_max=40, daily_review_max=40, daily_other_max=40
        ),
        now=NOW,
    )
    # raw = floor(600*60/180*0.8) = 160，cap 之和 120 → quota 120
    assert report.outcome.quota == 120
    assert report.time_ledger is not None
    assert report.time_ledger.daily_minutes == 600
    assert report.time_ledger.raw_capacity == 160
    assert report.entry.total == 5


@pytest.mark.asyncio
async def test_time_ledger_columns_are_persisted(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    await scheduler.allocate_with_report(
        ctx,
        [make_candidate(uuid4(), category="due_recent") for _ in range(2)],
        capacity=DailyCapacity(daily_new_max=5, daily_review_max=5, daily_other_max=5),
        now=NOW,
    )
    async with db.session() as session:
        row = await session.scalar(
            select(CapacityLedger).where(CapacityLedger.user_id == user_id)
        )
    assert row is not None
    assert row.daily_minutes == 60
    assert row.weighted_avg_sec == pytest.approx(180.0)
    assert row.completion_factor == pytest.approx(0.8)
    assert row.last_request_key
    assert row.last_batch["quota"] == 15


@pytest.mark.asyncio
async def test_temporary_daily_minutes_override(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    capacity = DailyCapacity(daily_new_max=40, daily_review_max=40, daily_other_max=40)
    full = await scheduler.allocate_with_report(
        ctx,
        [make_candidate(uuid4(), category="due_recent") for _ in range(3)],
        capacity=capacity,
        now=NOW,
    )
    assert full.outcome.quota == 16
    # 临时下调到 30 分钟 → raw = floor(30*60/180*0.8) = 8
    lowered = await scheduler.allocate_with_report(
        ctx,
        [make_candidate(uuid4(), category="due_recent") for _ in range(3)],
        capacity=capacity,
        now=NOW,
        daily_minutes=30,
    )
    assert lowered.outcome.quota == 8
    assert lowered.time_ledger is not None
    assert lowered.time_ledger.daily_minutes == 30


@pytest.mark.asyncio
async def test_same_allocation_request_is_idempotent(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    capacity = DailyCapacity(daily_new_max=6, daily_review_max=6, daily_other_max=6)
    candidates = [make_candidate(uuid4(), category="new") for _ in range(4)]
    first = await scheduler.allocate_with_report(
        ctx, candidates, capacity=capacity, now=NOW
    )
    second = await scheduler.allocate_with_report(
        ctx, list(candidates), capacity=capacity, now=NOW
    )
    # 同输入必须同输出：不能返回「空批」。
    assert second.replayed is True
    assert [str(item.knowledge_point_id) for item in second.outcome.allocated] == [
        str(item.knowledge_point_id) for item in first.outcome.allocated
    ]
    assert len(second.outcome.allocated) == 4
    assert second.entry.total == first.entry.total == 4


@pytest.mark.asyncio
async def test_completion_updates_used_minutes_and_duration_ema(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    service = PlanningService(db=db, config=config, scheduler=scheduler)
    task = await add_task(
        db,
        space_id=ctx.space_id,
        user_id=user_id,
        due_at=NOW,
        payload={"knowledge_point_id": str(uuid4())},
    )
    await service.complete_task(ctx, task.id, now=NOW, duration_sec=600)
    async with db.session() as session:
        row = await session.scalar(
            select(CapacityLedger).where(CapacityLedger.user_id == user_id)
        )
    assert row is not None
    assert row.used_minutes == 10
    assert row.avg_minutes_by_type["review"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_duration_ema_moves_with_each_completion(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    service = PlanningService(db=db, config=config, scheduler=scheduler)
    first = await add_task(db, space_id=ctx.space_id, user_id=user_id, due_at=NOW)
    second = await add_task(db, space_id=ctx.space_id, user_id=user_id, due_at=NOW)
    await service.complete_task(ctx, first.id, now=NOW, duration_sec=600)
    await service.complete_task(ctx, second.id, now=NOW, duration_sec=300)
    async with db.session() as session:
        row = await session.scalar(
            select(CapacityLedger).where(CapacityLedger.user_id == user_id)
        )
    # EMA(alpha=0.2)：10 → 10*0.8 + 5*0.2 = 9
    assert row.avg_minutes_by_type["review"] == pytest.approx(9.0)
    assert row.used_minutes == 15


# =============================================================================
# 10. 考试维度（exam_date 裁剪 / exam_prep 提比例）
# =============================================================================
def test_exam_prep_ratio_boost_near_exam() -> None:
    assert exam_prep_ratio(0.4, None) == 0.0
    assert exam_prep_ratio(0.4, 40) == 0.0
    assert exam_prep_ratio(0.4, 14) == pytest.approx(0.4)
    assert exam_prep_ratio(0.4, 7) > 0.4
    assert exam_prep_ratio(0.4, 1) == pytest.approx(0.8)
    assert exam_prep_ratio(0.9, 1) == 1.0


def test_exam_prep_pool_is_not_squeezed_by_daily_other_max() -> None:
    capacity = DailyCapacity(
        daily_new_max=10,
        daily_review_max=10,
        daily_other_max=2,
        exam_prep_max_ratio=0.4,
    )
    candidates = [
        *[make_candidate(uuid4(), category="exam_prep") for _ in range(20)],
        *[make_candidate(uuid4(), category="ability") for _ in range(5)],
    ]
    outcome = plan_allocation(
        candidates,
        capacity=capacity,
        quota=20,
        weekly_ability_count=5,
        now=NOW,
        days_to_exam=14,
        exam_prep_boost_days=14,
    )
    # exam_prep 独立池：0.4 × 20 = 8，不被 daily_other_max=2 挤压
    assert outcome.counts["exam_prep"] == 8
    assert outcome.counts["ability"] == 2
    assert sum(outcome.counts.values()) <= 20


@pytest.mark.asyncio
async def test_fixed_interval_due_clipped_to_exam_date(
    scheduler: PlanningScheduler, ctx: RequestContext
) -> None:
    exam_day = NOW.date() + timedelta(days=20)
    due = await scheduler.fixed_interval_due(
        ctx, step=5, base=NOW, exam_date=exam_day
    )
    # 60×0.8=48 天 → 被考试倒计时压到 20/2 = 10 天
    assert due == NOW + timedelta(days=10)
    # 考试就在今天 → 不能排到考后，裁剪到考试日（时刻保留）
    today_exam = await scheduler.fixed_interval_due(
        ctx, step=0, base=NOW, exam_date=NOW.date()
    )
    assert today_exam.date() == NOW.date()
    assert today_exam <= NOW


@pytest.mark.asyncio
async def test_past_exam_date_does_not_distort_schedule(
    scheduler: PlanningScheduler, ctx: RequestContext
) -> None:
    # 过期的考试记录不应把 due 拉到现在（否则会立刻堆出一批伪到期复习）。
    due = await scheduler.fixed_interval_due(
        ctx, step=2, base=NOW, exam_date=NOW.date() - timedelta(days=3)
    )
    assert due == NOW + timedelta(days=6)  # eff(2) = round(7*0.8)


@pytest.mark.asyncio
async def test_no_exam_keeps_previous_behaviour(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    scheduler = PlanningScheduler(config=config, db=db)
    capacity = DailyCapacity(daily_new_max=10, daily_review_max=10, daily_other_max=10)
    candidates = [
        *[make_candidate(uuid4(), category="due_recent") for _ in range(3)],
        *[make_candidate(uuid4(), category="exam_prep") for _ in range(3)],
    ]
    report = await scheduler.allocate_with_report(
        ctx, candidates, capacity=capacity, now=NOW
    )
    assert report.outcome.counts["exam_prep"] == 0
    assert report.outcome.counts["due_recent"] == 3
    assert report.exam_date is None
    assert report.days_to_exam is None


@pytest.mark.asyncio
async def test_capacity_allocate_resolves_nearest_exam(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    service = PlanningService(
        db=db, config=config, scheduler=PlanningScheduler(config=config, db=db)
    )
    await service.create_exam(
        ctx, subject="数学", exam_date=NOW.date() + timedelta(days=5)
    )
    await service.create_exam(
        ctx, subject="物理", exam_date=NOW.date() + timedelta(days=30)
    )
    nearest = await service.nearest_exam_date(ctx, now=NOW)
    assert nearest == NOW.date() + timedelta(days=5)
    report = await service.capacity_allocate(
        ctx,
        candidates=[make_candidate(uuid4(), category="exam_prep") for _ in range(3)],
        now=NOW,
    )
    assert report.exam_date == NOW.date() + timedelta(days=5)
    assert report.days_to_exam == 5
    assert report.outcome.counts["exam_prep"] >= 1


@pytest.mark.asyncio
async def test_capacity_allocate_accepts_explicit_exam_date(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    service = PlanningService(
        db=db, config=config, scheduler=PlanningScheduler(config=config, db=db)
    )
    explicit = NOW.date() + timedelta(days=3)
    report = await service.capacity_allocate(
        ctx,
        candidates=[make_candidate(uuid4(), category="exam_prep") for _ in range(2)],
        now=NOW,
        exam_date=explicit,
    )
    assert report.exam_date == explicit
    assert report.days_to_exam == 3


def test_exam_crud_permissions(client: Any) -> None:
    owner = {"X-User-Id": str(uuid4()), "X-Space-Id": str(uuid4())}
    created = client.post(
        "/api/v1/planning/exams",
        headers=owner,
        json={"subject": "数学", "exam_date": "2026-06-20", "note": "期末"},
    )
    assert created.status_code == 201, created.text
    exam = created.json()
    assert exam["subject"] == "数学"
    # 唯一 (space,user,subject,date)：重复提交幂等返回同一条
    again = client.post(
        "/api/v1/planning/exams",
        headers=owner,
        json={"subject": "数学", "exam_date": "2026-06-20", "note": "期末"},
    )
    assert again.status_code == 201
    assert again.json()["id"] == exam["id"]

    listed = client.get("/api/v1/planning/exams", headers=owner)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [exam["id"]]

    # 其他用户看不到也删不掉（space/user 隔离 → 404）
    stranger = {"X-User-Id": str(uuid4()), "X-Space-Id": str(uuid4())}
    assert client.get("/api/v1/planning/exams", headers=stranger).json() == []
    denied = client.delete(
        f"/api/v1/planning/exams/{exam['id']}", headers=stranger
    )
    assert denied.status_code == 404
    unauthenticated = client.post(
        "/api/v1/planning/exams",
        json={"subject": "数学", "exam_date": "2026-06-20"},
    )
    assert unauthenticated.status_code in {401, 403}

    deleted = client.delete(f"/api/v1/planning/exams/{exam['id']}", headers=owner)
    assert deleted.status_code == 204
    assert client.get("/api/v1/planning/exams", headers=owner).json() == []


# =============================================================================
# 11. 自动排程（attempt.recorded → review.scheduled → review 任务）
# =============================================================================
def test_review_event_mapping_follows_6_2_1_table() -> None:
    due_past = NOW - timedelta(days=10)
    base = dict(
        now=NOW,
        step=2,
        effective_interval_days=6,
        duration_ms=None,
        expected_sec=180.0,
    )
    assert (
        review_event_for_attempt(
            evidence_type="E3", is_correct=True, due_at=NOW, **base
        )
        == "first_contact"
    )
    assert (
        review_event_for_attempt(
            evidence_type="E1", is_correct=True, due_at=None, **base
        )
        == "first_contact"
    )
    assert (
        review_event_for_attempt(
            evidence_type="E5", is_correct=True, due_at=NOW, **base
        )
        == "E5"
    )
    assert (
        review_event_for_attempt(
            evidence_type="E2", is_correct=True, due_at=NOW, **base
        )
        == "E2"
    )
    assert (
        review_event_for_attempt(
            evidence_type="E1", is_correct=True, due_at=NOW, **base
        )
        == "pass"
    )
    assert (
        review_event_for_attempt(
            evidence_type="E1",
            is_correct=True,
            due_at=NOW,
            **{**base, "duration_ms": 400_000},
        )
        == "pass_slow"
    )
    assert (
        review_event_for_attempt(
            evidence_type="E4", is_correct=True, due_at=due_past, **base
        )
        == "overdue_pass"
    )
    assert (
        review_event_for_attempt(
            evidence_type="E1", is_correct=False, due_at=NOW, **base
        )
        == "fail"
    )


class FakeScheduledStates:
    """带 ``list_scheduled_states`` 扩展的替身（模拟 attempts 真实实现）。"""

    def __init__(self, rows: dict[UUID, dict[str, Any]]) -> None:
        self.rows = rows

    async def get_state(self, ctx: RequestContext, user_id: UUID, point_id: UUID):
        return None

    async def list_states(self, ctx, user_id, *, knowledge_point_ids=()):
        return []

    async def list_scheduled_states(self, ctx, user_id, *, due_before=None):
        rows = list(self.rows.values())
        if due_before is not None:
            rows = [
                row
                for row in rows
                if row.get("next_review_at") is not None
                and row["next_review_at"] <= due_before
            ]
        return rows


@pytest.mark.asyncio
async def test_attempt_scheduler_creates_idempotent_review_task(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    bus = EventBus()
    published: list[Any] = []

    async def handler(payload: Any) -> None:
        published.append(payload)

    bus.subscribe(Events.REVIEW_SCHEDULED, handler)
    kernel = PlanningScheduler(config=config, db=db)
    review = FixedIntervalReviewScheduler(kernel, db=db, events=bus)
    service = PlanningService(db=db, config=config, scheduler=kernel)
    point = uuid4()
    auto = AttemptScheduler(service=service, review=review, kernel=kernel)

    first = await auto.schedule_point(
        ctx,
        user_id=user_id,
        knowledge_point_id=point,
        evidence_type="E1",
        is_correct=True,
        duration_ms=60_000,
        now=NOW,
    )
    second = await auto.schedule_point(
        ctx,
        user_id=user_id,
        knowledge_point_id=point,
        evidence_type="E1",
        is_correct=True,
        duration_ms=60_000,
        now=NOW,
    )
    assert first.next_review_at == second.next_review_at == NOW + timedelta(days=1)
    assert len(published) == 2  # 两次都广播 review.scheduled
    assert published[0]["step"] == 0
    tasks = await service.list_tasks(ctx, status="pending")
    reviews = [task for task in tasks if task.task_type == "review"]
    assert len(reviews) == 1  # 同 user+kp+due 只留一条 open
    assert reviews[0].payload["knowledge_point_id"] == str(point)
    assert reviews[0].payload["sched_step"] == 0


@pytest.mark.asyncio
async def test_attempt_scheduler_skips_task_beyond_horizon(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    kernel = PlanningScheduler(config=config, db=db)
    review = FixedIntervalReviewScheduler(kernel, db=db, events=EventBus())
    service = PlanningService(db=db, config=config, scheduler=kernel)
    auto = AttemptScheduler(service=service, review=review, kernel=kernel)
    point = uuid4()
    state = ScheduledState(
        knowledge_point_id=point,
        sched_step=3,
        next_review_at=NOW - timedelta(days=1),
    )
    schedule = await auto.schedule_point(
        ctx,
        user_id=user_id,
        knowledge_point_id=point,
        evidence_type="E1",
        is_correct=True,
        duration_ms=30_000,
        now=NOW,
        state=state,
    )
    # step 3 → pass → 4；默认 scale 0.8 → eff(4) = round(30*0.8) = 24 天
    assert schedule.step == 4
    assert schedule.next_review_at == NOW + timedelta(days=24)
    tasks = await service.list_tasks(ctx)
    assert [task for task in tasks if task.task_type == "review"] == []


@pytest.mark.asyncio
async def test_next_due_prefers_state_table(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    kernel = PlanningScheduler(config=config, db=db)
    point = uuid4()
    due = NOW + timedelta(days=4)
    states = FakeScheduledStates(
        {
            point: {
                "knowledge_point_id": str(point),
                "sched_step": 2,
                "next_review_at": due,
                "mastery_prob": 0.7,
                "independent_sample_count": 2,
            }
        }
    )
    review = FixedIntervalReviewScheduler(kernel, db=db, knowledge_states=states)
    assert (
        await review.next_due(ctx, user_id=user_id, knowledge_point_id=point)
        == due
    )


@pytest.mark.asyncio
async def test_tasks_today_includes_due_review_sorted_by_due_at(
    db: Any,
    config: ConfigRegistry,
    ctx: RequestContext,
    space_id: UUID,
    user_id: UUID,
) -> None:
    service = PlanningService(db=db, config=config)
    await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        task_type="new",
        due_at=datetime(2026, 3, 6, 15, 0, tzinfo=UTC),
        payload={"knowledge_point_id": str(uuid4())},
    )
    await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        task_type="review",
        due_at=datetime(2026, 3, 6, 9, 0, tzinfo=UTC),
        payload={"knowledge_point_id": str(uuid4()), "scheduled_from": "state"},
    )
    today = await service.tasks_today(ctx, now=NOW)
    assert [task.task_type for task in today] == ["review", "new"]
    assert [task.due_at for task in today] == sorted(task.due_at for task in today)


@pytest.mark.asyncio
async def test_due_tasks_materialises_missing_review_from_state(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    point = uuid4()
    due = NOW - timedelta(hours=2)
    states = FakeScheduledStates(
        {
            point: {
                "knowledge_point_id": str(point),
                "sched_step": 1,
                "next_review_at": due,
                "mastery_prob": 0.6,
                "independent_sample_count": 2,
            }
        }
    )
    scheduler = PlanningScheduler(config=config, db=db, knowledge_states=states)
    service = PlanningService(
        db=db, config=config, scheduler=scheduler, knowledge_states=states
    )
    due_tasks = await service.due_tasks(ctx, now=NOW)
    assert len(due_tasks) == 1
    assert due_tasks[0].task_type == "review"
    assert due_tasks[0].payload["knowledge_point_id"] == str(point)
    again = await service.due_tasks(ctx, now=NOW)
    assert [task.task_id for task in again] == [task.task_id for task in due_tasks]


@pytest.mark.asyncio
async def test_schedule_from_state_materialises_review_tasks(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    near = uuid4()
    far = uuid4()
    states = FakeScheduledStates(
        {
            near: {
                "knowledge_point_id": str(near),
                "sched_step": 0,
                "next_review_at": NOW + timedelta(hours=12),
                "mastery_prob": 0.5,
                "independent_sample_count": 1,
            },
            far: {
                "knowledge_point_id": str(far),
                "sched_step": 2,
                "next_review_at": NOW + timedelta(days=10),
                "mastery_prob": 0.6,
                "independent_sample_count": 3,
            },
        }
    )
    service = PlanningService(db=db, config=config, knowledge_states=states)
    created = await service.schedule_from_state(ctx, now=NOW, days=1)
    assert len(created) == 1
    assert created[0].payload["knowledge_point_id"] == str(near)
    assert created[0].due_at == NOW + timedelta(hours=12)
    wider = await service.schedule_from_state(ctx, now=NOW, days=30)
    assert len(wider) == 2


# ------------------------------------------- 9. batched prerequisite evaluation
# SQL count regression guard for the 6.2.2 prerequisite gate: one selection used
# to run a five-query graph walk per candidate (287 statements at K=60). The
# batch path resolves the whole candidate set with a handful of IN queries.
class _SqlCounter:
    """Count every statement the fixture engine executes inside the block."""

    def __init__(self, db: Any) -> None:
        self._db = db
        self.statements: list[str] = []

    def __enter__(self) -> _SqlCounter:
        def _listener(conn, cursor, statement, parameters, context, executemany):
            self.statements.append(statement)

        self._listener = _listener
        event.listen(self._db.engine.sync_engine, "before_cursor_execute", _listener)
        return self

    def __exit__(self, *exc: object) -> None:
        event.remove(
            self._db.engine.sync_engine, "before_cursor_execute", self._listener
        )

    @property
    def selects(self) -> list[str]:
        return [
            statement
            for statement in self.statements
            if statement.lstrip().upper().startswith("SELECT")
        ]


def _knowledge_node(
    code: str,
    *,
    version: str | None = "v1",
    ordinal: int = 0,
    stage_tag: str = "middle",
    subject: str = "math",
    updated_at: datetime = NOW,
) -> KnowledgeNode:
    return KnowledgeNode(
        id=uuid4(),
        stage_tag=stage_tag,
        subject=subject,
        code=code,
        name=code,
        graph_version=version,
        ordinal=ordinal,
        updated_at=updated_at,
    )


def _knowledge_edge(
    source: KnowledgeNode,
    target: KnowledgeNode,
    *,
    version: str | None = "v1",
) -> KnowledgeEdge:
    return KnowledgeEdge(
        id=uuid4(),
        from_node_id=source.id,
        to_node_id=target.id,
        relation_type="prerequisite",
        graph_version=version,
    )


def _graph_scheduler(
    db: Any,
    config: ConfigRegistry,
    states: FakeStates,
) -> PlanningScheduler:
    """Scheduler wired with the *real* graph facade over the fixture db."""

    return PlanningScheduler(
        config=config,
        db=db,
        knowledge_graph=SqlKnowledgeGraphService(db),
        knowledge_states=states,
    )


async def _seed_prereq_chains(
    db: Any,
    *,
    chains: int,
    mastery: float = 0.05,
) -> tuple[list[UUID], list[UUID], list[UUID], dict[UUID, FakeState]]:
    """``chains`` independent ``base -> mid -> leaf`` graphs of one generation."""

    leaves: list[UUID] = []
    mids: list[UUID] = []
    bases: list[UUID] = []
    states: dict[UUID, FakeState] = {}
    async with db.session() as session:
        for index in range(chains):
            base = _knowledge_node(f"B{index}", ordinal=index * 3)
            mid = _knowledge_node(f"M{index}", ordinal=index * 3 + 1)
            leaf = _knowledge_node(f"L{index}", ordinal=index * 3 + 2)
            session.add_all([base, mid, leaf])
            session.add_all(
                [
                    _knowledge_edge(base, mid),
                    _knowledge_edge(mid, leaf),
                ]
            )
            leaves.append(leaf.id)
            mids.append(mid.id)
            bases.append(base.id)
            states[mid.id] = FakeState(
                mid.id, mastery_prob=mastery, independent_sample_count=5
            )
            states[base.id] = FakeState(
                base.id, mastery_prob=mastery, independent_sample_count=5
            )
    return leaves, mids, bases, states


@pytest.mark.asyncio
async def test_batched_prereq_gaps_match_the_single_node_contract(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    """The batch mirror must return exactly what ``prereq_gap`` returns.

    Covers the non-trivial paths of the walk: newest-version remap (``c1`` was
    re-imported in ``v2`` with an extra prerequisite), a space ``remove``
    override (``b1`` hidden), an ``add`` override carrying ``custom_prereqs``
    and the unversioned (``graph_version`` NULL) generation.
    """

    async with db.session() as session:
        # v1 generation: a1 -> b1 -> c1
        a1v1 = _knowledge_node("a1", ordinal=0, updated_at=NOW - timedelta(days=1))
        b1v1 = _knowledge_node("b1", ordinal=1, updated_at=NOW - timedelta(days=1))
        c1v1 = _knowledge_node("c1", ordinal=2, updated_at=NOW - timedelta(days=1))
        # v2 generation (newest): same codes plus x1, a *new* prerequisite.
        a1v2 = _knowledge_node("a1", version="v2", ordinal=0)
        b1v2 = _knowledge_node("b1", version="v2", ordinal=1)
        c1v2 = _knowledge_node("c1", version="v2", ordinal=2)
        x1v2 = _knowledge_node("x1", version="v2", ordinal=3)
        y1v2 = _knowledge_node("y1", version="v2", ordinal=4)
        s2v2 = _knowledge_node("s2", version="v2", ordinal=5)  # no prerequisites
        # Unversioned generation (manual graph CRUD).
        u1 = _knowledge_node(
            "u1", version=None, ordinal=0, stage_tag="high", subject="physics"
        )
        u2 = _knowledge_node(
            "u2", version=None, ordinal=1, stage_tag="high", subject="physics"
        )
        session.add_all(
            [a1v1, b1v1, c1v1, a1v2, b1v2, c1v2, x1v2, y1v2, s2v2, u1, u2]
        )
        session.add_all(
            [
                _knowledge_edge(a1v1, b1v1),
                _knowledge_edge(b1v1, c1v1),
                _knowledge_edge(a1v2, b1v2, version="v2"),
                _knowledge_edge(b1v2, c1v2, version="v2"),
                _knowledge_edge(x1v2, c1v2, version="v2"),
                _knowledge_edge(u1, u2, version=None),
            ]
        )
        # b1 is trimmed from this space; c1 gains the custom prerequisite y1.
        session.add_all(
            [
                SpaceGraphOverride(
                    id=uuid4(),
                    space_id=ctx.space_id,
                    node_id=b1v2.id,
                    override_type="remove",
                    payload={},
                ),
                SpaceGraphOverride(
                    id=uuid4(),
                    space_id=ctx.space_id,
                    node_id=c1v2.id,
                    override_type="add",
                    payload={"custom_prereqs": [str(y1v2.id)]},
                ),
            ]
        )

    states = FakeStates(
        {
            # Collapsed ancestors: gap = prereq_floor(0.35) - mastery.
            x1v2.id: FakeState(x1v2.id, mastery_prob=0.05, independent_sample_count=5),
            y1v2.id: FakeState(y1v2.id, mastery_prob=0.20, independent_sample_count=3),
            u1.id: FakeState(u1.id, mastery_prob=0.10, independent_sample_count=4),
            # b1 is hidden, so a strong a1 must not leak into the c1 gap.
            a1v2.id: FakeState(a1v2.id, mastery_prob=0.00, independent_sample_count=5),
        }
    )
    scheduler = _graph_scheduler(db, config, states)
    points = (c1v1.id, u2.id, s2v2.id)

    expected = {
        point: await scheduler.prereq_gap(
            ctx, user_id=user_id, knowledge_point_id=point
        )
        for point in points
    }
    batched = await scheduler.prereq_gaps(
        ctx, user_id=user_id, knowledge_point_ids=points
    )

    assert batched == expected
    # c1 (v1 id) is remapped onto the v2 generation: x1 (0.30) is the worst
    # gap, y1 (0.15) comes from the space add override.
    assert batched[c1v1.id] == pytest.approx(0.35 - 0.05)
    assert batched[u2.id] == pytest.approx(0.35 - 0.10)
    assert batched[s2v2.id] is None


@pytest.mark.asyncio
async def test_batched_prereq_gap_sql_is_flat_in_candidate_count(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    leaves, _mids, _bases, states = await _seed_prereq_chains(db, chains=60)
    scheduler = _graph_scheduler(db, config, FakeStates(states))

    with _SqlCounter(db) as small:
        narrow = await scheduler.prereq_gaps(
            ctx, user_id=user_id, knowledge_point_ids=tuple(leaves[:15])
        )
    with _SqlCounter(db) as large:
        wide = await scheduler.prereq_gaps(
            ctx, user_id=user_id, knowledge_point_ids=tuple(leaves)
        )

    # One prefetch per call regardless of K (the old path was ~5 queries each).
    assert len(small.statements) < 30
    assert len(large.statements) < 30
    assert len(large.statements) <= len(small.statements) + 1
    assert len(narrow) == 15
    assert len(wide) == 60
    assert all(gap == pytest.approx(0.30) for gap in wide.values())
    # Same candidate set twice → identical values (deterministic).
    assert (
        await scheduler.prereq_gaps(
            ctx, user_id=user_id, knowledge_point_ids=tuple(leaves)
        )
        == wide
    )


@pytest.mark.asyncio
async def test_aqse_k60_prerequisite_lookups_stay_under_30_statements(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    """End-to-end: the audit's K=60 selection with a real graph + real states."""

    leaves, mids, bases, states = await _seed_prereq_chains(db, chains=60)
    for index in range(60):
        if index % 2 == 1:
            # Odd chains are ready: every ancestor is above the 0.35 floor.
            for point_id in (mids[index], bases[index]):
                states[point_id] = FakeState(
                    point_id, mastery_prob=0.60, independent_sample_count=4
                )
    shared = FakeStates(states)
    scheduler = _graph_scheduler(db, config, shared)
    selector = AqseQuestionSelector(
        config=config,
        prereq_gap=scheduler.prereq_gap,
        knowledge_states=shared,
    )
    candidates = [
        QuestionCandidate(
            question_id=UUID(int=index + 1),
            difficulty=0.5,
            knowledge_point_ids=(leaf,),
            stage_tag="middle",
            quality_grade="A",
            metadata={"seen_count": 0},
        )
        for index, leaf in enumerate(leaves)
    ]
    limits = SelectionLimits(count=60, max_per_knowledge_point=10)

    with _SqlCounter(db) as counter:
        selected = await selector.select(ctx, candidates, limits=limits)
    selected_ids = [str(item.question_id) for item in selected]

    # Only the 30 ready chains survive the prerequisite gate.
    assert len(selected_ids) == 30
    assert len(counter.selects) < 30
    # Repeated selection of the same candidate set is byte-identical.
    with _SqlCounter(db) as again:
        repeated = await selector.select(ctx, candidates, limits=limits)
    assert [str(item.question_id) for item in repeated] == selected_ids
    assert len(again.selects) == len(counter.selects)


@pytest.mark.asyncio
async def test_batched_prereq_gaps_edge_cases(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    async with db.session() as session:
        orphan = _knowledge_node("orphan", ordinal=0)
        hidden = _knowledge_node("hidden", ordinal=1)
        session.add_all([orphan, hidden])
        session.add(
            SpaceGraphOverride(
                id=uuid4(),
                space_id=ctx.space_id,
                node_id=hidden.id,
                override_type="remove",
                payload={},
            )
        )
    scheduler = _graph_scheduler(db, config, FakeStates({}))

    # No knowledge points at all → no query, no gap.
    assert await scheduler.prereq_gaps(ctx, user_id=user_id, knowledge_point_ids=()) == {}
    # No prerequisite edges → the node is ready (None, not 0.0).
    assert await scheduler.prereq_gaps(
        ctx, user_id=user_id, knowledge_point_ids=(orphan.id,)
    ) == {orphan.id: None}
    # Missing / space-hidden nodes keep the loud contract behaviour.
    with pytest.raises(NotFound):
        await scheduler.prereq_gaps(
            ctx, user_id=user_id, knowledge_point_ids=(uuid4(),)
        )
    with pytest.raises(NotFound):
        await scheduler.prereq_gaps(
            ctx, user_id=user_id, knowledge_point_ids=(hidden.id,)
        )
    # The injected collaborator pair may be missing (planning boots alone).
    bare = PlanningScheduler(config=config, db=db)
    assert await bare.prereq_gaps(
        ctx, user_id=user_id, knowledge_point_ids=(orphan.id,)
    ) == {orphan.id: None}


@pytest.mark.asyncio
async def test_batched_prereq_gaps_fall_back_for_a_foreign_graph(
    db: Any, config: ConfigRegistry, ctx: RequestContext, user_id: UUID
) -> None:
    """A graph facade that is not backed by this db keeps the contract path."""

    downstream, weak = uuid4(), uuid4()
    graph = FakeGraph({downstream: [weak]})
    states = FakeStates(
        {weak: FakeState(weak, mastery_prob=0.05, independent_sample_count=5)}
    )
    scheduler = PlanningScheduler(
        config=config, db=db, knowledge_graph=graph, knowledge_states=states
    )
    assert await scheduler.prereq_gaps(
        ctx, user_id=user_id, knowledge_point_ids=(downstream,)
    ) == {downstream: pytest.approx(0.30)}


@pytest.mark.asyncio
async def test_prereq_graph_errors_surface_for_the_same_candidates(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    """Batching must not validate knowledge points the old filter never reached."""

    missing = uuid4()
    scheduler = _graph_scheduler(db, config, FakeStates({}))
    selector = AqseQuestionSelector(config=config, prereq_gap=scheduler.prereq_gap)
    # Rejected by the stage rule before the prerequisite gate → still no error.
    mismatched = make_question(stage_tag="college", point_ids=(missing,))
    assert (
        await selector.select(ctx, [mismatched], limits=SelectionLimits(count=1))
        == []
    )
    # A candidate that reaches the gate reports the missing knowledge point.
    in_stage = make_question(stage_tag="middle", point_ids=(missing,))
    with pytest.raises(NotFound):
        await selector.select(ctx, [in_stage], limits=SelectionLimits(count=1))


def test_real_bundle_wires_the_batched_prereq_path(db: Any, config: ConfigRegistry) -> None:
    """The production wiring (knowledge graph over the same db) must batch.

    The batch path mirrors the knowledge tables, so it is only taken when the
    resolved graph facade shares this database; this pins that the real
    ``container.build_bundle`` wiring satisfies the precondition instead of
    silently degrading to the per-candidate walk.
    """

    from app.kernel.config.settings import Settings
    from app.kernel.context import ModuleContext, ServiceRegistry
    from app.modules.knowledge.contracts import KnowledgeGraphService
    from app.modules.planning import container

    services = ServiceRegistry()
    graph = SqlKnowledgeGraphService(db)
    services.register(KnowledgeGraphService, graph, owner="knowledge")
    module_ctx = ModuleContext(
        settings=Settings(env="test", jwt_secret="x" * 40),
        db=db,
        config=config,
        events=EventBus(),
        services=services,
        module_name="planning",
    )
    bundle = container.build_bundle(module_ctx)
    assert bundle.knowledge_graph is graph
    assert bundle.scheduler._shares_knowledge_tables() is True
    assert bundle.selector._prereq_gap.__self__ is bundle.scheduler
    assert hasattr(bundle.selector._prereq_gap.__self__, "prereq_gaps")


# ------------------------------------------ 10. task idempotency probes in SQL
def test_task_idempotency_probes_compile_to_json_predicates() -> None:
    """The knowledge-point filter must be a JSON predicate, not a Python loop."""

    point = uuid4()
    statement = select(Task).where(
        Task.task_type == "review",
        Task.status.in_(("pending", "in_progress", "postponed")),
        _payload_knowledge_point(point),
    )
    compiled = statement.compile(dialect=postgresql.dialect())
    assert "->>" in str(compiled)
    # The JSON path key and the compared value are both bound parameters.
    values = [str(value) for value in compiled.params.values()]
    assert "knowledge_point_id" in values
    assert str(point) in values


@pytest.mark.asyncio
async def test_create_review_task_probe_is_one_filtered_select(
    db: Any,
    config: ConfigRegistry,
    ctx: RequestContext,
    space_id: UUID,
    user_id: UUID,
) -> None:
    point = uuid4()
    due = NOW
    async with db.session() as session:
        for index in range(200):
            session.add(
                Task(
                    id=uuid4(),
                    space_id=space_id,
                    user_id=user_id,
                    task_type="review",
                    title=f"noise-{index}",
                    due_at=due,
                    status="pending",
                    payload={"knowledge_point_id": str(uuid4())},
                )
            )
    existing = await add_task(
        db,
        space_id=space_id,
        user_id=user_id,
        task_type="review",
        due_at=due,
        payload={"knowledge_point_id": str(point)},
    )
    service = PlanningService(db=db, config=config)
    with _SqlCounter(db) as counter:
        info = await service.create_review_task(
            ctx, user_id=user_id, knowledge_point_id=point, due_at=due
        )
    assert info.task_id == existing.id
    # Exactly one statement: the probe itself (no full open-task fetch).
    assert len(counter.statements) == 1
    # A point without an open review task creates one: select + insert only.
    fresh = uuid4()
    with _SqlCounter(db) as counter:
        created = await service.create_review_task(
            ctx, user_id=user_id, knowledge_point_id=fresh, due_at=due
        )
    assert created.task_type == "review"
    assert len(counter.statements) == 2


@pytest.mark.asyncio
async def test_create_retest_task_probe_is_filtered_and_still_idempotent(
    db: Any,
    config: ConfigRegistry,
    ctx: RequestContext,
    space_id: UUID,
    user_id: UUID,
) -> None:
    point = uuid4()
    due = datetime(2026, 3, 7, 9, 0, tzinfo=UTC)
    service = PlanningService(db=db, config=config)
    first = await service.create_retest_task(
        ctx, user_id=user_id, knowledge_point_id=point, due_at=due
    )
    # Unrelated open tasks must stay invisible to the probe (and unfetched).
    async with db.session() as session:
        for index in range(200):
            session.add(
                Task(
                    id=uuid4(),
                    space_id=space_id,
                    user_id=user_id,
                    task_type="retest",
                    title=f"noise-{index}",
                    due_at=due,
                    status="pending",
                    payload={"knowledge_point_id": str(uuid4())},
                )
            )

    with _SqlCounter(db) as counter:
        second = await service.create_retest_task(
            ctx, user_id=user_id, knowledge_point_id=point, due_at=due
        )
    assert second.task_id == first.task_id
    assert len(counter.statements) == 1

    # Another due date is a distinct task (same as before).
    other = await service.create_retest_task(
        ctx,
        user_id=user_id,
        knowledge_point_id=point,
        due_at=due + timedelta(days=1),
    )
    assert other.task_id != first.task_id

    # The E3-degraded task is upgraded in place (select + update, no duplicate).
    variant = uuid4()
    with _SqlCounter(db) as counter:
        upgraded = await service.create_retest_task(
            ctx,
            user_id=user_id,
            knowledge_point_id=point,
            due_at=due,
            question_id=variant,
            variant_type="numeric",
        )
    assert upgraded.task_id == first.task_id
    assert upgraded.payload["question_id"] == str(variant)
    assert upgraded.payload["variant_type"] == "numeric"
    assert upgraded.payload["retest_degraded"] is False
    assert len(counter.statements) == 2
    async with db.session() as session:
        open_for_point = list(
            await session.scalars(
                select(Task).where(
                    Task.task_type == "retest",
                    Task.status.in_(("pending", "in_progress", "postponed")),
                    Task.payload["knowledge_point_id"].as_string() == str(point),
                )
            )
        )
    assert len(open_for_point) == 2  # the two distinct due dates


@pytest.mark.asyncio
async def test_create_retest_task_without_open_task_creates_one(
    db: Any, config: ConfigRegistry, ctx: RequestContext
) -> None:
    service = PlanningService(db=db, config=config)
    point = uuid4()
    with _SqlCounter(db) as counter:
        created = await service.create_retest_task(
            ctx, user_id=ctx.user_id, knowledge_point_id=point
        )
    assert created.task_type == "retest"
    assert created.payload["knowledge_point_id"] == str(point)
    assert created.payload["retest_degraded"] is True
    assert len(counter.statements) == 2  # probe + insert
