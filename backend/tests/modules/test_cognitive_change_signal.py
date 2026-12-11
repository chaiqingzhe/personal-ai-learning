"""T3 变化信号（任务 2.3 收窄）：只报「变了」，不报「为什么变」，不报掌握度。"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.modules.cognitive.algorithms import change_signal as cs
from app.modules.cognitive.contracts import ChangeDetection
from app.modules.cognitive.enums import (
    AbstainReason,
    CaveatCode,
    OutputMode,
    ResultKind,
)
from app.modules.cognitive.features import EventView

NOW = datetime(2026, 1, 10, 20, tzinfo=UTC)


def _events(outcomes: list[int]) -> list[EventView]:
    total = len(outcomes)
    return [
        EventView(
            event_id=uuid4(),
            question_id=uuid4(),
            knowledge_point_id=uuid4(),
            evidence_type="E1",
            is_correct=bool(y),
            hint_level="L0",
            duration_ms=90_000,
            is_retest=False,
            created_at=NOW - timedelta(hours=total - index),
        )
        for index, y in enumerate(outcomes)
    ]


def test_insufficient_samples_abstains() -> None:
    """前后不足 30 条 → abstain，不硬给结论。"""

    record = cs.detect(
        user_id=uuid4(), events=_events([1] * 30), as_of=NOW, computed_at=NOW
    )
    assert record.output_mode is OutputMode.ABSTAINED
    assert record.abstain_reason is AbstainReason.INSUFFICIENT_DATA
    assert record.value is None


def test_stable_series_does_not_alarm() -> None:
    """平稳序列不得报警（误报控制）。"""

    random.seed(11)
    flat = [1 if random.random() < 0.7 else 0 for _ in range(120)]
    record = cs.detect(
        user_id=uuid4(), events=_events(flat), as_of=NOW, computed_at=NOW
    )
    assert record.value.detected is False


def test_large_drop_is_detected() -> None:
    """明显下滑必须检出。"""

    random.seed(12)
    drop = [1 if random.random() < 0.85 else 0 for _ in range(60)] + [
        1 if random.random() < 0.30 else 0 for _ in range(60)
    ]
    record = cs.detect(
        user_id=uuid4(), events=_events(drop), as_of=NOW, computed_at=NOW
    )
    assert record.value.detected is True
    assert record.value.change_point_at is not None
    assert record.value.metric_after < record.value.metric_before


def test_change_signal_caveats() -> None:
    """必须带 cause_unknown + not_authoritative_mastery。"""

    random.seed(13)
    drop = [1 if random.random() < 0.9 else 0 for _ in range(60)] + [
        1 if random.random() < 0.2 else 0 for _ in range(60)
    ]
    record = cs.detect(
        user_id=uuid4(), events=_events(drop), as_of=NOW, computed_at=NOW
    )
    assert CaveatCode.CAUSE_UNKNOWN.value in record.caveats
    assert CaveatCode.NOT_AUTHORITATIVE_MASTERY.value in record.caveats


def test_change_detection_requires_false_alarm_note() -> None:
    """T1：change_detection 的误报基线说明必填。"""

    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ChangeDetection(detected=True, change_point_at=NOW, detector_name="cusum")


def test_detected_requires_change_point() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ChangeDetection(
            detected=True, detector_name="cusum", false_alarm_note="x"
        )


def test_output_kind_is_change_detection() -> None:
    random.seed(14)
    seq = [1 if random.random() < 0.6 else 0 for _ in range(120)]
    record = cs.detect(
        user_id=uuid4(), events=_events(seq), as_of=NOW, computed_at=NOW
    )
    assert record.value.result_kind is ResultKind.CHANGE_DETECTION


def test_no_mastery_value_is_emitted() -> None:
    """变化信号不得携带任何掌握度数值。"""

    random.seed(15)
    seq = [1 if random.random() < 0.5 else 0 for _ in range(120)]
    record = cs.detect(
        user_id=uuid4(), events=_events(seq), as_of=NOW, computed_at=NOW
    )
    payload = record.value.model_dump()
    forbidden = {"mastery", "mastery_prob", "p_mastery", "knowledge_level"}
    assert forbidden.isdisjoint(payload.keys())


def test_two_proportion_z_monotone() -> None:
    """差距越大 z 越大。"""

    small = cs.two_proportion_z(30, 100, 25, 100)
    large = cs.two_proportion_z(80, 100, 20, 100)
    assert large > small
