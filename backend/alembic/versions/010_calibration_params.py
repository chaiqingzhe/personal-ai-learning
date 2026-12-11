"""标定结果契约（Wave 1）：calibration_params + questions.statistical_difficulty

Revision ID: 010_calibration_params
Revises: 009_shadow_predictions
Create Date: 2026-12-08

本 revision 只做「加法」：

* 新建 ``calibration_params``：外部标定产出的模型参数/指标台账，按
  ``object_type`` + ``object_id`` 定位对象，``is_valid`` / ``is_active``
  标记结果可用与当前生效版本；只追加，不改既有表数据。
* ``questions`` 新增可空列 ``statistical_difficulty``（默认 NULL）：供独立
  eval-worker 回写统计难度，与人工 ``difficulty`` 分离，升级不写任何存量行。

``params`` / ``metrics`` 沿用 001/004/005 的「jsonb on PG / JSON on SQLite」
表达式；布尔默认值用 ``sa.true()``（001/005 的约定，PG 出 ``true``、
SQLite 出 ``1``）。本迁移不含 UPDATE/DELETE，降级只需删新列与新表，
不改既有表结构与存量数据。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# Dialect-neutral JSON: jsonb on PostgreSQL, JSON on SQLite.
JSONB = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

revision: str = "010_calibration_params"
down_revision: str | None = "009_shadow_predictions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "calibration_params",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("object_type", sa.String(length=32), nullable=False),
        sa.Column("object_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("model_name", sa.String(length=32), nullable=False),
        sa.Column("model_version", sa.String(length=96), nullable=False),
        sa.Column("params", JSONB, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("sample_size", sa.Integer(), nullable=True),
        sa.Column("metrics", JSONB, nullable=False, server_default=sa.text("'{}'")),
        sa.Column(
            "is_valid",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_calibration_params_object",
        "calibration_params",
        ["object_type", "object_id"],
    )
    op.create_index(
        "ix_calibration_params_model",
        "calibration_params",
        ["model_name", "model_version"],
    )
    op.add_column(
        "questions",
        sa.Column("statistical_difficulty", sa.Float(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("questions", "statistical_difficulty")
    op.drop_index(
        "ix_calibration_params_model", table_name="calibration_params"
    )
    op.drop_index(
        "ix_calibration_params_object", table_name="calibration_params"
    )
    op.drop_table("calibration_params")
