"""tutor_sessions.selection_reason / selection_material — 会话自证「为什么是这题、材料在哪」

Revision ID: 011_tutor_session_selection
Revises: 010_tutor_retest_pending
Create Date: 2026-12-11

背景（B3 验收 3）：任务单要求导师会话「显示选题原因和材料定位」。旧实现
``SessionCreateRequest`` 只有 ``question_id``，前端无从展示这两项，用户看到的是
「凭空开始的一道题」。

本迁移给 ``tutor_sessions`` 加两列：

- ``selection_reason``：为什么选这道题（来自课程节点 / 薄弱点 / 用户自选等），
  自由文本，可空（历史会话与自由提问没有）；
- ``selection_material``：材料定位（JSON：``title`` / ``locator`` / ``resource_id``
  / ``href``），可空。

两列都可空，存量会话不受影响；SQLite 走原生 ADD COLUMN，不需要 batch 重建。

``JSONB`` 在 SQLite 上渲染成 ``JSON``（``kernel.db.base`` 已在用同一写法，见
``tutor/models.py`` 的 ``rubric`` 列）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# 与 ``app.kernel.db.types.JSONB`` 保持一致：SQLite 存 JSON 文本，PostgreSQL 用原生 JSONB。
_JSONB = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

revision: str = "011_tutor_session_selection"
down_revision: str | None = "010_tutor_retest_pending"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tutor_sessions",
        sa.Column("selection_reason", sa.Text(), nullable=True),
    )
    op.add_column(
        "tutor_sessions",
        sa.Column("selection_material", _JSONB, nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("tutor_sessions") as batch:
        batch.drop_column("selection_material")
        batch.drop_column("selection_reason")