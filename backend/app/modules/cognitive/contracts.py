"""``cognitive`` 模块对外契约（其他模块只允许 import 本文件）。

本文件承载任务书附录 A.6 的 :class:`InferenceRecord` 判别联合与只读服务
协议。**设计红线**（逐条对应任务书）：

1. 推断不是事实（P-5）：``is_inference`` 恒真且序列化不可省略。
2. 不产出权威掌握度（DP-6）：``caveats`` 强制含
   ``not_authoritative_mastery``。
3. 缺版本三件套拒绝写入（T1）：``model`` 五个字段全部必填。
4. 概率/数值类必填区间（T1）：由 :class:`ProbabilityPrediction` /
   :class:`DurationPrediction` / :class:`PatternFinding` 的字段约束强制。
5. ``change_detection`` 不强制数值区间，但必须说明误报基线与
   ``cause_unknown``（T1）。
6. ``abstained`` 必须带 ``abstain_reason``（T1）。

判别联合用 Pydantic v2 的 ``Field(discriminator="result_kind")`` 实现，
``InferenceValue = Annotated[Union[...], Field(discriminator=...)]``。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Annotated, Any, Literal, Protocol, Union, runtime_checkable
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.kernel.contracts.context import RequestContext
from app.modules.cognitive.enums import (
    AbstainReason,
    CalibrationStatus,
    CaveatCode,
    EvidenceStage,
    InferenceStatus,
    InferenceTaskType,
    OutputMode,
    RecomputeState,
    ResultKind,
    allowed_transition,
)

__all__ = [
    "ChangeDetection",
    "ChangeDetectionValue",
    "DurationPrediction",
    "EvidenceRefModel",
    "EvidenceSufficiency",
    "EvidenceRef",
    "InferencePage",
    "InferenceReadService",
    "InferenceRecord",
    "InferenceRecordCreate",
    "InferenceStatusService",
    "InferenceSubject",
    "InferenceUncertainty",
    "ModelIdentity",
    "PatternFinding",
    "ProbabilityPrediction",
    "ScopeSpec",
    "ValueUnion",
]


# ---------------------------------------------------------------------------
# 基础值对象
# ---------------------------------------------------------------------------
class ModelIdentity(BaseModel):
    """版本三件套 + schema 版本（缺任何一项拒绝写入，T1）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_name: str = Field(min_length=1, max_length=64)
    model_version: str = Field(min_length=1, max_length=96)
    feature_version: str = Field(min_length=1, max_length=64)
    algorithm_version: str = Field(min_length=1, max_length=64)
    schema_version: int = Field(ge=1)


class InferenceSubject(BaseModel):
    """推断主体（如任务、知识点、时段桶）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: str = Field(min_length=1, max_length=48)
    id: str = Field(min_length=1, max_length=128)


class ScopeSpec(BaseModel):
    """适用范围（A.6）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    time_window: tuple[datetime, datetime] | None = None
    knowledge_point_ids: tuple[str, ...] = ()
    task_kind: str | None = Field(default=None, max_length=48)
    space_id: str | None = None
    population_prior_used: bool = False
    valid_until: datetime | None = None

    @field_validator("time_window")
    @classmethod
    def _check_window(
        cls, value: tuple[datetime, datetime] | None
    ) -> tuple[datetime, datetime] | None:
        if value is None:
            return None
        start, end = value
        if start > end:
            raise ValueError("time_window 起点不得晚于终点")
        return value


