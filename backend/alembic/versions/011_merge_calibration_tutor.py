"""合并 calibration 与 tutor 两条迁移分支

Revision ID: 011_merge_calibration_tutor
Revises: 009_tutor_turn_index_unique, 010_calibration_params
Create Date: 2026-12-09

合并 origin/main 后出现两个 head：

* ``009_tutor_turn_index_unique``：``007_embedding_provenance`` ->
  ``008_tutor_turn_degraded`` -> ``009_tutor_turn_index_unique``
* ``010_calibration_params``：``007_embedding_provenance`` ->
  ``008_knowledge_scope_mapping`` -> ``009_shadow_predictions`` ->
  ``010_calibration_params``

两条分支互不依赖，且各自只做加法（新表/新列/新索引）。本 merge revision
不执行任何 DDL，只把两条线收束到单一 head。
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "011_merge_calibration_tutor"
down_revision: tuple[str, str] | None = (
    "009_tutor_turn_index_unique",
    "010_calibration_params",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
