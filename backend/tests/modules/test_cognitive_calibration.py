"""T8 校准与覆盖（任务书 T8 / 11 章）—— 审计缺口修复的测试保护。

审计结论是「``calibration_status`` 恒为 ``uncalibrated``，但没有任何逻辑
根据实际表现改它」。本文件对三件事逐项给断言：

① **度量口径**（``calibration.py``）：ECE / MCE / Brier / LogLoss /
   可靠性曲线 / 覆盖率，空输入必须是 ``None`` 而不是 0。
② **回填与判定**（``calibration_monitor.py``）：``done`` → 1、逾期 → 0、
   未到期 → 跳过；样本不足 → ``insufficient_data``；ECE 超限 → ``uncalibrated``。
③ **降级真的落地**（``task_completion.predict`` 的 5 行矩阵）：未校准不得
   给点估计语义，区间也过宽时直接拒绝。

注意：本文件**不**声称校准已经「做成」——它只保证「声明与实测一致」。
真实数据到来后 ECE 会变，那时状态应当随之变化，这正是本文件要保护的行为。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

import app.modules.attempts.models  # noqa: F401
import app.modules.planning.models  # noqa: F401
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.modules.cognitive.algorithms import behavior_pattern, task_completion
from app.modules.cognitive.calibration import (
    CalibrationPair,
    IntervalPair,
    binned_coverage,
    brier_score,
    coverage,
    coverage_deviation,
    expected_calibration_error,
    log_loss,
    maximum_calibration_error,
    reliability_curve,
    stratify,
)
from app.modules.cognitive.calibration_monitor import (
    CalibrationMonitor,
    CalibrationReport,
    _build_report,
    _Observation,
)
from app.modules.cognitive.enums import (
    AbstainReason,
    CalibrationStatus,
    OutputMode,
)
from app.modules.cognitive.features import EventView, derive_task_features
from app.modules.cognitive.jobs import DailyLearningJob
from app.modules.cognitive.repository import InferenceLedgerRepository
from app.modules.evaluation.contracts import (
    COVERAGE_TOLERANCE,
    ECE_ABS_LIMIT,
    MIN_COVERAGE_SAMPLE,
)
from app.modules.planning.models import Task

#: 与 ``task_completion`` 的 90% 区间一致。
NOMINAL = 0.90

NOW = datetime(2026, 1, 10, 20, tzinfo=UTC)


# --------------------------------------------------------------------- 工具
def _ctx(user_id: UUID, space_id: UUID | None = None) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=space_id,
        role="system",
        request_id="t8",
        trace_id="t8",
    )


def _event(index: int, *, ok: bool = True, moment: datetime) -> EventView:
    return EventView(
        event_id=uuid4(),
        question_id=uuid4(),
        knowledge_point_id=uuid4(),
        evidence_type="E1",
        is_correct=ok,
        hint_level="L0",
        duration_ms=60_000,
        is_retest=False,
        created_at=moment,
    )


def _features(n: int, *, rate: float = 1.0, as_of: datetime = NOW):
    """``n`` 条事件、正确率 ``rate`` 的任务特征包。"""

    correct = int(round(n * rate))
    events = [
        _event(index, ok=index < correct, moment=as_of - timedelta(hours=index + 1))
        for index in range(n)
    ]
    return derive_task_features(
        task_due_at=as_of + timedelta(hours=24),
        task_created_at=as_of - timedelta(days=1),
        task_status="pending",
        task_type="new",
        events=events,
        prior_rate=None,
        as_of=as_of,
    )


def _predict(status: CalibrationStatus, *, n: int, rate: float = 1.0, ece=None):
    return task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t8",
        features=_features(n, rate=rate),
        as_of=NOW,
        computed_at=NOW,
        calibration_status=status,
        calibration_ece=ece,
    )


# ======================================================== ① 度量口径
def test_ece_is_zero_when_perfectly_calibrated() -> None:
    """预测率 = 实测率 -> ECE ≈ 0（每箱刚好装满预测值对应的正例比例）。"""

    pairs: list[CalibrationPair] = []
    for predicted in (0.05, 0.35, 0.65, 0.95):
        hits = round(predicted * 100)
        pairs += [CalibrationPair(predicted, 1.0) for _ in range(hits)]
        pairs += [CalibrationPair(predicted, 0.0) for _ in range(100 - hits)]

    assert expected_calibration_error(pairs) == pytest.approx(0.0, abs=1e-9)
    assert maximum_calibration_error(pairs) == pytest.approx(0.0, abs=1e-9)


def test_ece_detects_overconfidence() -> None:
    """全预测 0.9、实际 0.6 -> ECE = 0.3（实测数字，不是估算）。"""

    pairs = [CalibrationPair(0.9, 1.0 if index < 60 else 0.0) for index in range(100)]

    assert expected_calibration_error(pairs) == pytest.approx(0.3, abs=1e-9)
    assert maximum_calibration_error(pairs) == pytest.approx(0.3, abs=1e-9)
    assert expected_calibration_error(pairs) > ECE_ABS_LIMIT


def test_empty_input_returns_none_not_zero() -> None:
    """空输入必须是 ``None``：0 会被读成「完美校准」。"""

    assert brier_score([]) is None
    assert log_loss([]) is None
    assert expected_calibration_error([]) is None
    assert maximum_calibration_error([]) is None
    assert reliability_curve([]) == ()
    assert coverage([], NOMINAL) == (None, 0)
    assert binned_coverage([], NOMINAL) == (None, 0)
    assert coverage_deviation(None, NOMINAL) is None
    assert stratify([]) == {}


def test_brier_and_log_loss_match_hand_calculation() -> None:
    """``(0.8, 1)`` / ``(0.3, 0)``：Brier=(0.04+0.09)/2，LogLoss=(-ln.8-ln.7)/2。"""

    pairs = [CalibrationPair(0.8, 1.0), CalibrationPair(0.3, 0.0)]

    assert brier_score(pairs) == pytest.approx(0.065, abs=1e-12)
    # (-ln0.8 − ln0.7)/2 = (0.2231435513 + 0.3566749439)/2
    assert log_loss(pairs) == pytest.approx(0.289_909_247_6, abs=1e-9)


def test_coverage_counts_containment() -> None:
    """全包含 -> 1.0；全不包含 -> 0.0（并检查 lower>upper 自动交换不崩）。"""

    inside = [
        IntervalPair(0.5, 0.0, 1.0, 1.0),
        IntervalPair(0.2, 0.1, 0.3, 0.2),
    ]
    outside = [
        IntervalPair(0.5, 0.4, 0.6, 1.0),
        IntervalPair(0.7, 0.6, 0.8, 0.0),
    ]
    swapped = [IntervalPair(0.5, 0.9, 0.1, 0.5)]

    assert coverage(inside, NOMINAL) == (1.0, 2)
    assert coverage(outside, NOMINAL) == (0.0, 2)
    assert coverage(swapped, NOMINAL) == (1.0, 1)


def test_binned_coverage_is_not_degenerate_on_binary_outcomes() -> None:
    """0/1 结局下逐条覆盖率恒为 0，分箱口径才反映区间真实宽度。"""

    # 两个非空箱：0.25 箱实测 0.5（区间 [0.2,0.3] 装不下）→ 未命中；
    # 0.75 箱实测 0.75（区间 [0.7,0.8] 命中）。
    pairs = [
        IntervalPair(0.25, 0.20, 0.30, 1.0 if index < 50 else 0.0)
        for index in range(100)
    ] + [
        IntervalPair(0.75, 0.70, 0.80, 1.0 if index < 75 else 0.0)
        for index in range(100)
    ]

    point_cov, point_n = coverage(pairs, NOMINAL)
    binned_cov, bins = binned_coverage(pairs, NOMINAL)

    assert (point_cov, point_n) == (0.0, 200)
    assert bins == 2
    assert binned_cov == pytest.approx(0.5)
    assert coverage_deviation(binned_cov, NOMINAL) == pytest.approx(0.4)


def test_stratify_computes_each_stratum_separately() -> None:
    """两个 stratum 的 ECE 必须各自算对（边际 ≈ 0 不等于条件 ≈ 0）。"""

    good = [
        CalibrationPair(0.5, 1.0 if index < 50 else 0.0, "good")
        for index in range(100)
    ]
    bad = [
        CalibrationPair(0.9, 1.0 if index < 30 else 0.0, "bad")
        for index in range(100)
    ]
    grouped = stratify(good + bad)

    assert set(grouped) == {"good", "bad"}
    assert expected_calibration_error(grouped["good"]) == pytest.approx(0.0, abs=1e-9)
    assert expected_calibration_error(grouped["bad"]) == pytest.approx(0.6, abs=1e-9)
    # 边际 ECE 是加权平均，单个数字掩盖不了 bad 那一层
    assert expected_calibration_error(good + bad) == pytest.approx(0.3, abs=1e-9)


def test_reliability_curve_survives_extreme_probabilities() -> None:
    """极端概率 0/1、单箱、重复值都不能崩，且不返回空箱。"""

    curve = reliability_curve(
        [CalibrationPair(0.0, 0.0), CalibrationPair(1.0, 1.0)], bins=10
    )
    assert [item.count for item in curve] == [1, 1]
    assert curve[0].lower == 0.0
    assert curve[-1].upper == pytest.approx(1.0)

    single = reliability_curve([CalibrationPair(0.5, 1.0)], bins=1)
    assert len(single) == 1 and single[0].count == 1

    with pytest.raises(ValueError):
        reliability_curve([CalibrationPair(0.5, 1.0)], bins=0)


# ==================================================== ② 降级矩阵（5 行）
#: ``(calibration_status, n, rate, 期望 output_mode, 期望 abstain_reason)``
#: 说明：n=400 -> 区间半宽 ≈0.0098（窄）；n=6 且答对一半 -> 半宽 0.2001（宽，
#: 刚好越过 ``POINT_ESTIMATE_HALF_WIDTH=0.20``）。
DOWNGRADE_MATRIX = (
    (CalibrationStatus.CALIBRATED, 400, 1.0, OutputMode.POINT_WITH_INTERVAL, None),
    (CalibrationStatus.CALIBRATED, 6, 0.5, OutputMode.INTERVAL_ONLY, None),
    (CalibrationStatus.UNCALIBRATED, 400, 1.0, OutputMode.INTERVAL_ONLY, None),
    (
        CalibrationStatus.UNCALIBRATED,
        6,
        0.5,
        OutputMode.ABSTAINED,
        AbstainReason.INTERVAL_TOO_WIDE,
    ),
    (
        CalibrationStatus.INSUFFICIENT_DATA,
        400,
        1.0,
        OutputMode.ABSTAINED,
        AbstainReason.INSUFFICIENT_DATA,
    ),
)


def test_downgrade_matrix_all_five_rows() -> None:
    """逐行断言降级矩阵（T8 最关键的一条）。

    * 已校准 + 窄区间 -> 保留点估计
    * 已校准 + 宽区间 -> 只给区间
    * **未校准 + 窄区间 -> 只给区间**（降级：不给点估计语义）
    * **未校准 + 宽区间 -> 拒绝**（降级：宁可不说）
    * 样本不足 -> 拒绝
    """

    for index, (status, n, rate, mode, reason) in enumerate(DOWNGRADE_MATRIX, start=1):
        record = _predict(status, n=n, rate=rate, ece=0.0123)
        label = f"row{index} {status.value} n={n}"
        assert record.output_mode is mode, label
        assert record.abstain_reason is reason, label
        assert record.uncertainty.calibration.status is status, label
        assert record.uncertainty.calibration.ece == pytest.approx(0.0123), label
        if mode is OutputMode.ABSTAINED:
            assert record.value is None, label
        else:
            assert record.value is not None, label
            assert record.value.interval.lower <= record.value.p_done


def test_default_calibration_status_is_uncalibrated() -> None:
    """默认参数必须是未校准：安全默认，不给点估计语义。"""

    record = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t8",
        features=_features(400),
        as_of=NOW,
        computed_at=NOW,
    )

    assert record.uncertainty.calibration.status is CalibrationStatus.UNCALIBRATED
    assert record.uncertainty.calibration.ece is None
    assert record.output_mode is OutputMode.INTERVAL_ONLY


# ================================================ ③ 监控：回填与判定
async def _seed_task(
    db: Database,
    user_id: UUID,
    space_id: UUID,
    *,
    status: str,
    due_at: datetime | None,
    completed_at: datetime | None = None,
) -> UUID:
    task_id = uuid4()
    async with db.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=user_id,
                space_id=space_id,
                task_type="new",
                title=f"t8-{status}",
                due_at=due_at,
                status=status,
                completed_at=completed_at,
                postponed_count=0,
                payload={},
                scheduler_algorithm="fixed_interval",
                scheduler_version="v1",
                schema_version=1,
            )
        )
    return task_id


async def _seed_inference(
    db: Database,
    user_id: UUID,
    space_id: UUID,
    task_id: UUID,
    *,
    computed_at: datetime,
) -> float:
    """写入一条任务完成概率推断，返回它的 ``p_done``。"""

    record = task_completion.predict(
        user_id=user_id,
        subject_type="task",
        subject_id=str(task_id),
        features=derive_task_features(
            task_due_at=None,
            task_created_at=computed_at - timedelta(days=1),
            task_completed_at=None,
            task_status="pending",
            task_type="new",
            events=[
                _event(i, moment=computed_at - timedelta(hours=i + 1))
                for i in range(40)
            ],
            prior_rate=None,
            as_of=computed_at,
        ),
        as_of=computed_at,
        computed_at=computed_at,
        censoring_available=True,
        calibration_status=CalibrationStatus.UNCALIBRATED,
    )
    await InferenceLedgerRepository(db).insert(_ctx(user_id, space_id), record)
    assert record.value is not None
    return record.value.p_done


@pytest.mark.asyncio
async def test_monitor_backfills_done_task_as_one(db: Database) -> None:
    """任务状态 ``done`` -> outcome=1.0（单配对时 brier 必然是 ``(p−1)²``）。"""

    user_id, space_id = uuid4(), uuid4()
    computed_at = NOW - timedelta(hours=1)
    task_id = await _seed_task(
        db,
        user_id,
        space_id,
        status="done",
        due_at=computed_at + timedelta(hours=6),
        completed_at=NOW - timedelta(minutes=30),
    )
    p_done = await _seed_inference(
        db, user_id, space_id, task_id, computed_at=computed_at
    )

    report = await CalibrationMonitor(db).evaluate(as_of=NOW)

    assert report.n_pairs == 1
    assert report.skipped == 0
    assert report.brier == pytest.approx((p_done - 1.0) ** 2, abs=1e-12)


@pytest.mark.asyncio
async def test_monitor_backfills_overdue_task_as_zero(db: Database) -> None:
    """仍然开放但已过 ``due_at`` -> outcome=0.0。"""

    user_id, space_id = uuid4(), uuid4()
    computed_at = NOW - timedelta(hours=1)
    task_id = await _seed_task(
        db,
        user_id,
        space_id,
        status="pending",
        due_at=NOW - timedelta(hours=6),
    )
    p_done = await _seed_inference(
        db, user_id, space_id, task_id, computed_at=computed_at
    )

    report = await CalibrationMonitor(db).evaluate(as_of=NOW)

    assert report.n_pairs == 1
    assert report.brier == pytest.approx(p_done**2, abs=1e-12)


@pytest.mark.asyncio
async def test_monitor_skips_task_not_yet_due(db: Database) -> None:
    """未到期 -> 不配对（既不是完成、也不是失败），且计入 skipped。"""

    user_id, space_id = uuid4(), uuid4()
    task_id = await _seed_task(
        db,
        user_id,
        space_id,
        status="in_progress",
        due_at=NOW + timedelta(hours=12),
    )
    await _seed_inference(
        db, user_id, space_id, task_id, computed_at=NOW - timedelta(hours=1)
    )

    report = await CalibrationMonitor(db).evaluate(as_of=NOW)

    assert report.n_pairs == 0
    assert report.skipped == 1
    assert report.brier is None
    assert report.ece is None


@pytest.mark.asyncio
async def test_monitor_returns_insufficient_data_below_min_pairs(db: Database) -> None:
    """配对样本 < ``min_pairs`` -> ``insufficient_data``（不得声称校准）。"""

    user_id, space_id = uuid4(), uuid4()
    task_id = await _seed_task(
        db, user_id, space_id, status="done", due_at=NOW - timedelta(hours=3),
        completed_at=NOW - timedelta(hours=2),
    )
    await _seed_inference(
        db, user_id, space_id, task_id, computed_at=NOW - timedelta(hours=1)
    )

    report = await CalibrationMonitor(db).evaluate(as_of=NOW, min_pairs=30)

    assert report.status is CalibrationStatus.INSUFFICIENT_DATA
    assert report.n_pairs == 1
    assert any("min_pairs=30" in reason for reason in report.downgrade_reasons)


# ------------------------------------------------ 判定树（合成观测，纯计算）
def _obs(
    predicted: float,
    outcome: float,
    *,
    hour: int = 14,
    n: int = 20,
    version: str = "",
) -> _Observation:
    return _Observation(
        predicted=predicted,
        outcome=outcome,
        lower=max(0.0, predicted - 0.06),
        upper=min(1.0, predicted + 0.06),
        computed_at=datetime(2026, 1, 10, hour, tzinfo=UTC),
        evidence_n=n,
        task_type="task_completion_probability",
        model_version=version,
    )


def _overconfident(n: int = 40) -> list[_Observation]:
    """全预测 0.9、实际 60% -> ECE = 0.3。"""

    return [_obs(0.9, 1.0 if index < int(n * 0.6) else 0.0) for index in range(n)]


def _coverage_only_bad(n: int = 40) -> list[_Observation]:
    """ECE ≈ 0（预测=实测率）但区间太窄、全部「命中」-> 覆盖偏差 0.1。"""

    return [_obs(0.5, 1.0 if index < n // 2 else 0.0) for index in range(n)]


def _well_calibrated(per_bin: int = 100) -> list[_Observation]:
    """10 个非空箱、9 箱命中 -> ECE=0.03、覆盖率=0.9（偏差 0）-> 可判 calibrated。"""

    observations: list[_Observation] = []
    for index in range(10):
        predicted = index / 10.0 + 0.05
        rate = predicted if index else 0.35  # 第 0 箱故意落在区间外
        hits = int(per_bin * rate)
        observations += [
            _obs(predicted, 1.0 if item < hits else 0.0) for item in range(per_bin)
        ]
    return observations


def test_monitor_marks_uncalibrated_when_ece_exceeds_limit() -> None:
    """ECE 超限 -> ``uncalibrated`` + 写明原因的 reason 串。"""

    observations = _overconfident()
    report = _build_report(NOW, observations, 0, 30, None)

    assert report.status is CalibrationStatus.UNCALIBRATED
    assert report.ece == pytest.approx(0.3, abs=1e-9)
    assert report.ece > ECE_ABS_LIMIT
    assert any(reason.startswith("ece=") for reason in report.downgrade_reasons)


def test_overcoverage_is_conservative_and_not_downgraded() -> None:
    """**过覆盖**（coverage=1.0，区间最宽）不得被判 uncalibrated。

    这是校准判据的**方向性**约束。``binned_coverage`` 取值是
    ``k/非空箱数``，实测非空箱中位数恒为 8，刻度 1/8=0.125 大于
    ``COVERAGE_TOLERANCE=0.08``。若用双侧偏差，``k=8``（coverage=1.0，
    最保守、最不会骗人）的偏差 0.100 会被判失败，而 ``k=7``（0.875）
    反而通过——等于奖励「刚好偏一点」、惩罚保守，与 16.2 防「假装很确定」
    的本意相反。因此判据必须是**单侧**：只罚欠覆盖。
    """

    report = _build_report(NOW, _coverage_only_bad(), 0, 30, None)

    assert report.ece == pytest.approx(0.0, abs=1e-9)
    assert report.coverage == pytest.approx(1.0)
    # 过覆盖仍然算「偏差大」，但它是**保守**方向 -> 不降级，只留 note
    assert report.status is CalibrationStatus.CALIBRATED
    assert any("coverage_over" in reason for reason in report.downgrade_reasons)


def test_undercoverage_gate_thresholds() -> None:
    """单侧判据的阈值边界（直接测助手，不依赖能否构造出纯覆盖率场景）。

    ``_undercoverage`` / ``_overcoverage`` 的边界必须与
    ``NOMINAL_COVERAGE ± COVERAGE_TOLERANCE`` 严格一致。
    """

    from app.modules.cognitive.calibration_monitor import (
        NOMINAL_COVERAGE,
        _overcoverage,
        _undercoverage,
    )

    lower = NOMINAL_COVERAGE - COVERAGE_TOLERANCE  # 0.82
    upper = NOMINAL_COVERAGE + COVERAGE_TOLERANCE  # 0.98

    # 欠覆盖：危险方向 -> 应降级
    assert _undercoverage(0.0) is True
    assert _undercoverage(lower - 1e-9) is True
    assert _undercoverage(lower) is False          # 恰好达标不算欠
    assert _undercoverage(0.90) is False

    # 过覆盖：保守方向 -> 不降级
    assert _overcoverage(1.0) is True
    assert _overcoverage(upper + 1e-9) is True
    assert _overcoverage(upper) is False
    assert _overcoverage(0.90) is False

    # None 两侧都不算（无数据可判）
    assert _undercoverage(None) is False
    assert _overcoverage(None) is False


def test_coverage_and_ece_are_usually_aligned() -> None:
    """覆盖率与 ECE 通常同向：ECE 过关时预测≈实测率，区间必然覆盖它。

    所以「仅覆盖率触发降级」的场景很罕见——这也是为什么本文件用
    ``_undercoverage`` 单元测试锁定阈值，而不是硬造一个构造不出来的报告。
    ECE 明显偏离时覆盖率也会偏离，两者一起触发降级（本测试的
    ``_overconfident`` 场景即是）。
    """

    report = _build_report(NOW, _overconfident(), 0, 30, None)
    assert report.status is CalibrationStatus.UNCALIBRATED
    # 过度自信（预测 0.9 实际 0.6）会同时打穿 ECE 与覆盖
    assert report.ece > ECE_ABS_LIMIT


def test_monitor_marks_calibrated_only_when_all_gates_pass() -> None:
    """全部门槛真的过了才给 ``calibrated``（不是默认值）。"""

    report = _build_report(NOW, _well_calibrated(), 0, 30, None)

    assert report.ece == pytest.approx(0.03, abs=1e-9)
    assert report.ece <= ECE_ABS_LIMIT
    assert report.coverage == pytest.approx(0.9, abs=1e-9)
    assert report.coverage_deviation == pytest.approx(0.0, abs=1e-9)
    assert report.status is CalibrationStatus.CALIBRATED
    assert report.downgrade_reasons == ()
    # 分层也必须是干净的（否则条件覆盖会把状态打回 uncalibrated）
    assert report.by_stratum


def test_monitor_downgrades_on_conditional_coverage_failure() -> None:
    """边际覆盖过关、某一层条件覆盖不过 -> 仍判 ``uncalibrated``。"""

    good = _well_calibrated(per_bin=1000)
    # 30 条「凌晨」观测：预测 0.05、实际全为 1，区间装不下 -> 该层覆盖率 0；
    # 权重小到不足以把边际 ECE 顶过 0.05，所以只有条件覆盖能抓到它。
    bad = [_obs(0.05, 1.0, hour=3, n=200) for _ in range(MIN_COVERAGE_SAMPLE)]
    report = _build_report(NOW, good + bad, 0, 30, None)

    assert report.ece <= ECE_ABS_LIMIT, "边际 ECE 必须先过关"
    assert report.coverage_deviation <= COVERAGE_TOLERANCE, "边际覆盖必须先过关"
    assert report.status is CalibrationStatus.UNCALIBRATED
    assert any(
        reason.startswith("conditional_coverage_under[")
        for reason in report.downgrade_reasons
    )


# ------------------------------------------------ ④ 作业接线与行为规律回填
async def _seed_attempt_events(
    db: Database, user_id: UUID, space_id: UUID, n: int, *, moment_of, ok: bool = True
) -> None:
    from app.modules.cognitive.sources import ATTEMPT_EVENTS_READ

    async with db.session() as session:
        for index in range(n):
            await session.execute(
                ATTEMPT_EVENTS_READ.insert().values(
                    attempt_id=uuid4(),
                    space_id=space_id,
                    user_id=user_id,
                    question_id=uuid4(),
                    question_version=1,
                    client_attempt_id=uuid4(),
                    knowledge_point_id=None,
                    evidence_type="E1",
                    hint_level_used="L0",
                    viewed_solution_before_answer=False,
                    is_correct=ok,
                    duration_ms=60_000,
                    is_retest=False,
                    evidence_weight=1.0,
                    weight_source="v1_prior",
                    created_at=moment_of(index),
                )
            )


def test_job_maps_insufficient_data_to_uncalibrated_for_output() -> None:
    """输出策略：``insufficient_data`` 降级为 ``uncalibrated``（防自锁）。

    任务书要求 ``insufficient_data -> abstained``；但若作业层照搬，台账里
    永远只有 abstained（无 ``p_done``）-> 永远配不上对 -> 校准样本永远长不
    出来。所以作业层把它降级为「未校准、只给区间」，``predict`` 侧仍保留
    ``abstained`` 契约（见降级矩阵第 5 行）。
    """

    assert (
        DailyLearningJob._calibration_for_output(
            CalibrationStatus.INSUFFICIENT_DATA
        )
        is CalibrationStatus.UNCALIBRATED
    )
    assert (
        DailyLearningJob._calibration_for_output(CalibrationStatus.CALIBRATED)
        is CalibrationStatus.CALIBRATED
    )


@pytest.mark.asyncio
async def test_job_passes_calibrated_status_into_predict(
    db: Database, monkeypatch
) -> None:
    """monitor 说 ``calibrated`` -> 台账里的记录必须是 ``point_with_interval``。"""

    from app.modules.cognitive import calibration_monitor as monitor_module

    async def _fake_evaluate(self, *, as_of=None, min_pairs=30):
        return CalibrationReport(
            as_of=as_of or NOW,
            status=CalibrationStatus.CALIBRATED,
            ece=0.01,
            mce=0.02,
            brier=0.1,
            coverage=0.9,
            coverage_deviation=0.0,
            n_pairs=100,
            by_stratum={},
            downgrade_reasons=(),
        )

    monkeypatch.setattr(
        monitor_module.CalibrationMonitor, "evaluate", _fake_evaluate
    )

    user_id, space_id = uuid4(), uuid4()
    await _seed_attempt_events(
        db, user_id, space_id, 40, moment_of=lambda i: NOW - timedelta(hours=40 - i)
    )
    await _seed_task(
        db, user_id, space_id, status="pending", due_at=NOW + timedelta(hours=12)
    )

    report = await DailyLearningJob(db).run(as_of=NOW, user_ids=[user_id])

    assert report.calibration_status == CalibrationStatus.CALIBRATED.value
    assert report.calibration_ece == pytest.approx(0.01)

    records = await InferenceLedgerRepository(db).list(
        _ctx(user_id, space_id), limit=50
    )
    tasks = [
        item
        for item in records.items
        if item.task_type.value == "task_completion_probability"
    ]
    assert len(tasks) == 1
    assert tasks[0].output_mode is OutputMode.POINT_WITH_INTERVAL
    assert tasks[0].uncertainty.calibration.status is CalibrationStatus.CALIBRATED


@pytest.mark.asyncio
async def test_behavior_pattern_outcome_is_backfilled_from_later_events(
    db: Database,
) -> None:
    """行为规律的 outcome 用 ``computed_at`` 之后的同维度事件重算（已实现）。"""

    user_id, space_id = uuid4(), uuid4()
    computed_at = NOW - timedelta(hours=6)  # 14:00
    morning = datetime(2026, 1, 10, 9, tzinfo=UTC)  # 上午6-12 桶
    afternoon = datetime(2026, 1, 10, 13, tzinfo=UTC)  # 下午12-18 桶

    # 历史：上午 10 条只对 1 条（率 0.1）、下午 5 条全对（率 1.0）→ 总体 0.4，
    # 偏离最大的是「下午12-18」（gap 0.6），因此该维度产出的是下午那条。
    history = [
        _event(index, ok=index == 0, moment=morning - timedelta(minutes=index + 1))
        for index in range(10)
    ] + [
        _event(index, ok=True, moment=afternoon - timedelta(minutes=index + 1))
        for index in range(5)
    ]
    records = behavior_pattern.discover(
        user_id=user_id,
        events=history,
        as_of=computed_at,
        computed_at=computed_at,
    )
    assert records, "至少应产出一条规律（hour_bucket）"
    repo = InferenceLedgerRepository(db)
    for record in records:
        await repo.insert(_ctx(user_id, space_id), record)

    # computed_at 之后：下午桶里全部答错 -> 该规律的实际率应为 0
    later_start = datetime(2026, 1, 10, 16, tzinfo=UTC)
    await _seed_attempt_events(
        db,
        user_id,
        space_id,
        10,
        moment_of=lambda index: later_start + timedelta(minutes=index),
        ok=False,
    )

    async with db.session() as session:
        monitor = CalibrationMonitor(db)
        rows = await monitor._ledger_rows(session, NOW)
        observations, skipped = await monitor._pattern_observations(session, rows)

    afternoon_pairs = [
        item for item in observations if item.subject_id == "下午12-18"
    ]
    assert afternoon_pairs, "下午桶的历史全对，预测应接近 1.0"
    assert afternoon_pairs[0].predicted >= 0.99
    assert afternoon_pairs[0].outcome == pytest.approx(0.0)
    assert skipped >= 1, "上午桶没有后续样本，应被跳过而不是编造"


# ==================================== ⑤ 审计补强：重复配对与版本隔离
def test_monitor_gates_only_current_model_version() -> None:
    """换版本后旧记录仍 active：判定不得把上一代的坏校准算到这一代头上。"""

    old_version = [_obs(0.5, 1.0 if index < 50 else 0.0, version="1.0.0") for index in range(20)]
    new_version = [_obs(0.9, 1.0 if index < int(40 * 0.6) else 0.0, version="2.0.0") for index in range(40)]

    report = _build_report(NOW, old_version + new_version, 0, 30, None)

    assert report.evaluated_version == "2.0.0"
    assert report.n_pairs == 40, "只有当前版本参与判定"
    assert report.other_version_pairs == 20
    assert report.status is CalibrationStatus.UNCALIBRATED
    assert report.ece == pytest.approx(0.3, abs=1e-9), "按 2.0.0 自己算 ECE，不被 1.0.0 稀释"
    # 旧版本仍出现在分层里（可对比，但不参与判定）
    assert "model_version:1.0.0" in report.by_stratum
    assert "model_version:2.0.0" in report.by_stratum


@pytest.mark.asyncio
async def test_monitor_ignores_stale_duplicate_of_same_series(db: Database) -> None:
    """``stale`` 与新 ``active`` 并列时，只算 active（否则同一 outcome 重复计入）。"""

    from sqlalchemy import update

    from app.modules.cognitive.models import InferenceLedger

    user_id, space_id = uuid4(), uuid4()
    task_id = await _seed_task(
        db, user_id, space_id, status="done", due_at=NOW - timedelta(hours=4),
        completed_at=NOW - timedelta(hours=2),
    )
    await _seed_inference(
        db, user_id, space_id, task_id, computed_at=NOW - timedelta(hours=3)
    )
    # 模拟「检出变化 -> 旧记录置 stale」：stale 不会被新写入 supersede，
    # 于是它与新 active 并存（真实链路见 jobs._learn_user）。
    async with db.session() as session:
        await session.execute(
            update(InferenceLedger)
            .where(InferenceLedger.user_id == user_id)
            .values(status="stale")
        )
    await _seed_inference(
        db, user_id, space_id, task_id, computed_at=NOW - timedelta(hours=1)
    )

    report = await CalibrationMonitor(db).evaluate(as_of=NOW)

    assert report.n_pairs == 1, "同一 series 只能贡献一对"
    assert report.skipped == 0
