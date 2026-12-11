"""T1 契约与字段校验：缺版本拒绝、必填区间、abstained 语义、caveats 强制。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.modules.cognitive.contracts import (
    EvidenceRefModel,
    EvidenceSufficiency,
    InferenceRecordCreate,
    InferenceSubject,
    InferenceUncertainty,
    ModelIdentity,
    NumericInterval,
    ProbabilityPrediction,
    ScopeSpec,
)
from app.modules.cognitive.enums import (
    AbstainReason,
    CaveatCode,
    InferenceTaskType,
    OutputMode,
)

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)
DIGEST = "a" * 64


def _model(**overrides) -> ModelIdentity:
    data = dict(
        model_name="m",
        model_version="1",
        feature_version="f",
        algorithm_version="a",
        schema_version=1,
    )
    data.update(overrides)
    return ModelIdentity(**data)


def _base(**overrides) -> dict:
    data = dict(
        task_type=InferenceTaskType.TASK_COMPLETION_PROBABILITY,
        subject=InferenceSubject(type="task", id="t1"),
        scope=ScopeSpec(),
        output_mode=OutputMode.POINT_WITH_INTERVAL,
        evidence_stage="S3",
        abstain_reason=None,
        value=ProbabilityPrediction(
            p_done=0.6,
            interval=NumericInterval(level=0.9, lower=0.5, upper=0.7),
        ),
        uncertainty=InferenceUncertainty(),
        evidence_sufficiency=EvidenceSufficiency(
            n=20, effective_n=20.0, min_required=5, sufficient=True
        ),
        evidence_ref=EvidenceRefModel(
            kind="event_set",
            event_ids=(str(uuid4()),),
            count=1,
            scope_hash=DIGEST,
        ),
        model=_model(),
        as_of=NOW,
        computed_at=NOW + timedelta(minutes=1),
        caveats=(CaveatCode.NOT_AUTHORITATIVE_MASTERY.value,),
        scope_hash=DIGEST,
        evidence_scope_hash=DIGEST,
        inference_key="b" * 64,
        series_key="c" * 64,
    )
    data.update(overrides)
    return data


def test_valid_record_accepted() -> None:
    record = InferenceRecordCreate(**_base())
    assert record.task_type is InferenceTaskType.TASK_COMPLETION_PROBABILITY


def test_missing_version_rejected() -> None:
    """T1：缺任一版本字段必须拒绝。"""

    for field in (
        "model_name",
        "model_version",
        "feature_version",
        "algorithm_version",
    ):
        with pytest.raises(ValidationError):
            ModelIdentity(
                **{
                    "model_name": "m",
                    "model_version": "1",
                    "feature_version": "f",
                    "algorithm_version": "a",
                    "schema_version": 1,
                    field: "",
                }
            )


def test_probability_requires_interval() -> None:
    """T1：概率类缺区间必须拒绝。"""

    with pytest.raises(ValidationError):
        ProbabilityPrediction(p_done=0.5)  # type: ignore[call-arg]


def test_point_must_lie_in_interval() -> None:
    with pytest.raises(ValidationError):
        ProbabilityPrediction(
            p_done=0.9,
            interval=NumericInterval(level=0.9, lower=0.1, upper=0.5),
        )


def test_abstained_requires_reason_and_no_value() -> None:
    """T1：abstained 必须带原因且不得携带 value。"""

    with pytest.raises(ValidationError):
        InferenceRecordCreate(
            **_base(output_mode=OutputMode.ABSTAINED, value=None, abstain_reason=None)
        )
    with pytest.raises(ValidationError):
        InferenceRecordCreate(
            **_base(
                output_mode=OutputMode.ABSTAINED,
                abstain_reason=AbstainReason.INSUFFICIENT_DATA,
            )
        )


def test_abstained_valid_shape() -> None:
    record = InferenceRecordCreate(
        **_base(
            output_mode=OutputMode.ABSTAINED,
            value=None,
            abstain_reason=AbstainReason.CENSORING_UNAVAILABLE,
        )
    )
    assert record.abstain_reason is AbstainReason.CENSORING_UNAVAILABLE
    assert record.value is None


def test_missing_mastery_caveat_rejected() -> None:
    """DP-6：caveats 必须含 not_authoritative_mastery。"""

    with pytest.raises(ValidationError):
        InferenceRecordCreate(**_base(caveats=()))


def test_behavior_pattern_requires_descriptive_caveat() -> None:
    with pytest.raises(ValidationError):
        InferenceRecordCreate(
            **_base(
                task_type=InferenceTaskType.BEHAVIOR_PATTERN,
                value=None,
                output_mode=OutputMode.ABSTAINED,
                abstain_reason=AbstainReason.INSUFFICIENT_DATA,
                caveats=(CaveatCode.NOT_AUTHORITATIVE_MASTERY.value,),
            )
        )


def test_reserved_task_type_rejected() -> None:
    """V1 预留类型禁止写入。"""

    with pytest.raises(ValidationError):
        InferenceRecordCreate(
            **_base(
                task_type=InferenceTaskType.PREFERENCE,
                value=None,
                output_mode=OutputMode.ABSTAINED,
                abstain_reason=AbstainReason.POLICY_BLOCKED,
            )
        )


def test_task_value_pair_enforced() -> None:
    """task_type 与 result_kind 必须配对：错配必须拒绝。"""

    # behavior_pattern 配 probability_prediction -> 错配
    with pytest.raises(ValidationError):
        InferenceRecordCreate(
            **_base(
                task_type=InferenceTaskType.BEHAVIOR_PATTERN,
                caveats=(
                    CaveatCode.NOT_AUTHORITATIVE_MASTERY.value,
                    CaveatCode.DESCRIPTIVE_NOT_CAUSAL.value,
                ),
            )
        )

    # task_completion_probability 配 pattern_finding -> 错配
    from app.modules.cognitive.contracts import PatternFinding

    with pytest.raises(ValidationError):
        InferenceRecordCreate(
            **_base(
                task_type=InferenceTaskType.TASK_COMPLETION_PROBABILITY,
                value=PatternFinding(
                    dimension="hour_bucket",
                    stratum="night",
                    metric_name="success_rate",
                    observed_rate=0.5,
                    baseline_rate=0.6,
                    interval=NumericInterval(level=0.9, lower=0.3, upper=0.7),
                    support_n=10,
                    pattern_state="candidate",
                ),
            )
        )


def test_reserved_caveat_rejected() -> None:
    with pytest.raises(ValidationError):
        InferenceRecordCreate(**_base(caveats=("made_up_caveat",)))