class EvidenceRefModel(BaseModel):
    """证据引用（A.3 ``EvidenceRef`` 的持久化形态）。

    ``kind`` 决定哪些字段必填；校验在 :meth:`_check_kind_requirements`。
    大集合允许只存哈希 + 条数，但必须给出 ``count``。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["event_set", "event_query", "user_utterance_set", "composite"]
    event_ids: tuple[str, ...] = ()
    utterance_refs: tuple[Mapping[str, Any], ...] = ()
    query: Mapping[str, Any] | None = None
    count: int = Field(default=0, ge=0)
    scope_hash: str = Field(min_length=64, max_length=64)
    memory_refs: tuple[Mapping[str, Any], ...] = ()
    planning_refs: tuple[Mapping[str, Any], ...] = ()
    source_of_truth: tuple[str, ...] = ()
    #: 大集合时替代 ``event_ids`` 的哈希（可展开方法由契约文件规定）。
    event_ids_hash: str | None = Field(default=None, min_length=64, max_length=64)

    @model_validator(mode="after")
    def _check_kind_requirements(self) -> EvidenceRefModel:
        if self.kind in ("event_set", "composite"):
            empty = not self.event_ids and not self.event_ids_hash
            # 零证据是合法状态（abstained 的依据正是「查过但没有证据」），
            # 但此时 count 必须为 0，不能凭空声称有证据。
            if empty and self.count != 0:
                raise ValueError(
                    f"kind={self.kind} 未给 event_ids/event_ids_hash 时 count 必须为 0"
                )
        if self.kind == "event_query" and self.query is None:
            raise ValueError("kind=event_query 必须给 query")
        if self.kind == "user_utterance_set" and not self.utterance_refs:
            raise ValueError("kind=user_utterance_set 必须给 utterance_refs")
        expected = len(self.event_ids) + len(self.utterance_refs)
        # ``event_query`` 的 count 是「查询命中条数」，与显式列出的证据条数
        # 无关（查询条件下没有具体 id 列表）；``event_set`` / ``composite``
        # 才要求 count 与显式列表一致（大集合时用哈希 + 不小于列表长度）。
        if self.kind == "event_query":
            if self.count <= 0:
                raise ValueError(
                    "kind=event_query 的 count 必须为正（查询命中条数）"
                )
            return self
        if self.event_ids_hash:
            if self.count < expected:
                raise ValueError("count 不得小于显式列出的证据条数")
        elif self.count != expected:
            raise ValueError(
                f"count={self.count} 与证据条数 {expected} 不一致"
            )
        return self


class EvidenceSufficiency(BaseModel):
    """证据充分性（A.6）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    n: int = Field(ge=0)
    effective_n: float = Field(ge=0.0)
    min_required: int = Field(ge=0)
    sufficient: bool

    @model_validator(mode="after")
    def _check_consistency(self) -> EvidenceSufficiency:
        if self.sufficient and self.effective_n < self.min_required:
            raise ValueError(
                "sufficient=True 但 effective_n 小于 min_required，逻辑矛盾"
            )
        return self


class CalibrationInfo(BaseModel):
    """校准信息。默认必须是 ``uncalibrated``（A.4）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: CalibrationStatus = CalibrationStatus.UNCALIBRATED
    method: str | None = Field(default=None, max_length=64)
    ece: float | None = Field(default=None, ge=0.0, le=1.0)
    evaluated_on_version: str | None = Field(default=None, max_length=96)

    @model_validator(mode="after")
    def _check_calibrated_evidence(self) -> CalibrationInfo:
        if self.status is CalibrationStatus.CALIBRATED and self.method is None:
            raise ValueError("status=calibrated 必须给 method")
        return self


class InferenceUncertainty(BaseModel):
    """不确定性（A.6）。区间随 ``value`` 携带，不在顶层重复。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    calibration: CalibrationInfo = Field(default_factory=CalibrationInfo)
    coverage_note: str | None = Field(default=None, max_length=512)
    method_note: str | None = Field(default=None, max_length=512)


# ---------------------------------------------------------------------------
# 按 task_type 分型的 value 结构（判别联合）
# ---------------------------------------------------------------------------
class NumericInterval(BaseModel):
    """比例/概率区间。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    level: float = Field(gt=0.0, lt=1.0)
    lower: float = Field(ge=0.0, le=1.0)
    upper: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _check_order(self) -> NumericInterval:
        if self.lower > self.upper:
            raise ValueError("区间 lower 不得大于 upper")
        return self

    @property
    def half_width(self) -> float:
        return (self.upper - self.lower) / 2.0


class MinutesInterval(BaseModel):
    """时间区间（分钟，非负）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    level: float = Field(gt=0.0, lt=1.0)
    lower_minutes: float = Field(ge=0.0)
    upper_minutes: float = Field(ge=0.0)

    @model_validator(mode="after")
    def _check_order(self) -> MinutesInterval:
        if self.lower_minutes > self.upper_minutes:
            raise ValueError("区间 lower_minutes 不得大于 upper_minutes")
        return self


