"""参数学习（AL2）的代码正确性测试。

**重要**：AL2 当前**未授权**（任务书 1.2），生产默认闸门关闭
（``Settings.cognitive_learning_enabled = False``），因此本文件的测试
**不代表该能力已启用**，只验证「若将来授权，代码是否正确」。

为了让「学习产物落盘 + 回读」这类测试可运行，本文件用 autouse fixture
显式打开闸门；生产代码路径没有这个 fixture。
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _enable_learning_gate(monkeypatch):
    """仅在本测试文件内打开 AL2 闸门（生产默认仍为关闭）。"""

    from app.modules.cognitive.learning import params as params_module

    monkeypatch.setattr(params_module, "learning_allowed", lambda: True)
    yield



import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from app.modules.cognitive.features import EventView
from app.modules.cognitive.learning import (
    bkt,
    calibration,
    dataset,
    metrics,
    params,
    tuning,
)

DAY0 = datetime(2026, 1, 1, tzinfo=UTC)


def _event(moment: datetime, correct: bool, evidence: str = "E1") -> EventView:
    return EventView(
        event_id=uuid4(),
        question_id=uuid4(),
        knowledge_point_id=None,
        evidence_type=evidence,
        is_correct=correct,
        hint_level="L0",
        duration_ms=60_000,
        is_retest=False,
        created_at=moment,
        corrects_attempt_id=None,
        evidence_weight=1.0,
        weight_source="v1_prior",
    )


def _history(
    count: int = 800,
    *,
    night_rate: float = 0.85,
    day_rate: float = 0.35,
    seed: int = 5,
) -> list[EventView]:
    rng = random.Random(seed)
    events: list[EventView] = []
    for index in range(count):
        moment = DAY0 + timedelta(hours=index)
        rate = night_rate if moment.hour >= 18 or moment.hour < 6 else day_rate
        events.append(_event(moment, rng.random() < rate))
    return events


# --------------------------------------------------------------- metrics
def test_metrics_auc_brier_ece_reference_values() -> None:
    assert metrics.auc([0, 0, 1, 1], [0.1, 0.2, 0.8, 0.9]) == pytest.approx(1.0)
    assert metrics.auc([1, 1, 0, 0], [0.1, 0.2, 0.8, 0.9]) == pytest.approx(0.0)
    assert metrics.auc([0, 1], [0.5, 0.5]) == pytest.approx(0.5)
    assert metrics.auc([1, 0, 1, 0], [0.9, 0.8, 0.7, 0.6]) == pytest.approx(0.75)
    assert metrics.brier([1, 0], [0.9, 0.1]) == pytest.approx(0.01)
    assert metrics.ece([1, 0], [1.0, 0.0]) == pytest.approx(0.0)
    assert metrics.ece([1] * 5 + [0] * 5, [0.9] * 10) == pytest.approx(0.4)


def test_metrics_report_is_binned_and_weighted() -> None:
    curve = metrics.calibration_report([1, 0, 1], [0.2, 0.7, 0.9], bins=5)
    assert len(curve) == 3
    assert sum(item.count for item in curve) == 3
    assert all(0.0 <= item.gap <= 1.0 for item in curve)


# ----------------------------------------------------------- calibration
def test_overconfident_model_is_pulled_back() -> None:
    rng = random.Random(7)
    labels = [1 if rng.random() < 0.6 else 0 for _ in range(2000)]
    probs = [0.9] * 2000

    choice = calibration.choose_calibration(labels, probs)
    assert choice.method != "identity"
    assert choice.apply(0.9) == pytest.approx(0.6, abs=0.05)
    assert choice.ece_after < metrics.ece(labels, probs)


def test_calibration_falls_back_to_identity_on_small_samples() -> None:
    choice = calibration.choose_calibration([1, 0, 1], [0.9, 0.5, 0.2])
    assert choice.method == "identity"
    assert choice.n == 3


def test_calibrators_are_monotone_and_roundtrip() -> None:
    rng = random.Random(3)
    labels = [1 if rng.random() < 0.7 else 0 for _ in range(600)]
    probs = [rng.random() for _ in range(600)]

    isotonic = calibration.fit_isotonic(labels, probs)
    values = [isotonic.apply(index / 40) for index in range(41)]
    assert all(
        values[i] <= values[i + 1] + 1e-12 for i in range(len(values) - 1)
    )

    platt = calibration.fit_platt(labels, probs)
    assert platt.slope > 0

    choice = calibration.choose_calibration(labels, probs)
    restored = calibration.CalibrationChoice.from_dict(choice.as_dict())
    assert restored.method == choice.method
    for probe in (0.05, 0.3, 0.5, 0.75, 0.95):
        assert restored.apply(probe) == pytest.approx(choice.apply(probe), abs=1e-9)


# ------------------------------------------------------------------ BKT
def _simulate_bkt(count: int = 300, steps: int = 20, seed: int = 11):
    rng = random.Random(seed)
    truth = bkt.BKTParams(p_init=0.30, p_transit=0.20, p_guess=0.15, p_slip=0.10)
    sequences: list[list[int]] = []
    for _ in range(count):
        mastered = rng.random() < truth.p_init
        sequence: list[int] = []
        for _ in range(steps):
            rate = (1 - truth.p_slip) if mastered else truth.p_guess
            sequence.append(1 if rng.random() < rate else 0)
            if not mastered and rng.random() < truth.p_transit:
                mastered = True
        sequences.append(sequence)
    return truth, sequences


def test_bkt_fit_never_lowers_likelihood() -> None:
    truth, sequences = _simulate_bkt()
    start = bkt.log_likelihood(bkt.BKTParams(), sequences)
    fitted, fitted_ll = bkt.fit_sequences(sequences)
    assert fitted_ll >= start - 1e-6
    assert fitted_ll >= bkt.log_likelihood(truth, sequences) - 1e-6
    assert fitted.p_init == pytest.approx(truth.p_init, abs=0.12)
    assert fitted.p_transit == pytest.approx(truth.p_transit, abs=0.12)


def test_bkt_predicts_in_the_right_direction() -> None:
    truth, sequences = _simulate_bkt()
    fitted, _ = bkt.fit_sequences(sequences)
    after_hits = bkt.predict_correct(fitted, [1] * 6)
    after_misses = bkt.predict_correct(fitted, [0] * 6)
    assert after_hits > after_misses
    assert 0.0 < after_misses < 1.0 and 0.0 < after_hits < 1.0
    assert bkt.predict_correct(truth, []) == pytest.approx(
        truth.p_init * (1 - truth.p_slip) + (1 - truth.p_init) * truth.p_guess
    )


# -------------------------------------------------------------- dataset
def test_dataset_filters_independent_evidence_and_sorts() -> None:
    events = [
        _event(DAY0 + timedelta(hours=2), True, "E1"),
        _event(DAY0 + timedelta(hours=0), False, "E2"),
        _event(DAY0 + timedelta(hours=1), True, "E4"),
        _event(DAY0 + timedelta(hours=3), True, "E5"),
    ]
    samples = dataset.build_samples(events)
    assert [item.evidence_type for item in samples] == ["E4", "E1", "E5"]
    assert samples[0].created_at < samples[1].created_at


def test_walk_forward_has_no_lookahead() -> None:
    samples = dataset.build_samples(_history(60))
    pairs = list(dataset.walk_forward(samples, min_history=20))
    assert len(pairs) == 40
    # 第一条样本只能看到 20 条历史
    assert pairs[0][0].n == 20
    assert pairs[-1][0].n == 59
    # 每步的统计都是快照，互不影响
    assert pairs[0][0].n != pairs[1][0].n


# --------------------------------------------------------------- tuning
def test_tuning_accepts_when_pattern_really_helps() -> None:
    histories = [_history(seed=seed) for seed in (1, 2, 3, 4)]
    result = tuning.tune(histories)
    assert result.n_pairs >= tuning.MIN_PAIRS
    assert result.accepted is True, result.notes
    assert result.min_support in tuning.DEFAULT_CANDIDATES
    assert result.brier <= result.brier_baseline
    assert result.calibration is not None
    assert result.ece < 0.1


def test_tuning_refuses_without_enough_samples() -> None:
    result = tuning.tune([_history(40, seed=9)])
    assert result.accepted is False
    assert result.min_support == params.DEFAULT_MIN_SUPPORT
    assert result.n_pairs < tuning.MIN_PAIRS


def test_tuning_refuses_when_gain_is_noise() -> None:
    """时段差异极弱（0.500 vs 0.505）→ 改善不足护栏要求 → 必须拒绝。"""

    histories = [_history(900, night_rate=0.505, day_rate=0.500, seed=seed) for seed in (31, 32, 33, 34)]
    result = tuning.tune(histories)
    assert result.n_pairs >= tuning.MIN_PAIRS
    assert result.accepted is False, result.notes
    assert result.min_support == params.DEFAULT_MIN_SUPPORT
    assert result.brier == pytest.approx(result.brier_baseline)


def test_tuning_on_no_structure_data_stays_conservative() -> None:
    """无结构数据：要么拒绝，要么把 min_support 调高（学会「少用桶规律」）。

    绝不允许为了 Brier 反而把门檻调低、输出更多未必靠谱的规律。
    """

    rng = random.Random(17)
    histories = [
        [
            _event(DAY0 + timedelta(hours=index), rng.random() < 0.5)
            for index in range(600)
        ]
        for _ in range(4)
    ]
    result = tuning.tune(histories)
    assert result.n_pairs >= tuning.MIN_PAIRS
    assert result.brier <= result.brier_baseline + 1e-9
    # 无结构时最优候选一定更保守，护栏必须拦住
    assert result.accepted is False, result.notes
    assert result.min_support == result.baseline_min_support


# --------------------------------------------------------------- params
def test_learned_params_clamps_and_roundtrips(tmp_path: Path) -> None:
    wild = params.LearnedParams(min_support=999)
    assert wild.clamped().min_support == params.LearnedParams.BOUNDS["min_support"][1]

    original = params.LearnedParams(
        trained_at="2026-01-01T00:00:00+00:00",
        min_support=8,
        metrics={"brier": 0.21},
        notes=("手工构造",),
        accepted=True,
    )
    target = tmp_path / "learned.json"
    params.save(original, target)

    restored = params.load(target)
    assert restored is not None
    assert restored.min_support == 8
    assert restored.metrics["brier"] == pytest.approx(0.21)
    assert restored.fingerprint() == original.fingerprint()


def test_learned_params_tolerates_broken_file(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert params.load(broken) is None
    assert params.load(tmp_path / "missing.json") is None


def test_learned_params_fingerprint_ignores_timestamp() -> None:
    first = params.LearnedParams(min_support=5, trained_at="2026-01-01T00:00:00+00:00")
    second = params.LearnedParams(min_support=5, trained_at="2026-06-01T00:00:00+00:00")
    assert first.fingerprint() == second.fingerprint()
    assert first.fingerprint() != params.LearnedParams(min_support=6).fingerprint()


def test_learned_params_json_is_plain_and_stable(tmp_path: Path) -> None:
    target = tmp_path / "p.json"
    params.save(params.LearnedParams(min_support=5), target)
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["version"] == params.LEARNED_VERSION
    assert payload["min_support"] == 5
    assert payload["trained_at"]


# ---------------------------------------------------- 与每日学习的接线
def test_daily_job_uses_learned_min_support(tmp_path: Path, monkeypatch) -> None:
    """学到的参数必须能影响生产路径（而不是只躺在文件里）。"""

    from app.modules.cognitive import jobs
    from app.modules.cognitive.algorithms import behavior_pattern

    target = tmp_path / "learned_params.json"
    params.save(params.LearnedParams(min_support=9, accepted=True), target)
    monkeypatch.setattr(jobs.learned_params, "PARAMS_PATH", target)

    job = jobs.DailyLearningJob(db=object())  # 只需要 __init__ 读参数
    assert job._learned is not None
    assert job._learned.min_support == 9

    # 未产出学习文件时，行为与改动前一致
    monkeypatch.setattr(jobs.learned_params, "PARAMS_PATH", tmp_path / "absent.json")
    fallback = jobs.DailyLearningJob(db=object())
    assert fallback._learned is None
    assert behavior_pattern.MIN_SUPPORT == 5
