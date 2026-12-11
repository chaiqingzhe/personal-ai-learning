"""T6 特征与删失：证据阶段边界、effective_n、删失三态、provenance 三态。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.modules.cognitive.censoring import (
    CENSORING_VERSION,
    derive_censoring,
)
from app.modules.cognitive.enums import EvidenceStage
from app.modules.cognitive.features import (
    ABSENT,
    FALLBACK,
    PARSED,
    EventView,
    count_effective_evidence,
    derive_behavior_features,
    derive_evidence_stage,
    derive_task_features,
    wilson_interval,
)

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


def _event(**overrides) -> EventView:
    data = dict(
        event_id=uuid4(),
        question_id=uuid4(),
        knowledge_point_id=uuid4(),
        evidence_type="E1",
        is_correct=True,
        hint_level="L0",
        duration_ms=60_000,
        is_retest=False,
        created_at=NOW,
    )
    data.update(overrides)
    return EventView(**data)


# ---------------------------------------------------------------- 证据阶段
@pytest.mark.parametrize(
    ("effective_n", "expected"),
    [
        (0.0, EvidenceStage.S0),
        (1.0, EvidenceStage.S1),
        (4.0, EvidenceStage.S1),
        (5.0, EvidenceStage.S2),
        (15.0, EvidenceStage.S2),
        (16.0, EvidenceStage.S3),
        (40.0, EvidenceStage.S3),
        (41.0, EvidenceStage.S4),
        (500.0, EvidenceStage.S4),
    ],
)
def test_evidence_stage_boundaries(effective_n: float, expected: EvidenceStage) -> None:
    """T6：S0-S4 边界（含端点）与任务书 A.4 一致。"""

    assert derive_evidence_stage(effective_n) is expected


def test_negative_effective_n_treated_as_zero() -> None:
    assert derive_evidence_stage(-5.0) is EvidenceStage.S0


# ------------------------------------------------------------ effective_n
def test_only_independent_types_counted() -> None:
    """只有 E1/E4/E5 计入有效样本；E2/E3/E6 不计。"""

    events = [
        _event(evidence_type="E1"),
        _event(evidence_type="E4"),
        _event(evidence_type="E5"),
        _event(evidence_type="E2"),
        _event(evidence_type="E3"),
        _event(evidence_type="E6"),
    ]
    count, weight = count_effective_evidence(events)
    assert count == 3
    assert weight == pytest.approx(1.00 + 0.90 + 0.95, rel=1e-9)


def test_corrected_event_excluded() -> None:
    """更正事件指向的原事件不再计入。"""

    original = _event(evidence_type="E1")
    correction = _event(
        evidence_type="E1",
        corrects_attempt_id=original.event_id,
        is_correct=False,
    )
    count, _ = count_effective_evidence([original, correction])
    assert count == 1


def test_explicit_weight_wins() -> None:
    """显式 evidence_weight 优先于权威表。"""

    _, weight = count_effective_evidence(
        [_event(evidence_type="E1", evidence_weight=0.5)]
    )
    assert weight == pytest.approx(0.5)


# ---------------------------------------------------------------- 删失
def test_censoring_unavailable_when_due_at_missing() -> None:
    """due_at 缺失 → available=False，censored 必须保持 None。"""

    result = derive_censoring(
        due_at=None,
        completed_at=None,
        status="pending",
        created_at=NOW - timedelta(days=1),
        as_of=NOW,
    )
    assert result.available is False
    assert result.censored is None
    assert "due_at" in (result.reason or "")
    assert result.censoring_version == CENSORING_VERSION


def test_censoring_unavailable_when_created_at_missing() -> None:
    result = derive_censoring(
        due_at=NOW,
        completed_at=None,
        status="pending",
        created_at=None,
        as_of=NOW,
    )
    assert result.available is False
    assert "created_at" in (result.reason or "")


def test_censoring_false_when_done() -> None:
    created = NOW - timedelta(hours=10)
    result = derive_censoring(
        due_at=NOW,
        completed_at=NOW - timedelta(hours=4),
        status="done",
        created_at=created,
        as_of=NOW,
    )
    assert result.available is True
    assert result.censored is False
    assert result.observed_hours == pytest.approx(6.0)
    assert result.usable_as_duration is True


def test_censoring_true_when_overdue() -> None:
    created = NOW - timedelta(days=2)
    result = derive_censoring(
        due_at=NOW - timedelta(hours=1),
        completed_at=None,
        status="pending",
        created_at=created,
        as_of=NOW,
    )
    assert result.censored is True
    assert result.is_lower_bound is True
    assert result.observed_hours == pytest.approx(48.0)
    assert result.usable_as_duration is False


def test_censoring_none_when_not_due() -> None:
    result = derive_censoring(
        due_at=NOW + timedelta(days=3),
        completed_at=None,
        status="pending",
        created_at=NOW - timedelta(hours=1),
        as_of=NOW,
    )
    assert result.available is True
    assert result.censored is None


def test_censoring_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError):
        derive_censoring(
            due_at=datetime(2026, 1, 10, 12),
            completed_at=None,
            status="pending",
            created_at=NOW,
            as_of=NOW,
        )


# ------------------------------------------------------ task 特征 provenance
def test_task_features_marks_absent_when_due_at_missing() -> None:
    bundle = derive_task_features(
        task_due_at=None,
        task_created_at=None,
        task_status="pending",
        task_type="new",
        events=[],
        prior_rate=None,
        as_of=NOW,
    )
    assert bundle.provenance["due_urgency_hours"] == ABSENT
    assert bundle.provenance["past_completion_rate"] == FALLBACK
    assert bundle.provenance["recent_accuracy"] == FALLBACK
    assert bundle.is_absent("due_urgency_hours") is True


def test_task_features_parsed_when_data_present() -> None:
    events = [_event(is_correct=index % 2 == 0) for index in range(10)]
    bundle = derive_task_features(
        task_due_at=NOW + timedelta(hours=24),
        task_created_at=NOW - timedelta(days=1),
        task_status="pending",
        task_type="new",
        events=events,
        prior_rate=None,
        as_of=NOW,
    )
    assert bundle.provenance["due_urgency_hours"] == PARSED
    assert bundle.provenance["past_completion_rate"] == PARSED
    assert bundle.n_effective == 10
    assert bundle.effective_n == pytest.approx(10.0)


def test_task_features_duration_absent_when_no_duration() -> None:
    events = [_event(duration_ms=None) for _ in range(3)]
    bundle = derive_task_features(
        task_due_at=NOW + timedelta(hours=1),
        task_created_at=NOW,
        task_status="pending",
        task_type="new",
        events=events,
        prior_rate=None,
        as_of=NOW,
    )
    assert bundle.provenance["avg_duration_minutes"] == ABSENT


# ---------------------------------------------------------- 行为特征与区间
def test_behavior_features_empty_returns_empty_bundle() -> None:
    bundle = derive_behavior_features(events=[], as_of=NOW)
    assert bundle.total_n == 0
    assert bundle.strata == ()


def test_behavior_features_four_dimensions() -> None:
    events = [_event(is_correct=index % 2 == 0) for index in range(12)]
    bundle = derive_behavior_features(events=events, as_of=NOW)
    dimensions = {item.dimension for item in bundle.strata}
    assert "hour_bucket" in dimensions
    assert "weekday" in dimensions
    assert "hint_reliance" in dimensions


def test_wilson_interval_properties() -> None:
    lower, upper = wilson_interval(7, 10)
    assert 0.0 <= lower <= 0.7 <= upper <= 1.0
    assert lower < upper

    empty_lower, empty_upper = wilson_interval(0, 0)
    assert (empty_lower, empty_upper) == (0.0, 1.0)
