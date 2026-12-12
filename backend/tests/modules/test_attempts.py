"""``attempts`` 模块测试（纯逻辑优先，集成部分自带 SQLite + 假依赖）。

覆盖：

* 六档权重 / L2–L4→E3 / viewed_solution / E6 主客观 / degraded / calibrated；
* Beta 增量、懒衰减、先验不衰减、E2/E3/E6 不进后验、区间与不确定性；
* 五级映射每个分支 + 失败缓冲 + 单调性 + 配置项；
* 幂等、跨 space 拒答、版本冲突、并发同考点不丢更新、更正的作废重放；
* 账号级状态表（无 space_id）、事件表约束与索引；
* REST handler 的薄层直调（不依赖 identity/questions 的真实实现）。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from app.kernel.config.registry import ConfigRegistry
from app.kernel.config.settings import Settings
from app.kernel.context import ModuleContext, ServiceRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.estimator import MasteryLevel
from app.kernel.contracts.evidence import (
    AttemptEventIn,
    AttemptEventOut,
    EvidenceEventStore,
    EvidenceType,
    HintLevel,
    WeightSource,
)
from app.kernel.db.database import Database
from app.kernel.errors import Conflict, Forbidden, NotFound, ValidationFailed
from app.kernel.events import EventBus, Events
from app.modules.attempts import models
from app.modules.attempts.api import (
    _parse_uuid_list,
    get_knowledge_state,
    get_weights,
    list_attempts,
    list_capability_states,
    list_knowledge_states,
    record_attempt,
    recompute_knowledge_state,
    router as attempts_router,
)
from app.modules.attempts.contracts import KnowledgeStateService
from app.modules.attempts.estimator import (
    BetaCognitiveStateEstimator,
    BetaState,
    EvidenceSample,
    MappingConfig,
    UNIFORM_PRIOR,
    apply_sample,
    beta_interval,
    beta_ppf,
    decay_factor,
    decayed_evidence,
    map_mastery_level,
    mastery_probability,
    posterior,
    prior_from_estimate,
    replay,
    uncertainty,
)
from app.modules.attempts.evidence import (
    base_weight,
    coerce_event,
    is_objective_evidence,
    resolve_weights,
    round_weight,
    validate_event,
)
from app.modules.attempts.schemas import AttemptCreate
from app.modules.attempts.service import (
    DEFAULT_SAMPLE_WINDOW_DAYS,
    MAX_SAMPLE_LIMIT,
    RETEST_DEGRADED_MARKER,
    SqlEvidenceEventStore,
    SqlKnowledgeStateService,
    StateRepository,
    apply_retest_degradation,
    is_admin_context,
    is_degraded_retest,
)
from app.modules.questions.contracts import QuestionInfo

UTC = timezone.utc
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# 工具与假依赖（不 import identity/questions 的实现）
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


class FakeIdentity:
    """只实现 ``ensure_member`` / ``get_space`` 的结构化假服务。"""

    def __init__(self, members: set[UUID] | None = None) -> None:
        self.members = members if members is not None else set()

    async def ensure_member(self, ctx, space_id=None, *, roles=()):
        target = space_id or ctx.space_id
        if target is None or target not in self.members:
            raise Forbidden("not_a_member", "不是该 space 的有效成员")
        return SimpleNamespace(space_id=target, user_id=ctx.user_id, role="student")

    async def get_space(self, ctx, space_id):
        if space_id not in self.members:
            raise Forbidden("not_a_member", "不是该 space 的有效成员")
        return SimpleNamespace(space_id=space_id, stage_tag="stage", name="s")


class FakeQuestions:
    def __init__(self, infos: list[QuestionInfo]) -> None:
        self.infos = {info.question_id: info for info in infos}

    async def get_question_for_attempt(self, ctx, question_id: UUID) -> QuestionInfo:
        info = self.infos.get(question_id)
        if info is None:
            raise NotFound("question_not_found", "题目不存在")
        if info.space_id is not None and info.space_id != ctx.space_id:
            raise Forbidden("question_out_of_scope", "题目不在当前 space")
        return info


@dataclass(frozen=True)
class Ids:
    space: UUID
    user: UUID
    other_user: UUID
    kp1: UUID
    kp2: UUID


def make_question(
    space_id: UUID | None,
    knowledge_point_ids: tuple[UUID, ...],
    *,
    version: int = 1,
) -> QuestionInfo:
    return QuestionInfo(
        question_id=uuid4(),
        version=version,
        stage_tag="stage-a",
        scope="space",
        space_id=space_id,
        owner_user_id=None,
        quality_grade="A",
        question_type="choice",
        difficulty=0.5,
        knowledge_point_ids=knowledge_point_ids,
        stem="1 + 1 = ?",
        answer={"value": 2},
        solution_steps=[],
    )


def make_event(
    ids: Ids,
    question: QuestionInfo,
    *,
    evidence_type: EvidenceType = EvidenceType.E1,
    hint_level: HintLevel = HintLevel.L0,
    is_correct: bool = True,
    client_attempt_id: UUID | None = None,
    user_id: UUID | None = None,
    space_id: UUID | None = None,
    question_version: int | None = None,
    viewed_solution: bool = False,
    weight_source: WeightSource = WeightSource.V1_PRIOR,
    step_records: dict | None = None,
    **kwargs,
) -> AttemptEventIn:
    return AttemptEventIn(
        space_id=space_id or ids.space,
        user_id=user_id or ids.user,
        question_id=question.question_id,
        question_version=(
            question.version if question_version is None else question_version
        ),
        evidence_type=evidence_type,
        hint_level_used=hint_level,
        client_attempt_id=client_attempt_id or uuid4(),
        is_correct=is_correct,
        viewed_solution_before_answer=viewed_solution,
        weight_source=weight_source,
        step_records=step_records,
        **kwargs,
    )


def request_context(
    ids: Ids,
    *,
    user_id: UUID | None = None,
    role: str = "student",
) -> RequestContext:
    return RequestContext(
        user_id=user_id if user_id is not None else ids.user,
        space_id=ids.space,
        role=role,
        request_id="req-1",
        trace_id="trace-1",
    )


def sample(
    evidence_type: EvidenceType,
    is_correct: bool,
    weight: float,
    at: datetime = NOW,
    *,
    objective: bool = False,
) -> EvidenceSample:
    return EvidenceSample(
        evidence_type=evidence_type,
        is_correct=is_correct,
        evidence_weight=weight,
        occurred_at=at,
        objective=objective,
    )


@pytest.fixture
def ids() -> Ids:
    return Ids(
        space=uuid4(),
        user=uuid4(),
        other_user=uuid4(),
        kp1=uuid4(),
        kp2=uuid4(),
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def question(ids: Ids) -> QuestionInfo:
    return make_question(ids.space, (ids.kp1,))


@pytest_asyncio.fixture
async def database() -> Database:
    # 进程内 SQLite（StaticPool 单连接）足够验证事务/幂等/串行锁；
    # 生产 PostgreSQL 的 advisory lock 分支由 dialect 判断，SQLite 下不执行。
    db = Database("sqlite+aiosqlite:///:memory:")
    await db.create_all()
    try:
        yield db
    finally:
        await db.dispose()


@dataclass
class Rig:
    store: SqlEvidenceEventStore
    bus: EventBus
    estimator: BetaCognitiveStateEstimator
    identity: FakeIdentity
    questions: FakeQuestions
    config: ConfigRegistry


def build_rig(
    database: Database,
    clock: FakeClock,
    ids: Ids,
    *,
    questions: list[QuestionInfo] | None = None,
    members: set[UUID] | None = None,
    bus: EventBus | None = None,
) -> Rig:
    identity = FakeIdentity(
        set(members) if members is not None else {ids.space}
    )
    question_service = FakeQuestions(
        questions if questions is not None else [make_question(ids.space, (ids.kp1,))]
    )
    config = ConfigRegistry()
    event_bus = bus or EventBus()
    estimator = BetaCognitiveStateEstimator()
    store = SqlEvidenceEventStore(
        database,
        config=config,
        events=event_bus,
        estimator=estimator,
        identity=identity,
        questions=question_service,
        clock=clock,
    )
    return Rig(
        store=store,
        bus=event_bus,
        estimator=estimator,
        identity=identity,
        questions=question_service,
        config=config,
    )


async def load_row(database: Database, user_id: UUID, kp_id: UUID):
    async with database.session() as session:
        return await session.get(models.UserKnowledgeState, (user_id, kp_id))


def row_probability(row, now: datetime = NOW) -> float:
    return mastery_probability(StateRepository.beta_state_from_row(row), now)


def row_uncertainty(row, now: datetime = NOW) -> float:
    return uncertainty(StateRepository.beta_state_from_row(row), now)


# ---------------------------------------------------------------------------
# 1. 六档权重与硬规则（纯函数）
# ---------------------------------------------------------------------------


def test_weight_table_matches_project_book(ids: Ids, question: QuestionInfo) -> None:
    expected = {
        EvidenceType.E1: 1.00,
        EvidenceType.E5: 0.95,
        EvidenceType.E4: 0.90,
        EvidenceType.E2: 0.40,
        EvidenceType.E3: 0.20,
    }
    for evidence_type, weight in expected.items():
        event = make_event(ids, question, evidence_type=evidence_type)
        assert base_weight(event) == pytest.approx(weight)
        assert resolve_weights(event).evidence_weight == pytest.approx(weight)
    objective_e6 = make_event(
        ids, question, evidence_type=EvidenceType.E6, step_records={"objective": True}
    )
    subjective_e6 = make_event(ids, question, evidence_type=EvidenceType.E6)
    assert resolve_weights(objective_e6).evidence_weight == pytest.approx(0.85)
    assert resolve_weights(subjective_e6).evidence_weight == pytest.approx(0.60)


@pytest.mark.parametrize("hint", [HintLevel.L2, HintLevel.L3, HintLevel.L4])
def test_hint_level_forces_e3(ids: Ids, question: QuestionInfo, hint: HintLevel) -> None:
    event = make_event(ids, question, evidence_type=EvidenceType.E1, hint_level=hint)
    with pytest.raises(ValidationFailed) as excinfo:
        validate_event(coerce_event(event))
    assert excinfo.value.code == "hint_level_requires_e3"


def test_hint_level_l1_allows_e2(ids: Ids, question: QuestionInfo) -> None:
    event = make_event(
        ids, question, evidence_type=EvidenceType.E2, hint_level=HintLevel.L1
    )
    validate_event(coerce_event(event))
    assert resolve_weights(event).evidence_weight == pytest.approx(0.40)


@pytest.mark.parametrize(
    "evidence_type", [EvidenceType.E1, EvidenceType.E4, EvidenceType.E5]
)
def test_viewed_solution_forbids_independent_evidence(
    ids: Ids, question: QuestionInfo, evidence_type: EvidenceType
) -> None:
    event = make_event(
        ids, question, evidence_type=evidence_type, viewed_solution=True
    )
    with pytest.raises(ValidationFailed) as excinfo:
        validate_event(coerce_event(event))
    assert excinfo.value.code == "viewed_solution_requires_e3"


def test_viewed_solution_allows_e3(ids: Ids, question: QuestionInfo) -> None:
    event = make_event(
        ids,
        question,
        evidence_type=EvidenceType.E3,
        hint_level=HintLevel.L2,
        viewed_solution=True,
    )
    validate_event(coerce_event(event))
    assert resolve_weights(event).evidence_weight == pytest.approx(0.20)


def test_degraded_retest_weight_is_base_minus_010(
    ids: Ids, question: QuestionInfo
) -> None:
    e4 = make_event(
        ids, question, evidence_type=EvidenceType.E4, weight_source=WeightSource.DEGRADED
    )
    e5 = make_event(
        ids, question, evidence_type=EvidenceType.E5, weight_source=WeightSource.DEGRADED
    )
    assert resolve_weights(e4).evidence_weight == pytest.approx(0.80)
    assert resolve_weights(e5).evidence_weight == pytest.approx(0.85)
    assert resolve_weights(e4).weight_source is WeightSource.DEGRADED


def test_calibrated_source_is_rejected_in_v1(ids: Ids, question: QuestionInfo) -> None:
    event = make_event(
        ids,
        question,
        weight_source=WeightSource.CALIBRATED,
    )
    with pytest.raises(ValidationFailed) as excinfo:
        validate_event(coerce_event(event))
    assert excinfo.value.code == "calibrated_not_available"


def test_retest_requires_parent_attempt(ids: Ids, question: QuestionInfo) -> None:
    event = make_event(ids, question, is_retest=True)
    with pytest.raises(ValidationFailed) as excinfo:
        validate_event(coerce_event(event))
    assert excinfo.value.code == "retest_requires_parent"

    parent = uuid4()
    ok = make_event(ids, question, is_retest=True, parent_attempt_id=parent)
    validate_event(coerce_event(ok))


def test_e2_soft_evidence_is_signed(ids: Ids, question: QuestionInfo) -> None:
    correct = make_event(
        ids, question, evidence_type=EvidenceType.E2, hint_level=HintLevel.L1
    )
    wrong = make_event(
        ids,
        question,
        evidence_type=EvidenceType.E2,
        hint_level=HintLevel.L1,
        is_correct=False,
    )
    assert resolve_weights(correct).soft_evidence_weight == pytest.approx(0.40)
    assert resolve_weights(wrong).soft_evidence_weight == pytest.approx(-0.40)
    e1 = make_event(ids, question, evidence_type=EvidenceType.E1)
    assert resolve_weights(e1).soft_evidence_weight is None


def test_weights_keep_three_decimals(ids: Ids, question: QuestionInfo) -> None:
    assert round_weight(0.2004) == 0.2
    assert round_weight(0.1236) == 0.124
    degraded = make_event(
        ids, question, evidence_type=EvidenceType.E4, weight_source=WeightSource.DEGRADED
    )
    assert resolve_weights(degraded).evidence_weight == 0.8
    assert is_objective_evidence({"auto_graded": True}) is True
    assert is_objective_evidence({"auto_graded": False}) is False


def test_retest_degraded_marker_only_applies_to_retests(
    ids: Ids, question: QuestionInfo
) -> None:
    """``retest_degraded`` 标记 = planning 复测任务 payload 的无变式口径。"""

    parent = uuid4()
    retest = make_event(
        ids,
        question,
        evidence_type=EvidenceType.E4,
        is_retest=True,
        parent_attempt_id=parent,
        step_records={RETEST_DEGRADED_MARKER: True},
    )
    assert is_degraded_retest(retest) is True
    assert apply_retest_degradation(retest).weight_source is WeightSource.DEGRADED
    assert resolve_weights(apply_retest_degradation(retest)).evidence_weight == (
        pytest.approx(0.80)
    )

    # 非复测事件即使带标记也不降权（E4 仍是 v1_prior 0.90）。
    normal = make_event(
        ids,
        question,
        evidence_type=EvidenceType.E4,
        step_records={RETEST_DEGRADED_MARKER: True},
    )
    assert is_degraded_retest(normal) is False
    assert apply_retest_degradation(normal).weight_source is WeightSource.V1_PRIOR
    assert resolve_weights(apply_retest_degradation(normal)).evidence_weight == (
        pytest.approx(0.90)
    )

    # 有变式的复测（任务 payload retest_degraded=False）保持 v1_prior。
    with_variant = make_event(
        ids,
        question,
        evidence_type=EvidenceType.E5,
        is_retest=True,
        parent_attempt_id=parent,
        step_records={RETEST_DEGRADED_MARKER: False},
    )
    assert is_degraded_retest(with_variant) is False
    assert resolve_weights(apply_retest_degradation(with_variant)).evidence_weight == (
        pytest.approx(0.95)
    )


# ---------------------------------------------------------------------------
# 2. 先验 / Beta 增量 / 衰减 / 区间
# ---------------------------------------------------------------------------


def test_prior_caps_n0_and_falls_back_to_uniform() -> None:
    capped = prior_from_estimate(0.8, 50.0)
    assert capped.alpha == pytest.approx(8.0)  # m*n0, n0 封顶 10
    assert capped.beta == pytest.approx(2.0)
    assert prior_from_estimate(None, 5.0) == UNIFORM_PRIOR
    assert prior_from_estimate(0.9, 0.0) == UNIFORM_PRIOR


def test_beta_increment_matches_formula(ids: Ids) -> None:
    state = BetaState(evid_a=2.0, evid_b=1.0, as_of=NOW)
    after_correct = apply_sample(state, sample(EvidenceType.E1, True, 1.0))
    assert after_correct.evid_a == pytest.approx(3.0)
    assert after_correct.evid_b == pytest.approx(1.0)
    assert after_correct.independent_sample_count == 1

    after_wrong = apply_sample(state, sample(EvidenceType.E1, False, 1.0))
    assert after_wrong.evid_a == pytest.approx(2.0)
    assert after_wrong.evid_b == pytest.approx(2.0)

    # alpha = 1 + A, beta = 1 + B → p = 4 / 6
    assert mastery_probability(after_correct, NOW) == pytest.approx(4.0 / 6.0)


def test_decay_halves_evidence_after_one_half_life() -> None:
    state = BetaState(evid_a=4.0, evid_b=2.0, as_of=NOW, half_life_days=45.0)
    later = NOW + timedelta(days=45)
    evid_a, evid_b = decayed_evidence(state, later)
    assert evid_a == pytest.approx(2.0)
    assert evid_b == pytest.approx(1.0)
    assert decay_factor(45.0, 45.0) == pytest.approx(0.5)
    assert decay_factor(0.0, 45.0) == 1.0
    assert decay_factor(-3.0, 45.0) == 1.0


def test_prior_pseudo_counts_do_not_decay() -> None:
    state = BetaState(
        evid_a=4.0,
        evid_b=0.0,
        as_of=NOW,
        prior_alpha=6.0,
        prior_beta=4.0,
        half_life_days=45.0,
    )
    alpha, beta = posterior(state, NOW + timedelta(days=45))
    assert alpha == pytest.approx(6.0 + 2.0)
    assert beta == pytest.approx(4.0)


def test_only_e1_e4_e5_enter_posterior() -> None:
    for evidence_type in (EvidenceType.E2, EvidenceType.E3, EvidenceType.E6):
        state = apply_sample(
            BetaState(as_of=NOW),
            sample(evidence_type, True, 0.4, NOW, objective=True),
        )
        assert state.evid_a == pytest.approx(0.0)
        assert state.evid_b == pytest.approx(0.0)
        assert state.independent_sample_count == 0

    e2 = apply_sample(
        BetaState(as_of=NOW), sample(EvidenceType.E2, True, 0.4)
    )
    assert e2.has_e2_or_e3 is True
    e6 = apply_sample(
        BetaState(as_of=NOW), sample(EvidenceType.E6, True, 0.85, objective=True)
    )
    assert e6.last_objective_e6_pass_at == NOW


def test_beta_quantiles_match_closed_form() -> None:
    # Beta(1,2) 的 CDF = 1 - (1-x)^2
    assert beta_ppf(0.05, 1.0, 2.0) == pytest.approx(0.02532, abs=1e-4)
    assert beta_ppf(0.95, 1.0, 2.0) == pytest.approx(0.77639, abs=1e-4)
    low, high = beta_interval(1.0, 1.0)
    assert low == pytest.approx(0.05, abs=1e-6)
    assert high == pytest.approx(0.95, abs=1e-6)


def test_uncertainty_decreases_with_samples() -> None:
    widths = []
    state = BetaState(as_of=NOW)
    for _ in range(10):
        state = apply_sample(state, sample(EvidenceType.E1, True, 1.0))
        widths.append(uncertainty(state, NOW))
    assert widths[0] > widths[2] > widths[9]
    assert uncertainty(BetaState(), NOW) == pytest.approx(0.45, abs=1e-6)


def test_replay_sorts_events_and_decays_between_them() -> None:
    later = NOW + timedelta(days=45)
    samples = [
        sample(EvidenceType.E1, True, 1.0, later),
        sample(EvidenceType.E1, True, 1.0, NOW),
    ]
    state = replay(samples, half_life_days=45.0, now=later)
    # 先 NOW（A=1），再 later：A = 1 * 0.5 + 1 = 1.5；与增量口径一致
    assert state.evid_a == pytest.approx(1.5)
    assert state.independent_sample_count == 2
    assert state.as_of == later


# ---------------------------------------------------------------------------
# 3. 五级映射与失败缓冲
# ---------------------------------------------------------------------------


def test_mastery_mapping_transfer() -> None:
    level = map_mastery_level(
        0.90,
        0.75,
        n_ind=4,
        has_e4_pass=True,
        has_recent_e5_pass=True,
    )
    assert level is MasteryLevel.TRANSFER


def test_mastery_mapping_proficient() -> None:
    level = map_mastery_level(0.90, 0.75, n_ind=4, has_e4_pass=True)
    assert level is MasteryLevel.PROFICIENT


def test_mastery_mapping_basic() -> None:
    level = map_mastery_level(0.75, 0.55, n_ind=3)
    assert level is MasteryLevel.BASIC


def test_mastery_mapping_preliminary_by_probability_and_by_e2() -> None:
    assert (
        map_mastery_level(0.45, 0.20, n_ind=1) is MasteryLevel.PRELIMINARY
    )
    assert (
        map_mastery_level(0.20, 0.02, n_ind=0, has_e2_or_e3=True)
        is MasteryLevel.PRELIMINARY
    )


def test_mastery_mapping_unmastered() -> None:
    assert map_mastery_level(0.20, 0.02, n_ind=0) is MasteryLevel.UNMASTERED


def test_mastery_mapping_single_failure_demotes_one_level() -> None:
    level = map_mastery_level(
        0.90,
        0.75,
        n_ind=5,
        has_e4_pass=True,
        last_independent_result=False,
        prev_independent_result=True,
    )
    assert level is MasteryLevel.BASIC
    # 下限是初步理解，不会跌到未掌握
    assert (
        map_mastery_level(
            0.60,
            0.30,
            n_ind=1,
            last_independent_result=False,
            prev_independent_result=True,
        )
        is MasteryLevel.PRELIMINARY
    )


def test_mastery_mapping_double_failure_caps_at_preliminary() -> None:
    level = map_mastery_level(
        0.90,
        0.75,
        n_ind=5,
        has_e4_pass=True,
        last_independent_result=False,
        prev_independent_result=False,
    )
    assert level is MasteryLevel.PRELIMINARY


def test_mastery_mapping_double_failure_low_prob_falls_to_unmastered() -> None:
    level = map_mastery_level(
        0.30,
        0.10,
        n_ind=2,
        last_independent_result=False,
        prev_independent_result=False,
    )
    assert level is MasteryLevel.UNMASTERED


def test_mastery_mapping_is_monotone_in_probability() -> None:
    ranks = []
    for step in range(5, 96):
        prob = step / 100.0
        level = map_mastery_level(
            prob,
            prob - 0.05,
            n_ind=5,
            has_e4_pass=True,
        )
        ranks.append(
            (
                MasteryLevel.UNMASTERED,
                MasteryLevel.PRELIMINARY,
                MasteryLevel.BASIC,
                MasteryLevel.PROFICIENT,
                MasteryLevel.TRANSFER,
            ).index(level)
        )
    assert ranks == sorted(ranks)


def test_mastery_mapping_thresholds_come_from_config() -> None:
    strict = MappingConfig.from_section(
        {
            "proficient_min_independent": 6,
            "basic_min_prob": 0.95,
            "preliminary_min_prob": 0.60,
        }
    )
    default_level = map_mastery_level(0.75, 0.55, n_ind=5)
    strict_level = map_mastery_level(0.75, 0.55, n_ind=5, cfg=strict)
    assert default_level is MasteryLevel.BASIC
    assert strict_level is MasteryLevel.PRELIMINARY


def test_abc_mastery_mapping_two_arg_path() -> None:
    estimator = BetaCognitiveStateEstimator()
    assert estimator.mastery_mapping(0.20, 0.45) is MasteryLevel.UNMASTERED
    # 缺少 E4/E5 历史时，两参数兼容路径最高只能到 basic
    assert estimator.mastery_mapping(0.95, 0.03) is MasteryLevel.BASIC


# ---------------------------------------------------------------------------
# 4. 事件表 / 状态表结构
# ---------------------------------------------------------------------------


def test_knowledge_state_table_is_account_level() -> None:
    columns = {column.name for column in models.UserKnowledgeState.__table__.columns}
    assert "space_id" not in columns
    assert {"user_id", "knowledge_point_id"} <= columns
    assert {column.name for column in models.UserCapabilityState.__table__.columns} >= {
        "user_id",
        "capability_id",
        "estimate",
        "uncertainty",
        "sample_count",
        "estimator_version",
        "as_of",
        "schema_version",
    }
    primary_key = [
        column.name
        for column in models.UserKnowledgeState.__table__.primary_key.columns
    ]
    assert primary_key == ["user_id", "knowledge_point_id"]


def test_attempt_events_constraints_and_indexes() -> None:
    table = models.AttemptEvent.__table__
    columns = {column.name for column in table.columns}
    assert {
        "attempt_id",
        "space_id",
        "user_id",
        "question_id",
        "question_version",
        "stage_tag",
        "evidence_type",
        "hint_level_used",
        "viewed_solution_before_answer",
        "is_correct",
        "duration_ms",
        "step_records",
        "error_type",
        "evidence_weight",
        "weight_source",
        "soft_evidence_weight",
        "hint_detail",
        "parser_confidence",
        "external_task_id",
        "is_retest",
        "parent_attempt_id",
        "corrects_attempt_id",
        "client_attempt_id",
        "estimator_version",
        "created_at",
    } <= columns
    unique_names = {
        constraint.name
        for constraint in table.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }
    assert "uq_attempt_events_client_attempt" in unique_names
    index_names = {index.name for index in table.indexes}
    assert {
        "ix_attempt_events_space_user_question_created",
        "ix_attempt_events_user_question_created",
        "ix_attempt_events_user_knowledge_point",
    } <= index_names


def test_module_metadata_and_routes() -> None:
    from app.modules.attempts.module import module

    assert module.name == "attempts"
    # 4.4 第 0 层接线：attempts 依赖 diagnosis 的 PriorSignalService（依赖倒置，
    # diagnosis 不依赖 attempts，故 DAG 无环）。
    assert module.depends_on == ("identity", "questions", "diagnosis")
    paths = {route.path for route in attempts_router.routes}
    assert {
        "",
        "/{attempt_id}/correct",
        "/states/knowledge",
        "/states/knowledge/{knowledge_point_id}",
        "/states/capability",
        "/weights",
    } <= paths


# ---------------------------------------------------------------------------
# 5. Store 集成（SQLite + 假 identity/questions）
# ---------------------------------------------------------------------------


async def test_record_persists_event_and_updates_state(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    out = await rig.store.record(request_context(ids), make_event(ids, question))

    assert out.evidence_weight == pytest.approx(1.0)
    assert out.weight_source is WeightSource.V1_PRIOR
    assert out.metadata["from_cache"] is False
    assert out.metadata["knowledge_point_ids"] == [str(ids.kp1)]

    row = await load_row(database, ids.user, ids.kp1)
    assert row is not None
    assert row.independent_sample_count == 1
    assert row.evid_a == pytest.approx(1.0)
    assert row.mastery_level == MasteryLevel.PRELIMINARY.value
    assert row.provisional is True
    assert row_probability(row) > 0.5


async def test_idempotent_client_attempt_id_returns_existing_event(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    client_id = uuid4()
    first = await rig.store.record(
        request_context(ids), make_event(ids, question, client_attempt_id=client_id)
    )
    clock.advance(minutes=5)
    second = await rig.store.record(
        request_context(ids),
        make_event(ids, question, client_attempt_id=client_id, is_correct=False),
    )
    assert second.attempt_id == first.attempt_id
    assert second.metadata["from_cache"] is True
    assert second.is_correct is True  # 返回已存在事件，不覆盖

    row = await load_row(database, ids.user, ids.kp1)
    assert row.independent_sample_count == 1


async def test_cross_space_question_is_rejected(
    database: Database, clock: FakeClock, ids: Ids
) -> None:
    foreign = make_question(uuid4(), (ids.kp1,))
    rig = build_rig(database, clock, ids, questions=[foreign])
    with pytest.raises(Forbidden):
        await rig.store.record(request_context(ids), make_event(ids, foreign))


async def test_space_mismatch_is_rejected(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    event = make_event(ids, question, space_id=uuid4())
    with pytest.raises(Forbidden) as excinfo:
        await rig.store.record(request_context(ids), event)
    assert excinfo.value.code == "space_mismatch"


async def test_non_member_is_rejected(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question], members=set())
    with pytest.raises(Forbidden) as excinfo:
        await rig.store.record(request_context(ids), make_event(ids, question))
    assert excinfo.value.code == "not_a_member"


async def test_stale_question_version_conflicts(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    event = make_event(ids, question, question_version=question.version + 1)
    with pytest.raises(Conflict) as excinfo:
        await rig.store.record(request_context(ids), event)
    assert excinfo.value.code == "question_version_stale"


async def test_correct_voids_original_and_rolls_state_back(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    ctx = request_context(ids)
    original = await rig.store.record(ctx, make_event(ids, question))

    row = await load_row(database, ids.user, ids.kp1)
    assert row.evid_a == pytest.approx(1.0)
    before = row_probability(row)

    correction = make_event(ids, question, is_correct=False)
    corrected = await rig.store.correct(ctx, original.attempt_id, correction)
    assert corrected.corrects_attempt_id == original.attempt_id
    assert corrected.is_correct is False

    row = await load_row(database, ids.user, ids.kp1)
    assert row.evid_a == pytest.approx(0.0)
    assert row.evid_b == pytest.approx(1.0)
    assert row.independent_sample_count == 1  # 原事件作废，反向事件独立记账
    assert row_probability(row) < before
    assert row.mastery_level == MasteryLevel.UNMASTERED.value


async def test_correction_must_invert_is_correct(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    ctx = request_context(ids)
    original = await rig.store.record(ctx, make_event(ids, question))
    wrong = make_event(ids, question, is_correct=True)
    with pytest.raises(ValidationFailed) as excinfo:
        await rig.store.correct(ctx, original.attempt_id, wrong)
    assert excinfo.value.code == "correction_must_invert"


async def test_concurrent_same_kp_does_not_lose_updates(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    ctx = request_context(ids)
    events = [make_event(ids, question) for _ in range(8)]
    results = await asyncio.gather(*(rig.store.record(ctx, event) for event in events))

    assert len({result.attempt_id for result in results}) == 8
    row = await load_row(database, ids.user, ids.kp1)
    assert row.independent_sample_count == 8
    assert row.evid_a == pytest.approx(8.0)
    assert row.evid_b == pytest.approx(0.0)


async def test_attempt_recorded_event_is_published_once(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    bus = EventBus()
    received: list[dict] = []
    bus.subscribe(Events.ATTEMPT_RECORDED, lambda payload: received.append(payload))
    rig = build_rig(database, clock, ids, questions=[question], bus=bus)

    client_id = uuid4()
    await rig.store.record(
        request_context(ids), make_event(ids, question, client_attempt_id=client_id)
    )
    await rig.store.record(
        request_context(ids), make_event(ids, question, client_attempt_id=client_id)
    )
    assert len(received) == 1
    assert received[0]["requires_variant_retest"] is False
    assert received[0]["knowledge_state_changes"]


async def test_e3_marks_variant_retest_required(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    bus = EventBus()
    received: list[dict] = []
    bus.subscribe(Events.ATTEMPT_RECORDED, lambda payload: received.append(payload))
    rig = build_rig(database, clock, ids, questions=[question], bus=bus)
    event = make_event(
        ids,
        question,
        evidence_type=EvidenceType.E3,
        hint_level=HintLevel.L2,
        viewed_solution=True,
    )
    await rig.store.record(request_context(ids), event)
    assert received[0]["requires_variant_retest"] is True

    row = await load_row(database, ids.user, ids.kp1)
    assert row.evid_a == pytest.approx(0.0)
    assert row.mastery_level == MasteryLevel.PRELIMINARY.value
    assert row.provisional is True


async def test_degraded_retest_persists_degraded_weight(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    """E3 复测无变式 → ``weight_source=degraded``、E4 权重 0.90→0.80。"""

    rig = build_rig(database, clock, ids, questions=[question])
    ctx = request_context(ids)
    parent = uuid4()
    event = make_event(
        ids,
        question,
        evidence_type=EvidenceType.E4,
        is_retest=True,
        parent_attempt_id=parent,
        step_records={RETEST_DEGRADED_MARKER: True},
    )
    out = await rig.store.record(ctx, event)
    assert out.weight_source is WeightSource.DEGRADED
    assert out.evidence_weight == pytest.approx(0.80)
    assert out.is_retest is True

    async with database.session() as session:
        row = await session.get(models.AttemptEvent, out.attempt_id)
    assert row is not None
    assert row.weight_source == "degraded"
    assert float(row.evidence_weight) == pytest.approx(0.80)

    # 幂等：同 client_attempt_id 重放不重复入账，权重口径不变。
    replay = await rig.store.record(ctx, event)
    assert replay.attempt_id == out.attempt_id
    assert replay.metadata["from_cache"] is True
    assert replay.weight_source is WeightSource.DEGRADED
    assert replay.evidence_weight == pytest.approx(0.80)
    _, total = await rig.store.list_events(ctx)
    assert total == 1


async def test_retest_with_variant_keeps_v1_prior_weight(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    """复测任务带变式（``retest_degraded=False``）→ 正常权重，不降级。"""

    rig = build_rig(database, clock, ids, questions=[question])
    event = make_event(
        ids,
        question,
        evidence_type=EvidenceType.E5,
        is_retest=True,
        parent_attempt_id=uuid4(),
        step_records={RETEST_DEGRADED_MARKER: False},
    )
    out = await rig.store.record(request_context(ids), event)
    assert out.weight_source is WeightSource.V1_PRIOR
    assert out.evidence_weight == pytest.approx(0.95)


async def test_list_events_scopes_to_self_unless_admin(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    await rig.store.record(request_context(ids), make_event(ids, question))
    await rig.store.record(
        request_context(ids, user_id=ids.other_user),
        make_event(ids, question, user_id=ids.other_user),
    )

    own, total = await rig.store.list_events(request_context(ids))
    assert total == 1
    assert own[0].user_id == ids.user

    admin, admin_total = await rig.store.list_events(
        request_context(ids, role="owner")
    )
    assert admin_total == 2
    assert {item.user_id for item in admin} == {ids.user, ids.other_user}


async def test_knowledge_state_service_reads_views(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    repository = rig.store.state_repository
    service = SqlKnowledgeStateService(
        database, state_repository=repository, clock=clock
    )
    ctx = request_context(ids)
    assert await service.get_state(ctx, ids.user, ids.kp1) is None

    await rig.store.record(ctx, make_event(ids, question))
    view = await service.get_state(ctx, ids.user, ids.kp1)
    assert view is not None
    assert view.independent_sample_count == 1
    assert view.mastery_level == MasteryLevel.PRELIMINARY.value
    assert view.provisional is True
    assert 0.0 < view.mastery_prob < 1.0

    assert await service.list_states(ctx, ids.user) == [view]
    assert await service.list_states(ctx, ids.user, knowledge_point_ids=(uuid4(),)) == []


async def test_recompute_matches_incremental_state(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    ctx = request_context(ids)
    for _ in range(3):
        clock.advance(days=3)
        await rig.store.record(ctx, make_event(ids, question))

    row = await load_row(database, ids.user, ids.kp1)
    incremental_a = float(row.evid_a)

    repository = rig.store.state_repository
    async with database.session() as session:
        snapshot = await repository.recompute(
            session,
            user_id=ids.user,
            knowledge_point_id=ids.kp1,
            now=clock.now,
            space_id=ids.space,
        )
    row = await load_row(database, ids.user, ids.kp1)
    assert float(row.evid_a) == pytest.approx(incremental_a, abs=1e-9)
    assert snapshot.independent_sample_count == 3
    assert row.mastery_level == snapshot.mastery_level.value


async def test_multi_knowledge_point_question_updates_all_states(
    database: Database, clock: FakeClock, ids: Ids
) -> None:
    multi = make_question(ids.space, (ids.kp1, ids.kp2))
    rig = build_rig(database, clock, ids, questions=[multi])
    ctx = request_context(ids)
    out = await rig.store.record(ctx, make_event(ids, multi))

    assert out.metadata["knowledge_point_ids"] == [str(ids.kp1), str(ids.kp2)]
    for kp_id in (ids.kp1, ids.kp2):
        row = await load_row(database, ids.user, kp_id)
        assert row is not None
        assert row.independent_sample_count == 1
        assert row.evid_a == pytest.approx(1.0)

    # 列表按次要考点过滤也要能命中（JSON 包含匹配）
    items, total = await rig.store.list_events(ctx, knowledge_point_id=ids.kp2)
    assert total == 1
    assert items[0].attempt_id == out.attempt_id


async def test_provisional_and_unstable_flags(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    ctx = request_context(ids)
    await rig.store.record(ctx, make_event(ids, question))
    row = await load_row(database, ids.user, ids.kp1)
    assert row.provisional is True  # n_ind=1 < 2

    await rig.store.record(ctx, make_event(ids, question))
    row = await load_row(database, ids.user, ids.kp1)
    assert row.provisional is False
    assert row.unstable is False
    assert row.last_independent_result is True
    assert row.prev_independent_result is True

    await rig.store.record(ctx, make_event(ids, question, is_correct=False))
    row = await load_row(database, ids.user, ids.kp1)
    assert row.unstable is True
    assert row.last_independent_result is False
    assert row.prev_independent_result is True


async def test_correction_is_idempotent(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    ctx = request_context(ids)
    original = await rig.store.record(ctx, make_event(ids, question))
    client_id = uuid4()
    correction = make_event(ids, question, is_correct=False, client_attempt_id=client_id)

    first = await rig.store.correct(ctx, original.attempt_id, correction)
    second = await rig.store.correct(ctx, original.attempt_id, correction)
    assert second.attempt_id == first.attempt_id
    assert second.metadata["from_cache"] is True

    row = await load_row(database, ids.user, ids.kp1)
    assert row.independent_sample_count == 1
    assert row.evid_b == pytest.approx(1.0)


async def test_admin_can_view_other_users_attempt(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    out = await rig.store.record(
        request_context(ids, user_id=ids.other_user),
        make_event(ids, question, user_id=ids.other_user),
    )
    admin_ctx = request_context(ids, user_id=ids.user, role="owner")
    seen = await rig.store.get_attempt(admin_ctx, out.attempt_id)
    assert seen.attempt_id == out.attempt_id

    with pytest.raises(Forbidden):
        await rig.store.get_attempt(request_context(ids), out.attempt_id)


# ---------------------------------------------------------------------------
# 6. REST handler 薄层（直调，不启动 FastAPI 生命周期）
# ---------------------------------------------------------------------------


def api_request(database: Database, rig: Rig, clock: FakeClock) -> SimpleNamespace:
    settings = Settings(
        env="test",
        database_url="sqlite+aiosqlite://",
        jwt_secret="test-only-secret-that-is-at-least-32-bytes",
        dev_auth_enabled=True,
        cors_origins=[],
    )
    services = ServiceRegistry()
    module_ctx = ModuleContext(
        settings=settings,
        db=database,
        config=rig.config,
        events=rig.bus,
        services=services,
        module_name="attempts",
    )
    module_ctx.register_service(EvidenceEventStore, rig.store)
    module_ctx.register_service(
        KnowledgeStateService,
        SqlKnowledgeStateService(
            database, state_repository=rig.store.state_repository, clock=clock
        ),
    )
    state = SimpleNamespace(ctx=module_ctx, registry=None)
    return SimpleNamespace(app=SimpleNamespace(state=state))


async def test_api_record_and_list_handlers(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    request = api_request(database, rig, clock)
    ctx = request_context(ids)
    payload = AttemptCreate(
        question_id=question.question_id,
        question_version=question.version,
        evidence_type=EvidenceType.E1,
        hint_level_used=HintLevel.L0,
        client_attempt_id=uuid4(),
        is_correct=True,
    )
    response = await record_attempt(payload, request, ctx)
    assert response.user_id == ids.user
    assert response.metadata["from_cache"] is False

    listing = await list_attempts(
        request,
        ctx,
        question_id=None,
        knowledge_point_id=None,
        is_retest=None,
        limit=10,
        offset=0,
    )
    assert listing.total == 1
    assert listing.items[0].attempt_id == response.attempt_id


async def test_api_state_and_weights_handlers(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    request = api_request(database, rig, clock)
    ctx = request_context(ids)

    empty = await get_knowledge_state(ids.kp1, request, ctx, user_id=None)
    assert empty.provisional is True
    assert empty.mastery_level == MasteryLevel.UNMASTERED.value
    assert empty.mastery_prob == pytest.approx(0.5)

    await rig.store.record(ctx, make_event(ids, question))
    filled = await get_knowledge_state(ids.kp1, request, ctx, user_id=None)
    assert filled.independent_sample_count == 1
    assert filled.provisional is True

    weights = await get_weights(ctx)
    codes = {row["code"] for row in weights.weights}
    assert codes == {"E1", "E2", "E3", "E4", "E5", "E6"}
    assert weights.e6_subjective_weight == pytest.approx(0.60)
    assert weights.independent_evidence_types == ["E1", "E4", "E5"]
    assert set(weights.weight_source) == {"v1_prior", "degraded", "calibrated"}

    capability = await list_capability_states(request, ctx, user_id=None)
    assert capability.items == []


async def test_api_list_states_returns_empty_for_requested_only(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    request = api_request(database, rig, clock)
    ctx = request_context(ids)
    await rig.store.record(ctx, make_event(ids, question))

    response = await list_knowledge_states(
        request,
        ctx,
        user_id=None,
        knowledge_point_ids=[f"{ids.kp1},{ids.kp2}"],
    )
    assert [item.knowledge_point_id for item in response.items] == [ids.kp1]
    assert [item.knowledge_point_id for item in response.empty] == [ids.kp2]
    assert response.empty[0].provisional is True
    assert response.empty[0].mastery_prob == pytest.approx(0.5)

    assert _parse_uuid_list([f"{ids.kp1}", str(ids.kp2)]) == (ids.kp1, ids.kp2)
    with pytest.raises(ValidationFailed):
        _parse_uuid_list(["not-a-uuid"])


async def test_api_recompute_requires_admin(
    database: Database, clock: FakeClock, ids: Ids, question: QuestionInfo
) -> None:
    rig = build_rig(database, clock, ids, questions=[question])
    request = api_request(database, rig, clock)
    await rig.store.record(request_context(ids), make_event(ids, question))

    with pytest.raises(Forbidden):
        await recompute_knowledge_state(
            ids.kp1, request, request_context(ids), user_id=None
        )

    view = await recompute_knowledge_state(
        ids.kp1,
        request,
        request_context(ids, role="owner"),
        user_id=None,
    )
    assert view.knowledge_point_id == ids.kp1
    assert view.independent_sample_count == 1
    assert view.mastery_level == MasteryLevel.PRELIMINARY.value


def test_admin_role_helper() -> None:
    assert is_admin_context(
        RequestContext(
            user_id=uuid4(), space_id=uuid4(), role="owner", request_id="r", trace_id="t"
        )
    )
    assert not is_admin_context(
        RequestContext(
            user_id=uuid4(),
            space_id=uuid4(),
            role="student",
            request_id="r",
            trace_id="t",
        )
    )


def test_estimator_update_direction() -> None:
    """kernel ABC 的兼容单步更新：答对提高概率、答错降低概率。"""

    estimator = BetaCognitiveStateEstimator()
    base = estimator.update(
        _knowledge_view(mastery_prob=0.5, uncertainty=0.45),
        _event_out(EvidenceType.E1, is_correct=True),
    )
    assert base.mastery_prob > 0.5
    lower = estimator.update(
        _knowledge_view(mastery_prob=0.8, uncertainty=0.1),
        _event_out(EvidenceType.E1, is_correct=False),
    )
    assert lower.mastery_prob < 0.8


def _knowledge_view(*, mastery_prob: float, uncertainty: float):
    from app.kernel.contracts.estimator import UserKnowledgeState

    return UserKnowledgeState(
        user_id=uuid4(),
        knowledge_point_id=uuid4(),
        mastery_prob=mastery_prob,
        uncertainty=uncertainty,
        independent_sample_count=1,
        as_of=NOW,
        estimator_version="beta-v1",
    )


def _event_out(evidence_type: EvidenceType, *, is_correct: bool) -> AttemptEventOut:
    return AttemptEventOut(
        attempt_id=uuid4(),
        space_id=uuid4(),
        user_id=uuid4(),
        question_id=uuid4(),
        question_version=1,
        evidence_type=evidence_type,
        hint_level_used=HintLevel.L0,
        is_correct=is_correct,
        evidence_weight=1.0,
        weight_source=WeightSource.V1_PRIOR,
        created_at=NOW,
        client_attempt_id=uuid4(),
    )

# ---------------------------------------------------------------------------
# 9. 性能回归栅栏：一次作答的 SQL 条数（多考点不再逐考点回读）
# ---------------------------------------------------------------------------


def capture_sql(database: Database):
    """统计一段代码发出的 SQL 语句（``before_cursor_execute``，不含事务控制）。"""

    from contextlib import contextmanager

    from sqlalchemy import event as sa_event

    @contextmanager
    def _capture():
        statements: list[str] = []

        def _record(conn, cursor, statement, parameters, context, executemany):
            statements.append(" ".join(statement.split()))

        engine = database.engine.sync_engine
        sa_event.listen(engine, "before_cursor_execute", _record)
        try:
            yield statements
        finally:
            sa_event.remove(engine, "before_cursor_execute", _record)

    return _capture()


def _count(
    statements: list[str], verb: str, table: str, *, exclude: tuple[str, ...] = ()
) -> list[str]:
    return [
        statement
        for statement in statements
        if statement.startswith(verb)
        and f"FROM {table}" in statement
        and not any(marker in statement for marker in exclude)
    ]


async def test_history_load_is_one_in_query_for_all_points(
    database: Database, clock: FakeClock, ids: Ids
) -> None:
    """多考点历史一次 ``IN`` 查询取齐：1 条 SQL、按考点分组、不重复计数。"""

    multi = make_question(ids.space, (ids.kp1, ids.kp2))
    rig = build_rig(database, clock, ids, questions=[multi])
    ctx = request_context(ids)
    for _ in range(3):
        clock.advance(days=1)
        await rig.store.record(ctx, make_event(ids, multi))

    repository = rig.store.state_repository
    async with database.session() as session:
        with capture_sql(database) as statements:
            grouped = await repository.load_samples_many(
                session, ids.user, (ids.kp1, ids.kp2), now=clock.now
            )

    # 旧实现是「每考点各扫一遍用户全历史」，2 考点 = 2 条；现在恒为 1 条。
    assert len(statements) == 1
    query = statements[0]
    assert query.startswith("SELECT") and "attempt_events" in query
    assert " IN " in query  # 主考点下推为 IN (...)
    assert "LIKE" in query  # 次要考点走 JSON 快照包含（与 list_events 同口径）

    # 同一事件在主考点只计一次：主考点列命中 + JSON 快照命中不做重复累加。
    assert len(grouped[ids.kp1]) == 3
    assert len(grouped[ids.kp2]) == 3
    assert [item.occurred_at for item in grouped[ids.kp1]] == [
        item.occurred_at for item in grouped[ids.kp2]
    ]

    # 单考点便捷包装保持原语义（只返回该考点的样本）。
    async with database.session() as session:
        single = await repository.load_samples(
            session, ids.user, ids.kp1, now=clock.now
        )
    assert len(single) == 3


async def test_history_load_voids_corrected_event_in_batch(
    database: Database, clock: FakeClock, ids: Ids
) -> None:
    """批量取样本时仍按 ``corrects_attempt_id`` 作废原事件（更正语义不变）。"""

    multi = make_question(ids.space, (ids.kp1, ids.kp2))
    rig = build_rig(database, clock, ids, questions=[multi])
    ctx = request_context(ids)
    clock.advance(days=1)
    first = await rig.store.record(ctx, make_event(ids, multi))
    clock.advance(days=1)
    second = await rig.store.record(ctx, make_event(ids, multi))
    clock.advance(days=1)
    await rig.store.correct(
        ctx,
        second.attempt_id,
        make_event(ids, multi, is_correct=False),
    )

    repository = rig.store.state_repository
    async with database.session() as session:
        with capture_sql(database) as statements:
            grouped = await repository.load_samples_many(
                session, ids.user, (ids.kp1, ids.kp2), now=clock.now
            )
    assert len(statements) == 1
    # second 被更正作废；剩下 first + 更正事件，两个考点各 2 条。
    assert len(grouped[ids.kp1]) == 2
    assert len(grouped[ids.kp2]) == 2
    # 作废的是「原事件」，反向事件本身仍参与重放（is_correct=False）。
    assert sum(1 for item in grouped[ids.kp1] if item.is_correct) == 1
    assert sum(1 for item in grouped[ids.kp1] if not item.is_correct) == 1


async def test_two_point_attempt_costs_no_extra_sql_per_point(
    database: Database, clock: FakeClock, ids: Ids
) -> None:
    """一次 2 考点作答的 SQL 条数 == 一次 1 考点作答（不再按考点线性增长）。"""

    multi = make_question(ids.space, (ids.kp1, ids.kp2))
    single = make_question(ids.space, (ids.kp1,))
    rig = build_rig(database, clock, ids, questions=[multi, single])
    ctx = request_context(ids)

    # 预热：两个考点的状态行都已存在（落在 UPDATE 路径，而不是 INSERT）。
    clock.advance(days=1)
    await rig.store.record(ctx, make_event(ids, multi))
    clock.advance(days=1)
    await rig.store.record(ctx, make_event(ids, single))

    with capture_sql(database) as two_point:
        clock.advance(days=1)
        await rig.store.record(ctx, make_event(ids, multi))
    with capture_sql(database) as one_point:
        clock.advance(days=1)
        await rig.store.record(ctx, make_event(ids, single))

    # 读路径与考点数解耦：幂等预检 1 + 状态行 IN 1 + 历史 IN 1。
    reads_two = [statement for statement in two_point if statement.startswith("SELECT")]
    reads_one = [statement for statement in one_point if statement.startswith("SELECT")]
    assert len(reads_two) == len(reads_one) == 3, [s[:80] for s in reads_two]

    # 写路径：事件 1 条 INSERT + 每个状态行最多 1 条 UPDATE（脏列集合不同时
    # SQLAlchemy 会拆成两条，属行数而非考点数的线性，不是逐考点回读）。
    assert len(two_point) <= len(one_point) + 1
    # A5 影子旁路固定追加 SAVEPOINT/RELEASE + 1 条 UPDATE + 1 条 INSERT；
    # 这些是“每次作答”常量，不随考点数增长（上面的相对断言已守住）。
    assert len(two_point) <= 10

    history = _count(
        two_point, "SELECT", "attempt_events", exclude=("client_attempt_id = ?",)
    )
    states = _count(two_point, "SELECT", "user_knowledge_states")
    assert len(history) == 1, [statement[:80] for statement in history]
    assert len(states) == 1, [statement[:80] for statement in states]
    assert " IN " in history[0]
    assert " IN " in states[0]


async def test_apply_schedule_writes_back_in_one_update(
    database: Database, clock: FakeClock, ids: Ids
) -> None:
    """排程回写 = 单条 UPDATE（不再先 SELECT 再改 ORM 行）；缺行不建行。"""

    multi = make_question(ids.space, (ids.kp1, ids.kp2))
    rig = build_rig(database, clock, ids, questions=[multi])
    ctx = request_context(ids)
    await rig.store.record(ctx, make_event(ids, multi))

    repository = rig.store.state_repository
    due = NOW + timedelta(days=3)
    async with database.session() as session:
        with capture_sql(database) as statements:
            applied = await repository.apply_schedule(
                session,
                user_id=ids.user,
                knowledge_point_id=ids.kp2,
                step=2,
                next_review_at=due,
                algorithm="fixed_interval",
                version="v1",
                reason="attempt:pass",
                now=NOW,
            )
    assert applied is True
    assert len(statements) == 1 and statements[0].startswith("UPDATE")
    row = await load_row(database, ids.user, ids.kp2)
    assert row.sched_step == 2
    assert row.schedule_reason == "attempt:pass"
    assert row.scheduler_algorithm == "fixed_interval"
    assert row.next_review_at is not None

    # 行不存在：0 行受影响 → False，且不为此凭空建行（状态只由证据产生）。
    async with database.session() as session:
        with capture_sql(database) as statements:
            applied = await repository.apply_schedule(
                session,
                user_id=ids.other_user,
                knowledge_point_id=ids.kp1,
                step=1,
                next_review_at=due,
                now=NOW,
            )
    assert applied is False
    assert len(statements) == 1 and statements[0].startswith("UPDATE")
    assert await load_row(database, ids.other_user, ids.kp1) is None


async def test_list_scheduled_states_filters_requested_points_in_one_query(
    database: Database, clock: FakeClock, ids: Ids
) -> None:
    """排程读扩展：给出考点时用一次 ``IN`` 只读这些考点（自动排程少读全表）。"""

    multi = make_question(ids.space, (ids.kp1, ids.kp2))
    rig = build_rig(database, clock, ids, questions=[multi])
    ctx = request_context(ids)
    await rig.store.record(ctx, make_event(ids, multi))
    service = SqlKnowledgeStateService(
        database,
        state_repository=rig.store.state_repository,
        clock=clock,
    )

    with capture_sql(database) as statements:
        rows = await service.list_scheduled_states(
            ctx, ids.user, knowledge_point_ids=(ids.kp2,)
        )
    assert len(statements) == 1
    assert " IN " in statements[0]
    assert [row["knowledge_point_id"] for row in rows] == [str(ids.kp2)]

    # 省略过滤条件时保持原语义（全部状态行，next_due 的全量口径）。
    rows_all = await service.list_scheduled_states(ctx, ids.user)
    assert {row["knowledge_point_id"] for row in rows_all} == {
        str(ids.kp1),
        str(ids.kp2),
    }


# ---------------------------------------------------------------------------
# 10. 历史采样性能栅栏：默认 30 天时间窗 + LIMIT 夹取 + 大样本 P95
# ---------------------------------------------------------------------------
def _raw_event(
    ids: Ids,
    *,
    created_at: datetime,
    index: int,
    knowledge_point_ids: tuple[UUID, ...] | None = None,
) -> models.AttemptEvent:
    """直接构造 ``attempt_events`` 行（绕过 store，用于批量铺历史）。"""

    points = knowledge_point_ids or (ids.kp1,)
    return models.AttemptEvent(
        space_id=ids.space,
        user_id=ids.user,
        question_id=uuid4(),
        question_version=1,
        evidence_type="E1",
        hint_level_used="L0",
        is_correct=index % 2 == 0,
        evidence_weight=1.0,
        client_attempt_id=uuid4(),
        knowledge_point_id=points[0],
        knowledge_point_ids=[str(point) for point in points],
        created_at=created_at - timedelta(seconds=index),
    )


async def test_history_load_defaults_to_recent_window(
    database: Database, clock: FakeClock, ids: Ids
) -> None:
    """默认只回看最近 30 天；``window_days=None`` 才全历史（离线重算口径）。"""

    multi = make_question(ids.space, (ids.kp1,))
    rig = build_rig(database, clock, ids, questions=[multi])
    ctx = request_context(ids)
    clock.advance(days=1)
    await rig.store.record(ctx, make_event(ids, multi))

    # 45 天后再看：1 天前的旧事件落在默认 30 天窗外。
    clock.advance(days=45)
    repository = rig.store.state_repository
    async with database.session() as session:
        windowed = await repository.load_samples(
            session, ids.user, ids.kp1, now=clock.now
        )
    assert windowed == []

    async with database.session() as session:
        full = await repository.load_samples(
            session, ids.user, ids.kp1, window_days=None, now=clock.now
        )
    assert len(full) == 1

    # 30 天内有新证据时恢复正常返回。
    clock.advance(days=1)
    await rig.store.record(ctx, make_event(ids, multi))
    async with database.session() as session:
        recent = await repository.load_samples(
            session, ids.user, ids.kp1, now=clock.now
        )
    assert len(recent) == 1

    # 常量可被部署方引用（文档/报告里的默认值）。
    assert DEFAULT_SAMPLE_WINDOW_DAYS == 30


async def test_history_load_limit_is_capped_and_large_sample_p95(
    database: Database, clock: FakeClock, ids: Ids
) -> None:
    """LIMIT 夹到 5000；6000 条历史下重复采样的 P95 仍远低于 50ms。"""

    assert MAX_SAMPLE_LIMIT == 5_000
    multi = make_question(ids.space, (ids.kp1,))
    rig = build_rig(database, clock, ids, questions=[multi])

    rows = [_raw_event(ids, created_at=clock.now, index=i) for i in range(6_000)]
    async with database.session() as session:
        session.add_all(rows)

    repository = rig.store.state_repository
    async with database.session() as session:
        capped = await repository.load_samples(
            session, ids.user, ids.kp1, limit=10_000_000, now=clock.now
        )
    assert len(capped) == MAX_SAMPLE_LIMIT

    # 采样只取最近 limit 条：显式小 limit 生效。
    async with database.session() as session:
        small = await repository.load_samples(
            session, ids.user, ids.kp1, limit=25, now=clock.now
        )
    assert len(small) == 25

    # 6000 条历史、窗口内取 500 条：P95 < 50ms（SQLite 本地文件）。
    timings: list[float] = []
    async with database.session() as session:
        for _ in range(30):
            started = time.perf_counter()
            await repository.load_samples(
                session, ids.user, ids.kp1, limit=500, now=clock.now
            )
            timings.append(time.perf_counter() - started)
    timings.sort()
    p95 = timings[max(0, int(len(timings) * 0.95) - 1)]
    assert p95 < 0.05, f"P95={p95 * 1000:.1f}ms timings={timings}"
