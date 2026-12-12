"""题目 ↔ 图片资源绑定：新建 ``question_assets``

Revision ID: 018_question_assets
Revises: 017_merge_ab_heads
Create Date: 2026-12-12

只做「加法」：一张新表 ``question_assets``，不触碰 ``questions`` 的列与存量行。

* 一行 = 一张图片资源在某一题上的一次使用（同图可被多题复用）；
* ``question_id`` 外键指向 ``questions.id``，``ON DELETE CASCADE`` —— 题目删除
  时其图片绑定随之删除，不留悬空行；
* ``status``：``bound``（文件已落盘）/ ``missing``（需配图占位）/
  ``pending_review``（待复核）；
* ``storage_relpath`` 存相对 ``backend/data/question_assets/`` 的路径，缺图行为
  NULL；
* 索引：``question_id``（按题取图）、``sha256``（按哈希去重）、``status``
  （缺图统计）。

降级只删本表与其索引，不回写任何既有表。迁移不含 UPDATE/DELETE。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# Dialect-neutral JSON: jsonb on PostgreSQL, JSON on SQLite.
JSONB = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

revision: str = "018_question_assets"
down_revision: str | None = "017_merge_ab_heads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "question_assets",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "question_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey(
                "questions.id",
                ondelete="CASCADE",
                name="fk_question_assets_question_id_questions",
            ),
            nullable=False,
        ),
        sa.Column("asset_kind", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=True),
        sa.Column("storage_relpath", sa.String(length=1024), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("mime", sa.String(length=64), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("page_index", sa.Integer(), nullable=True),
        sa.Column("bbox", JSONB, nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("source_ref", JSONB, nullable=True),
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
    )
    op.create_index(
        "ix_question_assets_question", "question_assets", ["question_id"]
    )
    op.create_index("ix_question_assets_sha256", "question_assets", ["sha256"])
    op.create_index("ix_question_assets_status", "question_assets", ["status"])


def downgrade() -> None:
    op.drop_index("ix_question_assets_status", table_name="question_assets")
    op.drop_index("ix_question_assets_sha256", table_name="question_assets")
    op.drop_index("ix_question_assets_question", table_name="question_assets")
    op.drop_table("question_assets")
