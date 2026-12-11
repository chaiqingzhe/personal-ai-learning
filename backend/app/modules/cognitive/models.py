"""``cognitive`` 模块持久化模型（推断台账）。

设计要点：

1. **独立台账**（P-1/P-3）：只被本模块写，绝不写 ``attempt_events`` /
   ``user_knowledge_states`` / ``user_capability_states`` / ``user_memory_facts``
   / ``tasks``。
2. **不可变 + 追加状态事件**（A.4）。
3. **幂等由 DB 保证**（A.7）：``inference_key`` 唯一约束。
4. **同序列至多一条 active**（A.6）：``series_key`` 部分唯一索引。
5. **软删与状态正交**（A.4）。
6. **版本三件套**（A.6）：五列全部 NOT NULL。
7. **反查索引**：``inference_evidence_links`` 避免 JSONB 扫描。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.kernel.db.base import Base, SchemaVersionMixin, TimestampMixin
from app.kernel.db.types import JSONB
from app.modules.cognitive.enums import (
    CALIBRATION_STATUSES,
    EVIDENCE_STAGES,
    INFERENCE_STATUSES,
    INFERENCE_TASK_TYPES,
    OUTPUT_MODES,
    RECOMPUTE_STATES,
    RESULT_KINDS,
)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class InferenceLedger(Base, TimestampMixin, SchemaVersionMixin):
    """推断台账：一条推断一行，只追加 + 状态事件。"""

    __tablename__ = "inference_ledger"
    __table_args__ = (
        UniqueConstraint("inference_key", name="uq_inference_ledger_inference_key"),
        Index(
            "uq_inference_ledger_series_active",
            "series_key",
            unique=True,
            sqlite_where=text("status = 'active' AND deleted_at IS NULL"),
            postgresql_where=text("status = 'active' AND deleted_at IS NULL"),
        ),
        Index(
            "ix_inference_ledger_user_task_status",
            "user_id",
            "task_type",
            "status",
        ),
        Index("ix_inference_ledger_user_computed", "user_id", "computed_at"),
        Index("ix_inference_ledger_series", "series_key"),
        CheckConstraint(_in_list("task_type", INFERENCE_TASK_TYPES), name="task_type"),
        CheckConstraint(_in_list("status", INFERENCE_STATUSES), name="status"),
        CheckConstraint(_in_list("output_mode", OUTPUT_MODES), name="output_mode"),
        CheckConstraint(
            _in_list("evidence_stage", EVIDENCE_STAGES), name="evidence_stage"
        ),
        CheckConstraint(
            _in_list("recompute_state", RECOMPUTE_STATES), name="recompute_state"
        ),
        CheckConstraint(
            "result_kind IS NULL OR result_kind IN ("
            + ", ".join(repr(v) for v in RESULT_KINDS)
            + ")",
            name="result_kind",
        ),
        CheckConstraint(
            _in_list("calibration_status", CALIBRATION_STATUSES),
            name="calibration_status",
        ),
        CheckConstraint(
            "(deleted_at IS NULL AND deleted_by IS NULL)"
            " OR (deleted_at IS NOT NULL AND deleted_by IS NOT NULL)",
            name="soft_delete_trace",
        ),
        CheckConstraint(
            "(output_mode = 'abstained' AND abstain_reason IS NOT NULL)"
            " OR (output_mode <> 'abstained' AND abstain_reason IS NULL"
            " AND result_kind IS NOT NULL)",
            name="output_mode_consistency",
        ),
    )

    inference_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)

    is_inference: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )

    task_type: Mapped[str] = mapped_column(String(48), nullable=False)
    subject_type: Mapped[str] = mapped_column(String(48), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)

    scope_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    output_mode: Mapped[str] = mapped_column(String(24), nullable=False)
    evidence_stage: Mapped[str] = mapped_column(String(4), nullable=False)
    abstain_reason: Mapped[str | None] = mapped_column(String(32))

    result_kind: Mapped[str | None] = mapped_column(String(32))
    value_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    calibration_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="uncalibrated",
        server_default="uncalibrated",
    )
    calibration_method: Mapped[str | None] = mapped_column(String(64))
    calibration_ece: Mapped[float | None] = mapped_column(Float)
    coverage_note: Mapped[str | None] = mapped_column(Text)
    method_note: Mapped[str | None] = mapped_column(Text)

    evidence_n: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    evidence_effective_n: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0")
    )
    evidence_min_required: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    evidence_sufficient: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )

    evidence_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    evidence_scope_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_event_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    evidence_utterance_refs: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    evidence_query: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    evidence_memory_refs: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    evidence_planning_refs: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    evidence_source_of_truth: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list
    )

    model_name: Mapped[str] = mapped_column(String(64), nullable=False)
    model_version: Mapped[str] = mapped_column(String(96), nullable=False)
    feature_version: Mapped[str] = mapped_column(String(64), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False)

    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="active", server_default="active"
    )
    status_reason: Mapped[str | None] = mapped_column(String(256))
    supersedes_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))

    recompute_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="none", server_default="none"
    )
    recompute_reason: Mapped[str | None] = mapped_column(String(256))
    last_recomputed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    caveats: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)

    inference_key: Mapped[str] = mapped_column(String(64), nullable=False)
    series_key: Mapped[str] = mapped_column(String(64), nullable=False)

    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[str | None] = mapped_column(String(64))
    delete_reason: Mapped[str | None] = mapped_column(String(256))


class InferenceStatusEvent(Base):
    """状态事件（只追加）。状态变更不覆盖历史，以事件表达（A.4）。"""

    __tablename__ = "inference_status_events"
    __table_args__ = (
        Index(
            "ix_inference_status_events_inference", "inference_id", "recorded_at"
        ),
        Index(
            "ix_inference_status_events_user_recorded", "user_id", "recorded_at"
        ),
        CheckConstraint(
            _in_list("from_status", INFERENCE_STATUSES), name="from_status"
        ),
        CheckConstraint(_in_list("to_status", INFERENCE_STATUSES), name="to_status"),
    )

    event_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    inference_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    from_status: Mapped[str] = mapped_column(String(24), nullable=False)
    to_status: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(256))
    actor_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="system", server_default="system"
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class InferenceEvidenceLink(Base):
    """证据 → 推断反查表（索引命中，不扫 JSONB）。

    软删推断时把连接行 ``active=False``，不物理删除（保留审计）。
    """

    __tablename__ = "inference_evidence_links"
    __table_args__ = (
        UniqueConstraint(
            "inference_id", "event_id", name="uq_inference_evidence_links_pair"
        ),
        Index("ix_inference_evidence_links_event", "event_id", "active"),
        Index("ix_inference_evidence_links_user", "user_id"),
    )

    link_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    inference_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    event_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CognitiveConsumerState(Base):
    """消费者高水位（A.7）：游标 + 安全回看窗口 + 处理统计。"""

    __tablename__ = "cognitive_consumer_state"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "consumer_name", name="uq_cognitive_consumer_state_user_name"
        ),
    )

    state_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    consumer_name: Mapped[str] = mapped_column(String(48), nullable=False)
    cursor: Mapped[str | None] = mapped_column(String(256))
    safe_lag_seconds: Mapped[int | None] = mapped_column(Integer)
    processed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    failed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    dead_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


__all__ = [
    "CognitiveConsumerState",
    "InferenceEvidenceLink",
    "InferenceLedger",
    "InferenceStatusEvent",
]
