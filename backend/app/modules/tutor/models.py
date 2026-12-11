"""Tables owned by the ``tutor`` module (DOMAIN_MAP §6.3).

Money columns are stored as ``Float`` (RMB credits) so SQLite and PostgreSQL
behave identically in tests; production keeps the same precision contract as the
project book's ``NUMERIC(10,6)`` semantics (rounded at write time, 6 decimals).

``llm_call_logs`` / ``space_cost_monthly`` are append/aggregate tables: they have
no ``updated_at`` because rows are never mutated (aggregates only increment).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.kernel.db.base import (
    Base,
    SchemaVersionMixin,
    SpaceScopedMixin,
    TimestampMixin,
)
from app.kernel.db.types import JSONB


class LLMCallLog(Base, SpaceScopedMixin):
    """One external LLM call (or cache hit / failed attempt) for cost attribution."""

    __tablename__ = "llm_call_logs"
    __table_args__ = (
        Index("ix_llm_call_logs_space_created", "space_id", "created_at"),
        Index("ix_llm_call_logs_space_task", "space_id", "task_type"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True, index=True)
    task_type: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(128), nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_credits: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_class: Mapped[str] = mapped_column(String(16), nullable=False, default="text")
    cached: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fallback_from: Mapped[str | None] = mapped_column(String(128), nullable=True)
    finish_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    circuit_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # CONTRACTS §13 rule 3: every egress row keeps the scrubbing flag.
    pii_scrubbed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SpaceLLMConfig(Base, TimestampMixin):
    """One model preset per space (经济 / 均衡 / 高质量)."""

    __tablename__ = "space_llm_config"
    __table_args__ = (UniqueConstraint("space_id", name="uq_space_llm_config_space_id"),)

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    space_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    model_alias: Mapped[str] = mapped_column(String(128), nullable=False)
    fallback_alias: Mapped[str | None] = mapped_column(String(128), nullable=True)
    max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class SpaceCostMonthly(Base):
    """Monthly credit usage per ``(space, month, cost_class)``."""

    __tablename__ = "space_cost_monthly"

    space_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    cost_class: Mapped[str] = mapped_column(String(16), primary_key=True)
    used_credits: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    limit_credits: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Project book 1319 asks reports to show "未计价" separately; the count is
    # additive to the required column set and never used for the budget gate.
    unpriced_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class TutorSession(Base, TimestampMixin, SchemaVersionMixin, SpaceScopedMixin):
    """One learner question session; ``L0`` is always the starting level."""

    __tablename__ = "tutor_sessions"
    __table_args__ = (
        Index("ix_tutor_sessions_space_user", "space_id", "user_id"),
        Index("ix_tutor_sessions_node", "node_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    question_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    policy: Mapped[str] = mapped_column(String(32), nullable=False)
    current_hint_level: Mapped[str] = mapped_column(String(2), nullable=False, default="L0")
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    # Deterministic ladder bookkeeping (server-side only).
    no_progress_streak: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    hint_offered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hint_declined: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    auto_hint: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    attempt_submitted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    viewed_solution_before_answer: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    force_e3: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    max_hint_level_used: Mapped[str] = mapped_column(String(2), nullable=False, default="L0")
    l4_consumed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # N1: planning may be missing when an E3 retest should be created. The
    # obligation is remembered here and retried on the next tutor interaction,
    # instead of being published as an event nobody consumes.
    retest_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # B3 验收 3：会话要能自证「为什么是这道题」与「材料在哪」。
    # 都可空：自由提问与历史会话没有这两项。
    selection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    selection_material: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # B3 验收 1「节点能开始」：会话真实挂到知识节点上，而不是只靠一段文案。
    node_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)


class TutorTurn(Base):
    """One user/assistant/system message inside a session."""

    __tablename__ = "tutor_turns"
    __table_args__ = (
        Index("ix_tutor_turns_session_created", "session_id", "created_at"),
        # ``turn_index`` is allocated as ``max + 1``; two concurrent turns can
        # compute the same value. The unique index makes the loser visible
        # (and retryable) instead of silently corrupting turn ordering (N6a).
        UniqueConstraint(
            "session_id", "turn_index", name="uq_tutor_turns_session_turn_index"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    # Monotonic per-session index: SQLite ``now()`` is second-resolution, so
    # ordering by ``created_at`` alone would be non-deterministic inside a test.
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    hint_level: Mapped[str | None] = mapped_column(String(2), nullable=True)
    # Whether this assistant/system turn fell back to a canned reply. Persisted
    # so a degraded turn stays distinguishable from a real explanation after
    # the response is gone (#17).
    degraded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    progress_flag: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rubric: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Needed by the deterministic detector after a restart:
    # rule 1 compares ``error_type``, rule 2 diffs ``step_records``.
    error_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    step_records: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expected_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TutorProgressEvent(Base):
    """Append-only "no progress" evidence; one row per detected criterion."""

    __tablename__ = "tutor_progress_events"
    __table_args__ = (
        Index("ix_tutor_progress_events_session", "session_id", "turn_index"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    no_progress_reason: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


__all__ = [
    "LLMCallLog",
    "SpaceCostMonthly",
    "SpaceLLMConfig",
    "TutorProgressEvent",
    "TutorSession",
    "TutorTurn",
]