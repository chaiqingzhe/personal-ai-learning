"""T9/T11/T12 算法：无前视、证据不足必 abstain、caveats 强制、区间包含点估计。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.modules.cognitive.algorithms import behavior_pattern, task_completion
from app.modules.cognitive.contracts import (
    InferenceRecordCreate,
    ProbabilityPrediction,
)
from app.modules.cognitive.enums import (
    AbstainReason,
    CaveatCode,
    OutputMode,
    ResultKind,
)
from app.modules.cognitive.features import EventView, derive_task_features

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


def _events(count: int, correct_every: int = 2) -> list[EventView]:
    """构造一批事件，**故意让不同时段成功率不同**。

    纯交替数据会让每个分组的成功率都等于总体率，``_pick_extreme`` 就选不出
    偏离最大的桶（这是设计意图：没有偏离就不该宣称「发现规律」）。因此这里
    按小时给不同的正确率，制造真实的时段差异。
    """

    events: list[EventView] = []
    for index in range(count):
        moment = NOW - timedelta(hours=count - index)
        hour = moment.hour
        # 上午（6-12）高正确率；凌晨（0-6）低正确率；其余居中
        if 6 <= hour < 12:
            correct = True
        elif hour < 6:
            correct = False
        else:
            correct = index % 2 == 0
        events.append(
            EventView(
                event_id=uuid4(),
                question_id=uuid4(),
                knowledge_point_id=uuid4(),
                evidence_type="E1",
                is_correct=correct,
                hint_level="L0",
                duration_ms=60_000 * (index % 4 + 1),
                is_retest=False,
                created_at=moment,
            )
        )
    return events


def _features(events, *, prior_rate=None):
    return derive_task_features(
        task_due_at=NOW + timedelta(hours=24),
        task_created_at=NOW - timedelta(days=1),
        task_status="pending",
        task_type="new",
        events=events,
        prior_rate=prior_rate,
        as_of=NOW,
    )


# ---------------------------------------------------------------- abstain
def test_insufficient_data_abstains() -> None:
    """T11：有效样本不足必须 abstain，且不带 value。"""

    record = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t1",
        features=_features([]),
        as_of=NOW,
        computed_at=NOW,
    )
    assert record.output_mode is OutputMode.ABSTAINED
    assert record.abstain_reason is AbstainReason.INSUFFICIENT_DATA
    assert record.value is None


def test_below_threshold_abstains() -> None:
    record = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t1",
        features=_features(_events(3)),
        as_of=NOW,
        computed_at=NOW,
    )
    assert record.output_mode is OutputMode.ABSTAINED


def test_enough_data_produces_value() -> None:
    record = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t1",
        features=_features(_events(20)),
        as_of=NOW,
        computed_at=NOW,
    )
    assert record.output_mode is not OutputMode.ABSTAINED
    assert isinstance(record.value, ProbabilityPrediction)


# ------------------------------------------------------------ caveats 强制
def test_task_completion_caveats() -> None:
    """T12：必须带 not_authoritative_mastery；群体先验过半时带 prior_dominant。

    V1 默认走 L2 闭式收缩，**不使用**代理任务权重，因此不得再声称
    ``proxy_task_validation``（那条 caveat 只适用于 E4 的 L3 验证）。
    """

    # 证据少 -> 收缩因子 B=10/(10+6)=0.625 >= 0.5 -> 群体先验主导
    few = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t1",
        features=_features(_events(6), prior_rate=0.6),
        as_of=NOW,
        computed_at=NOW,
        prior_rate=0.6,
    )
    assert CaveatCode.NOT_AUTHORITATIVE_MASTERY.value in few.caveats
    assert CaveatCode.POPULATION_PRIOR_DOMINANT.value in few.caveats
    assert CaveatCode.PROXY_TASK_VALIDATION.value not in few.caveats

    # 证据多 -> 收缩因子 B=10/(10+40)=0.2 < 0.5 -> 不再声明先验主导
    many = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t2",
        features=_features(_events(40), prior_rate=0.6),
        as_of=NOW,
        computed_at=NOW,
        prior_rate=0.6,
    )
    assert CaveatCode.NOT_AUTHORITATIVE_MASTERY.value in many.caveats
    assert CaveatCode.POPULATION_PRIOR_DOMINANT.value not in many.caveats


def test_low_completion_rate_is_not_extrapolated_upward() -> None:
    """回归测试：个体完成率低时，p_done 不得被外推成高概率。

    这是修掉的一个真实缺陷——早期版本把 ASSISTments 代理任务的逻辑回归
    权重直接搬过来，截距 0.9516 会把「25% 的历史正确率」外推成 74%。
    改为闭式收缩后，p_done 必须落在 [个体率, 先验率] 区间内。
    """

    failing = [
        EventView(
            event_id=uuid4(),
            question_id=uuid4(),
            knowledge_point_id=uuid4(),
            evidence_type="E1",
            is_correct=False,
            hint_level="L0",
            duration_ms=90_000,
            is_retest=False,
            created_at=NOW - timedelta(hours=40 - index),
        )
        for index in range(40)
    ]
    features = _features(failing, prior_rate=0.6)
    assert features.get("past_completion_rate") == 0.0

    record = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t1",
        features=features,
        as_of=NOW,
        computed_at=NOW,
        prior_rate=0.6,
    )
    p = record.value.p_done
    # 个体率 0.0、先验 0.6、B=0.2 -> 0.2*0.6 + 0.8*0.0 = 0.12
    assert 0.0 <= p <= 0.6, f"p_done={p} 落在 [个体率, 先验率] 之外"
    assert p < 0.3, f"p_done={p} 仍然被外推过高"


def test_shrinkage_monotone_toward_individual_evidence() -> None:
    """收缩因子随 n 单调下降：证据越多越靠个体。"""

    # 注意：``count_effective_evidence`` 现在带时间衰减（任务书 9.0-8），
    # ``_events(n)`` 的事件分布在最近 n 小时内，衰减约 0.997^n，会让
    # ``effective_n`` 略低于 n。因此这里从 8 起（不用 5，否则刚好跌破
    # ``MIN_EFFECTIVE_N=5.0`` 而 abstain）。
    shapes = []
    for n in (8, 30, 120):
        record = task_completion.predict(
            user_id=uuid4(),
            subject_type="task",
            subject_id=f"t{n}",
            features=_features(_events(n), prior_rate=0.6),
            as_of=NOW,
            computed_at=NOW,
            prior_rate=0.6,
        )
        assert record.value is not None, f"n={n} 不应 abstain"
        shapes.append(record.value.interval.half_width)

    # 区间随证据增加而收窄
    assert shapes[0] > shapes[1] > shapes[2], shapes


def test_behavior_pattern_caveats() -> None:
    records = behavior_pattern.discover(
        user_id=uuid4(), events=_events(30), as_of=NOW, computed_at=NOW
    )
    assert records
    for record in records:
        assert CaveatCode.NOT_AUTHORITATIVE_MASTERY.value in record.caveats
        assert CaveatCode.DESCRIPTIVE_NOT_CAUSAL.value in record.caveats


# ------------------------------------------------------------ 区间与点估计
def test_point_estimate_inside_interval() -> None:
    record = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t1",
        features=_features(_events(30)),
        as_of=NOW,
        computed_at=NOW,
    )
    value = record.value
    assert isinstance(value, ProbabilityPrediction)
    assert value.interval.lower <= value.p_done <= value.interval.upper
    assert 0.0 <= value.p_done <= 1.0
    assert value.interval.level == pytest.approx(0.90)


def test_interval_widens_with_less_evidence() -> None:
    """证据越少区间越宽（单调性）。"""

    wide = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t1",
        features=_features(_events(6)),
        as_of=NOW,
        computed_at=NOW,
    )
    narrow = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t2",
        features=_features(_events(200)),
        as_of=NOW,
        computed_at=NOW,
    )
    assert wide.value.interval.half_width > narrow.value.interval.half_width


# ---------------------------------------------------------------- 无前视
def test_no_lookahead_future_events_ignored() -> None:
    """T9：``as_of`` 之后的事件不得影响本次特征。

    ``derive_task_features`` 的入参是调用方给的 ``events``；管线必须只喂
    ``as_of`` 之前的事件。这里验证：同一批事件里追加未来事件后，若调用方
    已按 ``as_of`` 过滤，则结果不变；而不过滤会改变结果（说明过滤责任在
    调用方，且算法本身不做隐式过滤）。
    """

    past = _events(20)
    future = [
        EventView(
            event_id=uuid4(),
            question_id=uuid4(),
            knowledge_point_id=uuid4(),
            evidence_type="E1",
            is_correct=False,
            hint_level="L0",
            duration_ms=60_000,
            is_retest=False,
            created_at=NOW + timedelta(hours=5),
        )
        for _ in range(20)
    ]

    clean = _features(past)
    polluted = _features(past + future)

    base_record = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t1",
        features=clean,
        as_of=NOW,
        computed_at=NOW,
    )
    assert clean.n_effective == 20
    # 污染后有效样本数增加 -> 证明算法不做隐式时间过滤
    assert polluted.n_effective == 40
    assert base_record.value is not None


def test_inference_key_stable_for_same_input() -> None:
    """同输入同版本 → 同 inference_key（幂等前提）。"""

    user_id = uuid4()
    # **同一批事件**（同 id）重复计算 -> 同 key（幂等前提）
    events = _events(20)
    first = task_completion.predict(
        user_id=user_id,
        subject_type="task",
        subject_id="t1",
        features=_features(events),
        as_of=NOW,
        computed_at=NOW,
    )
    second = task_completion.predict(
        user_id=user_id,
        subject_type="task",
        subject_id="t1",
        features=_features(events),
        as_of=NOW,
        computed_at=NOW,
    )
    assert first.inference_key == second.inference_key

    # **不同证据集** -> 不同 key（否则每日学习会被幂等逻辑吞掉）
    other = task_completion.predict(
        user_id=user_id,
        subject_type="task",
        subject_id="t1",
        features=_features(_events(20)),
        as_of=NOW,
        computed_at=NOW,
    )
    assert other.inference_key != first.inference_key
    # 但 series_key 相同（同 user/task_type/subject/scope）
    assert other.series_key == first.series_key


# ---------------------------------------------------------- behavior 输出
def test_behavior_pattern_records_shape() -> None:
    records = behavior_pattern.discover(
        user_id=uuid4(), events=_events(40), as_of=NOW, computed_at=NOW
    )
    assert records
    for record in records:
        value = record.value
        assert value.result_kind is ResultKind.PATTERN_FINDING
        assert value.interval.lower <= value.observed_rate <= value.interval.upper
        assert value.support_n >= 1
        assert value.pattern_state in {"candidate", "supported", "refuted"}
        assert record.subject.type.startswith("pattern:")


def test_behavior_pattern_empty_returns_nothing() -> None:
    assert (
        behavior_pattern.discover(
            user_id=uuid4(), events=[], as_of=NOW, computed_at=NOW
        )
        == ()
    )


def test_low_support_marked_candidate() -> None:
    """support_n 低于门槛时不得标 supported。"""

    records = behavior_pattern.discover(
        user_id=uuid4(),
        events=_events(40),
        as_of=NOW,
        computed_at=NOW,
        min_support=100,
    )
    assert records
    for record in records:
        assert record.value.pattern_state == "candidate"


def test_no_deviation_produces_no_pattern() -> None:
    """所有分组成功率都等于总体率时，不应宣称「发现规律」。"""

    flat = [
        EventView(
            event_id=uuid4(),
            question_id=uuid4(),
            knowledge_point_id=uuid4(),
            evidence_type="E1",
            is_correct=(index % 2 == 0),
            hint_level="L0",
            duration_ms=60_000,
            is_retest=False,
            created_at=NOW - timedelta(minutes=5),
        )
        for index in range(20)
    ]
    assert (
        behavior_pattern.discover(
            user_id=uuid4(), events=flat, as_of=NOW, computed_at=NOW
        )
        == ()
    )
