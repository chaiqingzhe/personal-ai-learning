"""REST 请求/响应模型（``/api/v1/attempts``）。

请求体只暴露「作答事实」，**不接受** ``user_id`` / ``space_id`` / ``evidence_weight``：
身份来自 ``RequestContext``，权重由 ``EvidenceEventStore`` 按六档表权威填充
（项目书 4.2 / 7.4）。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.evidence import (
    AttemptEventIn,
    AttemptEventOut,
    EvidenceType,
    HintLevel,
    WeightSource,
)
from app.kernel.errors import ValidationFailed


# 预计耗时在 ``step_records`` JSONB 里的保留键；V1 不新增列、不建迁移。
EXPECTED_DURATION_KEY = "expected_duration_ms"
#: 任务 / 导师会话引用（优先落 JSONB 与既有 ``external_task_id``，不建迁移）。
TASK_ID_KEY = "task_id"
TUTOR_SESSION_ID_KEY = "tutor_session_id"
GRADING_SOURCE_KEY = "grading_source"


def _merge_refs(
    step_records: dict[str, Any] | None,
    *,
    task_id: UUID | None,
    tutor_session_id: UUID | None,
) -> dict[str, Any] | None:
    """把任务/导师会话引用并入 ``step_records``（不改动调用方字典）。"""

    if task_id is None and tutor_session_id is None:
        return step_records
    merged: dict[str, Any] = dict(step_records or {})
    if task_id is not None:
        merged.setdefault(TASK_ID_KEY, str(task_id))
    if tutor_session_id is not None:
        merged.setdefault(TUTOR_SESSION_ID_KEY, str(tutor_session_id))
    return merged


def _merge_expected_duration(
    step_records: dict[str, Any] | None,
    expected_duration_ms: int | None,
) -> dict[str, Any] | None:
    """把 ``expected_duration_ms`` 并入 ``step_records``（不改动调用方字典）。

    该值只用于练习页「实际耗时 > 2×预计」的无进展判定，不参与六档权重与
    Beta 后验：``is_objective_evidence`` 只认 ``objective/auto_graded`` 两个
    标记，因此这里追加键不会改变 E6 的客观/主观口径。
    """

    if expected_duration_ms is None:
        return step_records
    merged: dict[str, Any] = dict(step_records or {})
    merged[EXPECTED_DURATION_KEY] = int(expected_duration_ms)
    return merged


def _expected_duration_from(
    step_records: dict[str, Any] | None,
) -> int | None:
    """从已落库的 ``step_records`` 中取回 ``expected_duration_ms``。"""

    if not isinstance(step_records, dict):
        return None
    value = step_records.get(EXPECTED_DURATION_KEY)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


class AttemptCreate(BaseModel):
    """记录一次作答（body 字段对应 kernel ``AttemptEventIn``）。"""

    model_config = ConfigDict(extra="forbid")

    question_id: UUID
    question_version: int = Field(ge=1)
    evidence_type: EvidenceType | None = None
    hint_level_used: HintLevel | None = None
    client_attempt_id: UUID = Field(description="客户端生成，同一作答只入账一次")
    # 旧路径：客户端自报对错（兼容既有调用方）；新路径用 submitted_answer 由
    # 服务端按共享判分契约自动判分，或 self_report=True 记自评。
    is_correct: bool | None = None
    submitted_answer: Any | None = Field(
        default=None,
        description="学生原始作答；提供时由服务端自动判分（客观/待审/自评三态）",
    )
    self_report: bool = Field(
        default=False,
        description="学生自评「会做」；只记低权重 E3，不进入独立计数",
    )
    task_id: UUID | None = Field(
        default=None, description="关联的 planning 任务（落 step_records/external_task_id）"
    )
    tutor_session_id: UUID | None = Field(
        default=None, description="关联的导师会话（落 step_records）"
    )
    viewed_solution_before_answer: bool = False
    is_retest: bool = False
    parent_attempt_id: UUID | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    expected_duration_ms: int | None = Field(
        default=None,
        ge=0,
        le=86400000,
        description=(
            "预计耗时（毫秒），供练习页「实际耗时 > 2×预计」的无进展判定使用；"
            "V1 不新增列，随 step_records 落库并在响应 metadata 回显"
        ),
    )
    step_records: dict[str, Any] | None = Field(
        default=None,
        description=(
            "步骤级过程；E6 用 objective / auto_graded = true 标记客观判分"
            "（否则按主观成果自评 0.60 记账）"
        ),
    )
    error_type: str | None = Field(default=None, max_length=64)
    hint_detail: dict[str, Any] | None = None
    parser_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    external_task_id: str | None = Field(default=None, max_length=128)
    soft_evidence_weight: float | None = Field(default=None, ge=-1.0, le=1.0)
    weight_source: WeightSource = WeightSource.V1_PRIOR

    @property
    def uses_server_grading(self) -> bool:
        """是否走服务端判分入口（提交答案或自评），而非旧的自报对错。"""

        return self.self_report or self.submitted_answer is not None

    def to_event(
        self,
        ctx: RequestContext,
        *,
        is_correct: bool | None = None,
        evidence_type: EvidenceType | None = None,
        hint_level_used: HintLevel | None = None,
        step_records: dict[str, Any] | None = None,
    ) -> AttemptEventIn:
        if ctx.space_id is None or ctx.user_id is None:
            raise ValueError("记录作答需要 space_id 与 user_id 上下文")
        resolved_correct = self.is_correct if is_correct is None else is_correct
        if resolved_correct is None:
            raise ValidationFailed(
                "answer_required",
                "缺少可判定的作答：请传 is_correct（旧路径）或 submitted_answer/self_report",
                details={},
            )
        resolved_type = evidence_type or self.evidence_type
        if resolved_type is None:
            raise ValidationFailed(
                "evidence_type_required", "旧路径必须提供 evidence_type", details={}
            )
        resolved_hint = hint_level_used or self.hint_level_used or HintLevel.L0
        records = _merge_expected_duration(
            self.step_records if step_records is None else step_records,
            self.expected_duration_ms,
        )
        records = _merge_refs(
            records, task_id=self.task_id, tutor_session_id=self.tutor_session_id
        )
        return AttemptEventIn(
            space_id=ctx.space_id,
            user_id=ctx.user_id,
            question_id=self.question_id,
            question_version=self.question_version,
            evidence_type=resolved_type,
            hint_level_used=resolved_hint,
            client_attempt_id=self.client_attempt_id,
            is_correct=bool(resolved_correct),
            viewed_solution_before_answer=self.viewed_solution_before_answer,
            is_retest=self.is_retest,
            parent_attempt_id=self.parent_attempt_id,
            duration_ms=self.duration_ms,
            step_records=records,
            error_type=self.error_type,
            hint_detail=self.hint_detail,
            parser_confidence=self.parser_confidence,
            external_task_id=self.external_task_id
            or (str(self.task_id) if self.task_id is not None else None),
            soft_evidence_weight=self.soft_evidence_weight,
            weight_source=self.weight_source,
        )


class AttemptCorrection(BaseModel):
    """更正一条已入账的作答；``is_correct`` 由 Store 取反，不接受客户端指定。"""

    model_config = ConfigDict(extra="forbid")

    question_id: UUID
    question_version: int = Field(ge=1)
    evidence_type: EvidenceType
    hint_level_used: HintLevel
    client_attempt_id: UUID
    viewed_solution_before_answer: bool = False
    duration_ms: int | None = Field(default=None, ge=0)
    step_records: dict[str, Any] | None = Field(
        default=None,
        description=(
            "步骤级过程；E6 用 objective / auto_graded = true 标记客观判分"
            "（否则按主观成果自评 0.60 记账）"
        ),
    )
    error_type: str | None = Field(default=None, max_length=64)
    hint_detail: dict[str, Any] | None = None
    parser_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    external_task_id: str | None = Field(default=None, max_length=128)
    soft_evidence_weight: float | None = Field(default=None, ge=-1.0, le=1.0)

    def to_event(self, ctx: RequestContext, *, inverted_is_correct: bool) -> AttemptEventIn:
        if ctx.space_id is None or ctx.user_id is None:
            raise ValueError("更正作答需要 space_id 与 user_id 上下文")
        return AttemptEventIn(
            space_id=ctx.space_id,
            user_id=ctx.user_id,
            question_id=self.question_id,
            question_version=self.question_version,
            evidence_type=self.evidence_type,
            hint_level_used=self.hint_level_used,
            client_attempt_id=self.client_attempt_id,
            is_correct=inverted_is_correct,
            viewed_solution_before_answer=self.viewed_solution_before_answer,
            duration_ms=self.duration_ms,
            step_records=self.step_records,
            error_type=self.error_type,
            hint_detail=self.hint_detail,
            parser_confidence=self.parser_confidence,
            external_task_id=self.external_task_id,
            soft_evidence_weight=self.soft_evidence_weight,
        )


class KnowledgeStateChange(BaseModel):
    """一条作答写入后某个知识点的状态快照。

    结构与 ``attempt.recorded`` / ``attempt.corrected`` 事件 payload 里的
    ``knowledge_state_changes[*]`` 保持一致；``mastery_level`` 是五级映射结果
    （``mastery_prob`` 按读时懒衰减重算，此处保留 6 位小数）。
    """

    model_config = ConfigDict(extra="forbid")

    knowledge_point_id: UUID
    mastery_level: str
    mastery_prob: float
    uncertainty: float
    independent_sample_count: int
    provisional: bool


class AttemptEventResponse(BaseModel):
    """``AttemptEventOut`` 的 HTTP 投影（``metadata.from_cache`` 表示幂等命中）。"""

    model_config = ConfigDict(from_attributes=True)

    attempt_id: UUID
    space_id: UUID
    user_id: UUID
    question_id: UUID
    question_version: int
    evidence_type: EvidenceType
    hint_level_used: HintLevel
    is_correct: bool
    evidence_weight: float
    weight_source: WeightSource
    created_at: datetime
    client_attempt_id: UUID
    viewed_solution_before_answer: bool
    is_retest: bool
    parent_attempt_id: UUID | None
    duration_ms: int | None
    step_records: dict[str, Any] | None
    error_type: str | None
    hint_detail: dict[str, Any] | None
    parser_confidence: float | None
    external_task_id: str | None
    soft_evidence_weight: float | None
    corrects_attempt_id: UUID | None
    estimator_version: str | None
    metadata: dict[str, Any] = Field(default_factory=dict)
    knowledge_state_changes: list[KnowledgeStateChange] = Field(
        default_factory=list,
        description=(
            "本次写入后涉及知识点的状态快照（幂等命中时为当前状态）；"
            "默认空列表，保证旧客户端向后兼容"
        ),
    )


def attempt_response(
    out: AttemptEventOut,
    *,
    knowledge_state_changes: Sequence[KnowledgeStateChange] = (),
) -> AttemptEventResponse:
    # ``expected_duration_ms`` 落库在 ``step_records``（不新增列），响应里在
    # ``metadata`` 回显一份，练习页无需再解析 ``step_records``。
    metadata = dict(out.metadata)
    expected_duration_ms = _expected_duration_from(out.step_records)
    if expected_duration_ms is not None:
        metadata.setdefault(EXPECTED_DURATION_KEY, expected_duration_ms)
    return AttemptEventResponse(
        attempt_id=out.attempt_id,
        space_id=out.space_id,
        user_id=out.user_id,
        question_id=out.question_id,
        question_version=out.question_version,
        evidence_type=out.evidence_type,
        hint_level_used=out.hint_level_used,
        is_correct=out.is_correct,
        evidence_weight=out.evidence_weight,
        weight_source=out.weight_source,
        created_at=out.created_at,
        client_attempt_id=out.client_attempt_id,
        viewed_solution_before_answer=out.viewed_solution_before_answer,
        is_retest=out.is_retest,
        parent_attempt_id=out.parent_attempt_id,
        duration_ms=out.duration_ms,
        step_records=out.step_records,
        error_type=out.error_type,
        hint_detail=out.hint_detail,
        parser_confidence=out.parser_confidence,
        external_task_id=out.external_task_id,
        soft_evidence_weight=out.soft_evidence_weight,
        corrects_attempt_id=out.corrects_attempt_id,
        estimator_version=out.estimator_version,
        metadata=metadata,
        knowledge_state_changes=list(knowledge_state_changes),
    )


class AttemptListResponse(BaseModel):
    items: list[AttemptEventResponse]
    total: int
    limit: int
    offset: int


class AttemptAnswerResponse(BaseModel):
    """服务端判分入口的响应：三态 + 真实证据等级 + 可选已入账事件。

    ``status=recorded`` 时 ``attempt`` 是已入账事件；``pending_review`` 时
    不写证据（``attempt=None``），原始作答照常返回给客户端待人工复核。
    """

    status: str
    grading_source: str
    question_id: UUID
    question_version: int
    is_correct: bool | None
    evidence_type: str | None = None
    evidence_weight: float | None = None
    independent: bool = False
    task_id: str | None = None
    tutor_session_id: str | None = None
    attempt: AttemptEventResponse | None = None
    knowledge_state_changes: list[KnowledgeStateChange] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeStateResponse(BaseModel):
    user_id: UUID
    knowledge_point_id: UUID
    mastery_prob: float
    uncertainty: float
    independent_sample_count: int
    mastery_level: str
    as_of: datetime
    provisional: bool


class KnowledgeStateListResponse(BaseModel):
    items: list[KnowledgeStateResponse]
    empty: list[KnowledgeStateResponse] = Field(
        default_factory=list,
        description="显式查询但尚无证据的知识点（Beta(1,1) 空状态，provisional=true）",
    )


class CapabilityStateResponse(BaseModel):
    user_id: UUID
    capability_id: UUID
    estimate: float
    uncertainty: float
    sample_count: int
    estimator_version: str
    as_of: datetime
    schema_version: int


class CapabilityStateListResponse(BaseModel):
    items: list[CapabilityStateResponse]


__all__ = [
    "AttemptAnswerResponse",
    "AttemptCorrection",
    "AttemptCreate",
    "AttemptEventResponse",
    "AttemptListResponse",
    "CapabilityStateListResponse",
    "CapabilityStateResponse",
    "KnowledgeStateChange",
    "KnowledgeStateListResponse",
    "KnowledgeStateResponse",
    "attempt_response",
]