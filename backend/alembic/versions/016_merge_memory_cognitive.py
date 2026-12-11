"""合并迁移：memory 5A-5D 与 cognitive 推断台账

Revision ID: 016_merge_memory_cognitive
Revises: 015_memory_subject_scope, 012_cognitive_ledger
Create Date: 2026-12-10

两条链在 ``011_merge_calibration_tutor`` 之后分叉：

* memory: 012_memory_assertion_core → 013 → 014 → 015_memory_subject_scope
* cognitive: 012_cognitive_ledger

本迁移只负责把两个 head 合并为一个，不产生 DDL；upgrade/downgrade 均为空。
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "016_merge_memory_cognitive"
down_revision: str | tuple[str, ...] | None = (
    "015_memory_subject_scope",
    "012_cognitive_ledger",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass


__all__ = ["down_revision", "downgrade", "revision", "upgrade"]
