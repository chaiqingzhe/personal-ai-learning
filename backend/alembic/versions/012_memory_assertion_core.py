"""memory 模块：可治理断言模型 11 张 ``memory_*`` 表

Revision ID: 012_memory_assertion_core
Revises: 011_merge_calibration_tutor
Create Date: 2026-12-10

**手写迁移**：只新建 11 张表与索引，**不 ALTER ``user_memory_facts``**（旧接口
在切读完成前保持可读可写；``downgrade`` 只删本 revision 的对象）。

表（建表顺序即依赖顺序）：

1. ``memory_assertion``        断言主表（含 I3 部分唯一索引）
2. ``memory_evidence``         证据链（FK→assertion，不建跨模块 FK）
3. ``memory_revision``         修订/审计（逻辑只追加，DB 不强制）
4. ``memory_entity``           实体（V1 预留）
5. ``memory_relation``         关系（V1 预留，FK→entity/assertion）
6. ``memory_conflict``         冲突组（V1 预留）
7. ``memory_derivation_run``   派生运行台账
8. ``memory_summary``          摘要（含 active 槽位部分唯一索引）
9. ``memory_change_feed``      变更流 / outbox（``change_seq`` 全局单调）
10. ``memory_deletion_log``    删除/擦除日志
11. ``memory_job``             作业台账

可移植性约定（与 001/005 的人工修正一致）：

* JSON 列用 ``sa.JSON().with_variant(postgresql.JSONB(), "postgresql")``；
* 布尔默认 ``sa.false()``（PG 出 ``false``、SQLite 出 ``0``）；
* 时间默认 ``sa.text("(CURRENT_TIMESTAMP)")``；
* 部分唯一索引同时声明 ``postgresql_where`` 与 ``sqlite_where``；
* 所有约束/索引显式命名，保证 ``create_all``（测试路径）与迁移 DDL 一致；
* PG 额外建全局 ``memory_change_seq_seq`` 序列；SQLite 不支持序列，仓储用
  ``MAX+1`` 事务内分配（仅开发/测试）。

``downgrade`` 逆序 drop 全部 11 张表；旧表 ``user_memory_facts`` 完全不碰。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "012_memory_assertion_core"
down_revision: str | None = "011_merge_calibration_tutor"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONB = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

NOW = sa.text("(CURRENT_TIMESTAMP)")
ACTIVE_SLOT_PREDICATE = (
    "status = 'accepted' AND valid_to IS NULL AND deleted_at IS NULL"
)
SUMMARY_ACTIVE_SLOT_PREDICATE = (
    "status = 'active' AND valid_to IS NULL AND deleted_at IS NULL"
)


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _create_assertion() -> None:
    op.create_table(
        "memory_assertion",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("space_id", sa.Uuid(), nullable=True),
        sa.Column("assertion_type", sa.String(length=16), nullable=False),
        sa.Column("origin_type", sa.String(length=16), nullable=False),
        sa.Column(
            "authority_level",
            sa.String(length=16),
            server_default=sa.text("'self_report'"),
            nullable=False,
        ),
        sa.Column("source_trust", sa.String(length=24), nullable=True),
        sa.Column(
            "subject_type",
            sa.String(length=32),
            server_default=sa.text("'user'"),
            nullable=False,
        ),
        sa.Column("subject_id", sa.String(length=128), nullable=True),
        sa.Column("subject_key", sa.String(length=200), nullable=False),
        sa.Column("predicate", sa.String(length=120), nullable=False),
        sa.Column("object_value", sa.Text(), nullable=True),
        sa.Column("object_type", sa.String(length=24), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("fact_type", sa.String(length=48), nullable=True),
        sa.Column("normalized_key", sa.String(length=64), nullable=True),
        sa.Column(
            "confidence",
            sa.Float(),
            server_default=sa.text("0.5"),
            nullable=False,
        ),
        sa.Column(
            "confidence_calibrated",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'proposed'"),
            nullable=False,
        ),
        sa.Column(
            "valid_from",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "version", sa.Integer(), server_default=sa.text("1"), nullable=False
        ),
        sa.Column("supersedes_id", sa.Uuid(), nullable=True),
        sa.Column("superseded_by_id", sa.Uuid(), nullable=True),
        sa.Column("conflict_group_id", sa.Uuid(), nullable=True),
        sa.Column("derivation_run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "review_required",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "created_by",
            sa.String(length=16),
            server_default=sa.text("'user'"),
            nullable=False,
        ),
        sa.Column("updated_by", sa.String(length=16), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_by", sa.String(length=16), nullable=True),
        sa.Column("delete_reason", sa.String(length=32), nullable=True),
        sa.Column("legacy_fact_id", sa.Uuid(), nullable=True),
        sa.Column("embedding", JSONB, nullable=True),
        sa.Column("decay_score", sa.Float(), nullable=True),
        sa.Column("retention_policy_id", sa.Uuid(), nullable=True),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('proposed', 'accepted', 'conflicted', 'superseded', "
            "'rejected', 'retracted', 'archived', 'deleted')",
            name=op.f("ck_memory_assertion_status"),
        ),
        sa.CheckConstraint(
            "assertion_type IN ('fact', 'preference', 'goal', 'observation', 'summary')",
            name=op.f("ck_memory_assertion_assertion_type"),
        ),
        sa.CheckConstraint(
            "origin_type IN ('user_stated', 'system_observed', 'ai_inferred')",
            name=op.f("ck_memory_assertion_origin_type"),
        ),
        sa.CheckConstraint(
            "authority_level IN ('official', 'verified', 'self_report', 'model_inference')",
            name=op.f("ck_memory_assertion_authority_level"),
        ),
        sa.CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name=op.f("ck_memory_assertion_confidence_range"),
        ),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from",
            name=op.f("ck_memory_assertion_valid_range"),
        ),
        sa.CheckConstraint(
            "version >= 1", name=op.f("ck_memory_assertion_version_positive")
        ),
        sa.CheckConstraint(
            "deleted_at IS NULL OR "
            "(deleted_by IS NOT NULL AND delete_reason IS NOT NULL)",
            name=op.f("ck_memory_assertion_deleted_fields"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_assertion")),
    )
    op.create_index(
        "uq_memory_assertion_active_slot",
        "memory_assertion",
        ["user_id", "subject_key", "predicate"],
        unique=True,
        postgresql_where=sa.text(ACTIVE_SLOT_PREDICATE),
        sqlite_where=sa.text(ACTIVE_SLOT_PREDICATE),
    )
    op.create_index(
        "uq_memory_assertion_legacy_fact",
        "memory_assertion",
        ["legacy_fact_id"],
        unique=True,
    )
    op.create_index(
        "ix_memory_assertion_user_id", "memory_assertion", ["user_id"]
    )
    op.create_index(
        "ix_memory_assertion_space_id", "memory_assertion", ["space_id"]
    )
    op.create_index(
        "ix_memory_assertion_user_status_valid",
        "memory_assertion",
        ["user_id", "status", "valid_to"],
    )
    op.create_index(
        "ix_memory_assertion_user_type_status",
        "memory_assertion",
        ["user_id", "assertion_type", "status"],
    )
    op.create_index(
        "ix_memory_assertion_user_fact_type",
        "memory_assertion",
        ["user_id", "fact_type", "status"],
    )
    op.create_index(
        "ix_memory_assertion_user_recorded",
        "memory_assertion",
        ["user_id", "recorded_at"],
    )
    op.create_index(
        "ix_memory_assertion_user_subject",
        "memory_assertion",
        ["user_id", "subject_key", "predicate"],
    )
    op.create_index(
        "ix_memory_assertion_normalized_key",
        "memory_assertion",
        ["normalized_key"],
    )
    op.create_index(
        "ix_memory_assertion_supersedes", "memory_assertion", ["supersedes_id"]
    )
    op.create_index(
        "ix_memory_assertion_superseded_by",
        "memory_assertion",
        ["superseded_by_id"],
    )
    op.create_index(
        "ix_memory_assertion_conflict",
        "memory_assertion",
        ["conflict_group_id"],
    )
    op.create_index(
        "ix_memory_assertion_derivation_run",
        "memory_assertion",
        ["derivation_run_id"],
    )
    op.create_index(
        "ix_memory_assertion_review_required",
        "memory_assertion",
        ["review_required"],
    )
    op.create_index(
        "ix_memory_assertion_deleted_at", "memory_assertion", ["deleted_at"]
    )


def _create_evidence() -> None:
    op.create_table(
        "memory_evidence",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("assertion_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("source_kind", sa.String(length=24), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=True),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column("session_id", sa.Uuid(), nullable=True),
        sa.Column("utterance_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "evidence_role",
            sa.String(length=16),
            server_default=sa.text("'supports'"),
            nullable=False,
        ),
        sa.Column("relevance_score", sa.Float(), nullable=True),
        sa.Column("quote", sa.Text(), nullable=True),
        sa.Column("quote_start", sa.Integer(), nullable=True),
        sa.Column("quote_end", sa.Integer(), nullable=True),
        sa.Column("source_authority", sa.String(length=16), nullable=True),
        sa.Column("position", sa.Integer(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'valid'"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source_kind IN ('attempt_event', 'user_utterance', "
            "'system_observation', 'ai_extraction')",
            name=op.f("ck_memory_evidence_source_kind"),
        ),
        sa.CheckConstraint(
            "evidence_role IN ('supports', 'contradicts', 'context')",
            name=op.f("ck_memory_evidence_evidence_role"),
        ),
        sa.CheckConstraint(
            "status IN ('valid', 'retracted', 'tombstoned')",
            name=op.f("ck_memory_evidence_status"),
        ),
        sa.CheckConstraint(
            "relevance_score IS NULL OR "
            "(relevance_score >= 0.0 AND relevance_score <= 1.0)",
            name=op.f("ck_memory_evidence_relevance_range"),
        ),
        sa.CheckConstraint(
            "(source_kind = 'attempt_event' AND event_id IS NOT NULL) OR "
            "(source_kind = 'user_utterance' AND message_id IS NOT NULL "
            "AND session_id IS NOT NULL AND utterance_hash IS NOT NULL) OR "
            "(source_kind IN ('system_observation', 'ai_extraction') "
            "AND (event_id IS NOT NULL OR message_id IS NOT NULL))",
            name=op.f("ck_memory_evidence_ref"),
        ),
        sa.ForeignKeyConstraint(
            ["assertion_id"],
            ["memory_assertion.id"],
            name=op.f("fk_memory_evidence_assertion_id_memory_assertion"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_evidence")),
    )
    op.create_index(
        "uq_memory_evidence_event",
        "memory_evidence",
        ["assertion_id", "event_id", "evidence_role"],
        unique=True,
        postgresql_where=sa.text("event_id IS NOT NULL"),
        sqlite_where=sa.text("event_id IS NOT NULL"),
    )
    op.create_index(
        "uq_memory_evidence_message",
        "memory_evidence",
        ["assertion_id", "message_id", "evidence_role"],
        unique=True,
        postgresql_where=sa.text("message_id IS NOT NULL"),
        sqlite_where=sa.text("message_id IS NOT NULL"),
    )
    op.create_index(
        "ix_memory_evidence_assertion_id", "memory_evidence", ["assertion_id"]
    )
    op.create_index(
        "ix_memory_evidence_user_id", "memory_evidence", ["user_id"]
    )
    op.create_index(
        "ix_memory_evidence_event_id", "memory_evidence", ["event_id"]
    )
    op.create_index(
        "ix_memory_evidence_message_id", "memory_evidence", ["message_id"]
    )
    op.create_index(
        "ix_memory_evidence_session_id", "memory_evidence", ["session_id"]
    )


def _create_revision() -> None:
    op.create_table(
        "memory_revision",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("assertion_id", sa.Uuid(), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("change_type", sa.String(length=16), nullable=False),
        sa.Column("snapshot", JSONB, nullable=False),
        sa.Column("change_reason", sa.Text(), nullable=True),
        sa.Column(
            "changed_by",
            sa.String(length=32),
            server_default=sa.text("'system'"),
            nullable=False,
        ),
        sa.Column("actor_type", sa.String(length=16), nullable=True),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("prev_revision_id", sa.Uuid(), nullable=True),
        sa.Column("checksum", sa.String(length=64), nullable=True),
        sa.Column("prev_checksum", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "change_type IN ('create', 'update', 'supersede', 'merge', 'split', "
            "'retract', 'archive', 'restore', 'delete', 'conflict')",
            name=op.f("ck_memory_revision_change_type"),
        ),
        sa.CheckConstraint(
            "revision_no >= 1", name=op.f("ck_memory_revision_revision_positive")
        ),
        sa.ForeignKeyConstraint(
            ["assertion_id"],
            ["memory_assertion.id"],
            name=op.f("fk_memory_revision_assertion_id_memory_assertion"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_revision")),
    )
    op.create_index(
        "uq_memory_revision_assertion_no",
        "memory_revision",
        ["assertion_id", "revision_no"],
        unique=True,
    )
    op.create_index(
        "ix_memory_revision_assertion_created",
        "memory_revision",
        ["assertion_id", "created_at"],
    )


def _create_entity() -> None:
    op.create_table(
        "memory_entity",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("entity_type", sa.String(length=32), nullable=False),
        sa.Column("canonical_name", sa.String(length=200), nullable=False),
        sa.Column("normalized_name", sa.String(length=200), nullable=False),
        sa.Column(
            "aliases",
            JSONB,
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column("ontology_version", sa.String(length=32), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'active'"),
            nullable=False,
        ),
        sa.Column("merged_into_id", sa.Uuid(), nullable=True),
        sa.Column(
            "valid_from",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('active', 'merged', 'tombstoned')",
            name=op.f("ck_memory_entity_status"),
        ),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from",
            name=op.f("ck_memory_entity_valid_range"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_entity")),
    )
    op.create_index(
        "uq_memory_entity_user_type_name",
        "memory_entity",
        ["user_id", "entity_type", "normalized_name"],
        unique=True,
    )
    op.create_index("ix_memory_entity_user_id", "memory_entity", ["user_id"])
    op.create_index(
        "ix_memory_entity_user_type_status",
        "memory_entity",
        ["user_id", "entity_type", "status"],
    )


def _create_relation() -> None:
    op.create_table(
        "memory_relation",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("from_entity_id", sa.Uuid(), nullable=False),
        sa.Column("to_entity_id", sa.Uuid(), nullable=False),
        sa.Column("relation_type", sa.String(length=48), nullable=False),
        sa.Column("assertion_id", sa.Uuid(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("source_event_id", sa.Uuid(), nullable=True),
        sa.Column(
            "valid_from",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "from_entity_id <> to_entity_id",
            name=op.f("ck_memory_relation_distinct_entities"),
        ),
        sa.CheckConstraint(
            "confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)",
            name=op.f("ck_memory_relation_confidence_range"),
        ),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from",
            name=op.f("ck_memory_relation_valid_range"),
        ),
        sa.ForeignKeyConstraint(
            ["from_entity_id"],
            ["memory_entity.id"],
            name=op.f("fk_memory_relation_from_entity_id_memory_entity"),
        ),
        sa.ForeignKeyConstraint(
            ["to_entity_id"],
            ["memory_entity.id"],
            name=op.f("fk_memory_relation_to_entity_id_memory_entity"),
        ),
        sa.ForeignKeyConstraint(
            ["assertion_id"],
            ["memory_assertion.id"],
            name=op.f("fk_memory_relation_assertion_id_memory_assertion"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_relation")),
    )
    op.create_index("ix_memory_relation_user_id", "memory_relation", ["user_id"])
    op.create_index(
        "ix_memory_relation_user_from",
        "memory_relation",
        ["user_id", "from_entity_id"],
    )
    op.create_index(
        "ix_memory_relation_user_to",
        "memory_relation",
        ["user_id", "to_entity_id"],
    )
    op.create_index(
        "ix_memory_relation_assertion_id", "memory_relation", ["assertion_id"]
    )


def _create_conflict() -> None:
    op.create_table(
        "memory_conflict",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'detected'"),
            nullable=False,
        ),
        sa.Column("subject_key", sa.String(length=200), nullable=False),
        sa.Column("predicate", sa.String(length=120), nullable=False),
        sa.Column(
            "assertion_ids",
            JSONB,
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column("winner_assertion_id", sa.Uuid(), nullable=True),
        sa.Column("resolution", sa.String(length=32), nullable=True),
        sa.Column("resolved_by", sa.String(length=32), nullable=True),
        sa.Column("resolution_reason", sa.Text(), nullable=True),
        sa.Column(
            "detected_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('time_varying', 'fixed')",
            name=op.f("ck_memory_conflict_kind"),
        ),
        sa.CheckConstraint(
            "status IN ('detected', 'conflicting', 'resolved', 'superseded')",
            name=op.f("ck_memory_conflict_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_conflict")),
    )
    op.create_index("ix_memory_conflict_user_id", "memory_conflict", ["user_id"])
    op.create_index(
        "ix_memory_conflict_user_status",
        "memory_conflict",
        ["user_id", "status"],
    )
    op.create_index(
        "ix_memory_conflict_user_subject",
        "memory_conflict",
        ["user_id", "subject_key", "predicate"],
    )


def _create_derivation_run() -> None:
    op.create_table(
        "memory_derivation_run",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("run_type", sa.String(length=24), nullable=False),
        sa.Column(
            "trigger_kind",
            sa.String(length=16),
            server_default=sa.text("'job'"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("model_name", sa.String(length=64), nullable=True),
        sa.Column("model_version", sa.String(length=32), nullable=True),
        sa.Column("prompt_version", sa.String(length=32), nullable=True),
        sa.Column("prompt_hash", sa.String(length=64), nullable=True),
        sa.Column("algorithm_version", sa.String(length=32), nullable=True),
        sa.Column(
            "input_scope",
            JSONB,
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("input_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("input_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "output_refs",
            JSONB,
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column(
            "produced_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "rejected_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "run_type IN ('extraction', 'consolidation', 'summary', "
            "'conflict_judge', 'embedding', 'legacy_import', 'decay', 'cleanup')",
            name=op.f("ck_memory_derivation_run_run_type"),
        ),
        sa.CheckConstraint(
            "trigger_kind IN ('user', 'job', 'system', 'migration')",
            name=op.f("ck_memory_derivation_run_trigger_kind"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'dead', 'dry_run')",
            name=op.f("ck_memory_derivation_run_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_derivation_run")),
    )
    op.create_index(
        "ix_memory_derivation_run_user_id", "memory_derivation_run", ["user_id"]
    )
    op.create_index(
        "ix_memory_derivation_run_user_type_created",
        "memory_derivation_run",
        ["user_id", "run_type", "created_at"],
    )
    op.create_index(
        "ix_memory_derivation_run_status", "memory_derivation_run", ["status"]
    )


def _create_summary() -> None:
    op.create_table(
        "memory_summary",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("tier", sa.String(length=8), nullable=False),
        sa.Column("scope_type", sa.String(length=24), nullable=False),
        sa.Column("scope_key", sa.String(length=200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "source_assertion_ids",
            JSONB,
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column(
            "source_event_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'active'"),
            nullable=False,
        ),
        sa.Column("generator_version", sa.String(length=64), nullable=False),
        sa.Column("derivation_run_id", sa.Uuid(), nullable=True),
        sa.Column("token_count", sa.Integer(), nullable=True),
        sa.Column(
            "valid_from",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "generated_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_by", sa.String(length=16), nullable=True),
        sa.Column("delete_reason", sa.String(length=32), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "tier IN ('short', 'mid', 'long')",
            name=op.f("ck_memory_summary_tier"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'stale', 'superseded')",
            name=op.f("ck_memory_summary_status"),
        ),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from",
            name=op.f("ck_memory_summary_valid_range"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_summary")),
    )
    op.create_index(
        "uq_memory_summary_active_slot",
        "memory_summary",
        ["user_id", "tier", "scope_type", "scope_key"],
        unique=True,
        postgresql_where=sa.text(SUMMARY_ACTIVE_SLOT_PREDICATE),
        sqlite_where=sa.text(SUMMARY_ACTIVE_SLOT_PREDICATE),
    )
    op.create_index("ix_memory_summary_user_id", "memory_summary", ["user_id"])
    op.create_index(
        "ix_memory_summary_user_tier_status",
        "memory_summary",
        ["user_id", "tier", "status"],
    )
    op.create_index(
        "ix_memory_summary_scope", "memory_summary", ["scope_type", "scope_key"]
    )
    op.create_index(
        "ix_memory_summary_derivation_run",
        "memory_summary",
        ["derivation_run_id"],
    )
    op.create_index(
        "ix_memory_summary_deleted_at", "memory_summary", ["deleted_at"]
    )


def _create_change_feed() -> None:
    op.create_table(
        "memory_change_feed",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "change_seq",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("target_type", sa.String(length=24), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=True),
        sa.Column("target_version", sa.Integer(), nullable=True),
        sa.Column(
            "effective_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "detail",
            JSONB,
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('event_corrected', 'event_deleted', 'message_deleted', "
            "'events_erased', 'assertion_created', 'assertion_accepted', "
            "'assertion_superseded', 'assertion_conflicted', 'assertion_rejected', "
            "'assertion_retracted', 'assertion_archived', 'assertion_deleted', "
            "'summary_rebuilt', 'memory_erased')",
            name=op.f("ck_memory_change_feed_kind"),
        ),
        sa.CheckConstraint(
            "target_type IN ('assertion', 'evidence', 'summary', 'entity', "
            "'relation', 'conflict', 'memory', 'event', 'message')",
            name=op.f("ck_memory_change_feed_target_type"),
        ),
        sa.CheckConstraint(
            "change_seq >= 1",
            name=op.f("ck_memory_change_feed_change_seq_positive"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_change_feed")),
    )
    op.create_index(
        "uq_memory_change_feed_change_seq",
        "memory_change_feed",
        ["change_seq"],
        unique=True,
    )
    op.create_index(
        "ix_memory_change_feed_user_seq",
        "memory_change_feed",
        ["user_id", "change_seq"],
    )
    op.create_index(
        "ix_memory_change_feed_kind_recorded",
        "memory_change_feed",
        ["kind", "recorded_at"],
    )
    op.create_index(
        "ix_memory_change_feed_target",
        "memory_change_feed",
        ["target_type", "target_id"],
    )
    op.create_index(
        "ix_memory_change_feed_user_id", "memory_change_feed", ["user_id"]
    )


def _create_deletion_log() -> None:
    op.create_table(
        "memory_deletion_log",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("target_type", sa.String(length=24), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=True),
        sa.Column("request_kind", sa.String(length=24), nullable=False),
        sa.Column("requested_by", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "propagation_status",
            sa.String(length=16),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "scope",
            JSONB,
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("backup_purge_due", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verification_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("residual_risk", sa.Text(), nullable=True),
        sa.Column(
            "detail",
            JSONB,
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "target_type IN ('event', 'message', 'assertion', 'evidence', "
            "'summary', 'entity', 'relation', 'memory', 'user', 'space')",
            name=op.f("ck_memory_deletion_log_target_type"),
        ),
        sa.CheckConstraint(
            "request_kind IN ('retract', 'soft_delete', 'source_deleted', "
            "'account_erase', 'retention', 'correction')",
            name=op.f("ck_memory_deletion_log_request_kind"),
        ),
        sa.CheckConstraint(
            "reason IN ('user_request', 'gdpr', 'retention', 'error', 'legal', "
            "'source_deleted')",
            name=op.f("ck_memory_deletion_log_reason"),
        ),
        sa.CheckConstraint(
            "propagation_status IN ('pending', 'propagating', 'applied', "
            "'verified', 'failed')",
            name=op.f("ck_memory_deletion_log_propagation_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_deletion_log")),
    )
    op.create_index(
        "ix_memory_deletion_log_user_id", "memory_deletion_log", ["user_id"]
    )
    op.create_index(
        "ix_memory_deletion_log_user_requested",
        "memory_deletion_log",
        ["user_id", "requested_at"],
    )
    op.create_index(
        "ix_memory_deletion_log_status",
        "memory_deletion_log",
        ["propagation_status"],
    )
    op.create_index(
        "ix_memory_deletion_log_target",
        "memory_deletion_log",
        ["target_type", "target_id"],
    )


def _create_job() -> None:
    op.create_table(
        "memory_job",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("job_type", sa.String(length=32), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "priority",
            sa.Integer(),
            server_default=sa.text("100"),
            nullable=False,
        ),
        sa.Column(
            "payload",
            JSONB,
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("dedupe_key", sa.String(length=128), nullable=True),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "max_attempts",
            sa.Integer(),
            server_default=sa.text("5"),
            nullable=False,
        ),
        sa.Column(
            "run_after",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column("locked_by", sa.String(length=64), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=NOW,
            nullable=False,
        ),
        sa.Column(
            "schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "job_type IN ('decay', 'expire', 'cleanup', 'rebuild_summary', "
            "'reindex', 'backfill', 'verify_evidence')",
            name=op.f("ck_memory_job_job_type"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'dead', "
            "'cancelled', 'dry_run')",
            name=op.f("ck_memory_job_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_job")),
    )
    op.create_index(
        "ix_memory_job_status_run_after", "memory_job", ["status", "run_after"]
    )
    op.create_index(
        "ix_memory_job_user_type", "memory_job", ["user_id", "job_type"]
    )
    op.create_index("ix_memory_job_dedupe_key", "memory_job", ["dedupe_key"])
    op.create_index("ix_memory_job_user_id", "memory_job", ["user_id"])


def upgrade() -> None:
    if _is_postgresql():
        op.execute("CREATE SEQUENCE IF NOT EXISTS memory_change_seq_seq")
    _create_assertion()
    _create_evidence()
    _create_revision()
    _create_entity()
    _create_relation()
    _create_conflict()
    _create_derivation_run()
    _create_summary()
    _create_change_feed()
    _create_deletion_log()
    _create_job()


def downgrade() -> None:
    # 逆序：关系先于实体、证据/修订先于断言；索引随表删除（SQLite/PG 均如此）。
    op.drop_table("memory_job")
    op.drop_table("memory_deletion_log")
    op.drop_table("memory_change_feed")
    op.drop_table("memory_summary")
    op.drop_table("memory_derivation_run")
    op.drop_table("memory_conflict")
    op.drop_table("memory_relation")
    op.drop_table("memory_entity")
    op.drop_table("memory_revision")
    op.drop_table("memory_evidence")
    op.drop_table("memory_assertion")
    if _is_postgresql():
        op.execute("DROP SEQUENCE IF EXISTS memory_change_seq_seq")


__all__ = [
    "down_revision",
    "downgrade",
    "revision",
    "upgrade",
]
