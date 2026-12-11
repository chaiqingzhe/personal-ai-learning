"""Request/response schemas for ``/api/v1/tutor``.

The API deliberately exposes no gateway key, base URL or other space's config
(project book 1378–1388).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

_STRICT = ConfigDict(extra="forbid")


# --------------------------------------------------------------------- requests
class SessionMaterial(BaseModel):
    """材料定位（B3 验收 3）：这是哪份材料、在材料里的哪一处。

    ``title`` 必填（哪怕是「课程节点：一元一次方程」这种合成标题）；
    ``locator``、``resource_id``、``href`` 都可空——能做到哪一步取决于上游有没有。
    """

    model_config = _STRICT

    title: str = Field(min_length=1, max_length=200)
    locator: str | None = Field(default=None, max_length=200)
    resource_id: UUID | None = None
    href: str | None = Field(default=None, max_length=500)


class SessionCreateRequest(BaseModel):
    model_config = _STRICT

    question_id: UUID | None = None
    # 为什么选这道题（课程节点 / 薄弱点 / 用户自选）。可空 = 自由提问。
    selection_reason: str | None = Field(default=None, max_length=500)
    material: SessionMaterial | None = None
    # 从课程节点进来时带上该节点，会话与知识节点建立真实关联（B3 验收 1）。
    node_id: UUID | None = None


class TurnRequest(BaseModel):
    model_config = _STRICT

    message: str = Field(min_length=1, max_length=8000)
    step_records: list[dict[str, Any]] | None = None
    error_type: str | None = Field(default=None, max_length=32)
    duration_ms: int | None = Field(default=None, ge=0)
    expected_duration_ms: int | None = Field(default=None, ge=0)
    # ``None`` = infer from error_type/step_records (see service.respond).
    submitted: bool | None = None


class HintAcceptRequest(BaseModel):
    model_config = _STRICT

    # Only ``L4`` needs an explicit target; otherwise the next rung is used.
    target_level: str | None = Field(default=None, max_length=2)


class PauseRequest(BaseModel):
    model_config = _STRICT

    paused: bool = True


class RubricRequest(BaseModel):
    model_config = _STRICT

    self_explanation: str = Field(min_length=1, max_length=4000)


class LLMConfigRequest(BaseModel):
    model_config = _STRICT

    model_alias: str = Field(min_length=1, max_length=128)
    fallback_alias: str | None = Field(default=None, max_length=128)
    max_tokens: int | None = Field(default=None, gt=0, le=100000)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    enabled: bool = True


# -------------------------------------------------------------------- responses
class ProgressSchema(BaseModel):
    model_config = _STRICT

    no_progress: bool
    reasons: list[str]
    streak: int
    escalated: bool = False


class SessionResponse(BaseModel):
    model_config = _STRICT

    session_id: UUID
    space_id: UUID
    user_id: UUID
    question_id: UUID | None
    policy: str
    solution_view: str
    max_hint_level: int
    current_hint_level: str
    paused: bool
    status: str
    no_progress_streak: int
    hint_offered: bool
    hint_declined: bool
    auto_hint: bool
    viewed_solution_before_answer: bool
    force_e3: bool
    max_hint_level_used: str
    # N1: E3 复测本应创建但 planning 暂不可用，下一次交互会重试。
    retest_pending: bool = False
    # B3 验收 3：会话自带的选题原因 + 材料定位（历史会话/自由提问为空）。
    selection_reason: str | None = None
    material: SessionMaterial | None = None
    # B3 验收 1：从课程节点进来时挂上的知识节点。
    node_id: UUID | None = None
    #: B3「区分微课和题目提示」：question_hint=按题给出的阶梯提示；
    #: micro_lesson=节点级微课（无题，讲这一节）；free=自由提问。
    content_kind: str = "free"
    created_at: datetime | None = None
    updated_at: datetime | None = None


class TurnRecord(BaseModel):
    """一个已落库的回合（用于刷新后恢复对话，B3 验收 4）。"""

    model_config = _STRICT

    turn_id: UUID
    turn_index: int
    role: str
    content: str
    hint_level: str | None
    degraded: bool
    created_at: datetime | None = None


class TurnsResponse(BaseModel):
    model_config = _STRICT

    session_id: UUID
    items: list[TurnRecord]
    total: int


class TurnResponse(BaseModel):
    model_config = _STRICT

    session_id: UUID
    turn_id: UUID | None
    reply: str
    reply_source: str
    hint_level: str
    previous_hint_level: str
    progress: ProgressSchema
    upgrade_offered: bool
    offered_level: str | None
    evidence_type: str
    e3_required: bool
    degraded: bool
    paused: bool
    force_e3: bool


class ProgressResponse(BaseModel):
    model_config = _STRICT

    session_id: UUID
    current_hint_level: str
    no_progress_streak: int
    total_no_progress_events: int
    last_reason: str | None
    paused: bool
    status: str


class SolutionResponse(BaseModel):
    model_config = _STRICT

    session_id: UUID
    question_id: UUID | None
    available: bool
    solution: str | None
    solution_view: str
    evidence_type: str
    e3_required: bool
    retest_triggered: bool
    retest_reason: str | None


class RubricResponse(BaseModel):
    model_config = _STRICT

    session_id: UUID
    root_cause_match: bool
    path_coherent: bool
    confidence: float
    satisfied: bool
    degraded: bool
    hint_level: str
    previous_hint_level: str
    downgraded: bool


class CostLineResponse(BaseModel):
    model_config = _STRICT

    month: str
    cost_class: str
    used_credits: float
    limit_credits: float | None
    unpriced_calls: int


class CostResponse(BaseModel):
    model_config = _STRICT

    space_id: UUID
    month: str
    lines: list[CostLineResponse]
    total_credits: float


class LLMCallLogEntry(BaseModel):
    """One read-only ``llm_call_logs`` row.

    The table stores no prompt/response body, and this schema deliberately
    mirrors only the attribution columns — a call log is metadata, never content.
    """

    model_config = _STRICT

    created_at: datetime | None = None
    model: str
    provider: str | None = None
    task_type: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_credits: float | None = None
    cached: bool = False
    fallback_from: str | None = None
    status: str = "ok"


class LLMCallsResponse(BaseModel):
    """``GET /llm/calls`` — newest-first, space-scoped call流水 (owner/admin)."""

    model_config = _STRICT

    space_id: UUID
    month: str | None = None
    limit: int
    offset: int
    total: int
    items: list[LLMCallLogEntry]


class LLMConfigResponse(BaseModel):
    model_config = _STRICT

    space_id: UUID
    model_alias: str
    fallback_alias: str | None
    max_tokens: int | None
    temperature: float | None
    enabled: bool
    updated_at: datetime | None = None
    # Gateway metadata is read-only and derived from env; the key itself is
    # represented by a boolean only — never by its value.
    warning: str | None = None
    base_url: str = ""
    has_api_key: bool = False
    default_model: str = ""


class LLMModelEntry(BaseModel):
    """One model alias returned by the gateway (``raw`` stays server-side)."""

    model_config = _STRICT

    id: str
    owned_by: str | None = None


class LLMModelsResponse(BaseModel):
    """``GET /llm/models`` — discovery status is data, not an HTTP error."""

    model_config = _STRICT

    available: bool
    models: list[LLMModelEntry]
    default_model: str = ""
    cached: bool = False
    base_url_configured: bool = False
    api_key_configured: bool = False
    reason: str | None = None
    hint: str | None = None


class LLMConfigOverviewResponse(BaseModel):
    """``GET /llm/config`` — owner/admin only; never contains the API key."""

    model_config = _STRICT

    space_id: UUID
    model_alias: str
    fallback_alias: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    enabled: bool = True
    updated_at: datetime | None = None
    config_present: bool = False
    base_url: str = ""
    has_api_key: bool = False
    default_model: str = ""
    models_available: bool = False
    available_models: list[LLMModelEntry] = Field(default_factory=list)
    models_reason: str | None = None
    models_hint: str | None = None


class CircuitStateResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    state: str


class LLMHealthResponse(BaseModel):
    model_config = _STRICT

    ok: bool
    gateway_reachable: bool
    gateway_models: list[str]
    circuits: dict[str, dict[str, Any]]
    checked_at: datetime | None
    degraded: bool


__all__ = [
    "CircuitStateResponse",
    "CostLineResponse",
    "CostResponse",
    "HintAcceptRequest",
    "LLMCallLogEntry",
    "LLMCallsResponse",
    "LLMConfigOverviewResponse",
    "LLMConfigRequest",
    "LLMConfigResponse",
    "LLMHealthResponse",
    "LLMModelEntry",
    "LLMModelsResponse",
    "PauseRequest",
    "ProgressResponse",
    "ProgressSchema",
    "RubricRequest",
    "RubricResponse",
    "SessionCreateRequest",
    "SessionMaterial",
    "SessionResponse",
    "SolutionResponse",
    "TurnRecord",
    "TurnRequest",
    "TurnResponse",
    "TurnsResponse",
]