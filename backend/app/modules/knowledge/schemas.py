"""Pydantic v2 request/response models for ``/api/v1/knowledge``."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

RelationType = Literal["prerequisite", "unknown"]
ReviewStatus = Literal["pending", "approved", "rejected"]
CapabilityLayer = Literal[
    "knowledge",
    "skill",
    "generic_cognitive",
    "subject",
    "composite",
]

MAX_PAGE = 200


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore")


# --------------------------------------------------------------------------
# Knowledge nodes
# --------------------------------------------------------------------------
class KnowledgeNodeCreate(_Request):
    stage_tag: str = Field(min_length=1, max_length=32)
    subject: str = Field(min_length=1, max_length=64)
    code: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    parent_id: UUID | None = None
    source_ref: str | None = Field(default=None, max_length=200)
    license_ref: str | None = Field(default=None, max_length=200)
    graph_version: str | None = Field(default=None, max_length=64)
    ordinal: int = Field(default=0, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeNodeUpdate(_Request):
    stage_tag: str | None = Field(default=None, min_length=1, max_length=32)
    subject: str | None = Field(default=None, min_length=1, max_length=64)
    code: str | None = Field(default=None, min_length=1, max_length=160)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    parent_id: UUID | None = None
    source_ref: str | None = Field(default=None, max_length=200)
    license_ref: str | None = Field(default=None, max_length=200)
    graph_version: str | None = Field(default=None, max_length=64)
    ordinal: int | None = Field(default=None, ge=0)
    metadata: dict[str, Any] | None = None


class KnowledgeNodeOut(_Response):
    id: UUID
    stage_tag: str
    subject: str
    code: str
    name: str
    description: str | None = None
    parent_id: UUID | None = None
    source_ref: str | None = None
    license_ref: str | None = None
    graph_version: str | None = None
    ordinal: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    schema_version: int = 1
    created_at: datetime | None = None
    updated_at: datetime | None = None


class KnowledgeNodeListResponse(_Response):
    items: list[KnowledgeNodeOut]
    total: int
    limit: int
    offset: int


class PrerequisiteResponse(_Response):
    node_id: UUID
    max_depth: int
    prerequisite_ids: list[UUID]
    nodes: list[KnowledgeNodeOut]


class KnowledgeNodeDeleted(_Response):
    deleted: bool
    node_id: UUID


# --------------------------------------------------------------------------
# Knowledge edges
# --------------------------------------------------------------------------
class KnowledgeEdgeCreate(_Request):
    from_node_id: UUID
    to_node_id: UUID
    relation_type: RelationType = "prerequisite"
    weight: float = Field(default=1.0, ge=0.0)
    source_ref: str | None = Field(default=None, max_length=200)
    graph_version: str | None = Field(default=None, max_length=64)


class KnowledgeEdgeOut(_Response):
    id: UUID
    from_node_id: UUID
    to_node_id: UUID
    relation_type: str
    weight: float = 1.0
    source_ref: str | None = None
    graph_version: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class KnowledgeEdgeDeleted(_Response):
    deleted: bool
    edge_id: UUID


# --------------------------------------------------------------------------
# Graph import
# --------------------------------------------------------------------------
class GraphImportNode(_Request):
    code: str = Field(min_length=1, max_length=160)
    name: str | None = Field(default=None, max_length=200)
    stage_tag: str | None = Field(default=None, max_length=32)
    subject: str | None = Field(default=None, max_length=64)
    description: str | None = None
    parent_code: str | None = Field(default=None, max_length=160)
    ordinal: int = Field(default=0, ge=0)
    source_ref: str | None = Field(default=None, max_length=200)
    license_ref: str | None = Field(default=None, max_length=200)
    graph_version: str | None = Field(default=None, max_length=64)
    metadata: dict[str, Any] = Field(default_factory=dict)


class GraphImportEdge(_Request):
    from_code: str = Field(min_length=1, max_length=160)
    to_code: str = Field(min_length=1, max_length=160)
    from_stage_tag: str | None = Field(default=None, max_length=32)
    to_stage_tag: str | None = Field(default=None, max_length=32)
    relation_type: RelationType = "prerequisite"
    weight: float = Field(default=1.0, ge=0.0)


class GraphImportRequest(_Request):
    stage_tag: str | None = Field(default=None, max_length=32)
    subject: str | None = Field(default=None, max_length=64)
    graph_version: str | None = Field(default=None, max_length=64)
    source_ref: str | None = Field(default=None, max_length=200)
    license_ref: str | None = Field(default=None, max_length=200)
    nodes: list[GraphImportNode] = Field(default_factory=list)
    edges: list[GraphImportEdge] = Field(default_factory=list)


class GraphImportResponse(_Response):
    created: int
    updated: int
    edges_created: int
    edges_skipped: int
    nodes_total: int
    edges_total: int


# --------------------------------------------------------------------------
# Capability graph
# --------------------------------------------------------------------------
class CapabilityCreate(_Request):
    code: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=200)
    layer: CapabilityLayer
    parent_id: UUID | None = None
    description: str | None = None
    ordinal: int = Field(default=0, ge=0)


class CapabilityOut(_Response):
    id: UUID
    code: str
    name: str
    layer: str
    parent_id: UUID | None = None
    description: str | None = None
    ordinal: int = 0
    schema_version: int = 1
    created_at: datetime | None = None
    updated_at: datetime | None = None


class CapabilityListResponse(_Response):
    items: list[CapabilityOut]
    total: int
    limit: int
    offset: int


class CapabilityLinkCreate(_Request):
    question_id: UUID
    capability_id: UUID
    weight: float = Field(default=1.0, ge=0.0)
    source: str = Field(default="manual", min_length=1, max_length=64)


class CapabilityLinkOut(_Response):
    id: UUID
    question_id: UUID
    capability_id: UUID
    weight: float = 1.0
    source: str = "manual"
    created_at: datetime | None = None
    updated_at: datetime | None = None


class CapabilityLinkDeleted(_Response):
    deleted: bool
    link_id: UUID


class QuestionCapabilityItem(_Response):
    link_id: UUID
    question_id: UUID
    capability_id: UUID
    weight: float = 1.0
    source: str = "manual"
    capability_code: str
    capability_name: str
    layer: str
    created_at: datetime | None = None


class QuestionCapabilitiesResponse(_Response):
    question_id: UUID
    items: list[QuestionCapabilityItem]


# --------------------------------------------------------------------------
# Stats
# --------------------------------------------------------------------------
class GraphStatsResponse(_Response):
    nodes: int
    edges: int
    capabilities: int
    question_links: int
    overrides: int
    by_stage: dict[str, int] = Field(default_factory=dict)
    by_relation: dict[str, int] = Field(default_factory=dict)
    by_layer: dict[str, int] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# Graph browsing (P1-7)
# --------------------------------------------------------------------------
class GraphTreeNode(_Response):
    """One node of the nested tree; ``children`` stops at ``max_depth``."""

    id: UUID
    stage_tag: str
    subject: str
    code: str
    name: str
    description: str | None = None
    parent_id: UUID | None = None
    ordinal: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    depth: int = 1
    children: list["GraphTreeNode"] = Field(default_factory=list)


GraphTreeNode.model_rebuild()


class GraphTreeResponse(_Response):
    stage_tag: str | None = None
    subject: str | None = None
    max_depth: int = 3
    total: int = 0
    returned: int = 0
    dropped: int = 0
    truncated: bool = False
    roots: list[GraphTreeNode] = Field(default_factory=list)


class GraphSearchItem(_Response):
    id: UUID
    stage_tag: str
    subject: str
    code: str
    name: str
    description: str | None = None
    parent_id: UUID | None = None
    ordinal: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    matched_fields: list[str] = Field(default_factory=list)


class GraphSearchResponse(_Response):
    q: str
    items: list[GraphSearchItem]
    total: int
    limit: int
    offset: int


class EdgeWeightUpdate(_Request):
    """New weight for one prerequisite edge (0 = weakest, 100 = strongest)."""

    weight: float = Field(ge=0.0, le=100.0)


# --------------------------------------------------------------------------
# Knowledge chunk ↔ graph links (P1-8)
# --------------------------------------------------------------------------
class ChunkLinkRequest(_Request):
    chunk_id: UUID
    node_ids: list[UUID] = Field(min_length=1, max_length=100)
    source: str = Field(default="manual", min_length=1, max_length=64)


class ChunkLinkItem(_Response):
    id: UUID
    chunk_id: UUID
    node_id: UUID
    space_id: UUID
    source: str = "manual"
    created_at: datetime | None = None


class ChunkLinkResponse(_Response):
    chunk_id: UUID
    space_id: UUID
    node_ids: list[UUID]
    created: int = 0
    existing: int = 0
    idempotent: bool = False
    links: list[ChunkLinkItem] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Explicit node ↔ question mapping (A2)
# --------------------------------------------------------------------------
class NodeQuestionLinkRequest(_Request):
    """Only question UUIDs are accepted; question bodies stay in their module."""

    question_ids: list[UUID] = Field(min_length=1, max_length=100)
    space_id: UUID | None = None
    locator: str | None = Field(default=None, max_length=512)
    review_status: ReviewStatus = "pending"


class NodeQuestionWriteResponse(_Response):
    node_id: UUID
    created: int = 0
    existing: int = 0
    invalid_question_ids: list[str] = Field(default_factory=list)
    missing_questions: list[UUID] = Field(default_factory=list)
    missing_nodes: list[UUID] = Field(default_factory=list)
    question_ids: list[UUID] = Field(default_factory=list)


class NodeQuestionItem(_Response):
    question_id: UUID
    locator: str | None = None
    review_status: str = "pending"
    source_ref: str | None = None
    created_at: datetime | None = None


class NodeQuestionsResponse(_Response):
    node_id: UUID
    items: list[NodeQuestionItem] = Field(default_factory=list)


class QuestionNodesResponse(_Response):
    question_id: UUID
    node_ids: list[UUID] = Field(default_factory=list)


__all__ = [
    "CapabilityCreate",
    "CapabilityLayer",
    "CapabilityLinkCreate",
    "CapabilityLinkDeleted",
    "CapabilityLinkOut",
    "CapabilityListResponse",
    "CapabilityOut",
    "ChunkLinkItem",
    "ChunkLinkRequest",
    "ChunkLinkResponse",
    "EdgeWeightUpdate",
    "GraphImportEdge",
    "GraphImportNode",
    "GraphImportRequest",
    "GraphImportResponse",
    "GraphSearchItem",
    "GraphSearchResponse",
    "GraphStatsResponse",
    "GraphTreeNode",
    "GraphTreeResponse",
    "KnowledgeEdgeCreate",
    "KnowledgeEdgeDeleted",
    "KnowledgeEdgeOut",
    "KnowledgeNodeCreate",
    "KnowledgeNodeDeleted",
    "KnowledgeNodeListResponse",
    "KnowledgeNodeOut",
    "KnowledgeNodeUpdate",
    "MAX_PAGE",
    "NodeQuestionItem",
    "NodeQuestionLinkRequest",
    "NodeQuestionsResponse",
    "NodeQuestionWriteResponse",
    "PrerequisiteResponse",
    "QuestionCapabilitiesResponse",
    "QuestionCapabilityItem",
    "QuestionNodesResponse",
    "RelationType",
    "ReviewStatus",
]