"""Pydantic 请求/响应模型（``/api/v1/diagnosis``）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

PriorSourceInput = Literal[
    "imported",
    "self_report",
    "graph_topology",
    "peer_aggregate",
    "llm_draft",
]


class SessionCreateIn(BaseModel):
    """建会话；``stage_tag`` 省略时取当前 space 的学段。"""

    model_config = ConfigDict(extra="forbid")

    stage_tag: str | None = Field(default=None, max_length=32)


class AnswerIn(BaseModel):
    """一题作答；可传原始作答由服务端判分，或沿用自报 ``is_correct``。"""

    model_config = ConfigDict(extra="forbid")

    question_id: UUID
    is_correct: bool | None = None
    submitted_answer: Any | None = Field(
        default=None, description="学生原始作答；提供时按共享判分契约自动判分"
    )
    duration_ms: int | None = Field(default=None, ge=0)
    task_id: UUID | None = Field(
        default=None, description="关联的 planning 任务（落 step_records/external_task_id）"
    )
    tutor_session_id: UUID | None = Field(
        default=None, description="关联的导师会话（落 step_records）"
    )


class PriorSignalIn(BaseModel):
    """写入一档第 0 层先验信号（唯一键 user+kp+source）。"""

    model_config = ConfigDict(extra="forbid")

    knowledge_point_id: UUID
    source: PriorSourceInput
    payload: dict[str, Any] = Field(default_factory=dict)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    version: str | None = Field(default=None, max_length=64)


class PriorSignalOut(BaseModel):
    ok: bool = True
    source: str


class SessionOut(BaseModel):
    """会话投影（预算、状态、结论 JSON）。"""

    session_id: UUID
    space_id: UUID
    user_id: UUID
    stage_tag: str
    status: str
    question_budget: int
    asked_count: int
    max_sessions: int
    started_at: datetime
    ended_at: datetime | None = None
    provisional: bool
    stopped_reason: str | None = None
    verdict: dict[str, Any] | None = None


class QuestionOut(BaseModel):
    """下一题投影（含选题时的预测通过概率，供客户端解释难度）。"""

    question_id: UUID
    version: int
    stem: str
    question_type: str
    difficulty: float | None = None
    knowledge_point_ids: list[UUID]
    predicted_probability: float


class AnswerOut(BaseModel):
    """答题结果 + 是否已触发停诊。"""

    session: SessionOut
    stopped: bool
    stop_reason: str | None = None
    question_id: UUID
    is_correct: bool | None
    grading_source: str = "objective_auto"


class VerdictEntryOut(BaseModel):
    """单知识点三档结论。"""

    knowledge_point_id: UUID
    level: str
    mastery_estimate: float
    uncertainty: float
    is_provisional: bool
    unstable: bool = False


class VerdictOut(BaseModel):
    """会话结论（三档 + provisional / unstable 副标记）。"""

    session_id: UUID
    status: str
    provisional: bool
    stopped_reason: str | None = None
    end_reason: str | None = None
    entries: list[VerdictEntryOut] = Field(default_factory=list)


__all__ = [
    "AnswerIn",
    "AnswerOut",
    "PriorSignalIn",
    "PriorSignalOut",
    "QuestionOut",
    "SessionCreateIn",
    "SessionOut",
    "VerdictEntryOut",
    "VerdictOut",
]