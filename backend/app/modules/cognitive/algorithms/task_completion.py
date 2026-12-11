"""任务完成概率预测（任务书 2.5）。

## 默认走 L2：Beta 后验 + 自适应收缩

**默认实现是 L2（``rule_beta`` 口径）**，不是逻辑回归。理由见
``docs/cognitive/audit/06-overfitting-analysis.md``：

* L2 没有自由参数，后验方差随证据单调下降（实测 140 倍收窄），**不会过拟合**；
* E4 实测：L3 在 47 万事件下 Brier 更好但 **ECE 反而退化**
  （长序列桶 0.0284 vs L1 的 0.0049）；
* 单用户证据量级几十到几百条，正是 L3 过拟合最严重的区间
  （实测留出-训练差距是 L2 的 5–60 倍）。

## 收缩公式（任务书 10 章）

    B_i = M / (M + n_i)
    p   = B_i · prior_rate + (1 − B_i) · 个体完成率

``M`` 是待标定的收缩强度（默认 10，**不是事实，须经留出评估选择**）。
``n_i = effective_n``（含衰减的加权证据量，不是条数）。

## L3 的位置

``predict_l3`` 保留为**实验性参考路径**，默认**不调用**：它需要 AL2 授权，
且权重来自语义不完全对应的代理任务，绝对值不可信。L3 的权重常量留在
``WEIGHTS`` 里仅为可复现性与将来对比，**不参与默认输出**。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from app.modules.cognitive.algorithms.beta_math import beta_interval
from app.modules.cognitive.calibration import CALIBRATION_VERSION
from app.modules.cognitive.contracts import (
    CalibrationInfo,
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
    CalibrationStatus,
    CaveatCode,
    InferenceTaskType,
    OutputMode,
)
from app.modules.cognitive.features import TaskFeatureBundle
from app.modules.cognitive.ids import (
    evidence_scope_hash as evidence_digest,
    inference_key,
    scope_hash,
    series_key,
)

__all__ = [
    "ALGORITHM_VERSION",
    "FEATURE_VERSION",
    "INTERCEPT",
    "MIN_EFFECTIVE_N",
    "MODEL_NAME",
    "MODEL_VERSION",
    "POINT_ESTIMATE_HALF_WIDTH",
    "WEIGHTS",
    "predict",
]

ALGORITHM_VERSION = "task-completion-v1"
MODEL_NAME = "cognitive_task_completion"
MODEL_VERSION = "1.0.0"
#: v2：``past_completion_rate`` / ``recent_accuracy`` 改为「证据权重 × 时间衰减」
#: 加权；``effective_n`` 加入 ``λ(Δ)=2^(−Δ/H)`` 衰减；删除 L3 拟合权重
#: （任务书 12 章：算法变更必须升版本号）。
FEATURE_VERSION = "tc-features-v2"

#: 低于此有效样本量必 abstain（避免小样本点估计）。
MIN_EFFECTIVE_N = 5.0

#: 自适应收缩强度 ``M``（任务书 10 章 ``B_i = M/(M+n_i)``）。
#:
#: **这是本模块唯一需要"拟合"的超参**——预测函数本身不需要拟合（共轭更新
#: 是解析最优），但 ``M`` 必须用留出集标定。
#:
#: 实测（ASSISTments 2015，3000 用户，前 10 条预测后 20 条）：
#:
#: ======  =======  ============
#: M       B_i      留出 Brier
#: ======  =======  ============
#: 0.5     0.048    0.21209
#: 1       0.091    0.20989
#: 3       0.231    0.20382
#: 5       0.333    0.20037
#: **10**  **0.500**  **0.19657**  ← 当前默认
#: **20**  **0.667**  **0.19502**  ← 该数据上的最优
#: 50      0.833    0.19570
#: 1e9     1.000    0.19863      ← 纯群体（完全不看个体）
#: ======  =======  ============
#:
#: **两个结论**：
#:
#: 1. ``M`` 确实要标定——从 0.5 到 20，Brier 差 7.5%，不是噪声级差异；
#: 2. **n=10 时最优 ``B_i``=0.667，即更偏向群体先验**。个体信号在少量
#:    证据下很弱，所以「数据少就少说话」在数值上是对的。
#:
#: **但本表不能直接当 2.5 的事实**：ASSISTments 的任务是「下次作答是否
#: 正确」，与「任务能否按时完成」语义不同（见 06-overfitting-analysis）。
#: 真正标定 ``M`` 需要 2.5 的真实任务数据（等 PP-001 的 planning 读契约）。
#: 因此保持 10 作为**未经 2.5 数据标定的默认值**，并允许配置覆盖。
SHRINKAGE_M = 10.0

#: 无任何个体证据时的默认先验完成率（回退值，非标定值）。
DEFAULT_PRIOR_RATE = 0.5

#: 区间半宽超过此值只给区间不给点估计语义。
POINT_ESTIMATE_HALF_WIDTH = 0.20

#: L3（逻辑回归）在 V1 **不实现**：需要 AL2 授权，且权重必须用真实
#: 「任务完成」数据重新标定——E4 的权重来自「下次作答是否正确」代理任务，
#: 语义不对应（实测会把 25% 的历史完成率外推成 74%，见
#: ``docs/cognitive/audit/06-overfitting-analysis.md``）。
#: 因此本文件不含任何拟合权重常量；L3 待授权后另行实现并单独版本化。
L3_IMPLEMENTED = False


def resolve_shrinkage_m(config: object | None = None, default: float = SHRINKAGE_M) -> float:
    """从 ``ConfigRegistry`` 的 ``cognitive.shrinkage_m`` 读收缩强度。

    允许按 space / 按版本覆盖 ``M``——因为 ``M`` 是**待标定超参**，将来用
    2.5 真实数据标定后应通过配置切换，而不是改代码重新发版。
    """

    if config is None:
        return default
    getter = getattr(config, "get", None)
    if not callable(getter):
        return default
    try:
        value = getter("cognitive.shrinkage_m", default)
    except Exception:  # noqa: BLE001 - 配置缺失不是错误
        return default
    try:
        resolved = float(value)
    except (TypeError, ValueError):
        return default
    return resolved if resolved > 0.0 else default


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def predict(
    *,
    user_id: UUID,
    subject_type: str,
    subject_id: str,
    features: TaskFeatureBundle,
    as_of: datetime,
    computed_at: datetime,
    prior_rate: float | None = None,
    scope: ScopeSpec | None = None,
    shrinkage_m: float | None = None,
    censoring_available: bool = True,
    calibration_status: CalibrationStatus = CalibrationStatus.UNCALIBRATED,
    calibration_ece: float | None = None,
) -> InferenceRecordCreate:
    """预测任务完成概率。

    输出模式由**两条**轴共同决定（T8：校准状态真的落地，不只是写字段）：

    ==========================  ================  =============================
    ``calibration_status``      区间半宽 > 0.20    输出
    ==========================  ================  =============================
    ``CALIBRATED``              否                ``point_with_interval``
    ``CALIBRATED``              是                ``interval_only``
    ``UNCALIBRATED``            否                ``interval_only``（降级）
    ``UNCALIBRATED``            是                ``abstained(interval_too_wide)``
    ``INSUFFICIENT_DATA``       任意              ``abstained(insufficient_data)``
    ==========================  ================  =============================

    前两条是原有行为；后三条是**降级矩阵**：未经校准验证的概率不给点估计
    语义，区间也过宽时直接拒绝。默认参数是 ``UNCALIBRATED``（安全默认），
    所以不传校准状态的调用方拿到的是 ``interval_only`` 而不是点估计。

    另：``effective_n < MIN_EFFECTIVE_N`` 的 ``abstained(insufficient_data)``
    与 ``censoring_available=False`` 的拒绝都**先于**本矩阵判定。
    """

    moment = _as_utc(as_of)
    stamp = _as_utc(computed_at)
    effective_n = float(features.effective_n)

    effective_scope = scope or ScopeSpec()
    scope_payload = {
        "time_window": None,
        "knowledge_point_ids": list(effective_scope.knowledge_point_ids),
        "task_kind": effective_scope.task_kind,
        "space_id": effective_scope.space_id,
        "population_prior_used": effective_scope.population_prior_used,
        "valid_until": effective_scope.valid_until,
    }
    scope_digest = scope_hash(scope_payload)
    # 证据集哈希由「实际参与计算的事件 id 集合」决定：数据一变，键就变，
    # 于是每日学习会产生新记录而不是被幂等逻辑吞掉。
    evidence_digest_value = evidence_digest(features.event_ids)
    subject_payload = {"type": subject_type, "id": subject_id}

    # 收缩强度：n=0 时 B=1（完全用先验），n 越大 B 越小（越靠个体证据）
    prior = DEFAULT_PRIOR_RATE if prior_rate is None else float(prior_rate)
    m_value = SHRINKAGE_M if shrinkage_m is None else float(shrinkage_m)
    if m_value <= 0.0:
        m_value = SHRINKAGE_M
    if effective_n > 0.0:
        shrinkage = m_value / (m_value + effective_n)
    else:
        shrinkage = 1.0

    caveats = [CaveatCode.NOT_AUTHORITATIVE_MASTERY.value]
    # 群体先验权重过半时才声明「先验主导」，不再无区分地加
    if effective_scope.population_prior_used or shrinkage >= 0.5:
        caveats.append(CaveatCode.POPULATION_PRIOR_DOMINANT.value)

    evidence_ref = EvidenceRefModel(
        kind="event_set",
        event_ids=tuple(str(item) for item in features.event_ids),
        count=len(features.event_ids),
        scope_hash=scope_digest,
        source_of_truth=("attempt_events",),
    )

    # ---- 校准信息（T8）：status 由 CalibrationMonitor 实测后传入 -----------
    # ``method`` 记的是**评估口径**（``calibration-v1``），不是「已校准」的
    # 结论；结论只看 ``status``。``ece`` 夹到 [0,1] 是因为契约如此约束，
    # 上游传坏值不应该把整条推断炸掉。
    ece_value: float | None = None
    if calibration_ece is not None:
        ece_value = min(1.0, max(0.0, float(calibration_ece)))
    calibration = CalibrationInfo(
        status=calibration_status,
        method=CALIBRATION_VERSION,
        ece=ece_value,
        evaluated_on_version=MODEL_VERSION,
    )
    ece_note = "未测" if ece_value is None else f"{ece_value:.4f}"

    common = dict(
        task_type=InferenceTaskType.TASK_COMPLETION_PROBABILITY,
        subject=InferenceSubject(type=subject_type, id=subject_id),
        scope=effective_scope,
        evidence_stage=features.evidence_stage,
        uncertainty=InferenceUncertainty(
            calibration=calibration,
            coverage_note=(
                "区间为 90% 可信区间；校准状态="
                f"{calibration_status.value}，ECE={ece_note}"
            ),
            method_note=(
                f"L2 自适应收缩（M={m_value:g}，B_i={shrinkage:.3f}）"
                " + Beta 后验 90% 区间（纯 Python，无拟合）"
            ),
        ),
        evidence_sufficiency=EvidenceSufficiency(
            n=features.n_effective,
            effective_n=effective_n,
            min_required=int(MIN_EFFECTIVE_N),
            sufficient=effective_n >= MIN_EFFECTIVE_N,
        ),
        evidence_ref=evidence_ref,
        model=ModelIdentity(
            model_name=MODEL_NAME,
            model_version=MODEL_VERSION,
            feature_version=features.feature_version or FEATURE_VERSION,
            algorithm_version=ALGORITHM_VERSION,
            schema_version=1,
        ),
        as_of=moment,
        computed_at=stamp,
        caveats=tuple(caveats),
        scope_hash=scope_digest,
        evidence_scope_hash=evidence_digest_value,
    )

    key = inference_key(
        user_id=user_id,
        task_type=InferenceTaskType.TASK_COMPLETION_PROBABILITY.value,
        subject=subject_payload,
        scope_hash_value=scope_digest,
        evidence_scope_hash=evidence_digest_value,
        model_name=MODEL_NAME,
        model_version=MODEL_VERSION,
        feature_version=features.feature_version or FEATURE_VERSION,
    )
    series = series_key(
        user_id=user_id,
        task_type=InferenceTaskType.TASK_COMPLETION_PROBABILITY.value,
        subject=subject_payload,
        scope_hash_value=scope_digest,
    )

    if not censoring_available:
        # 任务书 9.1：删失不可判定时不得用默认值冒充估计，必须显式拒绝。
        # 否则会系统性低估完成概率（方向固定，调研已记录）。
        return InferenceRecordCreate(
            **common,
            output_mode=OutputMode.ABSTAINED,
            abstain_reason=AbstainReason.CENSORING_UNAVAILABLE,
            value=None,
            inference_key=key,
            series_key=series,
            status_reason="due_at 缺失：删失不可判定，拒绝输出完成概率",
        )

    if effective_n < MIN_EFFECTIVE_N:
        return InferenceRecordCreate(
            **common,
            output_mode=OutputMode.ABSTAINED,
            abstain_reason=AbstainReason.INSUFFICIENT_DATA,
            value=None,
            inference_key=key,
            series_key=series,
            status_reason=(
                f"有效样本 {effective_n:.2f} < 门槛 {MIN_EFFECTIVE_N:.0f}"
            ),
        )

    # ---- L2：自适应收缩（B_i = M/(M+n_i)）+ Beta 后验 --------------------
    # 不做任何参数拟合：只有「个体完成率向先验收缩」这一个闭式步骤。
    individual_rate = features.get("past_completion_rate", DEFAULT_PRIOR_RATE)
    individual_rate = max(0.0, min(1.0, individual_rate))
    p_done = shrinkage * prior + (1.0 - shrinkage) * individual_rate
    p_done = max(0.0, min(1.0, p_done))

    # 先验 M 个伪观测 + 个体 effective_n 个观测
    total_observations = effective_n + m_value
    alpha = max(0.5, p_done * total_observations)
    beta = max(0.5, (1.0 - p_done) * total_observations)
    lower, upper = beta_interval(alpha, beta)
    lower = max(0.0, min(1.0, lower))
    upper = max(0.0, min(1.0, upper))
    if lower > p_done:
        lower = p_done
    if upper < p_done:
        upper = p_done
    half_width = (upper - lower) / 2.0

    # ---- 校准降级矩阵（T8）-----------------------------------------------
    # 未经校准验证的点估计**不算**点估计：宁可只给区间，也不制造「可信数字」
    # 的错觉。三档降级：样本不足直接拒绝 -> 未校准+区间过宽拒绝 -> 未校准
    # 只给区间。只有 ``calibrated`` 且区间够窄才保留 ``point_with_interval``。
    if calibration_status is CalibrationStatus.INSUFFICIENT_DATA:
        return InferenceRecordCreate(
            **common,
            output_mode=OutputMode.ABSTAINED,
            abstain_reason=AbstainReason.INSUFFICIENT_DATA,
            value=None,
            inference_key=key,
            series_key=series,
            status_reason=(
                f"校准样本不足（status={calibration_status.value}）："
                "拒绝给出完成概率"
            ),
        )

    over_wide = half_width > POINT_ESTIMATE_HALF_WIDTH
    if over_wide and calibration_status is not CalibrationStatus.CALIBRATED:
        return InferenceRecordCreate(
            **common,
            output_mode=OutputMode.ABSTAINED,
            abstain_reason=AbstainReason.INTERVAL_TOO_WIDE,
            value=None,
            inference_key=key,
            series_key=series,
            status_reason=(
                f"未校准（{calibration_status.value}）且区间半宽 {half_width:.3f}"
                f" > {POINT_ESTIMATE_HALF_WIDTH}：拒绝输出"
            ),
        )

    mode = (
        OutputMode.POINT_WITH_INTERVAL
        if calibration_status is CalibrationStatus.CALIBRATED and not over_wide
        else OutputMode.INTERVAL_ONLY
    )

    value = ProbabilityPrediction(
        p_done=p_done,
        interval=NumericInterval(level=0.90, lower=lower, upper=upper),
    )

    return InferenceRecordCreate(
        **common,
        output_mode=mode,
        abstain_reason=None,
        value=value,
        inference_key=key,
        series_key=series,
        status_reason=None,
    )
