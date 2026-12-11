"""pgvector backfill：纯函数单测 + PG-only 真列集成测试。

没有 ``PG_TEST_URL`` 时只跑纯函数（CI 的 ``pg-smoke`` 会设置该变量并
``alembic upgrade head``，因此 ``embedding_vec`` 列与 HNSW 索引真实存在）。
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from scripts.backfill_embedding_vec import (
    DIMENSIONS,
    backfill,
    check_schema,
    normalize_embedding,
    summarize_provenance,
    vector_literal,
)

PG_TEST_URL = os.environ.get("PG_TEST_URL", "").strip()


def test_vector_literal_is_pgvector_text_format() -> None:
    assert vector_literal([0.5, -1.25, 3]) == "[0.5,-1.25,3]"


def test_normalize_embedding_accepts_list_and_json_string() -> None:
    assert normalize_embedding([1, 2.5]) == [1.0, 2.5]
    assert normalize_embedding("[1, 2.5]") == [1.0, 2.5]
    assert normalize_embedding(None) is None
    assert normalize_embedding("not-json") is None
    assert normalize_embedding({"a": 1}) is None
    assert normalize_embedding(["x"]) is None


def test_backfill_refuses_sqlite(tmp_path: Any) -> None:
    from scripts.backfill_embedding_vec import main

    assert main(["--database-url", f"sqlite+aiosqlite:///{tmp_path}/x.db"]) == 2


def test_embedding_dimension_matches_config_default() -> None:
    """维度口径：脚本的 halfvec(1024) 必须与 llm.embedding.dim 一致。"""

    config_path = (
        Path(__file__).resolve().parents[2] / "app" / "kernel" / "config" / "defaults.json"
    )
    config = json.loads(config_path.read_text(encoding="utf-8"))
    embedding = config["llm"]["embedding"]
    assert embedding["dim"] == DIMENSIONS
    assert embedding["model_alias"] == "embed"


def test_summarize_provenance_flags_dimension_mismatch() -> None:
    lines, mismatched = summarize_provenance(
        [("embed", DIMENSIONS, 3), ("legacy-embed", 768, 2), (None, None, 1)]
    )
    assert lines == [
        f"model=embed dim={DIMENSIONS} chunks=3",
        "model=legacy-embed dim=768 chunks=2",
        "model=<unrecorded> dim=unknown chunks=1",
    ]
    assert mismatched == 2


pytestmark_pg = pytest.mark.skipif(
    not PG_TEST_URL,
    reason="PG_TEST_URL 未设置（pgvector 真列只在 CI pg-smoke / 真实 PG 上验证）",
)


def _vector(seed: float = 0.0) -> list[float]:
    return [seed + index / 10000.0 for index in range(DIMENSIONS)]


async def _exec(engine: AsyncEngine, sql: str, params: dict[str, Any]) -> None:
    async with engine.begin() as connection:
        await connection.execute(text(sql), params)


async def _scalar(engine: AsyncEngine, sql: str, params: dict[str, Any]) -> Any:
    async with engine.begin() as connection:
        return (await connection.execute(text(sql), params)).scalar()


@pytestmark_pg
def test_backfill_writes_halfvec_and_cosine_order_works() -> None:
    async def _run() -> None:
        engine = create_async_engine(PG_TEST_URL, pool_pre_ping=True)
        user_id, space_id = uuid.uuid4(), uuid.uuid4()
        document_id, chunk_id = uuid.uuid4(), uuid.uuid4()
        try:
            assert await check_schema(engine) is None
            await _exec(
                engine,
                "INSERT INTO users (id, email, password_hash, is_active, platform_role) "
                "VALUES (:id, :email, 'x', true, 'student')",
                {"id": user_id, "email": f"pgv-{user_id}@example.test"},
            )
            await _exec(
                engine,
                "INSERT INTO spaces (id, name, stage_tag, kind, owner_user_id, settings, status) "
                "VALUES (:id, :name, 'middle', 'individual', :owner, '{}'::jsonb, 'active')",
                {"id": space_id, "name": f"pgv-space-{space_id}", "owner": user_id},
            )
            await _exec(
                engine,
                "INSERT INTO source_documents "
                "(id, space_id, user_id, name, mime, size_bytes, sha256, status, "
                " parse_generation, index_version, metadata) "
                "VALUES (:id, :space, :user, 'x.txt', 'text/plain', 1, :sha, "
                " 'parsed', 1, 1, '{}'::jsonb)",
                {
                    "id": document_id,
                    "space": space_id,
                    "user": user_id,
                    "sha": "a" * 64,
                },
            )
            await _exec(
                engine,
                "INSERT INTO knowledge_chunks "
                "(id, space_id, source_id, parse_generation, index_version, chunk_type, "
                " content, content_hash, embedding) "
                "VALUES (:id, :space, :source, 1, 1, 'text', 'hello', :hash, "
                " CAST(:embedding AS jsonb))",
                {
                    "id": chunk_id,
                    "space": space_id,
                    "source": document_id,
                    "hash": "b" * 64,
                    "embedding": vector_literal(_vector(0.1)),
                },
            )
            assert (
                await _scalar(
                    engine,
                    "SELECT embedding_vec IS NULL FROM knowledge_chunks WHERE id = :id",
                    {"id": chunk_id},
                )
                is True
            )

            stats = await backfill(engine, batch_size=10, limit=None, dry_run=False)
            assert stats["updated"] == 1

            stored = await _scalar(
                engine,
                "SELECT embedding_vec IS NOT NULL FROM knowledge_chunks WHERE id = :id",
                {"id": chunk_id},
            )
            assert stored is True

            # 真正的 `<=>` 查询：不应报错，且能找到这一行。
            found = await _scalar(
                engine,
                "SELECT id FROM knowledge_chunks WHERE space_id = :space "
                "AND embedding_vec IS NOT NULL "
                "ORDER BY embedding_vec <=> CAST(:query AS halfvec) LIMIT 1",
                {"space": space_id, "query": vector_literal(_vector(0.1))},
            )
            assert found == chunk_id
        finally:
            async with engine.begin() as connection:
                await connection.execute(
                    text("DELETE FROM knowledge_chunks WHERE id = :id"), {"id": chunk_id}
                )
                await connection.execute(
                    text("DELETE FROM source_documents WHERE id = :id"),
                    {"id": document_id},
                )
                await connection.execute(
                    text("DELETE FROM spaces WHERE id = :id"), {"id": space_id}
                )
                await connection.execute(
                    text("DELETE FROM users WHERE id = :id"), {"id": user_id}
                )
            await engine.dispose()

    asyncio.run(_run())