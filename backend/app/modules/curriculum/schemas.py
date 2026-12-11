"""Pydantic v2 schemas for the curriculum module."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

MIN_DIFFICULTY = 1
MAX_DIFFICULTY = 5


class OutlineNode(BaseModel):
    """One concept in a generated outline."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=200)
    summary: str = Field(default="", max_length=2000)
    difficulty: int = Field(default=3, ge=MIN_DIFFICULTY, le=MAX_DIFFICULTY)
    prereqs: list[str] = Field(default_factory=list)

    @field_validator("code", "name")
    @classmethod
    def _strip(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped


class Outline(BaseModel):
    """The full model answer: a topic title plus a concept DAG."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    nodes: list[OutlineNode] = Field(min_length=1, max_length=80)


class TopicCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    stage_tag: str = Field(min_length=1, max_length=32)
    subject: str = Field(min_length=1, max_length=64)
    goal: str | None = Field(default=None, max_length=2000)


class TopicResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    stage_tag: str
    subject: str
    goal: str | None
    status: str
    error: str | None
    graph_version: int
    created_at: datetime


class TopicListResponse(BaseModel):
    items: list[TopicResponse]
    total: int


class OutlineResponse(BaseModel):
    topic_id: UUID
    version: int
    title: str
    nodes: list[OutlineNode]
    model: str | None
    prompt_version: str
    created_at: datetime


class MaterializeResponse(BaseModel):
    topic_id: UUID
    nodes_written: int
    edges_written: int
    graph_version: int


class PathNode(BaseModel):
    code: str
    name: str
    difficulty: int
    depth: int


class PathResponse(BaseModel):
    topic_id: UUID
    ordered_codes: list[str]
    nodes: list[PathNode]
    total: int


class CourseNextNode(BaseModel):
    """The node a course page should open next."""

    node_id: UUID | None = None
    code: str
    name: str
    summary: str | None = None
    difficulty: int
    #: 1-based position inside the ordered study path.
    position: int


class CourseNextSource(BaseModel):
    """Textbook provenance of the next node (read-only chunk locator)."""

    chunk_id: UUID
    locator: str | None = None
    page: int | None = None
    bbox: list[float] | None = None
    precision: str
    source_version: str | None = None
    title: str | None = None


class CourseNextQuestion(BaseModel):
    """Student-safe question projection: never carries the standard answer."""

    question_id: UUID
    version: int
    stem: str
    question_type: str
    difficulty: float | None = None
    quality_grade: str


class CourseNextProgress(BaseModel):
    """Resume state derived from persisted evidence, not process memory."""

    completed: int
    total: int
    current: str | None = None
    percent: int
    resumed: bool


class CourseNextResponse(BaseModel):
    topic_id: UUID
    graph_version: int
    next_node: CourseNextNode | None = None
    reason: str
    sources: list[CourseNextSource] = Field(default_factory=list)
    questions: list[CourseNextQuestion] = Field(default_factory=list)
    content_gap: bool = False
    content_gap_reason: str | None = None
    progress: CourseNextProgress
    #: Echo of the applied presentation preference (never affects selection).
    style: str | None = None
