"""memory 模块：检索层索引（阶段 3A）

Revision ID: 014_memory_retrieval_indexes
Revises: 013_legacy_fact_dedupe
Create Date: 2026-12-10

只做 PostgreSQL 增量，**SQLite 整支 no-op**（测试/本地 dev 由 ``create_all``
或关键词 ``LIKE`` 兜底，不依赖这些索引）：

1. ``memory_assertion.embedding_vec halfvec(1024)`` —— 与
   ``003_pgvector_embedding_vec`` 同口径的可空 V2 向量列；pgvector 缺失时只发
   ``NOTICE`` 并跳过，绝不阻断迁移。该列**不映射**进 ``models.py``，在
   ``alembic/env.py`` 的 ``PG_ONLY_COLUMNS`` 登记，避免 autogenerate 反复
   ``drop_column``。
2. ``ix_pg_memory_assertion_embedding_vec_hnsw`` —— HNSW（m=16,
   ef_construction=128），供 ``embedding_vec <=> :vec`` 的余弦排序使用。
3. ``ix_pg_memory_assertion_content_trgm`` / ``..._subject_key_trgm`` ——
   pg_trgm GIN，表达式用 ``lower(col)``，与 SQLAlchemy ``icontains`` 生成的
   ``lower(col) LIKE lower(:q)`` 逐字对齐。
4. ``ix_pg_memory_assertion_content_fts`` —— ``to_tsvector('simple',
   coalesce(content, ''))`` 表达式 GIN，与检索层 FTS 路由表达式一致。

所有索引使用 ``ix_pg_`` 前缀：``alembic/env.py`` 的 ``include_object`` 会跳过
它们，不会出现在 autogenerate 的 diff 里。

**限制（与 D2 裁决一致）**：``simple`` 分词器不切中文，纯 CJK 查询的 FTS
路由在代码里直接跳过，靠 ``content`` 的 trigram/``LIKE`` 召回；是否引入
``zhparser``/``pg_jieba`` 待真实语料实测后另议（不在本迁移）。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from alembic import op

logger = logging.getLogger("alembic.migrations")

revision: str = "014_memory_retrieval_indexes"
down_revision: str | None = "013_legacy_fact_dedupe"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "memory_assertion"
COLUMN_NAME = "embedding_vec"
HNSW_INDEX = "ix_pg_memory_assertion_embedding_vec_hnsw"
CONTENT_TRGM_INDEX = "ix_pg_memory_assertion_content_trgm"
SUBJECT_TRGM_INDEX = "ix_pg_memory_assertion_subject_key_trgm"
CONTENT_FTS_INDEX = "ix_pg_memory_assertion_content_fts"

#: pgvector 缺失时 RETURN（跳过列），列存在性检查在索引前重复一次。
COLUMN_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'halfvec') THEN
        RAISE NOTICE 'halfvec 类型不存在（pgvector 缺失），跳过 memory_assertion.embedding_vec';
        RETURN;
    END IF;
    EXECUTE 'ALTER TABLE memory_assertion ADD COLUMN IF NOT EXISTS embedding_vec halfvec(1024)';
    EXECUTE 'COMMENT ON COLUMN memory_assertion.embedding_vec IS ''V2 semantic search column: halfvec(1024) + HNSW. JSONB embedding stays the portable fallback.''';
END
$$"""

HNSW_SQL = f"""
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'halfvec') THEN
        RAISE NOTICE 'halfvec 类型不存在（pgvector 缺失），跳过 HNSW 索引';
        RETURN;
    END IF;
    EXECUTE 'CREATE INDEX IF NOT EXISTS {HNSW_INDEX} '
         || 'ON memory_assertion USING hnsw (embedding_vec halfvec_cosine_ops) '
         || 'WITH (m = 16, ef_construction = 128)';
END
$$"""

#: pg_trgm 未安装时只 NOTICE；trigram/LIKE 仍能工作，只是退化为顺序扫描。
TRGM_SQL = f"""
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
        RAISE NOTICE 'pg_trgm 未安装，跳过 memory_assertion trigram 索引';
        RETURN;
    END IF;
    EXECUTE 'CREATE INDEX IF NOT EXISTS {CONTENT_TRGM_INDEX} '
         || 'ON memory_assertion USING gin (lower(content) gin_trgm_ops)';
    EXECUTE 'CREATE INDEX IF NOT EXISTS {SUBJECT_TRGM_INDEX} '
         || 'ON memory_assertion USING gin (lower(subject_key) gin_trgm_ops)';
END
$$"""

#: 表达式必须与检索层 FTS 路由逐字一致，否则规划器不会命中该索引。
FTS_SQL = f"""
CREATE INDEX IF NOT EXISTS {CONTENT_FTS_INDEX}
    ON memory_assertion
    USING gin (to_tsvector('simple', coalesce(content, '')))
"""

DROP_INDEXES_SQL = (
    f"DROP INDEX IF EXISTS {CONTENT_FTS_INDEX}",
    f"DROP INDEX IF EXISTS {SUBJECT_TRGM_INDEX}",
    f"DROP INDEX IF EXISTS {CONTENT_TRGM_INDEX}",
    f"DROP INDEX IF EXISTS {HNSW_INDEX}",
)
DROP_COLUMN_SQL = f"ALTER TABLE {TABLE} DROP COLUMN IF EXISTS {COLUMN_NAME}"


def _is_postgresql() -> bool:
    """真实 PG 方言（在线与 ``--sql`` 离线 bind 都带 dialect）；SQLite 返回 False。"""

    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgresql():
        logger.debug("跳过 014_memory_retrieval_indexes：当前方言非 PostgreSQL")
        return
    for statement in (COLUMN_SQL, HNSW_SQL, TRGM_SQL, FTS_SQL):
        op.execute(statement)
    logger.info(
        "已创建 memory_assertion.embedding_vec（halfvec(1024)）与检索索引"
    )


def downgrade() -> None:
    if not _is_postgresql():
        logger.debug("跳过 014_memory_retrieval_indexes 回滚：当前方言非 PostgreSQL")
        return
    # 索引依赖列，先删索引；扩展是数据库级共享资产，不回滚。
    for statement in DROP_INDEXES_SQL:
        op.execute(statement)
    op.execute(DROP_COLUMN_SQL)
    logger.info("已回滚 014_memory_retrieval_indexes：索引与向量列已删除")


__all__ = [
    "COLUMN_NAME",
    "CONTENT_FTS_INDEX",
    "CONTENT_TRGM_INDEX",
    "HNSW_INDEX",
    "SUBJECT_TRGM_INDEX",
    "down_revision",
    "downgrade",
    "revision",
    "upgrade",
]
