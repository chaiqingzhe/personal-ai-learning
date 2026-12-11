"""A5 验收：pyBKT 影子预测 + FSRS 只读建议 + 版本锁 + pgvector 环境守卫。

覆盖任务单要求：
* 影子预测不改 mastery / next_review_at / sched_step / task.due_at；
* 结果只采后续独立作答，排除自评（E6 主观）、看解析、E2/E3 提示事件；
* FSRS 建议只写 payload/响应，``due_at`` 不变；
* 模型/维度版本锁，且三档门槛与 ``evaluation.contracts`` 不漂移；
* pgvector 真 PG 测试由 ``PG_TEST_URL`` 守卫（无环境时 skip 并给原因）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.evidence import (
    AttemptEventIn,
    EvidenceType,
    HintLevel,
    WeightSource,
)
from app.kernel.db.database import Database
from app.kernel.events import EventBus
from app.modules.attempts import models
from app.modules.attempts.shadow import (
    ENGINE_FALLBACK,
    ENGINE_PYBKT,
    PYBKT_PINNED_VERSION,
    PYBKT_VERSION_RANGE,
    ResolvedPrediction,
    SHADOW_COLD_START_SPLITS,
    SHADOW_ECE_ABS_LIMIT,
    SHADOW_ECE_RELATIVE_IMPROVEMENT,
    SHADOW_FALLBACK_MODEL_VERSION,
    SHADOW_MIN_SWITCH_SAMPLE,
    SHADOW_MODEL_VERSION,
    SHADOW_MODEL_NAME,
    ShadowPredictionService,
    bkt_forward_probability,
    build_shadow_report,
    current_engine,
    laplace_baseline,
    model_version_for,
    pybkt_available,
)
from app.modules.attempts.shadow_models import ShadowPrediction
from app.modules.attempts.service import SqlEvidenceEventStore
from app.modules.attempts.timeutil import as_utc
from app.modules.evaluation import contracts as eval_contracts
from app.modules.planning.models import Task
from app.modules.planning.review_suggestion import (
    FSRS_SHADOW_MODEL_VERSION,
    SOURCE_FIXED_FALLBACK,
    SOURCE_OFFLINE_PARAMS,
    suggest_review_interval,
    with_review_suggestion,
)
from app.modules.questions.contracts import QuestionInfo

NOW = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)


# --------------------------------------------------------------------- helpers
def context(space_id: UUID, user_id: UUID) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=space_id,
        role="student",
        request_id="req-shadow",
        trace_id="trace-shadow",
    )


async def seed_state(
    database: Database,
    *,
    user_id: UUID,
    knowledge_point_id: UUID,
    next_review_at: datetime,
) -> None:
    row = models.UserKnowledgeState(
        user_id=user_id,
        knowledge_point_id=knowledge_point_id,
        evid_a=2.0,
        evid_b=1.0,
        as_of=NOW - timedelta(days=1),
        independent_sample_count=3,
        mastery_level="basic",
        prior_source="uniform",
        provisional=False,
        sched_step=2,
        next_review_at=next_review_at,
        scheduler_algorithm="fixed_interval",
        scheduler_version="v1",
        estimator_version="beta-v1",
    )
    async with database.session() as session:
        session.add(row)
        await session.flush()


async def seed_task(
    database: Database,
    *,
    space_id: UUID,
    user_id: UUID,
    due_at: datetime,
) -> UUID:
    task = Task(
        space_id=space_id,
        user_id=user_id,
        task_type="review",
        title="复习",
        due_at=due_at,
        payload={},
        scheduler_algorithm="fixed_interval",
        scheduler_version="v1",
    )
    async with database.session() as session:
        session.add(task)
        await session.flush()
        task_id = task.id
    return task_id


def make_attempt(
    *,
    space_id: UUID,
    user_id: UUID,
    knowledge_point_id: UUID,
    at: datetime,
    correct: bool = True,
    evidence_type: str = "E1",
    hint_level: str = "L0",
    viewed_solution: bool = False,
    question_id: UUID | None = None,
) -> models.AttemptEvent:
    return models.AttemptEvent(
        space_id=space_id,
        user_id=user_id,
        question_id=question_id or uuid4(),
        question_version=1,
        evidence_type=evidence_type,
        hint_level_used=hint_level,
        viewed_solution_before_answer=viewed_solution,
        is_correct=correct,
        evidence_weight=1.0,
        weight_source="v1_prior",
        client_attempt_id=uuid4(),
        knowledge_point_id=knowledge_point_id,
        knowledge_point_ids=[str(knowledge_point_id)],
        created_at=at,
    )


@pytest_asyncio.fixture
async def database() -> Database:
    db = Database("sqlite+aiosqlite:///:memory:")
    await db.create_all()
    try:
        yield db
    finally:
        await db.dispose()


# ------------------------------------------------- 1. 旁路只读：不改状态/期限
async def test_shadow_prediction_does_not_touch_mastery_or_due_at(
    database: Database,
) -> None:
    space_id, user_id, knowledge_point_id = uuid4(), uuid4(), uuid4()
    question_id = uuid4()
    next_review_at = NOW + timedelta(days=5)
    due_at = NOW + timedelta(days=3)
    await seed_state(
        database,
        user_id=user_id,
        knowledge_point_id=knowledge_point_id,
        next_review_at=next_review_at,
    )
    task_id = await seed_task(
        database, space_id=space_id, user_id=user_id, due_at=due_at
    )
    async with database.session() as session:
        session.add_all(
            [
                make_attempt(
                    space_id=space_id,
                    user_id=user_id,
                    knowledge_point_id=knowledge_point_id,
                    at=NOW - timedelta(hours=2),
                    correct=True,
                    question_id=question_id,
                ),
                make_attempt(
                    space_id=space_id,
                    user_id=user_id,
                    knowledge_point_id=knowledge_point_id,
                    at=NOW - timedelta(hours=1),
                    correct=False,
                    question_id=question_id,
                ),
            ]
        )
        await session.flush()

    service = ShadowPredictionService(database)
    prediction = await service.record_prediction(
        context(space_id, user_id),
        user_id=user_id,
        knowledge_point_id=knowledge_point_id,
        question_id=question_id,
        now=NOW,
    )

    assert prediction.model_name == SHADOW_MODEL_NAME
    # CI 默认不安装可选依赖 pybkt，此时影子预测走降级公式，版本串是 fallback。
    expected_version = (
        SHADOW_MODEL_VERSION if pybkt_available() else SHADOW_FALLBACK_MODEL_VERSION
    )
    assert prediction.model_version == expected_version
    assert as_utc(prediction.predicted_at) == NOW
    assert 0.0 <= prediction.predicted_prob <= 1.0
    assert prediction.engine in {ENGINE_PYBKT, ENGINE_FALLBACK}
    assert prediction.model_version == model_version_for(prediction.engine)
    assert prediction.user_seq_index == 3
    assert prediction.item_count == 2
    assert prediction.outcome_attempt_id is None

    async with database.session() as session:
        state = await session.get(
            models.UserKnowledgeState, (user_id, knowledge_point_id)
        )
        task = await session.get(Task, task_id)
        count = (
            await session.execute(
                select(func.count()).select_from(ShadowPrediction)
            )
        ).scalar_one()

    assert state is not None
    assert state.evid_a == pytest.approx(2.0)
    assert state.evid_b == pytest.approx(1.0)
    assert state.mastery_level == "basic"
    assert state.sched_step == 2
    assert as_utc(state.next_review_at) == next_review_at
    assert task is not None
    assert as_utc(task.due_at) == due_at
    assert task.payload == {}
    assert count == 1


# ------------------------------------------- 2. 只采后续独立作答（排除自评等）
async def test_outcome_collection_excludes_self_report_and_viewed_solution(
    database: Database,
) -> None:
    space_id, user_id, knowledge_point_id = uuid4(), uuid4(), uuid4()
    service = ShadowPredictionService(database)
    prediction = await service.record_prediction(
        context(space_id, user_id),
        user_id=user_id,
        knowledge_point_id=knowledge_point_id,
        now=NOW,
    )

    eligible = make_attempt(
        space_id=space_id,
        user_id=user_id,
        knowledge_point_id=knowledge_point_id,
        at=NOW + timedelta(hours=5),
        correct=False,
        evidence_type="E1",
    )
    ineligible = [
        # 看解析后作答
        make_attempt(
            space_id=space_id,
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            at=NOW + timedelta(hours=1),
            correct=True,
            evidence_type="E1",
            viewed_solution=True,
        ),
        # 提示后作答 / 讲解后作答
        make_attempt(
            space_id=space_id,
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            at=NOW + timedelta(hours=2),
            correct=True,
            evidence_type="E2",
            hint_level="L1",
        ),
        make_attempt(
            space_id=space_id,
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            at=NOW + timedelta(hours=3),
            correct=True,
            evidence_type="E3",
            hint_level="L2",
        ),
        # 自评（E6 主观）
        make_attempt(
            space_id=space_id,
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            at=NOW + timedelta(hours=4),
            correct=True,
            evidence_type="E6",
        ),
        eligible,
    ]
    async with database.session() as session:
        session.add_all(ineligible)
        await session.flush()

    resolved = await service.resolve_outcomes(now=NOW + timedelta(hours=6))
    assert resolved == 1

    async with database.session() as session:
        row = await session.get(ShadowPrediction, prediction.id)
    assert row is not None
    assert row.outcome_attempt_id == eligible.attempt_id
    assert row.outcome_evidence_type == "E1"
    assert row.outcome_correct is False
    assert as_utc(row.resolved_at) == NOW + timedelta(hours=5)

    # 只有自评事件的考点：不得回填任何“结果”
    other_kp = uuid4()
    self_report_only = await service.record_prediction(
        context(space_id, user_id),
        user_id=user_id,
        knowledge_point_id=other_kp,
        now=NOW,
    )
    async with database.session() as session:
        session.add(
            make_attempt(
                space_id=space_id,
                user_id=user_id,
                knowledge_point_id=other_kp,
                at=NOW + timedelta(hours=1),
                correct=True,
                evidence_type="E6",
            )
        )
        await session.flush()
    await service.resolve_outcomes(now=NOW + timedelta(hours=2))
    async with database.session() as session:
        unresolved = await session.get(ShadowPrediction, self_report_only.id)
    assert unresolved is not None
    assert unresolved.outcome_attempt_id is None


# ------------------------------------------------- 3. FSRS 建议只读、不改 due_at
async def test_fsrs_suggestion_never_writes_due_at(database: Database) -> None:
    space_id, user_id = uuid4(), uuid4()
    due_at = NOW + timedelta(days=2)
    task_id = await seed_task(
        database, space_id=space_id, user_id=user_id, due_at=due_at
    )

    offline = suggest_review_interval(now=NOW, interval_days=8)
    assert offline.source == SOURCE_OFFLINE_PARAMS
    assert offline.model_version == FSRS_SHADOW_MODEL_VERSION
    assert offline.interval_days == 8

    payload = with_review_suggestion({"origin": "review"}, offline)
    assert "due_at" not in payload
    assert payload["origin"] == "review"
    assert payload["review_suggestion"]["interval_days"] == 8
    assert payload["review_suggestion"]["algorithm"] == "fsrs_shadow"

    async with database.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        due_before = as_utc(task.due_at)
        task.payload = payload
        await session.flush()

    async with database.session() as session:
        task = await session.get(Task, task_id)
    assert task is not None
    assert as_utc(task.due_at) == due_before == due_at
    assert task.payload["review_suggestion"]["interval_days"] == 8

    fallback = suggest_review_interval(now=NOW, step=1)
    assert fallback.source == SOURCE_FIXED_FALLBACK
    assert fallback.interval_days == 3  # DEFAULT_INTERVALS_DAYS[1]


# --------------------------------------------------------- 4. 版本锁 / 模型口径
def test_version_lock_and_thresholds_match_project_book() -> None:
    assert PYBKT_VERSION_RANGE == ">=1.5,<2"
    assert f"pybkt=={PYBKT_PINNED_VERSION}" in SHADOW_MODEL_VERSION
    assert SHADOW_MODEL_VERSION.startswith(SHADOW_MODEL_NAME)
    assert "fallback" in SHADOW_FALLBACK_MODEL_VERSION
    assert model_version_for(ENGINE_PYBKT) == SHADOW_MODEL_VERSION
    assert model_version_for(ENGINE_FALLBACK) == SHADOW_FALLBACK_MODEL_VERSION
    assert FSRS_SHADOW_MODEL_VERSION == "fsrs-4.5-shadow-v1"

    # 影子模块不能 import evaluation（边界规则），数值由测试守卫不漂移。
    assert SHADOW_ECE_ABS_LIMIT == eval_contracts.ECE_ABS_LIMIT
    assert SHADOW_ECE_RELATIVE_IMPROVEMENT == eval_contracts.ECE_RELATIVE_IMPROVEMENT
    assert SHADOW_MIN_SWITCH_SAMPLE == eval_contracts.MIN_SWITCH_SAMPLE


def test_engine_follows_pybkt_availability_with_fallback_formula() -> None:
    """pyBKT 可用时 engine/model_version 指向锁定版本；降级公式始终可算。"""

    if pybkt_available():
        assert current_engine() == ENGINE_PYBKT
    else:  # pragma: no cover - 本机已安装 1.5.0
        assert current_engine() == ENGINE_FALLBACK
    fallback_probability = bkt_forward_probability([True, False], use_pybkt=False)
    assert 0.0 <= fallback_probability <= 1.0


def test_bkt_model_rule_is_per_knowledge_point_and_deterministic() -> None:
    history = [True, True, False]
    assert bkt_forward_probability(history) == bkt_forward_probability(history)
    assert bkt_forward_probability([True]) > bkt_forward_probability([False])
    assert bkt_forward_probability([]) == pytest.approx(0.445)
    assert laplace_baseline([]) == pytest.approx(0.5)
    assert laplace_baseline([True, False]) == pytest.approx(2 / 4)


# --------------------------------------------- 5. 三档基线与门槛（不足样本只报告）
def test_shadow_report_reports_three_cold_start_splits() -> None:
    tiny = build_shadow_report(
        [ResolvedPrediction(predicted_prob=0.7, baseline_prob=0.5, correct=True)]
    )
    assert tiny.decision == "insufficient_sample"
    assert tiny.thresholds["ece_abs_limit"] == SHADOW_ECE_ABS_LIMIT
    assert "样本不足" in tiny.reasons[0]

    rows = [
        ResolvedPrediction(
            predicted_prob=0.8 if index % 2 == 0 else 0.2,
            baseline_prob=0.6 if index % 2 == 0 else 0.4,
            correct=index % 2 == 0,
            user_seq_index=2,
            item_count=3,
        )
        for index in range(SHADOW_MIN_SWITCH_SAMPLE)
    ]
    report = build_shadow_report(rows)
    assert set(report.splits) == {"all", *SHADOW_COLD_START_SPLITS}
    for split in SHADOW_COLD_START_SPLITS:
        assert report.splits[split].sample_count == SHADOW_MIN_SWITCH_SAMPLE
    assert report.decision in {"eligible", "blocked"}
    assert report.splits["all"].candidate_auc is not None


# ---------------------------------------------------------------------------
# 6. 作答写入路径自动接线（EvidenceEventStore.record）
# ---------------------------------------------------------------------------
class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


class _Identity:
    def __init__(self, space_id: UUID) -> None:
        self.space_id = space_id

    async def ensure_member(self, ctx, space_id=None, *, roles=()):
        return SimpleNamespace(
            space_id=space_id or self.space_id, user_id=ctx.user_id, role="student"
        )

    async def get_space(self, ctx, space_id):
        return SimpleNamespace(space_id=space_id, stage_tag="stage-a", name="s")


class _Questions:
    def __init__(self, info: QuestionInfo) -> None:
        self.info = info

    async def get_question_for_attempt(self, ctx, question_id: UUID) -> QuestionInfo:
        return self.info


def make_question(space_id: UUID, knowledge_point_id: UUID) -> QuestionInfo:
    return QuestionInfo(
        question_id=uuid4(),
        version=1,
        stage_tag="stage-a",
        scope="space",
        space_id=space_id,
        owner_user_id=None,
        quality_grade="A",
        question_type="choice",
        difficulty=0.5,
        knowledge_point_ids=(knowledge_point_id,),
        stem="1 + 1 = ?",
        answer={"value": 2},
        solution_steps=[],
    )


def make_event_in(
    space_id: UUID,
    user_id: UUID,
    question: QuestionInfo,
    *,
    evidence_type: EvidenceType = EvidenceType.E1,
    hint_level: HintLevel = HintLevel.L0,
    is_correct: bool = True,
    viewed_solution: bool = False,
) -> AttemptEventIn:
    return AttemptEventIn(
        space_id=space_id,
        user_id=user_id,
        question_id=question.question_id,
        question_version=question.version,
        evidence_type=evidence_type,
        hint_level_used=hint_level,
        client_attempt_id=uuid4(),
        is_correct=is_correct,
        viewed_solution_before_answer=viewed_solution,
        weight_source=WeightSource.V1_PRIOR,
    )


def build_attempt_store(
    database: Database,
    clock: _Clock,
    space_id: UUID,
    question: QuestionInfo,
) -> SqlEvidenceEventStore:
    from app.modules.attempts.estimator import BetaCognitiveStateEstimator

    return SqlEvidenceEventStore(
        database,
        config=ConfigRegistry(),
        events=EventBus(),
        estimator=BetaCognitiveStateEstimator(),
        identity=_Identity(space_id),
        questions=_Questions(question),
        clock=clock,
    )


async def shadow_rows(database: Database) -> list[ShadowPrediction]:
    async with database.session() as session:
        return list(
            (
                await session.execute(
                    select(ShadowPrediction).order_by(
                        ShadowPrediction.predicted_at.asc()
                    )
                )
            )
            .scalars()
            .all()
        )


async def test_independent_attempt_auto_creates_and_resolves_shadow(
    database: Database,
) -> None:
    space_id, user_id, knowledge_point_id = uuid4(), uuid4(), uuid4()
    clock = _Clock(NOW)
    question = make_question(space_id, knowledge_point_id)
    store = build_attempt_store(database, clock, space_id, question)
    ctx = context(space_id, user_id)

    first = await store.record(
        ctx,
        make_event_in(space_id, user_id, question, is_correct=True),
    )
    rows = await shadow_rows(database)
    assert len(rows) == 1
    first_prediction = rows[0]
    assert first_prediction.user_seq_index == 1
    assert first_prediction.outcome_attempt_id is None
    assert as_utc(first_prediction.predicted_at) == NOW
    assert first_prediction.model_version == model_version_for(
        first_prediction.engine
    )
    assert first_prediction.baseline_name == "laplace_rate"

    clock.advance(hours=1)
    second = await store.record(
        ctx,
        make_event_in(space_id, user_id, question, is_correct=False),
    )
    rows = await shadow_rows(database)
    assert len(rows) == 2
    assert rows[0].outcome_attempt_id == second.attempt_id
    assert rows[0].outcome_correct is False
    assert rows[0].outcome_evidence_type == "E1"
    assert rows[1].outcome_attempt_id is None
    assert rows[1].user_seq_index == 2
    assert first.attempt_id != second.attempt_id


async def test_non_independent_attempt_never_generates_or_resolves_shadow(
    database: Database,
) -> None:
    space_id, user_id, knowledge_point_id = uuid4(), uuid4(), uuid4()
    clock = _Clock(NOW)
    question = make_question(space_id, knowledge_point_id)
    store = build_attempt_store(database, clock, space_id, question)
    ctx = context(space_id, user_id)

    await store.record(ctx, make_event_in(space_id, user_id, question))
    assert len(await shadow_rows(database)) == 1

    clock.advance(hours=1)
    # 看解析（E3 + viewed_solution）与提示后作答（E2/L1）都不算独立证据。
    await store.record(
        ctx,
        make_event_in(
            space_id,
            user_id,
            question,
            evidence_type=EvidenceType.E3,
            viewed_solution=True,
            is_correct=True,
        ),
    )
    clock.advance(hours=1)
    await store.record(
        ctx,
        make_event_in(
            space_id,
            user_id,
            question,
            evidence_type=EvidenceType.E2,
            hint_level=HintLevel.L1,
            is_correct=True,
        ),
    )

    rows = await shadow_rows(database)
    assert len(rows) == 1
    assert rows[0].outcome_attempt_id is None


async def test_main_attempt_succeeds_and_due_at_is_untouched(
    database: Database,
) -> None:
    space_id, user_id, knowledge_point_id = uuid4(), uuid4(), uuid4()
    clock = _Clock(NOW)
    question = make_question(space_id, knowledge_point_id)
    store = build_attempt_store(database, clock, space_id, question)
    due_at = NOW + timedelta(days=2)
    task_id = await seed_task(
        database, space_id=space_id, user_id=user_id, due_at=due_at
    )

    out = await store.record(
        context(space_id, user_id),
        make_event_in(space_id, user_id, question, is_correct=True),
    )
    assert out.attempt_id

    async with database.session() as session:
        state = await session.get(
            models.UserKnowledgeState, (user_id, knowledge_point_id)
        )
        task = await session.get(Task, task_id)
    assert state is not None
    assert state.independent_sample_count == 1
    assert state.mastery_level
    assert state.next_review_at is None  # 影子不写排程字段
    assert task is not None
    assert as_utc(task.due_at) == due_at
    assert len(await shadow_rows(database)) == 1


async def test_shadow_failure_is_isolated_from_main_attempt(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    space_id, user_id, knowledge_point_id = uuid4(), uuid4(), uuid4()
    clock = _Clock(NOW)
    question = make_question(space_id, knowledge_point_id)
    store = build_attempt_store(database, clock, space_id, question)

    async def boom(self, *args, **kwargs):  # noqa: ANN001 - 模拟影子旁路崩溃
        raise RuntimeError("shadow down")

    monkeypatch.setattr(ShadowPredictionService, "observe_from_samples", boom)
    out = await store.record(
        context(space_id, user_id),
        make_event_in(space_id, user_id, question, is_correct=True),
    )
    assert out.attempt_id
    async with database.session() as session:
        state = await session.get(
            models.UserKnowledgeState, (user_id, knowledge_point_id)
        )
    assert state is not None
    assert state.independent_sample_count == 1
    assert await shadow_rows(database) == []
