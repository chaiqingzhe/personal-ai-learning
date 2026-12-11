"""认知模块推断台账（阶段 2）：inference_ledger + 状态事件 + 反查表 + 消费者状态

Revision ID: 012_cognitive_ledger
Revises: 011_merge_calibration_tutor
Create Date: 2026-12-10

本 revision **只做加法**：新建四张表，不修改任何既有表、不写任何存量行。

* ``inference_ledger`` —— 推断台账。幂等键 ``inference_key`` 唯一；
  ``series_key`` 上的**部分唯一索引**保证同序列至多一条 ``active`` 且未软删
  （SQLite 与 PostgreSQL 均支持 partial index）。
* ``inference_status_events`` —— 状态事件（只追加），状态变更不覆盖历史。
* ``inference_evidence_links`` —— 证据事件 → 推断的反查表（索引命中，
  不扫 JSONB）。
* ``cognitive_consumer_state`` —— 消费者高水位与安全回看窗口。

降级只需删这四张表；既有表结构与存量数据不受影响。

``schema_version`` 沿用 ``SchemaVersionMixin`` 的 1。JSON 列沿用 001/004/005
的「jsonb on PG / JSON on SQLite」口径；布尔默认值用 ``sa.true()``。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# Dialect-neutral JSON: jsonb on PostgreSQL, JSON on SQLite.
JSONB = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

revision: str = "012_cognitive_ledger"
down_revision: str | None = "011_merge_calibration_tutor"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


TASK_TYPES = (
    "task_completion_probability",
    "behavior_pattern",
    "change_signal",
    "preference",
    "strategy_effect_readout",
    "memory_value_hint",
    "priority_hint",
)
STATUSES = ("active", "stale", "superseded", "revoked", "expired")
OUTPUT_MODES = ("abstained", "interval_only", "point_with_interval")
EVIDENCE_STAGES = ("S0", "S1", "S2", "S3", "S4")
RECOMPUTE_STATES = ("none", "requested", "running", "failed")
RESULT_KINDS = (
    "probability_prediction",
    "duration_prediction",
    "pattern_finding",
    "change_detection",
)
CALIBRATION_STATUSES = ("calibrated", "uncalibrated", "insufficient_data")


def _in_list(values: tuple[str, ...]) -> str:
    return ", ".join(repr(value) for value in values)


def upgrade() -> None:
    op.create_table(
        "inference_ledger",
        sa.Column("inference_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "is_inference",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column("task_type", sa.String(length=48), nullable=False),
        sa.Column("subject_type", sa.String(length=48), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=False),
        sa.Column("scope_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "scope_json", JSONB, nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column("output_mode", sa.String(length=24), nullable=False),
        sa.Column("evidence_stage", sa.String(length=4), nullable=False),
        sa.Column("abstain_reason", sa.String(length=32), nullable=True),
        sa.Column("result_kind", sa.String(length=32), nullable=True),
        sa.Column("value_json", JSONB, nullable=True),
        sa.Column(
            "calibration_status",
            sa.String(length=24),
            nullable=False,
            server_default="uncalibrated",
        ),
        sa.Column("calibration_method", sa.String(length=64), nullable=True),
        sa.Column("calibration_ece", sa.Float(), nullable=True),
        sa.Column("coverage_note", sa.Text(), nullable=True),
        sa.Column("method_note", sa.Text(), nullable=True),
        sa.Column("evidence_n", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "evidence_effective_n",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "evidence_min_required",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "evidence_sufficient",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("evidence_kind", sa.String(length=24), nullable=False),
        sa.Column("evidence_scope_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "evidence_event_ids",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
        sa.Column(
            "evidence_utterance_refs",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
        sa.Column("evidence_query", JSONB, nullable=True),
        sa.Column(
            "evidence_memory_refs",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
        sa.Column(
            "evidence_planning_refs",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
        sa.Column(
            "evidence_source_of_truth",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
        sa.Column("model_name", sa.String(length=64), nullable=False),
        sa.Column("model_version", sa.String(length=96), nullable=False),
        sa.Column("feature_version", sa.String(length=64), nullable=False),
        sa.Column("algorithm_version", sa.String(length=64), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="active",
        ),
        sa.Column("status_reason", sa.String(length=256), nullable=True),
        sa.Column("supersedes_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column(
            "recompute_state",
            sa.String(length=16),
            nullable=False,
            server_default="none",
        ),
        sa.Column("recompute_reason", sa.String(length=256), nullable=True),
        sa.Column("last_recomputed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "caveats", JSONB, nullable=False, server_default=sa.text("'[]'")
        ),
        sa.Column("inference_key", sa.String(length=64), nullable=False),
        sa.Column("series_key", sa.String(length=64), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_by", sa.String(length=64), nullable=True),
        sa.Column("delete_reason", sa.String(length=256), nullable=True),
        sa.Column(
            "schema_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("inference_key", name="uq_inference_ledger_inference_key"),
        sa.CheckConstraint(
            f"task_type IN ({_in_list(TASK_TYPES)})", name="ck_inference_ledger_task_type"
        ),
        sa.CheckConstraint(
            f"status IN ({_in_list(STATUSES)})", name="ck_inference_ledger_status"
        ),
        sa.CheckConstraint(
            f"output_mode IN ({_in_list(OUTPUT_MODES)})",
            name="ck_inference_ledger_output_mode",
        ),
        sa.CheckConstraint(
            f"evidence_stage IN ({_in_list(EVIDENCE_STAGES)})",
            name="ck_inference_ledger_evidence_stage",
        ),
        sa.CheckConstraint(
            f"recompute_state IN ({_in_list(RECOMPUTE_STATES)})",
            name="ck_inference_ledger_recompute_state",
        ),
        sa.CheckConstraint(
            f"result_kind IS NULL OR result_kind IN ({_in_list(RESULT_KINDS)})",
            name="ck_inference_ledger_result_kind",
        ),
        sa.CheckConstraint(
            f"calibration_status IN ({_in_list(CALIBRATION_STATUSES)})",
            name="ck_inference_ledger_calibration_status",
        ),
        sa.CheckConstraint(
            "(deleted_at IS NULL AND deleted_by IS NULL)"
            " OR (deleted_at IS NOT NULL AND deleted_by IS NOT NULL)",
            name="ck_inference_ledger_soft_delete_trace",
        ),
        sa.CheckConstraint(
            "(output_mode = 'abstained' AND abstain_reason IS NOT NULL)"
            " OR (output_mode <> 'abstained' AND abstain_reason IS NULL"
            " AND result_kind IS NOT NULL)",
            name="ck_inference_ledger_output_mode_consistency",
        ),
    )

    # 同序列至多一条 active 且未软删：partial unique index（SQLite/PG 通用）
    op.create_index(
        "uq_inference_ledger_series_active",
        "inference_ledger",
        ["series_key"],
        unique=True,
        postgresql_where=sa.text("status = 'active' AND deleted_at IS NULL"),
        sqlite_where=sa.text("status = 'active' AND deleted_at IS NULL"),
    )
    op.create_index(
        "ix_inference_ledger_user_task_status",
        "inference_ledger",
        ["user_id", "task_type", "status"],
    )
    op.create_index(
        "ix_inference_ledger_user_computed",
        "inference_ledger",
        ["user_id", "computed_at"],
    )
    op.create_index("ix_inference_ledger_series", "inference_ledger", ["series_key"])

    op.create_table(
        "inference_status_events",
        sa.Column("event_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("inference_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("from_status", sa.String(length=24), nullable=False),
        sa.Column("to_status", sa.String(length=24), nullable=False),
        sa.Column("reason", sa.String(length=256), nullable=True),
        sa.Column(
            "actor_type",
            sa.String(length=16),
            nullable=False,
            server_default="system",
        ),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            f"from_status IN ({_in_list(STATUSES)})",
            name="ck_inference_status_events_from_status",
        ),
        sa.CheckConstraint(
            f"to_status IN ({_in_list(STATUSES)})",
            name="ck_inference_status_events_to_status",
        ),
    )
    op.create_index(
        "ix_inference_status_events_inference",
        "inference_status_events",
        ["inference_id", "recorded_at"],
    )
    op.create_index(
        "ix_inference_status_events_user_recorded",
        "inference_status_events",
        ["user_id", "recorded_at"],
    )

    op.create_table(
        "inference_evidence_links",
        sa.Column("link_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("inference_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("event_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "active", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "inference_id", "event_id", name="uq_inference_evidence_links_pair"
        ),
    )
    op.create_index(
        "ix_inference_evidence_links_event",
        "inference_evidence_links",
        ["event_id", "active"],
    )
    op.create_index(
        "ix_inference_evidence_links_user", "inference_evidence_links", ["user_id"]
    )

    op.create_table(
        "cognitive_consumer_state",
        sa.Column("state_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("consumer_name", sa.String(length=48), nullable=False),
        sa.Column("cursor", sa.String(length=256), nullable=True),
        sa.Column("safe_lag_seconds", sa.Integer(), nullable=True),
        sa.Column(
            "processed_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "failed_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "dead_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "user_id",
            "consumer_name",
            name="uq_cognitive_consumer_state_user_name",
        ),
    )


def downgrade() -> None:
    op.drop_table("cognitive_consumer_state")
    op.drop_index("ix_inference_evidence_links_user", table_name="inference_evidence_links")
    op.drop_index("ix_inference_evidence_links_event", table_name="inference_evidence_links")
    op.drop_table("inference_evidence_links")
    op.drop_index(
        "ix_inference_status_events_user_recorded",
        table_name="inference_status_events",
    )
    op.drop_index(
        "ix_inference_status_events_inference",
        table_name="inference_status_events",
    )
    op.drop_table("inference_status_events")
    op.drop_index("ix_inference_ledger_series", table_name="inference_ledger")
    op.drop_index("ix_inference_ledger_user_computed", table_name="inference_ledger")
    op.drop_index(
        "ix_inference_ledger_user_task_status", table_name="inference_ledger"
    )
    op.drop_index("uq_inference_ledger_series_active", table_name="inference_ledger")
    op.drop_table("inference_ledger")
