"""记忆检索 PG 集成测试：真实 ``embedding_vec``（halfvec）+ FTS 路由。

没有 ``PG_TEST_URL`` 时整体 skip；CI 的 pg-smoke 会设置该变量并
``alembic upgrade head``（含 014 的 ``memory_assertion.embedding_vec`` 与索引）。
测试数据按测试 ``user_id`` 在结束时清理。
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.modules.memory.retriever import MemoryRetriever

PG_TEST_URL = os.environ.get("PG_TEST_URL", "").strip()

pytestmark = pytest.mark.skipif(
    not PG_TEST_URL,
    reason="PG_TEST_URL 未设置（pgvector 真列只在 CI pg-smoke / 真实 PG 上验证）",
)

DIMENSIONS = 1024
NOW = datetime.now(UTC)


def _ctx(user_id: UUID) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=None,
        role="student",
        request_id="req-memory-retriever-pg",
        trace_id="trace-memory-retriever-pg",
    )


def _vector(seed: float) -> list[float]:
    return [seed + index / 10000.0 for index in range(DIMENSIONS)]


def _vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(format(float(value), ".8g") for value in vector) + "]"


async def _has_pgvector_column(engine: AsyncEngine) -> bool:
    async with engine.begin() as connection:
        row = (
            await connection.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = 'memory_assertion' "
                    "AND column_name = 'embedding_vec' LIMIT 1"
                )
            )
        ).scalar_one_or_none()
    return row is not None


async def _insert_assertion(
    engine: AsyncEngine,
    *,
    assertion_id: UUID,
    user_id: UUID,
    content: str,
    subject_key: str,
    embedding: list[float],
    recorded_at: datetime = NOW,
) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO memory_assertion "
                "(id, user_id, assertion_type, origin_type, authority_level, "
                " subject_type, subject_key, predicate, content, confidence, "
                " status, valid_from, recorded_at, updated_at, embedding, "
                " embedding_vec) "
                "VALUES (:id, :user_id, 'fact', 'user_stated', 'self_report', "
                " 'user', :subject_key, 'prefers', :content, 0.8, "
                " 'accepted', :recorded_at, :recorded_at, :recorded_at, "
                " CAST(:embedding AS jsonb), CAST(:embedding_vec AS halfvec(1024)))"
            ),
            {
                "id": assertion_id,
                "user_id": user_id,
                "subject_key": subject_key,
                "content": content,
                "recorded_at": recorded_at,
                "embedding": _vector_literal(embedding),
                "embedding_vec": _vector_literal(embedding),
            },
        )


async def _cleanup(engine: AsyncEngine, user_ids: list[UUID]) -> None:
    async with engine.begin() as connection:
        for user_id in user_ids:
            await connection.execute(
                text("DELETE FROM memory_assertion WHERE user_id = :user_id"),
                {"user_id": user_id},
            )


def test_pgvector_route_prefers_embedding_vec_and_isolates_accounts() -> None:
    async def _run() -> None:
        db = Database(PG_TEST_URL)
        user_id, other_id = uuid.uuid4(), uuid.uuid4()
        best_id, worst_id, foreign_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        try:
            if not await _has_pgvector_column(db.engine):
                pytest.skip("memory_assertion.embedding_vec 不存在（pgvector/014 缺失）")
            await _insert_assertion(
                db.engine,
                assertion_id=best_id,
                user_id=user_id,
                content="数学建模偏好",
                subject_key=f"pg-best-{best_id}",
                embedding=_vector(1.0),
            )
            await _insert_assertion(
                db.engine,
                assertion_id=worst_id,
                user_id=user_id,
                content="数学阅读习惯",
                subject_key=f"pg-worst-{worst_id}",
                embedding=_vector(-1.0),
            )
            await _insert_assertion(
                db.engine,
                assertion_id=foreign_id,
                user_id=other_id,
                content="数学建模偏好",
                subject_key=f"pg-foreign-{foreign_id}",
                embedding=_vector(1.0),
            )

            # 用不命中关键词/FTS 的查询，只让向量路由贡献排名，
            # 避免 RRF 融合后「关键词近因」掩盖 pgvector 的余弦排序。
            result = await MemoryRetriever(db).search(
                _ctx(user_id), "zzz-vector-only", query_vector=_vector(1.0),
                budget_tokens=4000,
            )

            assert result.routes["vector"]["status"] == "ok"
            assert result.routes["vector"]["engine"] == "pgvector"
            assert result.routes["keyword"]["candidates"] == 0
            returned = [item.assertion_id for item in result.items]
            assert foreign_id not in returned
            assert returned[0] == best_id
            assert worst_id in returned
        finally:
            await _cleanup(db.engine, [user_id, other_id])
            await db.dispose()

    asyncio.run(_run())


def test_pg_fts_route_matches_ascii_query() -> None:
    async def _run() -> None:
        db = Database(PG_TEST_URL)
        user_id = uuid.uuid4()
        assertion_id = uuid.uuid4()
        try:
            await _insert_assertion(
                db.engine,
                assertion_id=assertion_id,
                user_id=user_id,
                content="prefers spaced repetition for learning",
                subject_key=f"pg-fts-{assertion_id}",
                embedding=_vector(0.5),
            )

            result = await MemoryRetriever(db).search(
                _ctx(user_id), "learning", budget_tokens=4000
            )

            assert result.routes["fts"]["status"] == "ok"
            assert result.routes["fts"]["candidates"] >= 1
            assert assertion_id in [item.assertion_id for item in result.items]
        finally:
            await _cleanup(db.engine, [user_id])
            await db.dispose()

    asyncio.run(_run())


def test_pg_fts_skips_cjk_only_query() -> None:
    async def _run() -> None:
        db = Database(PG_TEST_URL)
        try:
            result = await MemoryRetriever(db).search(_ctx(uuid.uuid4()), "数学")
            assert result.routes["fts"] == {
                "status": "skipped",
                "reason": "cjk_query_without_tokenizer",
            }
        finally:
            await db.dispose()

    asyncio.run(_run())
