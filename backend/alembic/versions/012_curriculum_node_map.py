"""curriculum topics: persist the code -> knowledge node id map

B3 验收 1「同一门课程，两个账号按先修状态从不同位置开始」需要把大纲里的
``code`` 对齐到知识图谱的 ``knowledge_nodes.id``。``materialize()`` 本来就算出
了这份映射并只用于建边，这里把它整份存进 ``curriculum_topics.node_map``。

Revision ID: 012_curriculum_node_map
Revises: 011_tutor_session_selection
Create Date: 2026-12-11
"""

from __future__ import annotations

from typing import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "012_curriculum_node_map"
down_revision: str | None = "011_tutor_session_selection"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

_JSONB = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column(
        "curriculum_topics",
        sa.Column("node_map", _JSONB, nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("curriculum_topics") as batch:
        batch.drop_column("node_map")