class ProbabilityPrediction(BaseModel):
    """``task_completion_probability`` 的概率部分（区间必填）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    result_kind: Literal[ResultKind.PROBABILITY_PREDICTION] = (
        ResultKind.PROBABILITY_PREDICTION
    )
    p_done: float = Field(ge=0.0, le=1.0)
    interval: NumericInterval

    @model_validator(mode="after")
    def _check_point_in_interval(self) -> ProbabilityPrediction:
        if not (self.interval.lower <= self.p_done <= self.interval.upper):
            raise ValueError("p_done 必须落在 interval 内")
        return self


class DurationPrediction(BaseModel):
    """耗时预测（区间必填、非负、单位固定 minutes）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    result_kind: Literal[ResultKind.DURATION_PREDICTION] = (
        ResultKind.DURATION_PREDICTION
    )
    expected_minutes: float = Field(ge=0.0)
    interval: MinutesInterval
    unit: Literal["minutes"] = "minutes"

    @model_validator(mode="after")
    def _check_point_in_interval(self) -> DurationPrediction:
        if not (
            self.interval.lower_minutes
            <= self.expected_minutes
            <= self.interval.upper_minutes
        ):
            raise ValueError("expected_minutes 必须落在 interval 内")
        return self


class PatternFinding(BaseModel):
    """行为规律发现（比例区间与 support_n 必填）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    result_kind: Literal[ResultKind.PATTERN_FINDING] = ResultKind.PATTERN_FINDING
    dimension: str = Field(min_length=1, max_length=64)
    stratum: str = Field(min_length=1, max_length=64)
    metric_name: str = Field(min_length=1, max_length=64)
    observed_rate: float = Field(ge=0.0, le=1.0)
    baseline_rate: float = Field(ge=0.0, le=1.0)
    interval: NumericInterval
    support_n: int = Field(ge=1)
    pattern_state: Literal["candidate", "supported", "refuted"]

    @model_validator(mode="after")
    def _check_rate_in_interval(self) -> PatternFinding:
        if not (
            self.interval.lower <= self.observed_rate <= self.interval.upper
        ):
            raise ValueError("observed_rate 必须落在 interval 内")
        if self.pattern_state == "refuted" and self.support_n < 1:
            raise ValueError("refuted 必须有 support_n")
        return self


class ChangeDetection(BaseModel):
    """变化信号。**不强制数值区间**，但必须给误报基线（T1）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    result_kind: Literal[ResultKind.CHANGE_DETECTION] = (
        ResultKind.CHANGE_DETECTION
    )
    detected: bool
    change_point_at: datetime | None = None
    change_point_event_id: str | None = Field(default=None, max_length=64)
    metric_before: float | None = None
    metric_after: float | None = None
    statistic: float | None = None
    threshold: float | None = None
    detector_name: str = Field(min_length=1, max_length=64)
    #: 误报基线说明（必填）：如「合成白噪声 1000 次，α=0.005 下平均 2.1 次误报」
    false_alarm_note: str = Field(min_length=1, max_length=512)
    #: 检测器是否确定性（KSWIN 非确定性必须为 False 并说明）
    deterministic: bool = True

    @model_validator(mode="after")
    def _check_detected_fields(self) -> ChangeDetection:
        if self.detected and self.change_point_at is None:
            raise ValueError("detected=True 必须给 change_point_at")
        return self


ValueUnion = Annotated[
    Union[
        ProbabilityPrediction,
        DurationPrediction,
        PatternFinding,
        ChangeDetection,
    ],
    Field(discriminator="result_kind"),
]


