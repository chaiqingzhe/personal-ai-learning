"""memory 模块：旧表 user_memory_facts 幂等哈希 + 空证据 DDL 兜底

Revision ID: 013_legacy_fact_dedupe
Revises: 012_memory_assertion_core
Create Date: 2026-12-10

本迁移只 ALTER 旧表 ``user_memory_facts``，不碰 012 的 11 张 ``memory_*`` 表：

1. 新增 ``content_hash`` / ``evidence_hash``（``sha256``，先给空串默认值以便
   SQLite 的 ``ADD COLUMN NOT NULL`` 与 PG 的存量行都能成立）；
2. 对历史行回填两列（Python 侧确定性哈希，与 service 同口径）；``# data_scope: global``
   （哈希是对全表历史行的确定性重算，不按 space 过滤，也不改变任何业务字段）；
3. 去掉临时默认值；
4. 按方言建空证据 CHECK（PG ``jsonb_array_length(...) > 0``；SQLite
   ``source_event_ids <> '[]'``，SQLite 走 ``batch_alter_table`` 重建）；
5. 建部分唯一索引 ``uq_user_memory_facts_active_dedupe``（仅 ``status='active'``
   占槽；归档行不占槽，归档后可重建）。

downgrade 逆序删索引、CHECK 与两列（SQLite 同样走 batch 重建）。
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "013_legacy_fact_dedupe"
down_revision: str | None = "012_memory_assertion_core"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONB = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
TABLE = "user_memory_facts"
DEDUPE_INDEX = "uq_user_memory_facts_active_dedupe"
#: 裸后缀：Alembic/模型共用 ``ck_%(table_name)s_%(constraint_name)s`` 命名约定，
#: 传全名会被二次加前缀。两方言各一个名字，与 ``models.UserMemoryFact`` 声明一致。
EMPTY_EVIDENCE_CHECK_SQLITE = "source_event_ids_nonempty"
EMPTY_EVIDENCE_CHECK_PG = "source_event_ids_nonempty_pg"
ACTIVE_PREDICATE = "status = 'active'"


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _normalize_content(content: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", content).split())


def _content_hash(content: str) -> str:
    return hashlib.sha256(_normalize_content(content).encode("utf-8")).hexdigest()


def _evidence_hash(event_ids: Sequence[object]) -> str:
    material = "\x00".join(sorted(str(item) for item in event_ids))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _backfill_hashes() -> None:
    """对历史行重算两列（迁移内置哈希，避免 import 业务实现随代码漂移）。

    离线（``alembic upgrade --sql``）模式只有记 SQL 的 MockConnection、没有可读
    数据，与 ``009_tutor_turn_index_unique`` 同约定跳过；因此 PG 若走 ``--sql``
    部署，必须在升级后另跑一次在线回填，否则历史行哈希为空、唯一索引语义不成立。
    """

    if op.get_context().as_sql:
        return
    bind = op.get_bind()
    table = sa.table(
        TABLE,
        sa.column("id", sa.Uuid()),
        sa.column("content", sa.Text()),
        sa.column("source_event_ids", JSONB),
        sa.column("content_hash", sa.String(length=64)),
        sa.column("evidence_hash", sa.String(length=64)),
    )
    rows = bind.execute(
        sa.select(table.c.id, table.c.content, table.c.source_event_ids)
    ).all()
    for row in rows:
        event_ids = row.source_event_ids or []
        if isinstance(event_ids, str):  # SQLite 反射兜底：JSON 文本
            event_ids = json.loads(event_ids)
        bind.execute(
            sa.update(table)
            .where(table.c.id == row.id)
            .values(
                content_hash=_content_hash(row.content or ""),
                evidence_hash=_evidence_hash(event_ids),
            )
        )


def _duplicate_slots() -> list[tuple[str, str, int]]:
    """升级前已存在的 ``(user_id, fact_type)`` 重复槽位（同内容 + 同证据）。

    离线（``--sql``）模式无数据可查，返回空；重复数据由在线路径拦截。历史重复行
    若存在，唯一索引会以晦涩的 IntegrityError 失败，这里先给出可执行的提示。
    """

    if op.get_context().as_sql:
        return []
    rows = op.get_bind().exec_driver_sql(
        f"SELECT user_id, fact_type, COUNT(*) AS n FROM {TABLE}"
        " WHERE status = 'active'"
        " GROUP BY user_id, fact_type, content_hash, evidence_hash"
        " HAVING COUNT(*) > 1"
        f" ORDER BY user_id, fact_type LIMIT 10"
    ).fetchall()
    return [(str(row[0]), str(row[1]), int(row[2])) for row in rows]


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column(
            "content_hash",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("''"),
        ),
    )
    op.add_column(
        TABLE,
        sa.Column(
            "evidence_hash",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("''"),
        ),
    )
    _backfill_hashes()

    duplicates = _duplicate_slots()
    if duplicates:
        preview = "; ".join(
            f"user={user_id} fact_type={fact_type} 有 {count} 条"
            for user_id, fact_type, count in duplicates
        )
        raise RuntimeError(
            "user_memory_facts 已有重复的 (user_id, fact_type, 内容, 证据) active 行，"
            "无法建立唯一去重索引。请先人工归档或删除重复行再重试："
            f"{preview}。"
        )

    if _is_postgresql():
        op.alter_column(TABLE, "content_hash", server_default=None)
        op.alter_column(TABLE, "evidence_hash", server_default=None)
        op.create_check_constraint(
            EMPTY_EVIDENCE_CHECK_PG,
            TABLE,
            "jsonb_array_length(source_event_ids) > 0",
        )
    else:
        # SQLite 无 ALTER COLUMN / ADD CONSTRAINT：一次 batch 重建里同时收尾。
        with op.batch_alter_table(TABLE, recreate="always") as batch:
            batch.alter_column("content_hash", server_default=None)
            batch.alter_column("evidence_hash", server_default=None)
            batch.create_check_constraint(
                EMPTY_EVIDENCE_CHECK_SQLITE, "source_event_ids <> '[]'"
            )

    op.create_index(
        DEDUPE_INDEX,
        TABLE,
        ["user_id", "fact_type", "content_hash", "evidence_hash"],
        unique=True,
        postgresql_where=sa.text(ACTIVE_PREDICATE),
        sqlite_where=sa.text(ACTIVE_PREDICATE),
    )


def downgrade() -> None:
    op.drop_index(DEDUPE_INDEX, table_name=TABLE)
    if _is_postgresql():
        op.drop_constraint(EMPTY_EVIDENCE_CHECK_PG, TABLE, type_="check")
        op.drop_column(TABLE, "content_hash")
        op.drop_column(TABLE, "evidence_hash")
    else:
        with op.batch_alter_table(TABLE, recreate="always") as batch:
            batch.drop_constraint(EMPTY_EVIDENCE_CHECK_SQLITE, type_="check")
            batch.drop_column("content_hash")
            batch.drop_column("evidence_hash")


__all__ = [
    "down_revision",
    "downgrade",
    "revision",
    "upgrade",
]
