"""``memory`` 模块持久化模型（AI 记忆，V1 预留 + 强证据约束）。

旧表（阶段 2 切读完成前保持可读可写）：

* ``user_memory_facts`` —— **账号级**长期记忆断言（偏好、目标、习惯、约束…）。
  ``user_id`` 是唯一归属键；``space_id`` 只记录事实产生时的空间来源，**不参与
  权限过滤**（跨 space 切换不复制、不丢失记忆，和 ``user_knowledge_states``
  的账号级口径一致）。

阶段 2 新增的治理型存储（``012_memory_assertion_core``，11 张 ``memory_*`` 表）：
断言、证据、修订、实体、关系、冲突、派生运行、摘要、变更流、删除日志、作业
台账。枚举值逐字取自 ``docs/architecture/memory-cognitive-contract.md`` A.4；
``change_seq`` 全局单调（PG 序列 / SQLite ``MAX+1``，后者仅供开发与测试）。
``memory_revision`` **逻辑上只追加**：DDL 不阻止 UPDATE/DELETE，由 service
层保证不提供改写路径。

强约束（由 service 在写入前校验，DDL 只保证非空）：

* ``source_event_ids`` **NOT NULL**：每条记忆断言必须引用至少一条证据事件；
* 每个 id 必须能在同库 ``attempt_events`` 查到，且属于同一账号；
* 无证据的断言一律 422 ``evidence_required``。

``attempt_events`` 属于 ``attempts`` 模块。本模块**不 import 它的内部实现**，
而是在独立 :class:`~sqlalchemy.MetaData` 里做**只读 Core 镜像**（与
``evaluation`` 模块同一手法）：镜像不参与建表、不写库，只用于 ``SELECT``。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Sequence,
    String,
    Table,
    Text,
    Uuid,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.kernel.db.base import Base, SchemaVersionMixin, TimestampMixin
from app.kernel.db.types import JSONB

MEMORY_FACT_STATUSES: tuple[str, ...] = ("active", "archived")
#: 事实类型是开放枚举，但只接受 snake_case slug（防止写入自由文本）。
MEMORY_FACT_TYPES: tuple[str, ...] = (
    "preference",
    "goal",
    "habit",
    "constraint",
    "difficulty",
    "style",
    "other",
)

# ---------------------------------------------------------------------------
# 契约枚举（逐字取自 memory-cognitive-contract.md A.4，不得增删改名）
# ---------------------------------------------------------------------------
ASSERTION_STATUSES: tuple[str, ...] = (
    "proposed",
    "accepted",
    "conflicted",
    "superseded",
    "rejected",
    "retracted",
    "archived",
    "deleted",
)
ASSERTION_TYPES: tuple[str, ...] = (
    "fact",
    "preference",
    "goal",
    "observation",
    "summary",
)
ORIGIN_TYPES: tuple[str, ...] = ("user_stated", "system_observed", "ai_inferred")
AUTHORITY_LEVELS: tuple[str, ...] = (
    "official",
    "verified",
    "self_report",
    "model_inference",
)
SOURCE_KINDS: tuple[str, ...] = (
    "attempt_event",
    "user_utterance",
    "system_observation",
    "ai_extraction",
)
EVIDENCE_ROLES: tuple[str, ...] = ("supports", "contradicts", "context")
CONFLICT_KINDS: tuple[str, ...] = ("time_varying", "fixed")
CONFLICT_STATUSES: tuple[str, ...] = (
    "detected",
    "conflicting",
    "resolved",
    "superseded",
)
MEMORY_TIERS: tuple[str, ...] = ("short", "mid", "long")
SUMMARY_STATUSES: tuple[str, ...] = ("active", "stale", "superseded")
CHANGE_KINDS: tuple[str, ...] = (
    "event_corrected",
    "event_deleted",
    "message_deleted",
    "events_erased",
    "assertion_created",
    "assertion_accepted",
    "assertion_superseded",
    "assertion_conflicted",
    "assertion_rejected",
    "assertion_retracted",
    "assertion_archived",
    "assertion_deleted",
    "summary_rebuilt",
    "memory_erased",
)

#: 模块内部枚举（非跨模块口径；改值只需同步迁移，不受契约约束）。
EVIDENCE_STATUSES: tuple[str, ...] = ("valid", "retracted", "tombstoned")
REVISION_CHANGE_TYPES: tuple[str, ...] = (
    "create",
    "update",
    "supersede",
    "merge",
    "split",
    "retract",
    "archive",
    "restore",
    "delete",
    "conflict",
)
ENTITY_STATUSES: tuple[str, ...] = ("active", "merged", "tombstoned")
DERIVATION_RUN_TYPES: tuple[str, ...] = (
    "extraction",
    "consolidation",
    "summary",
    "conflict_judge",
    "embedding",
    "legacy_import",
    "decay",
    "cleanup",
)
DERIVATION_TRIGGER_KINDS: tuple[str, ...] = ("user", "job", "system", "migration")
DERIVATION_RUN_STATUSES: tuple[str, ...] = (
    "pending",
    "running",
    "succeeded",
    "failed",
    "dead",
    "dry_run",
)
CHANGE_TARGET_TYPES: tuple[str, ...] = (
    "assertion",
    "evidence",
    "summary",
    "entity",
    "relation",
    "conflict",
    "memory",
    "event",
    "message",
)
DELETION_TARGET_TYPES: tuple[str, ...] = (
    "event",
    "message",
    "assertion",
    "evidence",
    "summary",
    "entity",
    "relation",
    "memory",
    "user",
    "space",
)
DELETION_REQUEST_KINDS: tuple[str, ...] = (
    "retract",
    "soft_delete",
    "source_deleted",
    "account_erase",
    "retention",
    "correction",
)
DELETION_REASONS: tuple[str, ...] = (
    "user_request",
    "gdpr",
    "retention",
    "error",
    "legal",
    "source_deleted",
)
DELETION_PROPAGATION_STATUSES: tuple[str, ...] = (
    "pending",
    "propagating",
    "applied",
    "verified",
    "failed",
)
JOB_TYPES: tuple[str, ...] = (
    "decay",
    "expire",
    "cleanup",
    "rebuild_summary",
    "reindex",
    "backfill",
    "verify_evidence",
)
JOB_STATUSES: tuple[str, ...] = (
    "pending",
    "running",
    "succeeded",
    "failed",
    "dead",
    "cancelled",
    "dry_run",
)

#: I3 部分唯一索引谓词：契约 I3 的严格超集（软删行不永久占槽）。
ACTIVE_SLOT_PREDICATE = (
    "status = 'accepted' AND valid_to IS NULL AND deleted_at IS NULL"
)
#: 摘要的同类槽位谓词（与 A-13 的三值 status 对齐）。
SUMMARY_ACTIVE_SLOT_PREDICATE = (
    "status = 'active' AND valid_to IS NULL AND deleted_at IS NULL"
)

#: 全局单调 ``change_seq`` 的 PG 序列；SQLite 不支持序列，由仓储用 MAX+1 分配
#: （仅开发/测试）。挂在 ``Base.metadata`` 上使 PG 的 ``create_all`` 也建它。
MEMORY_CHANGE_SEQ = Sequence("memory_change_seq_seq", metadata=Base.metadata)

#: PG ``bigint`` / SQLite ``INTEGER``：SQLite 的 INTEGER 已是 64 位。
ChangeSeqType = BigInteger().with_variant(Integer(), "sqlite")

#: 只读镜像：与 ``attempts.models.AttemptEvent`` 列名一一对应，只取校验/回查
#: 需要的 9 列。独立 MetaData ⇒ 不参与 ``create_all``、不触发建模冲突。
READ_METADATA = MetaData()
ATTEMPT_EVENTS_READ = Table(
    "attempt_events",
    READ_METADATA,
    Column("attempt_id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True)),
    Column("user_id", Uuid(as_uuid=True)),
    Column("question_id", Uuid(as_uuid=True)),
    Column("knowledge_point_id", Uuid(as_uuid=True)),
    #: 阶段 5A：知识点级断言校验需要多考点事件（JSON 数组，只读）。
    Column("knowledge_point_ids", JSONB),
    Column("evidence_type", String(2)),
    Column("is_correct", Boolean),
    Column("created_at", DateTime(timezone=True)),
)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class UserMemoryFact(Base, TimestampMixin, SchemaVersionMixin):
    """账号级长期记忆断言；``source_event_ids`` 非空是硬约束。"""

    __tablename__ = "user_memory_facts"
    __table_args__ = (
        CheckConstraint(_in_list("status", MEMORY_FACT_STATUSES), name="status"),
        CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0", name="confidence_range"
        ),
        # R5：空证据的 DDL 兜底。SQLite 无 ``jsonb_array_length``，按方言分别声明
        # （``ddl_if`` 只让对应方言的 ``create_all`` 发射该约束）。
        CheckConstraint(
            "source_event_ids <> '[]'", name="source_event_ids_nonempty"
        ).ddl_if(dialect="sqlite"),
        CheckConstraint(
            "jsonb_array_length(source_event_ids) > 0",
            name="source_event_ids_nonempty_pg",
        ).ddl_if(dialect="postgresql"),
        Index("ix_user_memory_facts_user_status", "user_id", "status"),
        Index("ix_user_memory_facts_user_type", "user_id", "fact_type"),
        # R4：幂等槽位。同内容 + 同证据才视作同一条断言（不同证据仍是新断言）；
        # 归档行不占槽，归档后可重建（与旧行为一致）。
        Index(
            "uq_user_memory_facts_active_dedupe",
            "user_id",
            "fact_type",
            "content_hash",
            "evidence_hash",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True
    )
    #: 仅来源记录；账号级读取永不用它过滤（跨 space 记忆连续）。
    space_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True, index=True
    )
    fact_type: Mapped[str] = mapped_column(String(48), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    #: R4：``sha256(归一化 content)`` 与 ``sha256(排序后的 source_event_ids)``，
    #: 供部分唯一索引做 DB 级幂等（不再依赖 Python 取全表候选行比集合）。
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 证据事件 id 列表（JSONB，存字符串）；NOT NULL 是「无证据不记忆」的 DDL 兜底。
    source_event_ids: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
    )
    confidence: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.5,
        server_default=text("0.5"),
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="active",
        server_default=text("'active'"),
    )

    @property
    def evidence_count(self) -> int:
        return len(self.source_event_ids or ())


# ---------------------------------------------------------------------------
# 阶段 2：可治理断言模型（012_memory_assertion_core）
#
# 通用约定：主键 ``id`` 由应用侧 ``uuid4`` 生成；时间列 UTC；JSON 用
# ``kernel.db.types.JSONB``；外键只允许指向 ``memory_*`` 表（不建跨模块 FK）。
# ---------------------------------------------------------------------------
class MemoryAssertion(Base):
    """治理型断言主表（``AssertionView`` 的存储底座）。

    I3 由部分唯一索引 ``uq_memory_assertion_active_slot`` 兜底：同一
    ``(user_id, subject_key, predicate)`` 至多 1 条 ``accepted`` 且当前有效
    （``valid_to IS NULL``）、未软删的行。
    """

    __tablename__ = "memory_assertion"
    __table_args__ = (
        CheckConstraint(_in_list("status", ASSERTION_STATUSES), name="status"),
        CheckConstraint(
            _in_list("assertion_type", ASSERTION_TYPES), name="assertion_type"
        ),
        CheckConstraint(_in_list("origin_type", ORIGIN_TYPES), name="origin_type"),
        CheckConstraint(
            _in_list("authority_level", AUTHORITY_LEVELS), name="authority_level"
        ),
        CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0", name="confidence_range"
        ),
        # 契约 A-9；任务书要求严格 ``>``（兼容 NULL）。
        CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="valid_range"
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint(
            "deleted_at IS NULL OR "
            "(deleted_by IS NOT NULL AND delete_reason IS NOT NULL)",
            name="deleted_fields",
        ),
        Index(
            "uq_memory_assertion_active_slot",
            "user_id",
            "subject_key",
            "predicate",
            unique=True,
            postgresql_where=text(ACTIVE_SLOT_PREDICATE),
            sqlite_where=text(ACTIVE_SLOT_PREDICATE),
        ),
        Index("uq_memory_assertion_legacy_fact", "legacy_fact_id", unique=True),
        Index("ix_memory_assertion_user_id", "user_id"),
        Index("ix_memory_assertion_space_id", "space_id"),
        Index(
            "ix_memory_assertion_user_status_valid",
            "user_id",
            "status",
            "valid_to",
        ),
        Index(
            "ix_memory_assertion_user_type_status",
            "user_id",
            "assertion_type",
            "status",
        ),
        Index(
            "ix_memory_assertion_user_fact_type",
            "user_id",
            "fact_type",
            "status",
        ),
        Index("ix_memory_assertion_user_recorded", "user_id", "recorded_at"),
        Index(
            "ix_memory_assertion_user_subject",
            "user_id",
            "subject_key",
            "predicate",
        ),
        # 阶段 5A：按学科/知识点过滤（部分索引，旧行 academic_subject 为 NULL 不占索引）。
        Index(
            "ix_memory_assertion_user_academic_subject",
            "user_id",
            "academic_subject",
            "status",
            "valid_to",
            postgresql_where=text("academic_subject IS NOT NULL"),
            sqlite_where=text("academic_subject IS NOT NULL"),
        ),
        Index(
            "ix_memory_assertion_user_subject_type_id",
            "user_id",
            "subject_type",
            "subject_id",
            postgresql_where=text("subject_id IS NOT NULL"),
            sqlite_where=text("subject_id IS NOT NULL"),
        ),
        Index("ix_memory_assertion_normalized_key", "normalized_key"),
        Index("ix_memory_assertion_supersedes", "supersedes_id"),
        Index("ix_memory_assertion_superseded_by", "superseded_by_id"),
        Index("ix_memory_assertion_conflict", "conflict_group_id"),
        Index("ix_memory_assertion_derivation_run", "derivation_run_id"),
        Index("ix_memory_assertion_review_required", "review_required"),
        Index("ix_memory_assertion_deleted_at", "deleted_at"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    #: 仅来源记录；账号级读取不用它做权限过滤（DP-1）。
    space_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    assertion_type: Mapped[str] = mapped_column(String(16), nullable=False)
    origin_type: Mapped[str] = mapped_column(String(16), nullable=False)
    authority_level: Mapped[str] = mapped_column(
        String(16), nullable=False, default="self_report", server_default=text("'self_report'")
    )
    #: L4 外部未核验来源需要 ``external_unverified``；受控词表（不建 CHECK）。
    source_trust: Mapped[str | None] = mapped_column(String(24), nullable=True)
    subject_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="user", server_default=text("'user'")
    )
    subject_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: 归一化学科标签（阶段 5A）；NULL = 账号级未分学科（旧行不回填）。
    academic_subject: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: I3 唯一键的一部分：归一化主体键。
    subject_key: Mapped[str] = mapped_column(String(200), nullable=False)
    #: I3 唯一键的一部分：归一化谓词（受控词表，不建 CHECK）。
    predicate: Mapped[str] = mapped_column(String(120), nullable=False)
    object_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    object_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    #: 旧接口兼容列：原样保留 ``user_memory_facts.fact_type``。
    fact_type: Mapped[str | None] = mapped_column(String(48), nullable=True)
    normalized_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confidence: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.5, server_default=text("0.5")
    )
    #: V1 恒 false（契约 A.4：未校准的来源可靠度）。
    confidence_calibrated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="proposed", server_default=text("'proposed'")
    )
    valid_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    #: NULL = 当前有效（契约 A.3）。
    valid_to: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
        onupdate=func.now(),
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    supersedes_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    superseded_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    conflict_group_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    derivation_run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    #: 与 ``status`` 正交：引用的事件/消息被更正/删除后置真，等待复核。
    review_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    created_by: Mapped[str] = mapped_column(
        String(16), nullable=False, default="user", server_default=text("'user'")
    )
    updated_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deleted_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    delete_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 迁移幂等锚（= 旧 ``user_memory_facts.id``）；可空唯一，多 NULL 不冲突。
    legacy_fact_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    #: V1 预留（阶段 3A embedding）。
    embedding: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    #: V1 预留（衰减打分）。
    decay_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: V1 预留（DP-4 确认前不实现清理）。
    retention_policy_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemoryEvidence(Base):
    """证据链；``source_kind`` 严格区分证据门与断言来源（契约 A.4 / I9）。"""

    __tablename__ = "memory_evidence"
    __table_args__ = (
        CheckConstraint(_in_list("source_kind", SOURCE_KINDS), name="source_kind"),
        CheckConstraint(_in_list("evidence_role", EVIDENCE_ROLES), name="evidence_role"),
        CheckConstraint(_in_list("status", EVIDENCE_STATUSES), name="status"),
        CheckConstraint(
            "relevance_score IS NULL OR "
            "(relevance_score >= 0.0 AND relevance_score <= 1.0)",
            name="relevance_range",
        ),
        # I9：每种来源必须携带对应锚点，禁止自由文本冒充证据。
        CheckConstraint(
            "(source_kind = 'attempt_event' AND event_id IS NOT NULL) OR "
            "(source_kind = 'user_utterance' AND message_id IS NOT NULL "
            "AND session_id IS NOT NULL AND utterance_hash IS NOT NULL) OR "
            "(source_kind IN ('system_observation', 'ai_extraction') "
            "AND (event_id IS NOT NULL OR message_id IS NOT NULL))",
            name="ref",
        ),
        Index(
            "uq_memory_evidence_event",
            "assertion_id",
            "event_id",
            "evidence_role",
            unique=True,
            postgresql_where=text("event_id IS NOT NULL"),
            sqlite_where=text("event_id IS NOT NULL"),
        ),
        Index(
            "uq_memory_evidence_message",
            "assertion_id",
            "message_id",
            "evidence_role",
            unique=True,
            postgresql_where=text("message_id IS NOT NULL"),
            sqlite_where=text("message_id IS NOT NULL"),
        ),
        Index("ix_memory_evidence_assertion_id", "assertion_id"),
        Index("ix_memory_evidence_user_id", "user_id"),
        Index("ix_memory_evidence_event_id", "event_id"),
        Index("ix_memory_evidence_message_id", "message_id"),
        Index("ix_memory_evidence_session_id", "session_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    assertion_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("memory_assertion.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: 冗余归属，防跨账号串读。
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    #: ``attempt_events.attempt_id``；**不建 FK**（跨模块、归属由 service 校验）。
    event_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    message_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    session_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    utterance_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    evidence_role: Mapped[str] = mapped_column(
        String(16), nullable=False, default="supports", server_default=text("'supports'")
    )
    relevance_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quote_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_authority: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: 迁移保序：旧 ``source_event_ids`` 数组下标；新写入可空。
    position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="valid", server_default=text("'valid'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemoryRevision(Base):
    """断言修订/审计。

    逻辑上 **append-only**：DDL 不阻止 UPDATE/DELETE，service 层不得提供改写或
    删除路径；``(assertion_id, revision_no)`` 唯一保证版本号不重复。
    """

    __tablename__ = "memory_revision"
    __table_args__ = (
        CheckConstraint(
            _in_list("change_type", REVISION_CHANGE_TYPES), name="change_type"
        ),
        CheckConstraint("revision_no >= 1", name="revision_positive"),
        Index(
            "uq_memory_revision_assertion_no",
            "assertion_id",
            "revision_no",
            unique=True,
        ),
        Index(
            "ix_memory_revision_assertion_created", "assertion_id", "created_at"
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    assertion_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("memory_assertion.id"), nullable=False
    )
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    change_type: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 变更后的完整断言快照。
    snapshot: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    change_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    changed_by: Mapped[str] = mapped_column(
        String(32), nullable=False, default="system", server_default=text("'system'")
    )
    actor_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prev_revision_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prev_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemoryEntity(Base):
    """实体（V1 预留；阶段 3B 本体归一化后再写）。"""

    __tablename__ = "memory_entity"
    __table_args__ = (
        CheckConstraint(_in_list("status", ENTITY_STATUSES), name="status"),
        CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="valid_range"
        ),
        Index(
            "uq_memory_entity_user_type_name",
            "user_id",
            "entity_type",
            "normalized_name",
            unique=True,
        ),
        Index("ix_memory_entity_user_id", "user_id"),
        Index(
            "ix_memory_entity_user_type_status", "user_id", "entity_type", "status"
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    canonical_name: Mapped[str] = mapped_column(String(200), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(200), nullable=False)
    aliases: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'")
    )
    ontology_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    merged_into_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    valid_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    valid_to: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
        onupdate=func.now(),
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemoryRelation(Base):
    """实体关系（V1 预留）。"""

    __tablename__ = "memory_relation"
    __table_args__ = (
        CheckConstraint(
            "from_entity_id <> to_entity_id", name="distinct_entities"
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)",
            name="confidence_range",
        ),
        CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="valid_range"
        ),
        Index("ix_memory_relation_user_id", "user_id"),
        Index("ix_memory_relation_user_from", "user_id", "from_entity_id"),
        Index("ix_memory_relation_user_to", "user_id", "to_entity_id"),
        Index("ix_memory_relation_assertion_id", "assertion_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    from_entity_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("memory_entity.id"), nullable=False
    )
    to_entity_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("memory_entity.id"), nullable=False
    )
    relation_type: Mapped[str] = mapped_column(String(48), nullable=False)
    assertion_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("memory_assertion.id"), nullable=True
    )
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: 单事件来源；不建 FK（跨模块）。
    source_event_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    valid_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    valid_to: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
        onupdate=func.now(),
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemoryConflict(Base):
    """冲突组（V1 预留，表结构先定）。"""

    __tablename__ = "memory_conflict"
    __table_args__ = (
        CheckConstraint(_in_list("kind", CONFLICT_KINDS), name="kind"),
        CheckConstraint(_in_list("status", CONFLICT_STATUSES), name="status"),
        Index("ix_memory_conflict_user_id", "user_id"),
        Index("ix_memory_conflict_user_status", "user_id", "status"),
        Index(
            "ix_memory_conflict_user_subject", "user_id", "subject_key", "predicate"
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="detected", server_default=text("'detected'")
    )
    subject_key: Mapped[str] = mapped_column(String(200), nullable=False)
    predicate: Mapped[str] = mapped_column(String(120), nullable=False)
    #: 冲突成员 id 列表（避免第 12 张关联表）。
    assertion_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'")
    )
    winner_assertion_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    #: 受控词表：user_decision / authority / valid_from（不建 CHECK）。
    resolution: Mapped[str | None] = mapped_column(String(32), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    resolution_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
        onupdate=func.now(),
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemoryDerivationRun(Base):
    """派生运行台账（V1 仅迁移作业写）。"""

    __tablename__ = "memory_derivation_run"
    __table_args__ = (
        CheckConstraint(_in_list("run_type", DERIVATION_RUN_TYPES), name="run_type"),
        CheckConstraint(
            _in_list("trigger_kind", DERIVATION_TRIGGER_KINDS), name="trigger_kind"
        ),
        CheckConstraint(_in_list("status", DERIVATION_RUN_STATUSES), name="status"),
        Index("ix_memory_derivation_run_user_id", "user_id"),
        Index(
            "ix_memory_derivation_run_user_type_created",
            "user_id",
            "run_type",
            "created_at",
        ),
        Index("ix_memory_derivation_run_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    run_type: Mapped[str] = mapped_column(String(24), nullable=False)
    trigger_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="job", server_default=text("'job'")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    model_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    prompt_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    algorithm_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 事件范围/知识点/时间窗。
    input_scope: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    input_as_of: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    output_refs: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'")
    )
    produced_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    rejected_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
        onupdate=func.now(),
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemorySummary(Base):
    """摘要（派生物，可重建；V1 预留）。"""

    __tablename__ = "memory_summary"
    __table_args__ = (
        CheckConstraint(_in_list("tier", MEMORY_TIERS), name="tier"),
        CheckConstraint(_in_list("status", SUMMARY_STATUSES), name="status"),
        CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="valid_range"
        ),
        Index(
            "uq_memory_summary_active_slot",
            "user_id",
            "tier",
            "scope_type",
            "scope_key",
            unique=True,
            postgresql_where=text(SUMMARY_ACTIVE_SLOT_PREDICATE),
            sqlite_where=text(SUMMARY_ACTIVE_SLOT_PREDICATE),
        ),
        Index("ix_memory_summary_user_id", "user_id"),
        Index(
            "ix_memory_summary_user_tier_status", "user_id", "tier", "status"
        ),
        Index("ix_memory_summary_scope", "scope_type", "scope_key"),
        # 阶段 5A/5B：按账号 + scope 读摘要（总记忆/学科摘要）。
        Index(
            "ix_memory_summary_user_scope",
            "user_id",
            "scope_type",
            "scope_key",
            "tier",
            "status",
        ),
        Index("ix_memory_summary_derivation_run", "derivation_run_id"),
        Index("ix_memory_summary_deleted_at", "deleted_at"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    tier: Mapped[str] = mapped_column(String(8), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(24), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    #: 必非空由 service 校验（SQLite 下 JSON 数组长度不可移植地 CHECK）。
    source_assertion_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'")
    )
    source_event_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    #: I11：派生物必须可追溯生成器版本。
    generator_version: Mapped[str] = mapped_column(String(64), nullable=False)
    derivation_run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    token_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    valid_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    valid_to: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deleted_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    delete_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
        onupdate=func.now(),
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemoryChangeFeed(Base):
    """变更流 / outbox（MR-5 的唯一数据源）。

    ``change_seq`` **全局单调**（跨用户单序列，允许空洞）：PG 用
    ``memory_change_seq_seq``，SQLite（开发/测试）用事务内 ``MAX+1``。
    条目不可变，只 INSERT；``UNIQUE(change_seq)`` 兜底。
    """

    __tablename__ = "memory_change_feed"
    __table_args__ = (
        CheckConstraint(_in_list("kind", CHANGE_KINDS), name="kind"),
        CheckConstraint(
            _in_list("target_type", CHANGE_TARGET_TYPES), name="target_type"
        ),
        CheckConstraint("change_seq >= 1", name="change_seq_positive"),
        Index("uq_memory_change_feed_change_seq", "change_seq", unique=True),
        Index("ix_memory_change_feed_user_seq", "user_id", "change_seq"),
        Index(
            "ix_memory_change_feed_kind_recorded", "kind", "recorded_at"
        ),
        Index("ix_memory_change_feed_target", "target_type", "target_id"),
        Index("ix_memory_change_feed_user_id", "user_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    change_seq: Mapped[int] = mapped_column(ChangeSeqType, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    target_type: Mapped[str] = mapped_column(String(24), nullable=False)
    target_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    target_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    effective_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    #: 如 ``corrects_event_id`` / ``message_id``。
    detail: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemoryDeletionLog(Base):
    """删除/擦除日志（V1 只写日志与 dry_run，不做物理清理）。"""

    __tablename__ = "memory_deletion_log"
    __table_args__ = (
        CheckConstraint(
            _in_list("target_type", DELETION_TARGET_TYPES), name="target_type"
        ),
        CheckConstraint(
            _in_list("request_kind", DELETION_REQUEST_KINDS), name="request_kind"
        ),
        CheckConstraint(_in_list("reason", DELETION_REASONS), name="reason"),
        CheckConstraint(
            _in_list("propagation_status", DELETION_PROPAGATION_STATUSES),
            name="propagation_status",
        ),
        Index("ix_memory_deletion_log_user_id", "user_id"),
        Index(
            "ix_memory_deletion_log_user_requested", "user_id", "requested_at"
        ),
        Index("ix_memory_deletion_log_status", "propagation_status"),
        Index("ix_memory_deletion_log_target", "target_type", "target_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    target_type: Mapped[str] = mapped_column(String(24), nullable=False)
    #: 账号级擦除可为空。
    target_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    request_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    effective_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    propagation_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    scope: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    #: 备份残留到期时间（DP-4）。
    backup_purge_due: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    verification_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    residual_risk: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class MemoryJob(Base):
    """作业台账（V1 预留；对齐 ``curriculum_jobs`` 字段习惯）。"""

    __tablename__ = "memory_job"
    __table_args__ = (
        CheckConstraint(_in_list("job_type", JOB_TYPES), name="job_type"),
        CheckConstraint(_in_list("status", JOB_STATUSES), name="status"),
        Index("ix_memory_job_status_run_after", "status", "run_after"),
        Index("ix_memory_job_user_type", "user_id", "job_type"),
        Index("ix_memory_job_dedupe_key", "dedupe_key"),
        Index("ix_memory_job_user_id", "user_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    #: 全局作业可为空。
    user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    job_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100, server_default=text("100")
    )
    payload: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    dedupe_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    locked_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(CURRENT_TIMESTAMP)"),
        onupdate=func.now(),
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


__all__ = [
    "ACTIVE_SLOT_PREDICATE",
    "ASSERTION_STATUSES",
    "ASSERTION_TYPES",
    "ATTEMPT_EVENTS_READ",
    "AUTHORITY_LEVELS",
    "CHANGE_KINDS",
    "CHANGE_TARGET_TYPES",
    "CONFLICT_KINDS",
    "CONFLICT_STATUSES",
    "DELETION_PROPAGATION_STATUSES",
    "DELETION_REASONS",
    "DELETION_REQUEST_KINDS",
    "DELETION_TARGET_TYPES",
    "DERIVATION_RUN_STATUSES",
    "DERIVATION_RUN_TYPES",
    "DERIVATION_TRIGGER_KINDS",
    "ENTITY_STATUSES",
    "EVIDENCE_ROLES",
    "EVIDENCE_STATUSES",
    "JOB_STATUSES",
    "JOB_TYPES",
    "MEMORY_CHANGE_SEQ",
    "MEMORY_FACT_STATUSES",
    "MEMORY_FACT_TYPES",
    "MEMORY_TIERS",
    "MemoryAssertion",
    "MemoryChangeFeed",
    "MemoryConflict",
    "MemoryDeletionLog",
    "MemoryDerivationRun",
    "MemoryEntity",
    "MemoryEvidence",
    "MemoryJob",
    "MemoryRelation",
    "MemoryRevision",
    "MemorySummary",
    "ORIGIN_TYPES",
    "READ_METADATA",
    "REVISION_CHANGE_TYPES",
    "SOURCE_KINDS",
    "SUMMARY_ACTIVE_SLOT_PREDICATE",
    "SUMMARY_STATUSES",
    "UserMemoryFact",
]