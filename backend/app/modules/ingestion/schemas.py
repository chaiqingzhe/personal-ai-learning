"""Request/response schemas for ``/api/v1/ingestion``."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class DocumentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=512)
    mime: str = Field(default="application/octet-stream", max_length=128)
    content_base64: str | None = None
    storage_uri: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class DocumentOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    space_id: UUID
    user_id: UUID | None
    name: str
    mime: str
    size_bytes: int
    sha256: str
    storage_uri: str | None
    status: str
    parse_generation: int
    index_version: int
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    reused: bool = False


class ParseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parse_generation: int | None = Field(default=None, ge=1)
    profile: str | None = None


class ParseSubmitOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: UUID
    channel: str
    status: str


class ParseTaskOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    space_id: UUID
    user_id: UUID | None
    document_id: UUID
    parse_generation: int
    channel: str
    status: str
    attempt_count: int
    max_attempts: int
    external_task_id: str | None
    cost_credits: float
    parser_confidence: float | None
    next_poll_at: datetime | None
    last_error: str | None
    router_decision: dict[str, Any]
    payload: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class SearchFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scopes: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    stage_tag: str | None = None
    quality_grade_min: str | None = None
    knowledge_point_ids: list[str] = Field(default_factory=list)
    exclude_recent_days: int = Field(default=0, ge=0)
    extra: dict[str, Any] = Field(default_factory=dict)


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    top_k: int = Field(default=20, ge=1, le=100)
    filters: SearchFilters | None = None


class ChunkDetailOut(BaseModel):
    """Z7：单个材料片段（从课程/导师「跳到可验证位置」用）。

    比检索结果多带 ``document_title``，少带 ``score``/``route``——这里不是
    检索，不需要假装有相关度分数。
    """

    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    source_id: str
    document_title: str | None = None
    content: str
    source_page: int | None = None
    source_bbox: list[float] | None = None
    locator_precision: str | None = None


class ChunkOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    source_id: str
    content: str
    score: float
    route: str
    source_page: int | None
    source_bbox: list[float] | None
    metadata: dict[str, Any]


class SearchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunks: list[ChunkOut]
    routes: dict[str, Any]
    cached: bool


class EmbedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: UUID
    embedded: bool
    dim: int


class DocumentListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[DocumentOut]
    count: int
    # 全空间文档总数（忽略 limit/offset），供前端分页展示。
    total: int = 0


class ParseTaskListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ParseTaskOut]
    count: int


class PendingConfirmationOut(BaseModel):
    """One parse-failure confirmation (GET /ingestion/pending)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: str
    space_id: str
    user_id: str | None = None
    payload: dict[str, Any]
    dedupe_key: str
    status: str
    resolved_at: str | None = None
    resolution_note: str | None = None
    created_at: str | None = None


class PendingConfirmationListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[PendingConfirmationOut]
    count: int