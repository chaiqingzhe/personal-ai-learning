"""变化信号检测（任务书 2.3 收窄版）。

**只回答「变没变」，不回答「为什么变」，也不输出掌握度数值。**

两个检测器，纯 Python，无第三方数值库：

1. **CUSUM**（累积和）——主打**缓慢累积漂移**（「越跑越偏」的典型形态）
   ``S+ = max(0, S+ + (x − p0) − k)``，`S+ > h` 或 `S− > h` 报警
2. **双窗口 z 检验** —— 主打**突变**（前后各 ≥30 条比较）

## 参数与误报率（实测，``scripts/08_change_detector.py``）

CUSUM 网格（平稳序列 300 条，800 次重复）：

=======  =====  ==========  ==========  ==========  ============
k        h      平稳误报    大漂移      小漂移      缓慢下滑
=======  =====  ==========  ==========  ==========  ============
0.10     10     17.50%      100%        60.0%       46.0%
**0.15** **15** **1.38%**   **99.0%**   **15.2%**   **13.2%**
0.15     20     0.88%       97.2%       6.2%        4.2%
0.20     20     0.00%       85.2%       3.0%        0.8%
=======  =====  ==========  ==========  ==========  ============

**默认取 k=0.15, h=15.0**（误报 1.38%，大漂移不漏，缓变能抓）。

## 必须附带的 caveat

* ``cause_unknown`` —— 无法区分「真实变化 / 采集口径变化 / 业务规则变化 / 噪声」
* ``not_authoritative_mastery`` —— 不产出权威掌握度
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from app.modules.cognitive.contracts import (
    CalibrationInfo,
    ChangeDetection,
    EvidenceRefModel,
    EvidenceSufficiency,
    InferenceRecordCreate,
    InferenceSubject,
    InferenceUncertainty,
    ModelIdentity,
    ScopeSpec,
)
from app.modules.cognitive.enums import (
    AbstainReason,
    CaveatCode,
    EvidenceStage,
    InferenceTaskType,
    OutputMode,
)
from app.modules.cognitive.features import EventView
from app.modules.cognitive.ids import (
    evidence_scope_hash as evidence_digest,
    inference_key,
    scope_hash,
    series_key,
)

__all__ = [
    "ALGORITHM_VERSION",
    "CUSUM_H",
    "CUSUM_K",
    "FEATURE_VERSION",
    "MIN_WINDOW",
    "MODEL_NAME",
    "MODEL_VERSION",
    "WINDOW_Z",
    "Z_THRESHOLD",
    "detect",
    "two_proportion_z",
]

ALGORITHM_VERSION = "change-signal-v1"
MODEL_NAME = "cognitive_change_signal"
MODEL_VERSION = "1.0.0"
FEATURE_VERSION = "cs-features-v1"

#: 前后各至少这么多条（任务书 9.3 建议，待实测）。
MIN_WINDOW = 30

#: CUSUM 参数（见模块文档的误报率表）。
CUSUM_K = 0.15
CUSUM_H = 15.0

#: 双窗口 z 检验的窗口与阈值（突变检测）。
WINDOW_Z = 30
Z_THRESHOLD = 3.0

#: 误报基线说明（写进 ChangeDetection，强制必填）。
FALSE_ALARM_NOTE = (
    "误报基线实测（合成平稳序列 300 条 × 800 次）：CUSUM k=0.15/h=15 "
    "误报率 1.38%，大漂移检出 99.0%，缓慢下滑检出 13.2%；"
    "双窗口 z>3.0 误报率 0.15%~0.50%。"
    "真实数据误报率未测（无真实数据），此处为方法级验证。"
)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def two_proportion_z(x1: int, n1: int, x2: int, n2: int) -> float:
    """两比例 z 统计量绝对值（纯 Python）。"""

    if n1 < 2 or n2 < 2:
        return 0.0
    p1, p2 = x1 / n1, x2 / n2
    pooled = (x1 + x2) / (n1 + n2)
    variance = pooled * (1.0 - pooled) * (1.0 / n1 + 1.0 / n2)
    if variance <= 0.0:
        return 0.0
    return abs(p2 - p1) / math.sqrt(variance)


def _cusum(
    outcomes: Sequence[int],
    *,
    baseline_window: int = MIN_WINDOW,
    k: float = CUSUM_K,
    h: float = CUSUM_H,
) -> tuple[bool, int | None, float]:
    """返回 ``(是否报警, 报警位置索引, 最大累积和)``。"""

    if len(outcomes) < baseline_window + 1:
        return False, None, 0.0
    p0 = sum(outcomes[:baseline_window]) / baseline_window
    s_up = s_dn = 0.0
    peak = 0.0
    for offset, value in enumerate(outcomes[baseline_window:]):
        s_up = max(0.0, s_up + (value - p0) - k)
        s_dn = max(0.0, s_dn + (p0 - value) - k)
        peak = max(peak, s_up, s_dn)
        if s_up > h or s_dn > h:
            return True, baseline_window + offset, peak
    return False, None, peak


def detect(
    *,
    user_id: UUID,
    events: Sequence[EventView],
    as_of: datetime,
    computed_at: datetime,
    subject_type: str = "user",
    subject_id: str = "self",
    knowledge_point_id: str | None = None,
) -> InferenceRecordCreate:
    """检测是否发生显著变化。

    输出 ``change_signal``：``detected`` + 变化点 + 前后指标 + 检测器名 +
    误报基线。**不输出掌握度数值**。
    """

    moment = _as_utc(as_of)
    stamp = _as_utc(computed_at)

    ordered = sorted(events or (), key=lambda item: _as_utc(item.created_at))
    independent = [
        item for item in ordered if (item.evidence_type or "").upper() in {"E1", "E4", "E5"}
    ]
    outcomes = [1 if item.is_correct else 0 for item in independent]

    scope = ScopeSpec(knowledge_point_ids=(knowledge_point_id,) if knowledge_point_id else ())
    scope_payload = {
        "time_window": None,
        "knowledge_point_ids": list(scope.knowledge_point_ids),
        "task_kind": None,
        "space_id": None,
        "population_prior_used": False,
        "valid_until": None,
    }
    scope_digest = scope_hash(scope_payload)
    digest = evidence_digest([item.event_id for item in independent])
    subject_payload = {"type": subject_type, "id": subject_id}

    caveats = (
        CaveatCode.NOT_AUTHORITATIVE_MASTERY.value,
        CaveatCode.CAUSE_UNKNOWN.value,
    )

    evidence_ref = EvidenceRefModel(
        kind="event_set",
        event_ids=tuple(str(item.event_id) for item in independent),
        count=len(independent),
        scope_hash=scope_digest,
        source_of_truth=("attempt_events",),
    )

    # ---- 样本不足：abstain（任务书 9.3：前后各 >=30 条） ------------------
    if len(outcomes) < MIN_WINDOW * 2:
        return _build(
            user_id=user_id,
            subject_type=subject_type,
            subject_id=subject_id,
            subject=subject_payload,
            scope=scope,
            scope_digest=scope_digest,
            digest=digest,
            caveats=caveats,
            evidence_ref=evidence_ref,
            moment=moment,
            stamp=stamp,
            output_mode=OutputMode.ABSTAINED,
            abstain_reason=AbstainReason.INSUFFICIENT_DATA,
            value=None,
            sufficiency_n=len(outcomes),
            stage=EvidenceStage.S1 if outcomes else EvidenceStage.S0,
            reason=f"独立证据 {len(outcomes)} 条 < 前后各 {MIN_WINDOW} 条要求",
        )

    # ---- 两个检测器：CUSUM（缓变）+ 双窗口 z（突变） --------------------
    cusum_hit, cusum_at, cusum_peak = _cusum(outcomes)

    tail = outcomes[-WINDOW_Z:]
    before = outcomes[-2 * WINDOW_Z:-WINDOW_Z]
    z_value = two_proportion_z(
        sum(before), len(before), sum(tail), len(tail)
    )
    z_hit = z_value > Z_THRESHOLD
    z_at = len(outcomes) - WINDOW_Z

    detected = cusum_hit or z_hit
    statistic = max(cusum_peak, z_value)
    threshold = CUSUM_H if cusum_hit else Z_THRESHOLD
    detector = (
        "cusum" if cusum_hit else ("two_prop_z" if z_hit else "cusum+two_prop_z")
    )
    change_index = cusum_at if cusum_hit else (z_at if z_hit else None)

    change_at = None
    change_event = None
    if change_index is not None and 0 <= change_index < len(independent):
        change_at = _as_utc(independent[change_index].created_at)
        change_event = str(independent[change_index].event_id)

    # 指标应报告「变化点之前 vs 之后」，而不是固定窗口——否则漂移点前的
    # 窗口已经被污染，before/after 会看起来反了。
    if change_index is not None and 0 < change_index < len(outcomes):
        prev_seg = outcomes[:change_index]
        post_seg = outcomes[change_index:]
        metric_before = sum(prev_seg) / len(prev_seg) if prev_seg else None
        metric_after = sum(post_seg) / len(post_seg) if post_seg else None
    else:
        metric_before = (sum(before) / len(before)) if before else None
        metric_after = (sum(tail) / len(tail)) if tail else None

    value = ChangeDetection(
        detected=detected,
        change_point_at=change_at if detected else None,
        change_point_event_id=change_event if detected else None,
        metric_before=metric_before,
        metric_after=metric_after,
        statistic=round(statistic, 4),
        threshold=threshold,
        detector_name=detector,
        false_alarm_note=FALSE_ALARM_NOTE,
        deterministic=True,
    )

    n = len(outcomes)
    if n >= 41:
        stage = EvidenceStage.S4
    elif n >= 16:
        stage = EvidenceStage.S3
    else:
        stage = EvidenceStage.S2

    return _build(
        user_id=user_id,
        subject_type=subject_type,
        subject_id=subject_id,
        subject=subject_payload,
        scope=scope,
        scope_digest=scope_digest,
        digest=digest,
        caveats=caveats,
        evidence_ref=evidence_ref,
        moment=moment,
        stamp=stamp,
        output_mode=OutputMode.POINT_WITH_INTERVAL,
        abstain_reason=None,
        value=value,
        sufficiency_n=n,
        stage=stage,
        reason=None,
    )


def _build(
    *,
    user_id: UUID,
    subject_type: str,
    subject_id: str,
    subject: dict,
    scope: ScopeSpec,
    scope_digest: str,
    digest: str,
    caveats: tuple[str, ...],
    evidence_ref: EvidenceRefModel,
    moment: datetime,
    stamp: datetime,
    output_mode: OutputMode,
    abstain_reason,
    value,
    sufficiency_n: int,
    stage: EvidenceStage,
    reason: str | None,
) -> InferenceRecordCreate:
    """组装 ``InferenceRecordCreate``（abstain 与正常路径共用）。"""

    key = inference_key(
        user_id=user_id,
        task_type=InferenceTaskType.CHANGE_SIGNAL.value,
        subject=subject,
        scope_hash_value=scope_digest,
        evidence_scope_hash=digest,
        model_name=MODEL_NAME,
        model_version=MODEL_VERSION,
        feature_version=FEATURE_VERSION,
    )
    series = series_key(
        user_id=user_id,
        task_type=InferenceTaskType.CHANGE_SIGNAL.value,
        subject=subject,
        scope_hash_value=scope_digest,
    )
    return InferenceRecordCreate(
        task_type=InferenceTaskType.CHANGE_SIGNAL,
        subject=InferenceSubject(type=subject_type, id=subject_id),
        scope=scope,
        output_mode=output_mode,
        evidence_stage=stage,
        abstain_reason=abstain_reason,
        value=value,
        uncertainty=InferenceUncertainty(
            calibration=CalibrationInfo(),
            coverage_note="变化信号不提供数值区间，误报基线见 value 字段",
            method_note="CUSUM(k=0.15,h=15) + 双窗口 z 检验，纯 Python",
        ),
        evidence_sufficiency=EvidenceSufficiency(
            n=sufficiency_n,
            effective_n=float(sufficiency_n),
            min_required=MIN_WINDOW * 2,
            sufficient=sufficiency_n >= MIN_WINDOW * 2,
        ),
        evidence_ref=evidence_ref,
        model=ModelIdentity(
            model_name=MODEL_NAME,
            model_version=MODEL_VERSION,
            feature_version=FEATURE_VERSION,
            algorithm_version=ALGORITHM_VERSION,
            schema_version=1,
        ),
        as_of=moment,
        computed_at=stamp,
        caveats=caveats,
        status_reason=reason,
        scope_hash=scope_digest,
        evidence_scope_hash=digest,
        inference_key=key,
        series_key=series,
    )
