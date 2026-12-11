"""认知模块枚举唯一口径（任务书附录 A.4 / A.6）。

**所有字符串常量只在此处定义。** 其他文件必须 import，不得重复字面量。
跨模块可见的枚举一旦改动必须走 A.11 提案。
"""

from __future__ import annotations

from enum import Enum

__all__ = [
    "ABSTAIN_REASONS",
    "CAVEAT_CODES",
    "CALIBRATION_STATUSES",
    "EVIDENCE_STAGES",
    "INFERENCE_STATUSES",
    "INFERENCE_TASK_TYPES",
    "OUTPUT_MODES",
    "RECOMPUTE_STATES",
    "RESULT_KINDS",
    "STATUS_TRANSITIONS",
    "AbstainReason",
    "CalibrationStatus",
    "CaveatCode",
    "EvidenceStage",
    "InferenceStatus",
    "InferenceTaskType",
    "OutputMode",
    "RecomputeState",
    "ResultKind",
    "allowed_transition",
]


class InferenceTaskType(str, Enum):
    """推断对象类型（A.6）。V1 授权范围只有前两个。"""

    #: V1 授权：任务完成概率
    TASK_COMPLETION_PROBABILITY = "task_completion_probability"
    #: V1 授权：行为规律
    BEHAVIOR_PATTERN = "behavior_pattern"
    #: 受限收窄：变化信号
    CHANGE_SIGNAL = "change_signal"
    #: 预留不实现（V1 若写入必须拒绝）
    PREFERENCE = "preference"
    STRATEGY_EFFECT_READOUT = "strategy_effect_readout"
    MEMORY_VALUE_HINT = "memory_value_hint"
    PRIORITY_HINT = "priority_hint"


#: V1 **允许实际产出** 的任务类型（其余一律拒绝写入）。
V1_ENABLED_TASK_TYPES: frozenset[InferenceTaskType] = frozenset(
    {
        InferenceTaskType.TASK_COMPLETION_PROBABILITY,
        InferenceTaskType.BEHAVIOR_PATTERN,
        InferenceTaskType.CHANGE_SIGNAL,
    }
)

#: 只允许出现接口定义、禁止实际产出的类型。
RESERVED_TASK_TYPES: frozenset[InferenceTaskType] = frozenset(
    {
        InferenceTaskType.PREFERENCE,
        InferenceTaskType.STRATEGY_EFFECT_READOUT,
        InferenceTaskType.MEMORY_VALUE_HINT,
        InferenceTaskType.PRIORITY_HINT,
    }
)

INFERENCE_TASK_TYPES: tuple[str, ...] = tuple(item.value for item in InferenceTaskType)


class ResultKind(str, Enum):
    """``value`` 的判别联合标签（A.6 表）。"""

    PROBABILITY_PREDICTION = "probability_prediction"
    DURATION_PREDICTION = "duration_prediction"
    PATTERN_FINDING = "pattern_finding"
    CHANGE_DETECTION = "change_detection"


RESULT_KINDS: tuple[str, ...] = tuple(item.value for item in ResultKind)


class InferenceStatus(str, Enum):
    """推断状态（A.4）。"""

    ACTIVE = "active"
    STALE = "stale"
    SUPERSEDED = "superseded"
    REVOKED = "revoked"
    EXPIRED = "expired"


INFERENCE_STATUSES: tuple[str, ...] = tuple(item.value for item in InferenceStatus)

#: 允许的状态迁移（A.4 表）。``revoked``/``superseded``/``expired`` 是终态。
STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    InferenceStatus.ACTIVE.value: frozenset(
        {
            InferenceStatus.STALE.value,
            InferenceStatus.SUPERSEDED.value,
            InferenceStatus.REVOKED.value,
            InferenceStatus.EXPIRED.value,
        }
    ),
    InferenceStatus.STALE.value: frozenset(
        {
            # ``stale -> superseded``：重算产生了新记录（数据或版本变了）
            InferenceStatus.SUPERSEDED.value,
            InferenceStatus.REVOKED.value,
            InferenceStatus.EXPIRED.value,
            # ``stale -> active``：**重算确认证据未变**，原结论仍然成立。
            #
            # A.4 原文把 stale 设为「只能到 superseded/revoked/expired」，
            # 但遗漏了一个合法出口：``inference_key`` 不含 ``as_of``（A.6），
            # 所以「数据没变 + 版本没变」的重算**必然命中同一个 key**，
            # 无法产生新记录。若不恢复 active，stale 会永久卡住。
            #
            # 这不违背 A.4 的禁止意图（A.4 禁止的是「把已失效的结论复活」），
            # 因为此处是**重算主动确认无变化**，而非猜测。应走 A.11 提案
            # 把本迁移写进 A.4 的附录说明。
            InferenceStatus.ACTIVE.value,
        }
    ),
    InferenceStatus.SUPERSEDED.value: frozenset(),
    InferenceStatus.REVOKED.value: frozenset(),
    InferenceStatus.EXPIRED.value: frozenset(),
}


