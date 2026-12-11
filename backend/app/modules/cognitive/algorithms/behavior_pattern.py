"""行为规律发现（任务书 2.1，V1 授权算法之二）。

四个维度：

1. ``hour_bucket`` —— 四个时段（凌晨/上午/下午/晚上）
2. ``weekday`` —— 周一至周日
3. ``streak`` —— 连续失败 2+/3+ 后的作答表现
4. ``hint_reliance`` —— L2+ 高提示依赖 vs L0-L1 低依赖

每条输出强制带 ``descriptive_not_causal`` + ``not_authoritative_mastery``：
行为规律是**描述性**的，不是因果结论，也不是权威掌握度。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from app.modules.cognitive.contracts import (
    CalibrationInfo,
    EvidenceRefModel,
    EvidenceSufficiency,
    InferenceRecordCreate,
    InferenceSubject,
    InferenceUncertainty,
    ModelIdentity,
    NumericInterval,
    PatternFinding,
    ScopeSpec,
)
from app.modules.cognitive.enums import (
    CaveatCode,
    EvidenceStage,
    InferenceTaskType,
    OutputMode,
)
from app.modules.cognitive.features import (
    BehaviorFeatureBundle,
    PatternStratum,
    derive_behavior_features,
    wilson_interval,
)
from app.modules.cognitive.ids import (
    evidence_scope_hash as evidence_digest,
    inference_key,
    scope_hash,
    series_key,
)

__all__ = [
    "ALGORITHM_VERSION",
    "DIMENSIONS",
    "FEATURE_VERSION",
    "MIN_SUPPORT",
    "MODEL_NAME",
    "MODEL_VERSION",
    "SUPPORTED_RATE_GAP",
    "discover",
]

ALGORITHM_VERSION = "behavior-pattern-v1"
MODEL_NAME = "cognitive_behavior_pattern"
MODEL_VERSION = "1.0.0"
#: v2：``_group`` 的 ``success_rate`` 从「条数比例」改为「按证据权重 × 时间衰减
#: 加权」（任务书 9.0-4 提示降权 / 9.0-8 时间衰减）。数值口径已变，
#: 按任务书 12 章「升级任何依赖或算法 → 新版本号」升到 v2。
FEATURE_VERSION = "bp-features-v2"

#: 低于此支持度的分组只标 candidate，不标 supported。
MIN_SUPPORT = 5

#: 与总体成功率的差异门槛。
SUPPORTED_RATE_GAP = 0.15

DIMENSIONS: tuple[str, ...] = (
    "hour_bucket",
    "weekday",
    "streak",
    "hint_reliance",
)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _pick_extreme(
    strata: list[PatternStratum], overall: float
) -> PatternStratum | None:
    """选出与总体率偏离最大的分组。"""

    best: PatternStratum | None = None
    best_gap = 0.0
    for item in strata:
        gap = abs(item.success_rate - overall)
        if gap > best_gap:
            best = item
            best_gap = gap
    return best


def _build(
    *,
    user_id: UUID,
    stratum: PatternStratum,
    overall: float,
    total_n: int,
    as_of: datetime,
    computed_at: datetime,
    min_support: int,
    evidence_digest_value: str,
) -> InferenceRecordCreate | None:
    """把单个分组统计转成一条 ``InferenceRecordCreate``。"""

    if stratum.support_n <= 0:
        return None

    successes = round(stratum.success_rate * stratum.support_n)
    lower, upper = wilson_interval(successes, stratum.support_n)
    lower = max(0.0, min(1.0, lower))
    upper = max(0.0, min(1.0, upper))
    observed = max(lower, min(upper, stratum.success_rate))

    gap = abs(observed - overall)
    if stratum.support_n < min_support:
        state = "candidate"
    elif gap > SUPPORTED_RATE_GAP and not (lower <= overall <= upper):
        state = "supported"
    else:
        state = "candidate"

    scope = ScopeSpec()
    scope_payload = {
        "time_window": None,
        "knowledge_point_ids": [],
        "task_kind": None,
        "space_id": None,
        "population_prior_used": False,
        "valid_until": None,
    }
    scope_digest = scope_hash(scope_payload)
    subject_payload = {
        "type": f"pattern:{stratum.dimension}",
        "id": stratum.stratum,
    }

    caveats = (
        CaveatCode.NOT_AUTHORITATIVE_MASTERY.value,
        CaveatCode.DESCRIPTIVE_NOT_CAUSAL.value,
    )

    value = PatternFinding(
        dimension=stratum.dimension,
        stratum=stratum.stratum,
        metric_name="success_rate",
        observed_rate=observed,
        baseline_rate=max(0.0, min(1.0, overall)),
        interval=NumericInterval(level=0.90, lower=lower, upper=upper),
        support_n=stratum.support_n,
        pattern_state=state,
    )

    key = inference_key(
        user_id=user_id,
        task_type=InferenceTaskType.BEHAVIOR_PATTERN.value,
        subject=subject_payload,
        scope_hash_value=scope_digest,
        evidence_scope_hash=evidence_digest_value,
        model_name=MODEL_NAME,
        model_version=MODEL_VERSION,
        feature_version=FEATURE_VERSION,
    )
    series = series_key(
        user_id=user_id,
        task_type=InferenceTaskType.BEHAVIOR_PATTERN.value,
        subject=subject_payload,
        scope_hash_value=scope_digest,
    )

    if total_n <= 0:
        stage = EvidenceStage.S0
    elif total_n <= 4:
        stage = EvidenceStage.S1
    elif total_n <= 15:
        stage = EvidenceStage.S2
    elif total_n <= 40:
        stage = EvidenceStage.S3
    else:
        stage = EvidenceStage.S4

    return InferenceRecordCreate(
        task_type=InferenceTaskType.BEHAVIOR_PATTERN,
        subject=InferenceSubject(
            type=f"pattern:{stratum.dimension}", id=stratum.stratum
        ),
        scope=scope,
        output_mode=OutputMode.POINT_WITH_INTERVAL,
        evidence_stage=stage,
        abstain_reason=None,
        value=value,
        uncertainty=InferenceUncertainty(
            calibration=CalibrationInfo(),
            coverage_note="Wilson 90% 区间，未经校准验证",
            method_note="Wilson score interval（纯 Python）",
        ),
        evidence_sufficiency=EvidenceSufficiency(
            n=stratum.support_n,
            effective_n=float(stratum.support_n),
            min_required=min_support,
            sufficient=stratum.support_n >= min_support,
        ),
        evidence_ref=EvidenceRefModel(
            kind="event_query",
            query={
                "dimension": stratum.dimension,
                "stratum": stratum.stratum,
                "support_n": stratum.support_n,
            },
            count=stratum.support_n,
            scope_hash=scope_digest,
            source_of_truth=("attempt_events",),
        ),
        model=ModelIdentity(
            model_name=MODEL_NAME,
            model_version=MODEL_VERSION,
            feature_version=FEATURE_VERSION,
            algorithm_version=ALGORITHM_VERSION,
            schema_version=1,
        ),
        as_of=_as_utc(as_of),
        computed_at=_as_utc(computed_at),
        caveats=caveats,
        status_reason=None,
        scope_hash=scope_digest,
        evidence_scope_hash=evidence_digest_value,
        inference_key=key,
        series_key=series,
    )


def discover(
    *,
    user_id: UUID,
    events,
    as_of: datetime,
    computed_at: datetime,
    min_support: int = MIN_SUPPORT,
) -> tuple[InferenceRecordCreate, ...]:
    """发现行为规律，每个维度最多产出一条。"""

    moment = _as_utc(as_of)
    bundle: BehaviorFeatureBundle = derive_behavior_features(
        events=events, as_of=moment
    )
    if bundle.total_n == 0:
        return ()

    # 证据集哈希：数据一变键就变，保证每日学习能产生新记录。
    digest = evidence_digest([event.event_id for event in events])

    results: list[InferenceRecordCreate] = []
    for dimension in DIMENSIONS:
        candidates = [
            item for item in bundle.strata if item.dimension == dimension
        ]
        if not candidates:
            continue
        picked = _pick_extreme(candidates, bundle.overall_rate)
        if picked is None:
            continue
        record = _build(
            user_id=user_id,
            stratum=picked,
            overall=bundle.overall_rate,
            total_n=bundle.total_n,
            as_of=moment,
            computed_at=computed_at,
            min_support=min_support,
            evidence_digest_value=digest,
        )
        if record is not None:
            results.append(record)
    return tuple(results)