# ---------------------------------------------------------------------------
# 主记录
# ---------------------------------------------------------------------------
class InferenceRecordCreate(BaseModel):
    """写入台账的输入（仓储层强制注入 ``user_id``）。"""

    model_config = ConfigDict(extra="forbid")

    task_type: InferenceTaskType
    subject: InferenceSubject
    scope: ScopeSpec
    output_mode: OutputMode
    evidence_stage: EvidenceStage
    abstain_reason: AbstainReason | None = None
    value: ValueUnion | None = None
    uncertainty: InferenceUncertainty
    evidence_sufficiency: EvidenceSufficiency
    evidence_ref: EvidenceRefModel
    model: ModelIdentity
    as_of: datetime
    computed_at: datetime
    caveats: tuple[str, ...] = ()
    status_reason: str | None = Field(default=None, max_length=256)
    scope_hash: str = Field(min_length=64, max_length=64)
    evidence_scope_hash: str = Field(min_length=64, max_length=64)
    inference_key: str = Field(min_length=64, max_length=64)
    series_key: str = Field(min_length=64, max_length=64)

    @field_validator("caveats")
    @classmethod
    def _check_caveats(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        allowed = {item.value for item in CaveatCode}
        unknown = [item for item in value if item not in allowed]
        if unknown:
            raise ValueError(f"未知 caveat：{unknown}")
        return value

    @model_validator(mode="after")
    def _check_task_type_scope(self) -> InferenceRecordCreate:
        # V1 只允许三个 task_type 实际产出；预留类型一律拒绝写入
        if self.task_type is InferenceTaskType.PREFERENCE:
            raise ValueError("preference 在 V1 只保留接口，禁止写入")
        if self.task_type is InferenceTaskType.STRATEGY_EFFECT_READOUT:
            raise ValueError("strategy_effect_readout 在 V1 只保留接口，禁止写入")
        if self.task_type is InferenceTaskType.MEMORY_VALUE_HINT:
            raise ValueError("memory_value_hint 在 V1 只保留接口，禁止写入")
        if self.task_type is InferenceTaskType.PRIORITY_HINT:
            raise ValueError("priority_hint 在 V1 只保留接口，禁止写入")
        return self

    @model_validator(mode="after")
    def _check_output_mode(self) -> InferenceRecordCreate:
        if self.output_mode is OutputMode.ABSTAINED:
            if self.abstain_reason is None:
                raise ValueError("output_mode=abstained 必须给 abstain_reason")
            if self.value is not None:
                raise ValueError("output_mode=abstained 不得携带 value")
        else:
            if self.abstain_reason is not None:
                raise ValueError(
                    "非 abstained 不得携带 abstain_reason"
                )
            if self.value is None:
                raise ValueError(
                    f"output_mode={self.output_mode.value} 必须给 value"
                )
        return self

    @model_validator(mode="after")
    def _check_task_value_pair(self) -> InferenceRecordCreate:
        if self.value is None:
            return self
        kind = self.value.result_kind
        task = self.task_type
        if task is InferenceTaskType.TASK_COMPLETION_PROBABILITY:
            if kind not in (
                ResultKind.PROBABILITY_PREDICTION,
                ResultKind.DURATION_PREDICTION,
            ):
                raise ValueError(
                    "task_completion_probability 的 value 必须是"
                    " probability_prediction 或 duration_prediction"
                )
        elif task is InferenceTaskType.BEHAVIOR_PATTERN:
            if kind is not ResultKind.PATTERN_FINDING:
                raise ValueError(
                    "behavior_pattern 的 value 必须是 pattern_finding"
                )
        elif task is InferenceTaskType.CHANGE_SIGNAL:
            if kind is not ResultKind.CHANGE_DETECTION:
                raise ValueError("change_signal 的 value 必须是 change_detection")
        return self

    @model_validator(mode="after")
    def _check_mandatory_caveats(self) -> InferenceRecordCreate:
        present = set(self.caveats)
        # DP-6：认知模块永不产出权威掌握度
        if CaveatCode.NOT_AUTHORITATIVE_MASTERY.value not in present:
            raise ValueError(
                "caveats 必须包含 not_authoritative_mastery（DP-6）"
            )
        # 行为规律必须声明描述性而非因果
        if self.task_type is InferenceTaskType.BEHAVIOR_PATTERN:
            if CaveatCode.DESCRIPTIVE_NOT_CAUSAL.value not in present:
                raise ValueError(
                    "behavior_pattern 的 caveats 必须包含 descriptive_not_causal"
                )
        # 变化信号必须声明原因未知
        if self.task_type is InferenceTaskType.CHANGE_SIGNAL:
            if CaveatCode.CAUSE_UNKNOWN.value not in present:
                raise ValueError(
                    "change_signal 的 caveats 必须包含 cause_unknown"
                )
        # 群体先验主导时必须声明
        if self.scope.population_prior_used:
            if CaveatCode.POPULATION_PRIOR_DOMINANT.value not in present:
                raise ValueError(
                    "population_prior_used=True 时 caveats 必须包含"
                    " population_prior_dominant"
                )
        return self

    @model_validator(mode="after")
    def _check_time_order(self) -> InferenceRecordCreate:
        if self.as_of > self.computed_at:
            raise ValueError("as_of 不得晚于 computed_at")
        return self


class InferenceRecord(BaseModel):
    """台账中的一条推断（读模型）。"""

    model_config = ConfigDict(extra="forbid")

    inference_id: UUID
    user_id: UUID
    is_inference: Literal[True] = True
    task_type: InferenceTaskType
    subject: InferenceSubject
    scope: ScopeSpec
    output_mode: OutputMode
    evidence_stage: EvidenceStage
    abstain_reason: AbstainReason | None = None
    value: ValueUnion | None = None
    uncertainty: InferenceUncertainty
    evidence_sufficiency: EvidenceSufficiency
    evidence_ref: EvidenceRefModel
    model: ModelIdentity
    as_of: datetime
    computed_at: datetime
    status: InferenceStatus
    status_reason: str | None = None
    supersedes_id: UUID | None = None
    recompute_state: RecomputeState = RecomputeState.NONE
    recompute_reason: str | None = None
    last_recomputed_at: datetime | None = None
    caveats: tuple[str, ...] = ()
    inference_key: str
    series_key: str
    recorded_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    delete_reason: str | None = None

    @model_validator(mode="after")
    def _check_serialization(self) -> InferenceRecord:
        # is_inference 恒真：Pydantic 的 Literal[True] 已保证，这里只做显式提醒
        if self.is_inference is not True:  # pragma: no cover - 类型层已挡
            raise ValueError("is_inference 必须恒为 true")
        if self.deleted_at is not None and self.deleted_by is None:
            raise ValueError("软删必须记录 deleted_by")
        return self

    def transition_allowed(self, target: InferenceStatus) -> bool:
        """判定能否迁移到 ``target``（A.4 状态机）。"""

        return allowed_transition(self.status.value, target.value)


class InferencePage(BaseModel):
    """分页结果。"""

    model_config = ConfigDict(extra="forbid")

    items: tuple[InferenceRecord, ...] = ()
    next_cursor: str | None = None


# ---------------------------------------------------------------------------
# 只读服务协议（供上层/planning/tutor 消费）
# ---------------------------------------------------------------------------
@runtime_checkable
class InferenceReadService(Protocol):
    """上层只读接口（A.6）。空结果不是错误；无权限不泄露存在性。"""

    async def list_inferences(
        self,
        ctx: RequestContext,
        *,
        task_type: InferenceTaskType | None = None,
        subject_type: str | None = None,
        subject_id: str | None = None,
        status_in: Sequence[InferenceStatus] = (InferenceStatus.ACTIVE,),
        computed_after: datetime | None = None,
        computed_before: datetime | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> InferencePage:
        """按条件列出推断；默认只返回 ``active`` 且未软删。"""

    async def get_inference(
        self,
        ctx: RequestContext,
        *,
        inference_id: UUID,
    ) -> InferenceRecord | None:
        """读取单条（含证据引用）；非本人视为不存在。"""

    async def find_inferences_by_events(
        self,
        ctx: RequestContext,
        *,
        event_ids: Sequence[UUID],
    ) -> tuple[InferenceRecord, ...]:
        """反查引用了这些事件的推断（变更传播用）。"""


class InferenceStatusService(Protocol):
    """管理接口：撤销、过期、重算请求（受权限控制）。"""

    async def request_revoke(
        self,
        ctx: RequestContext,
        *,
        inference_id: UUID,
        reason: str,
    ) -> InferenceRecord:
        """用户申诉触发的撤销请求。"""

    async def request_recompute(
        self,
        ctx: RequestContext,
        *,
        inference_id: UUID,
        reason: str,
    ) -> InferenceRecord:
        """请求重算（不立即执行，只置 ``recompute_state=requested``）。"""
