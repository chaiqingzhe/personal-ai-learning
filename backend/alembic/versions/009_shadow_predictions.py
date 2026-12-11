"""影子预测台账（A5：pyBKT 影子运行）

Revision ID: 009_shadow_predictions
Revises: 008_knowledge_scope_mapping
Create Date: 2026-12-08

新增 ``shadow_predictions``：只追加的预测记录（模型/版本/预测时间/概率 +
同刻规则基线），结果只回填本表 ``outcome_*`` 列。表本身不持有任何其它模块
外键，也不写 ``user_knowledge_states`` / ``tasks.due_at``，因此迁移不触碰
既有数据，回滚只需删表。

``space_id`` 是租户过滤键（本表所有查询按它隔离）；本迁移不含 UPDATE/DELETE。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "009_shadow_predictions"
down_revision: str | None = "008_knowledge_scope_mapping"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "shadow_predictions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("space_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("knowledge_point_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("question_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("model_name", sa.String(length=32), nullable=False),
        sa.Column("model_version", sa.String(length=96), nullable=False),
        sa.Column("feature_version", sa.String(length=48), nullable=False),
        sa.Column("engine", sa.String(length=24), nullable=False),
        sa.Column(
            "predicted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("predicted_prob", sa.Float(), nullable=False),
        sa.Column("baseline_name", sa.String(length=32), nullable=False),
        sa.Column("baseline_prob", sa.Float(), nullable=False),
        sa.Column("user_seq_index", sa.Integer(), nullable=True),
        sa.Column("item_count", sa.Integer(), nullable=True),
        sa.Column("outcome_attempt_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("outcome_evidence_type", sa.String(length=2), nullable=True),
        sa.Column("outcome_correct", sa.Boolean(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("experiment_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "predicted_prob >= 0 AND predicted_prob <= 1",
            name="ck_shadow_predictions_predicted_prob_range",
        ),
        sa.CheckConstraint(
            "baseline_prob >= 0 AND baseline_prob <= 1",
            name="ck_shadow_predictions_baseline_prob_range",
        ),
    )
    op.create_index(
        "ix_shadow_predictions_space_id",
        "shadow_predictions",
        ["space_id"],
    )
    op.create_index(
        "ix_shadow_predictions_space_model_predicted",
        "shadow_predictions",
        ["space_id", "model_version", "predicted_at"],
    )
    op.create_index(
        "ix_shadow_predictions_user_kp_predicted",
        "shadow_predictions",
        ["user_id", "knowledge_point_id", "predicted_at"],
    )
    op.create_index(
        "ix_shadow_predictions_outcome",
        "shadow_predictions",
        ["outcome_attempt_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_shadow_predictions_outcome", table_name="shadow_predictions"
    )
    op.drop_index(
        "ix_shadow_predictions_user_kp_predicted", table_name="shadow_predictions"
    )
    op.drop_index(
        "ix_shadow_predictions_space_model_predicted", table_name="shadow_predictions"
    )
    op.drop_index(
        "ix_shadow_predictions_space_id", table_name="shadow_predictions"
    )
    op.drop_table("shadow_predictions")
