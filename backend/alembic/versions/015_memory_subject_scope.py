"""memory 模块：学科分层的基础列与索引（阶段 5A）

Revision ID: 015_memory_subject_scope
Revises: 014_memory_retrieval_indexes
Create Date: 2026-12-10

只做两件事：

1. ``memory_assertion.academic_subject varchar(64)`` —— 归一化学科标签；
   ``NULL`` 表示账号级未分学科（旧行不回填、不猜测）。
2. 三个普通索引：按学科过滤断言、按 ``subject_type/subject_id`` 精确过滤、
   按账号 + scope 读取摘要。

不修改 I3 部分唯一索引 ``uq_memory_assertion_active_slot``；不新增学科维表；
不引入 PG-only 类型。SQLite 与 PostgreSQL 均使用 ``op.*``，保证 upgrade/
downgrade 双向可逆。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "015_memory_subject_scope"
down_revision: str | None = "014_memory_retrieval_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SUBJECT_INDEX = "ix_memory_assertion_user_academic_subject"
SUBJECT_TYPE_INDEX = "ix_memory_assertion_user_subject_type_id"
SUMMARY_SCOPE_INDEX = "ix_memory_summary_user_scope"


def upgrade() -> None:
    op.add_column(
        "memory_assertion",
        sa.Column("academic_subject", sa.String(length=64), nullable=True),
    )
    op.create_index(
        SUBJECT_INDEX,
        "memory_assertion",
        ["user_id", "academic_subject", "status", "valid_to"],
        postgresql_where=sa.text("academic_subject IS NOT NULL"),
        sqlite_where=sa.text("academic_subject IS NOT NULL"),
    )
    op.create_index(
        SUBJECT_TYPE_INDEX,
        "memory_assertion",
        ["user_id", "subject_type", "subject_id"],
        postgresql_where=sa.text("subject_id IS NOT NULL"),
        sqlite_where=sa.text("subject_id IS NOT NULL"),
    )
    op.create_index(
        SUMMARY_SCOPE_INDEX,
        "memory_summary",
        ["user_id", "scope_type", "scope_key", "tier", "status"],
    )


def downgrade() -> None:
    op.drop_index(SUMMARY_SCOPE_INDEX, table_name="memory_summary")
    op.drop_index(SUBJECT_TYPE_INDEX, table_name="memory_assertion")
    op.drop_index(SUBJECT_INDEX, table_name="memory_assertion")
    with op.batch_alter_table("memory_assertion") as batch:
        batch.drop_column("academic_subject")


__all__ = [
    "SUMMARY_SCOPE_INDEX",
    "SUBJECT_INDEX",
    "SUBJECT_TYPE_INDEX",
    "down_revision",
    "downgrade",
    "revision",
    "upgrade",
]
