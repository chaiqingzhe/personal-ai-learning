"""tutor sessions: attach a session to a knowledge node

B3 验收 1「节点能开始」：从课程节点点进导师时，会话不再只靠一段
``selection_reason`` 文案关联，而是真的写一个 ``node_id``（在 ``knowledge_nodes``
里可见、可校验），后续才能把这次学习与节点的掌握度串起来。

Revision ID: 013_tutor_session_node
Revises: 012_curriculum_node_map
Create Date: 2026-12-11
"""

from __future__ import annotations

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "013_tutor_session_node"
down_revision: str | None = "012_curriculum_node_map"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tutor_sessions",
        sa.Column("node_id", sa.Uuid(as_uuid=True), nullable=True),
    )
    op.create_index(
        "ix_tutor_sessions_node",
        "tutor_sessions",
        ["node_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_tutor_sessions_node", table_name="tutor_sessions")
    with op.batch_alter_table("tutor_sessions") as batch:
        batch.drop_column("node_id")