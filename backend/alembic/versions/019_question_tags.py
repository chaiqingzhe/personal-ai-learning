"""题目标签列：年级 / 学期 / 版本 / 领域 / 章节 / 单元 / 学科大类 / 能力层级

Revision ID: 019_question_tags
Revises: 018_question_assets
Create Date: 2026-12-12

背景：题库现有 ``stage_tag`` / ``subject`` / ``knowledge_point_ids`` 三个可查询
标签，但「年级」「章节」「教材版本」「能力要求」只存在于 ``source_ref`` 的 JSON
里，无法直接按列过滤，导致「按年级+学科+知识点+能力配卷」只能全表扫 JSON。

本迁移只做「加法」：给 ``questions`` 增加 8 个可空列 + 2 个组合索引，不回填、
不改写任何存量行；回填由 ``scripts/backfill_question_tags.py`` 幂等完成，且回填
规则集中在 ``app/modules/questions/tagging.py``（导入新题时同一套规则自动跑）。

列语义：
* ``grade``         规范化年级：一年级…九年级 / 高一…高三 / 大学 / 未分年级；
* ``semester``      上册 / 下册 / 全一册（部分题库缺失，允许 NULL）；
* ``edition``       教材版本（人教版/部编版/外研版…，部分题库缺失）；
* ``domain``        课标领域（数与代数/图形与几何/…；中学理科按章节给）；
* ``chapter``       章名（如「第三章 一元一次方程」）；
* ``unit``          单元名（英语 Unit 3 / 教材单元）；
* ``subject_family`` 学科大类（math / medicine / law / …），把 300 多个大学科目
                     原始标签归并到 ~30 个大类，供「同学科大过滤」；
* ``ability_level`` Bloom 能力层级：识记 / 理解 / 应用 / 分析 / 评价 / 创造；
                     明细链接写 ``question_capability_links``。

索引：
* ``ix_questions_grade_subject``：按年级+学科过滤（配卷主路径）；
* ``ix_questions_ability``：按能力层级过滤。

降级只删本迁移新增的列与索引，不触碰既有数据。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "019_question_tags"
down_revision: str | None = "018_question_assets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: (column, type) pairs; all nullable so existing rows stay valid.
_NEW_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("grade", sa.String(length=24)),
    ("semester", sa.String(length=16)),
    ("edition", sa.String(length=32)),
    ("domain", sa.String(length=64)),
    ("chapter", sa.String(length=128)),
    ("unit", sa.String(length=128)),
    ("subject_family", sa.String(length=32)),
    ("ability_level", sa.String(length=16)),
)


def upgrade() -> None:
    for name, column_type in _NEW_COLUMNS:
        op.add_column("questions", sa.Column(name, column_type, nullable=True))
    op.create_index(
        "ix_questions_grade_subject", "questions", ["grade", "subject"]
    )
    op.create_index("ix_questions_ability", "questions", ["ability_level"])


def downgrade() -> None:
    op.drop_index("ix_questions_ability", table_name="questions")
    op.drop_index("ix_questions_grade_subject", table_name="questions")
    for name, _column_type in reversed(_NEW_COLUMNS):
        op.drop_column("questions", name)