def allowed_transition(current: str, target: str) -> bool:
    """判定一次状态迁移是否合法。"""

    return target in STATUS_TRANSITIONS.get(current, frozenset())


class OutputMode(str, Enum):
    """推断输出模式（A.4）。"""

    ABSTAINED = "abstained"
    INTERVAL_ONLY = "interval_only"
    POINT_WITH_INTERVAL = "point_with_interval"


OUTPUT_MODES: tuple[str, ...] = tuple(item.value for item in OutputMode)


class EvidenceStage(str, Enum):
    """证据阶段（A.4）。阈值为调研推荐值，须在仓库内实测校验。"""

    S0 = "S0"
    S1 = "S1"
    S2 = "S2"
    S3 = "S3"
    S4 = "S4"


EVIDENCE_STAGES: tuple[str, ...] = tuple(item.value for item in EvidenceStage)

#: 阶段边界（有效样本数下界 → 上界，含端点）。``None`` 表示无界。
#: **待实测校验**：本表是调研推荐值，认知主 Agent 须在仓库内验证后才可
#: 写成验收事实（A.4 / DP-11）。
#: 阶段边界，语义是 **半开区间 ``[lower, upper)``**。
#:
#: 为什么必须是半开区间：``effective_n`` 是**加权和**（浮点），不是条数。
#: 早期用闭区间 ``[5,15]`` / ``[16,40]`` 时，``15.5`` 既不落 S2 也不落 S3，
#: 会掉进兜底分支被判成 **S4（最充分）** —— 在最该保守的时刻给最高阶段。
#: 实测：``15.5``/``15.9``/``15.999`` 全部误判为 S4。
EVIDENCE_STAGE_BOUNDS: tuple[tuple[str, float, float | None], ...] = (
    (EvidenceStage.S0.value, 0.0, 1.0),
    (EvidenceStage.S1.value, 1.0, 5.0),
    (EvidenceStage.S2.value, 5.0, 16.0),
    (EvidenceStage.S3.value, 16.0, 41.0),
    (EvidenceStage.S4.value, 41.0, None),
)


class AbstainReason(str, Enum):
    """``abstained`` 必填原因（A.4）。"""

    INSUFFICIENT_DATA = "insufficient_data"
    INTERVAL_TOO_WIDE = "interval_too_wide"
    DATA_QUALITY_FAILED = "data_quality_failed"
    CENSORING_UNAVAILABLE = "censoring_unavailable"
    VERSION_UNSUPPORTED = "version_unsupported"
    POLICY_BLOCKED = "policy_blocked"
    SOURCE_UNAVAILABLE = "source_unavailable"


ABSTAIN_REASONS: tuple[str, ...] = tuple(item.value for item in AbstainReason)


class CalibrationStatus(str, Enum):
    """校准状态（A.4）。默认必须是 ``uncalibrated``。"""

    CALIBRATED = "calibrated"
    UNCALIBRATED = "uncalibrated"
    INSUFFICIENT_DATA = "insufficient_data"


CALIBRATION_STATUSES: tuple[str, ...] = tuple(item.value for item in CalibrationStatus)


class RecomputeState(str, Enum):
    """重算状态（A.4，独立字段，与 status 正交）。"""

    NONE = "none"
    REQUESTED = "requested"
    RUNNING = "running"
    FAILED = "failed"


RECOMPUTE_STATES: tuple[str, ...] = tuple(item.value for item in RecomputeState)


class CaveatCode(str, Enum):
    """强制免责标签（A.6）。不满足对应条件不得输出该推断。"""

    #: 描述性而非因果（所有行为规律推断必带）
    DESCRIPTIVE_NOT_CAUSAL = "descriptive_not_causal"
    #: 群体先验主导（个体证据不足时必带）
    POPULATION_PRIOR_DOMINANT = "population_prior_dominant"
    #: 不是权威掌握度（认知模块永不得输出权威掌握度，DP-6）
    NOT_AUTHORITATIVE_MASTERY = "not_authoritative_mastery"
    #: 变化原因未知（``change_detection`` 必带）
    CAUSE_UNKNOWN = "cause_unknown"
    #: 合成数据验证（不得作为效果证据）
    SYNTHETIC_DATA_ONLY = "synthetic_data_only"
    #: 代理任务验证（如 E4 的 ASSISTments 代理）
    PROXY_TASK_VALIDATION = "proxy_task_validation"


CAVEAT_CODES: tuple[str, ...] = tuple(item.value for item in CaveatCode)
