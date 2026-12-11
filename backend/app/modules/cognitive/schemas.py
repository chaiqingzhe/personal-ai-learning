"""HTTP 层的请求/响应模型（只做形状转换，不含业务逻辑）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "CapabilitiesOut",
    "DailyLearningRequest",
    "RecomputeJobRequest",
    "InferenceDetailOut",
    "InferenceListOut",
    "RecomputeRequest",
    "RevokeRequest",
]


class InferenceDetailOut(BaseModel):
    """单条推断的对外形态（``is_inference`` 恒在，不可省略）。"""

    model_config = ConfigDict(extra="forbid")

    inference_id: UUID
    is_inference: Literal[True] = True
    task_type: str
    subject_type: str
    subject_id: str
    output_mode: str
    evidence_stage: str
    abstain_reason: str | None = None
    result_kind: str | None = None
    value: dict[str, Any] | None = None
    uncertainty: dict[str, Any]
    evidence_sufficiency: dict[str, Any]
    caveats: list[str] = Field(default_factory=list)
    model: dict[str, Any]
    as_of: datetime
    computed_at: datetime
    status: str
    status_reason: str | None = None
    recompute_state: str
    deleted_at: datetime | None = None


class InferenceListOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[InferenceDetailOut] = Field(default_factory=list)
    next_cursor: str | None = None
    count: int = 0


class RevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=256)


class RecomputeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=256)


class CapabilityItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    status: Literal["supported", "unsupported", "degraded"]
    note: str | None = None


class CapabilitiesOut(BaseModel):
    """能力协商（模仿 MR-0 的语义，供上层判断降级行为）。"""

    model_config = ConfigDict(extra="forbid")

    module: str = "cognitive"
    contract_version: str
    task_types: list[CapabilityItem] = Field(default_factory=list)
    sources: list[CapabilityItem] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class DailyLearningRequest(BaseModel):
    """每日学习的手动触发参数。"""

    model_config = ConfigDict(extra="forbid")

    dry_run: bool = False
    limit_users: int = Field(default=500, ge=1, le=2000)
    events_per_user: int = Field(default=2000, ge=10, le=5000)


class RecomputeJobRequest(BaseModel):
    """重算 / 周期触发参数。"""

    model_config = ConfigDict(extra="forbid")

    dry_run: bool = False
    limit_users: int = Field(default=200, ge=1, le=2000)
    events_per_user: int = Field(default=2000, ge=10, le=5000)
