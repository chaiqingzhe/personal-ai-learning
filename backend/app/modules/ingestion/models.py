"""Tables owned by the ``ingestion`` module (DOMAIN_MAP §7.3).

Five tables, all space-scoped with ``space_id``:

* ``source_documents`` — immutable source objects (unique per space+sha256).
* ``parse_tasks`` — async parse state machine (unique idempotency key).
* ``knowledge_chunks`` — retrieval units with page/bbox provenance.
* ``pii_scrub_logs`` — counts only; never plaintext.
* ``retrieval_metrics`` — one observable row per retrieval call (7.3-09).

``metadata`` is a reserved attribute name on SQLAlchemy declarative classes, so
``source_documents.metadata`` is mapped to the Python attribute ``doc_metadata``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.kernel.db.base import Base, SpaceScopedMixin
from app.kernel.db.types import JSONB

#: Statuses that no longer block a new parse generation.
TERMINAL_TASK_STATUSES: tuple[str, ...] = ("succeeded", "failed", "cancelled")
_TERMINAL_SQL = "'succeeded', 'failed', 'cancelled'"

#: 切块溯源定位精度的合法取值（A2 资料切块溯源）。
#: 精度次序 ``bbox`` > ``item`` > ``section`` > ``page`` > ``file``。
LOCATOR_PRECISIONS: tuple[str, ...] = ("page", "section", "bbox", "file", "item")


class SourceDocument(Base, SpaceScopedMixin):
    """One uploaded/imported source object."""

    __tablename__ = "source_documents"
    __table_args__ = (
        UniqueConstraint(
            "space_id",
            "sha256",
            name="uq_source_documents_space_sha256",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    mime: Mapped[str] = mapped_column(String(128), nullable=False, default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_uri: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    parse_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    index_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    doc_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ParseTask(Base, SpaceScopedMixin):
    """Async parse state; the database is the only source of truth."""

    __tablename__ = "parse_tasks"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_parse_tasks_idempotency_key"),
        Index(
            "ix_parse_tasks_status_next_poll_at",
            "status",
            "next_poll_at",
        ),
        Index(
            "uq_parse_tasks_active_doc_gen",
            "document_id",
            "parse_generation",
            unique=True,
            sqlite_where=text(f"status NOT IN ({_TERMINAL_SQL})"),
            postgresql_where=text(f"status NOT IN ({_TERMINAL_SQL})"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    document_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("source_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    parse_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    channel: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    external_task_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    cost_credits: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    parser_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    next_poll_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class KnowledgeChunk(Base, SpaceScopedMixin):
    """Retrieval unit with full page/bbox provenance."""

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "parse_generation",
            "content_hash",
            name="uq_knowledge_chunks_source_gen_hash",
        ),
        Index("ix_knowledge_chunks_space_index_version", "space_id", "index_version"),
        # 关键词召回专用：SQLite 上 ``(space_id, content)`` 覆盖索引让 LIKE 变成
        # index-only scan（79k 行 20s → 0.1s），避免为了取 content 而把整行
        # （含 22KB embedding JSON）读出来。生产 PG 走 pgvector + pg_trgm，见
        # ``020_knowledge_chunk_content_index`` 迁移说明。
        Index("ix_knowledge_chunks_space_content", "space_id", "content"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    source_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("source_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    parse_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    index_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    chunk_type: Mapped[str] = mapped_column(String(32), nullable=False, default="text")
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Frozen source version at parse time: ``f"{parse_generation}:{index_version}"``。
    #: 解析时写入一次，后续 embedding 不得重算（A 线合并引入）。
    source_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_bbox: Mapped[list[float] | None] = mapped_column(JSONB, nullable=True)
    #: 定位精度：page / section / bbox / file / item。没有 bbox 就不得声称 bbox。
    locator_precision: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="page",
        server_default=text("'page'"),
    )
    embedding: Mapped[list[float] | None] = mapped_column(JSONB, nullable=True)
    #: Provenance of ``embedding`` (007 migration). A vector without a model and
    #: dimension cannot be invalidated when the embedding model changes.
    embedding_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    embedding_dim: Mapped[int | None] = mapped_column(Integer, nullable=True)
    embedded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    embedding_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    owner_acl: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class PiiScrubLog(Base, SpaceScopedMixin):
    """Count-only audit of the pre-egress scrub gate (never plaintext)."""

    __tablename__ = "pii_scrub_logs"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    document_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("source_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    entity_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    policy: Mapped[str] = mapped_column(String(32), nullable=False, default="scrub_required")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class RetrievalMetric(Base, SpaceScopedMixin):
    """One row per retrieval call (project book 7.3 / 1634–1636).

    The row is written **after** the search result is produced and its failure is
    swallowed by :class:`~app.modules.ingestion.retrieval.HybridRetrievalService`:
    检索成本可观测，但指标缺失永远不能把一次检索请求变成 5xx。

    ``route`` is the *final* route label of the call (``cache_hit`` /
    ``empty_query`` / a single contributing route / ``hybrid``), which is what
    the per-route aggregation groups on. ``query_hash`` is a SHA-256 of the
    normalized query text — the raw query is never persisted here, so the table
    cannot leak learner questions into an analytics dump.
    """

    __tablename__ = "retrieval_metrics"
    __table_args__ = (
        Index(
            "ix_retrieval_metrics_space_route_created",
            "space_id",
            "route",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    query_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    route: Mapped[str] = mapped_column(String(32), nullable=False)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    result_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cached: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )