"""Tables for the knowledge graph and capability graph.

Two layers live here (project book 8.4 / 2396-2453):

* public objective topology: ``knowledge_nodes`` / ``knowledge_edges``;
* space-scoped trimming: ``space_graph_overrides`` (never skipped, even when a
  ready-made taxonomy is imported).

Capability dimensions and question links implement the five-layer capability
graph of 3.4 / 432-445. ``question_capability_links`` stores ``question_id``
only; the ``questions`` table belongs to the ``questions`` module and is
intentionally **not** imported or duplicated here. ``knowledge_chunk_links``
does the same for the ``ingestion`` module's retrieval chunks: it stores
``chunk_id`` + ``space_id`` only (P1-8 知识库↔图谱关联).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.kernel.db.base import Base, SchemaVersionMixin, TimestampMixin
from app.kernel.db.types import JSONB

# V1 relation set (3.4 / 448-456): related/derived/conflicting edges must not be
# persisted at all, so the domain is closed and enforced by a CHECK constraint.
RELATION_TYPES: tuple[str, ...] = ("prerequisite", "unknown")

# Space trimming operations. ``add`` re-enables a node and may carry custom
# prerequisites; ``remove`` hides it; ``reorder`` only changes presentation order.
OVERRIDE_TYPES: tuple[str, ...] = ("add", "remove", "reorder")

# Node ownership. ``public`` rows are the shared objective graph (visible in
# every space); ``course`` rows are materialised from one curriculum topic and
# are visible only inside ``space_id``. Two courses may use the same ``code``
# without overwriting each other.
NODE_SCOPES: tuple[str, ...] = ("public", "course")

# Question ↔ node link review states (A2: explicit textbook-node → question map).
REVIEW_STATUSES: tuple[str, ...] = ("pending", "approved", "rejected")

# Five capability layers (3.4 / 432-438).
CAPABILITY_LAYERS: tuple[str, ...] = (
    "knowledge",
    "skill",
    "generic_cognitive",
    "subject",
    "composite",
)

_RELATION_CHECK = "relation_type IN ('prerequisite', 'unknown')"
_OVERRIDE_CHECK = "override_type IN ('add', 'remove', 'reorder')"
_LAYER_CHECK = (
    "layer IN ('knowledge', 'skill', 'generic_cognitive', 'subject', 'composite')"
)
_SCOPE_CHECK = "scope IN ('public', 'course')"
_REVIEW_CHECK = "review_status IN ('pending', 'approved', 'rejected')"


class KnowledgeNode(Base, TimestampMixin, SchemaVersionMixin):
    """One knowledge point: either a public concept or one course's node.

    Identity depends on ``scope``:

    * ``public`` — ``(stage_tag, code, graph_version)`` is the natural key, so
      re-importing one graph version stays idempotent and older versions remain
      readable (both enforced by the partial unique index below).
    * ``course`` — ``(space_id, topic_id, code)`` is the natural key: two
      curriculum topics may use the same ``code`` and never overwrite each
      other; deleting one topic's rows leaves the other topic's rows intact.

    ``space_id`` is NULL for public rows (legacy behaviour: globally visible)
    and set for course rows. The partial unique indexes are the database-level
    guarantee; ``writer.py`` repeats the same keys in its lookup.
    """

    __tablename__ = "knowledge_nodes"
    # ``graph_version`` is part of the public natural key: importing a new graph
    # version keeps the previous rows (history) instead of overwriting them, so
    # nodes and edges of one version can never drift apart. Rows without a
    # version (manual CRUD / NULL) are de-duplicated by the application layer;
    # SQL unique constraints treat NULLs as distinct on SQLite and PostgreSQL.
    __table_args__ = (
        CheckConstraint(_SCOPE_CHECK, name="scope_valid"),
        # Public identity: same as the pre-migration unique constraint, but only
        # for public rows so course rows do not collide with imported concepts.
        Index(
            "uq_knowledge_nodes_public_identity",
            "stage_tag",
            "code",
            "graph_version",
            unique=True,
            sqlite_where=text("scope = 'public'"),
            postgresql_where=text("scope = 'public'"),
        ),
        # Course identity: one row per (space, topic, code). Regenerating the
        # same topic updates its rows; another topic keeps its own rows.
        Index(
            "uq_knowledge_nodes_course_identity",
            "space_id",
            "topic_id",
            "code",
            unique=True,
            sqlite_where=text("scope = 'course'"),
            postgresql_where=text("scope = 'course'"),
        ),
        Index("ix_knowledge_nodes_stage_subject", "stage_tag", "subject"),
        Index("ix_knowledge_nodes_stage_version", "stage_tag", "graph_version"),
        Index("ix_knowledge_nodes_code", "code"),
        Index("ix_knowledge_nodes_scope_space", "scope", "space_id"),
        Index("ix_knowledge_nodes_topic", "topic_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    stage_tag: Mapped[str] = mapped_column(String(32), nullable=False)
    subject: Mapped[str] = mapped_column(String(64), nullable=False)
    code: Mapped[str] = mapped_column(String(160), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    # ``public`` (shared graph) or ``course`` (one curriculum topic). Legacy
    # rows default to ``public`` with ``space_id``/``topic_id`` NULL.
    scope: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="public",
        server_default=text("'public'"),
    )
    space_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    topic_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    parent_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_nodes.id", ondelete="SET NULL"),
        nullable=True,
    )
    # 8.4 rule 3 / 2431: every imported row carries provenance + graph version.
    source_ref: Mapped[str | None] = mapped_column(String(200))
    license_ref: Mapped[str | None] = mapped_column(String(200))
    graph_version: Mapped[str | None] = mapped_column(String(64))
    ordinal: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    # ``metadata`` is reserved by SQLAlchemy declarative, so the attribute is
    # ``meta`` while the column keeps the documented name.
    meta: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
    )

    @property
    def node_id(self) -> UUID:
        """Alias kept for the ``knowledge_nodes.node_id`` wording of 8.4."""

        return self.id


class KnowledgeEdge(Base, TimestampMixin):
    """Directed edge; ``from_node_id`` is a prerequisite of ``to_node_id``."""

    __tablename__ = "knowledge_edges"
    __table_args__ = (
        UniqueConstraint(
            "from_node_id",
            "to_node_id",
            "relation_type",
            "graph_version",
            name="uq_knowledge_edges_triple_version",
        ),
        CheckConstraint(_RELATION_CHECK, name="relation_type"),
        CheckConstraint("from_node_id <> to_node_id", name="no_self_loop"),
        Index("ix_knowledge_edges_to_relation", "to_node_id", "relation_type"),
        Index("ix_knowledge_edges_from_relation", "from_node_id", "relation_type"),
        Index("ix_knowledge_edges_graph_version", "graph_version"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    from_node_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_nodes.id", ondelete="CASCADE"),
        nullable=False,
    )
    to_node_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_nodes.id", ondelete="CASCADE"),
        nullable=False,
    )
    relation_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="prerequisite",
        server_default=text("'prerequisite'"),
    )
    weight: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=1.0,
        server_default=text("1.0"),
    )
    source_ref: Mapped[str | None] = mapped_column(String(200))
    graph_version: Mapped[str | None] = mapped_column(String(64))


class SpaceGraphOverride(Base, TimestampMixin):
    """Space-scoped trimming of the shared public graph (8.4 / 2444-2450)."""

    __tablename__ = "space_graph_overrides"
    __table_args__ = (
        UniqueConstraint(
            "space_id",
            "node_id",
            "override_type",
            name="uq_space_graph_overrides_triple",
        ),
        CheckConstraint(_OVERRIDE_CHECK, name="override_type"),
        Index("ix_space_graph_overrides_space", "space_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    space_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    node_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_nodes.id", ondelete="CASCADE"),
        nullable=False,
    )
    override_type: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
    )


class CapabilityDimension(Base, TimestampMixin, SchemaVersionMixin):
    """One node of the five-layer capability graph."""

    __tablename__ = "capability_dimensions"
    __table_args__ = (
        UniqueConstraint("code", name="uq_capability_dimensions_code"),
        CheckConstraint(_LAYER_CHECK, name="layer"),
        Index("ix_capability_dimensions_layer", "layer", "ordinal"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    code: Mapped[str] = mapped_column(String(80), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    layer: Mapped[str] = mapped_column(String(32), nullable=False)
    parent_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("capability_dimensions.id", ondelete="SET NULL"),
        nullable=True,
    )
    description: Mapped[str | None] = mapped_column(Text)
    ordinal: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )


class QuestionCapabilityLink(Base, TimestampMixin):
    """Manual question ↔ capability association (V1, 3294).

    Only ``question_id`` is stored: no ``questions`` table and no cross-module
    import lives in this module.
    """

    __tablename__ = "question_capability_links"
    __table_args__ = (
        UniqueConstraint(
            "question_id",
            "capability_id",
            name="uq_question_capability_links_pair",
        ),
        Index("ix_question_capability_links_question", "question_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    question_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    capability_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("capability_dimensions.id", ondelete="CASCADE"),
        nullable=False,
    )
    weight: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=1.0,
        server_default=text("1.0"),
    )
    source: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="manual",
        server_default=text("'manual'"),
    )


class KnowledgeChunkLink(Base, TimestampMixin):
    """Space-scoped bridge between one retrieval chunk and knowledge nodes.

    ``knowledge`` owns this table and stores ``chunk_id`` only — no import of
    the ``ingestion`` module's models and no duplicated chunk columns. The chunk
    ownership check is a read-only query issued by this module's API layer (see
    ``SqlKnowledgeStore.link_chunk``), so the row can never point at a chunk of
    another space. ``UNIQUE(chunk_id, node_id)`` makes re-posting a link
    idempotent.
    """

    __tablename__ = "knowledge_chunk_links"
    __table_args__ = (
        UniqueConstraint(
            "chunk_id", "node_id", name="uq_knowledge_chunk_links_pair"
        ),
        Index("ix_knowledge_chunk_links_chunk", "chunk_id"),
        Index("ix_knowledge_chunk_links_space_node", "space_id", "node_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    space_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    chunk_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    node_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_nodes.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="manual",
        server_default=text("'manual'"),
    )


class KnowledgeNodeQuestion(Base, TimestampMixin):
    """Explicit textbook-node → question mapping (A2).

    Only the question **UUID** is stored: the ``questions`` table belongs to the
    ``questions`` module and is never imported or duplicated here. The row also
    carries the source locator (chapter/page/item reference) and a review state
    so an imported mapping can be reported as ``pending`` before an editor
    approves it. ``UNIQUE(node_id, question_id)`` makes re-posting the same
    mapping idempotent.

    ``space_id`` is NULL for a mapping on a public node and set for a course
    node; queries always filter it so one space cannot read another space's
    course mapping.
    """

    __tablename__ = "knowledge_node_questions"
    __table_args__ = (
        UniqueConstraint(
            "node_id", "question_id", name="uq_knowledge_node_questions_pair"
        ),
        CheckConstraint(_REVIEW_CHECK, name="review_status_valid"),
        Index("ix_knowledge_node_questions_question", "question_id"),
        Index(
            "ix_knowledge_node_questions_space_node", "space_id", "node_id"
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    node_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_nodes.id", ondelete="CASCADE"),
        nullable=False,
    )
    question_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    space_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    source_ref: Mapped[str | None] = mapped_column(String(200))
    #: Human-readable locator inside the source (e.g. ``p.12#3`` / ``ch.3-A2``).
    locator: Mapped[str | None] = mapped_column(String(512))
    review_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )


KNOWLEDGE_TABLES: tuple[str, ...] = (
    KnowledgeNode.__tablename__,
    KnowledgeEdge.__tablename__,
    SpaceGraphOverride.__tablename__,
    CapabilityDimension.__tablename__,
    QuestionCapabilityLink.__tablename__,
    KnowledgeChunkLink.__tablename__,
    KnowledgeNodeQuestion.__tablename__,
)

__all__ = [
    "CAPABILITY_LAYERS",
    "KNOWLEDGE_TABLES",
    "NODE_SCOPES",
    "OVERRIDE_TYPES",
    "RELATION_TYPES",
    "REVIEW_STATUSES",
    "CapabilityDimension",
    "KnowledgeChunkLink",
    "KnowledgeEdge",
    "KnowledgeNode",
    "KnowledgeNodeQuestion",
    "QuestionCapabilityLink",
    "SpaceGraphOverride",
]
