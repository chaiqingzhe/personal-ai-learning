"""知识节点归属维度 + 节点↔题目映射 + 切块溯源（A2）

Revision ID: 008_knowledge_scope_mapping
Revises: 007_embedding_provenance
Create Date: 2026-12-08

三件事，均为**新增/加宽**，旧数据默认继续按公共概念工作：

1. ``knowledge_nodes`` 增加 ``scope`` / ``space_id`` / ``topic_id``。
   旧行回填为 ``scope='public'``、``space_id``/``topic_id`` 为 NULL（与迁移前
   "全局可见的公共概念"完全一致）。旧的唯一约束
   ``uq_knowledge_nodes_stage_code_version`` 换成两个部分唯一索引：
   * ``uq_knowledge_nodes_public_identity``：``(stage_tag, code, graph_version)``
     仅限 ``scope='public'``，公共导入保持幂等；
   * ``uq_knowledge_nodes_course_identity``：``(space_id, topic_id, code)``
     仅限 ``scope='course'``，同 code 的不同课程互不覆盖。
2. 新建 ``knowledge_node_questions``：只存题目 UUID + 定位/审核状态，
   不复制题干，也不持有 questions 表的外键。唯一键 ``(node_id, question_id)``
   使重复写入幂等。
3. ``knowledge_chunks`` 增加 ``source_version`` 与 ``locator_precision``。
   ``source_version`` 口径为 ``f"{parse_generation}:{index_version}"``：
   parse_generation 是同一 sha256 的解析代数，index_version 是该文档切块
   索引代数；写入时固化，后续 embedding 重排不会改写它。扫描件占位文本
   由切块层直接跳过（本迁移不回填历史正文）。

SQLite 不支持普通 ``DROP CONSTRAINT``，因此两条表结构变更都走
``batch_alter_table``，upgrade/downgrade 双向可跑。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "008_knowledge_scope_mapping"
down_revision: str | None = "007_embedding_provenance"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ------------------------------------------------------------ knowledge_nodes
    with op.batch_alter_table("knowledge_nodes") as batch:
        batch.add_column(
            sa.Column(
                "scope",
                sa.String(length=16),
                nullable=False,
                server_default="public",
            )
        )
        batch.add_column(sa.Column("space_id", sa.Uuid(as_uuid=True), nullable=True))
        batch.add_column(sa.Column("topic_id", sa.Uuid(as_uuid=True), nullable=True))
        batch.drop_constraint(
            "uq_knowledge_nodes_stage_code_version", type_="unique"
        )
        batch.create_check_constraint(
            "ck_knowledge_nodes_scope_valid", "scope IN ('public', 'course')"
        )

    op.create_index(
        "uq_knowledge_nodes_public_identity",
        "knowledge_nodes",
        ["stage_tag", "code", "graph_version"],
        unique=True,
        sqlite_where=sa.text("scope = 'public'"),
        postgresql_where=sa.text("scope = 'public'"),
    )
    op.create_index(
        "uq_knowledge_nodes_course_identity",
        "knowledge_nodes",
        ["space_id", "topic_id", "code"],
        unique=True,
        sqlite_where=sa.text("scope = 'course'"),
        postgresql_where=sa.text("scope = 'course'"),
    )
    op.create_index(
        "ix_knowledge_nodes_scope_space", "knowledge_nodes", ["scope", "space_id"]
    )
    op.create_index("ix_knowledge_nodes_topic", "knowledge_nodes", ["topic_id"])

    # --------------------------------------------------- knowledge_node_questions
    op.create_table(
        "knowledge_node_questions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "node_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("knowledge_nodes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("question_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("space_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("source_ref", sa.String(length=200), nullable=True),
        sa.Column("locator", sa.String(length=512), nullable=True),
        sa.Column(
            "review_status",
            sa.String(length=16),
            nullable=False,
            server_default="pending",
        ),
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
        sa.UniqueConstraint(
            "node_id",
            "question_id",
            name="uq_knowledge_node_questions_pair",
        ),
        sa.CheckConstraint(
            "review_status IN ('pending', 'approved', 'rejected')",
            name="ck_knowledge_node_questions_review_status_valid",
        ),
    )
    op.create_index(
        "ix_knowledge_node_questions_question",
        "knowledge_node_questions",
        ["question_id"],
    )
    op.create_index(
        "ix_knowledge_node_questions_space_node",
        "knowledge_node_questions",
        ["space_id", "node_id"],
    )

    # ----------------------------------------------------------- knowledge_chunks
    with op.batch_alter_table("knowledge_chunks") as batch:
        batch.add_column(sa.Column("source_version", sa.String(length=64), nullable=True))
        batch.add_column(
            sa.Column(
                "locator_precision",
                sa.String(length=16),
                nullable=False,
                server_default="page",
            )
        )

    # Backfill the frozen provenance for existing chunks. ``||`` works on both
    # SQLite and PostgreSQL once both integers are cast to text.
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            "UPDATE knowledge_chunks "
            "SET source_version = parse_generation::text || ':' || index_version::text"
        )
    else:
        op.execute(
            "UPDATE knowledge_chunks "
            "SET source_version = CAST(parse_generation AS TEXT) || ':' "
            "|| CAST(index_version AS TEXT)"
        )


def downgrade() -> None:
    with op.batch_alter_table("knowledge_chunks") as batch:
        batch.drop_column("locator_precision")
        batch.drop_column("source_version")

    op.drop_index(
        "ix_knowledge_node_questions_space_node",
        table_name="knowledge_node_questions",
    )
    op.drop_index(
        "ix_knowledge_node_questions_question",
        table_name="knowledge_node_questions",
    )
    op.drop_table("knowledge_node_questions")

    op.drop_index("ix_knowledge_nodes_topic", table_name="knowledge_nodes")
    op.drop_index("ix_knowledge_nodes_scope_space", table_name="knowledge_nodes")
    op.drop_index("uq_knowledge_nodes_course_identity", table_name="knowledge_nodes")
    op.drop_index("uq_knowledge_nodes_public_identity", table_name="knowledge_nodes")

    with op.batch_alter_table("knowledge_nodes") as batch:
        batch.drop_constraint("ck_knowledge_nodes_scope_valid", type_="check")
        batch.drop_column("topic_id")
        batch.drop_column("space_id")
        batch.drop_column("scope")
        batch.create_unique_constraint(
            "uq_knowledge_nodes_stage_code_version",
            ["stage_tag", "code", "graph_version"],
        )
