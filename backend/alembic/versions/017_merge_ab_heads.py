"""AB 合线：把 A 线迁移链与 B 线迁移链收束为单一 head

Revision ID: 017_merge_ab_heads
Revises: 016_merge_memory_cognitive, 013_tutor_session_node
Create Date: 2026-12-11

合并 A、B 两线代码时，两侧的迁移链各自有独立 head：

* A 线：``007_embedding_provenance`` -> ``008_knowledge_scope_mapping`` ->
  ``009_shadow_predictions`` -> ``010_calibration_params`` ->
  ``011_merge_calibration_tutor``（已收束 ``009_tutor_turn_index_unique``）
  -> ``012_memory_assertion_core`` / ``012_cognitive_ledger`` ->
  ... -> ``016_merge_memory_cognitive``（head A）
* B 线：``008_tutor_turn_degraded`` -> ``009_tutor_turn_index_unique`` ->
  ``010_tutor_retest_pending`` -> ``011_tutor_session_selection`` ->
  ``012_curriculum_node_map`` -> ``013_tutor_session_node``（head B）

两条链互不依赖，且各自只做加法（新表 / 新列 / 新索引）。本 revision 不执行
任何 DDL，只把两个 head 合并成一个，避免 ``alembic upgrade head`` 因多 head
报错。

注意：``downgrade`` 为空操作 —— 单独回退 merge revision 只是把两条链重新拆成
两个 head，不会删除任何对象；真正回退请分别 downgrade 各分支的最后一个业务
revision。
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "017_merge_ab_heads"
down_revision: str | tuple[str, ...] | None = (
    "016_merge_memory_cognitive",
    "013_tutor_session_node",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass


__all__ = ["down_revision", "downgrade", "revision", "upgrade"]