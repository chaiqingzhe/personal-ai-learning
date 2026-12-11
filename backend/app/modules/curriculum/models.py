"""Persistence for curriculum topics, outlines and generation jobs."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.kernel.db.base import Base, TimestampMixin
from app.kernel.db.types import JSONB

TOPIC_STATUSES: tuple[str, ...] = ("draft", "generating", "ready", "failed")
JOB_STATUSES: tuple[str, ...] = ("pending", "running", "done", "failed")


class CurriculumTopic(Base, TimestampMixin):
    """One user-supplied learning goal, e.g. "傅里叶变换"."""

    __tablename__ = "curriculum_topics"
    __table_args__ = (
        Index("ix_curriculum_topics_space", "space_id"),
        Index("ix_curriculum_topics_space_status", "space_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    space_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    created_by: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    stage_tag: Mapped[str] = mapped_column(String(32), nullable=False)
    subject: Mapped[str] = mapped_column(String(64), nullable=False)
    goal: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    error: Mapped[str | None] = mapped_column(Text)
    graph_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: 大纲 code → ``knowledge_nodes.id``，由 materialize 整份覆盖写入。
    #: 为空 = 这门课还没落图（或落图早于本列），起点按「全部未掌握」处理。
    node_map: Mapped[dict[str, str] | None] = mapped_column(JSONB)


class CurriculumOutline(Base, TimestampMixin):
    """A generated outline. Versions are kept so a regeneration is auditable."""

    __tablename__ = "curriculum_outlines"
    __table_args__ = (
        Index("ix_curriculum_outlines_topic", "topic_id"),
        Index("ix_curriculum_outlines_topic_version", "topic_id", "version"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    topic_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("curriculum_topics.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    model: Mapped[str | None] = mapped_column(String(120))
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False, default="v1")


class CurriculumJob(Base, TimestampMixin):
    """Generation attempt bookkeeping (mirrors the worker job pattern)."""

    __tablename__ = "curriculum_jobs"
    __table_args__ = (Index("ix_curriculum_jobs_topic", "topic_id"),)

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    topic_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("curriculum_topics.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
