"""knowledge_chunks(space_id, content) 覆盖索引：让关键词召回不再读整行

Revision ID: 020_knowledge_chunk_content_index
Revises: 019_question_tags
Create Date: 2026-12-13

背景：keyword 路原来 ``SELECT * ... WHERE space_id=? AND (content LIKE … OR
title LIKE …)``，SQLite 必须取整行才能返回结果；而 ``knowledge_chunks`` 每行带
~22KB 的 embedding JSON，79,247 行的开发库单次检索要 20–34s。

改为两段式召回（先 ``SELECT id`` 走覆盖索引，再按 id 取行）后，SQLite 走
index-only scan：实测 ``(space_id, content)`` 索引下 8 个中文词项的 LIKE 是
0.10s（未建索引 29s）。

本迁移只在 SQLite 上建索引；PostgreSQL 的 btree 无法服务 leading-wildcard
LIKE，生产路径应使用 pgvector 做语义召回、再视情况开 ``pg_trgm``（GIN
``content gin_trgm_ops``）做关键词召回，故 PG 上不建这个用不上的大索引。

降级只删本迁移新增的索引。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "020_knowledge_chunk_content_index"
down_revision: str | Sequence[str] | None = "019_question_tags"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "ix_knowledge_chunks_space_content"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        # 见模块 docstring：PG 上 btree 对 LIKE '%x%' 无效，不建无用索引。
        return
    op.execute(
        f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
        "ON knowledge_chunks (space_id, content)"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    op.execute(f"DROP INDEX IF EXISTS {INDEX_NAME}")
