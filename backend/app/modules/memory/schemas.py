"""Pydantic 请求/响应模型（``/api/v1/memory``）。

记忆是**账号级**资源：``user_id`` 只来自请求上下文，body 不接受任何身份字段。
``source_event_ids`` 缺省为空列表而**不是**必填字段——这样漏传证据也会走
service 的 ``evidence_required`` 业务错误（422 + 明确 code），而不是笼统的
参数校验失败。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

FACT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


class MemoryFactCreateIn(BaseModel):
    """创建一条记忆断言；``source_event_ids`` 必须最终非空。"""

    model_config = ConfigDict(extra="forbid")

    fact_type: str = Field(default="other", max_length=48)
    content: str = Field(min_length=1, max_length=4000)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    source_event_ids: list[UUID] = Field(default_factory=list)

    @field_validator("fact_type")
    @classmethod
    def _validate_fact_type(cls, value: str) -> str:
        text = value.strip()
        if not FACT_TYPE_RE.match(text):
            raise ValueError("fact_type 必须是 snake_case slug（如 preference/goal）")
        return text

    @field_validator("content")
    @classmethod
    def _strip_content(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("content 不能为空")
        return text


class MemoryFactOut(BaseModel):
    id: UUID
    user_id: UUID
    space_id: UUID | None
    fact_type: str
    content: str
    source_event_ids: list[UUID]
    confidence: float
    status: str
    created_at: datetime
    updated_at: datetime


class MemoryFactListOut(BaseModel):
    items: list[MemoryFactOut]
    total: int
    limit: int
    offset: int


class MemorySourceEventOut(BaseModel):
    """回查到的证据事件投影（来自 ``attempt_events`` 只读镜像）。"""

    attempt_id: UUID
    space_id: UUID
    question_id: UUID
    knowledge_point_id: UUID | None
    evidence_type: str
    is_correct: bool
    created_at: datetime


class MemoryInferenceRefOut(BaseModel):
    """认知推断引用（只读展示；``is_inference`` 永远为 True）。"""

    inference_id: UUID
    task_type: str
    output_mode: str
    status: str
    as_of: datetime
    computed_at: datetime
    value: dict[str, Any] | None = None
    caveats: list[str] = Field(default_factory=list)
    is_inference: bool = True


class MemoryFactSourcesOut(BaseModel):
    fact_id: UUID
    source_event_ids: list[UUID]
    events: list[MemorySourceEventOut]
    #: 关于该事实的认知推断引用；认知模块缺席/影子模式/无推断时为空。
    inference_refs: list[MemoryInferenceRefOut] = Field(default_factory=list)