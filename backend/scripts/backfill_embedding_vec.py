"""Backfill ``knowledge_chunks.embedding_vec`` (pgvector V2 column).

The V1 pipeline stores embeddings in the portable JSONB column ``embedding`` and
retrieval falls back to Python cosine. Migration ``003`` adds a nullable
``halfvec(1024)`` column + HNSW index, but until this script runs the column is
empty, so the ``<=>`` read path is still gated off (see
``ingestion/retrieval.py::_pgvector_ready``).

Usage (from ``backend/``, PostgreSQL only)::

    APP_DATABASE_URL=postgresql+asyncpg://... \
        python -m scripts.backfill_embedding_vec --dry-run

    APP_DATABASE_URL=postgresql+asyncpg://... \
        python -m scripts.backfill_embedding_vec --batch-size 200

    # after the backfill: verify counts + EXPLAIN the HNSW plan
    python -m scripts.backfill_embedding_vec --verify

The script is idempotent: it only touches rows where ``embedding IS NOT NULL
AND embedding_vec IS NULL``. It never calls an embedding provider; it copies
the already-persisted JSONB vector, so it is safe to re-run and does not burn
gateway credits.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any, Iterable, Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

#: Must match migration 003 (``halfvec(1024)``) and the default
#: ``llm.embedding.dim`` in ``app/kernel/config/defaults.json``.
DIMENSIONS = 1024
COLUMN = "embedding_vec"
INDEX = "ix_pg_knowledge_chunks_embedding_vec_hnsw"
#: 007 迁移的溯源列；回填后的核对必须能回答「哪个模型 / 多少维」。
PROVENANCE_SQL = (
    "SELECT embedding_model, embedding_dim, count(*) FROM knowledge_chunks "
    "WHERE embedding IS NOT NULL "
    "GROUP BY embedding_model, embedding_dim ORDER BY 3 DESC"
)


def default_database_url() -> str:
    return os.environ.get("APP_DATABASE_URL", "").strip() or "sqlite+aiosqlite:///./dev.db"


def is_postgres_url(url: str) -> bool:
    lowered = url.strip().lower()
    return lowered.startswith(("postgresql", "postgres+"))


def vector_literal(values: Sequence[Any]) -> str:
    return "[" + ",".join(format(float(value), ".8g") for value in values) + "]"


def summarize_provenance(
    rows: Iterable[Sequence[Any]],
) -> tuple[list[str], int]:
    """把 ``(embedding_model, embedding_dim, count)`` 汇总成可打印口径。

    返回 ``(每行文本, 与 halfvec(1024) 维度不一致的块数)``。纯函数，SQLite/CI
    无 PG 时可单测，不依赖数据库。
    """

    lines: list[str] = []
    mismatched = 0
    for model, dim, count in rows:
        dim_value = None if dim is None else int(dim)
        if dim_value is not None and dim_value != DIMENSIONS:
            mismatched += int(count)
        label = model if isinstance(model, str) and model else "<unrecorded>"
        width = "unknown" if dim_value is None else str(dim_value)
        lines.append(f"model={label} dim={width} chunks={int(count)}")
    return lines, mismatched


def normalize_embedding(raw: Any) -> list[float] | None:
    """JSONB may arrive as a list (asyncpg) or a JSON string; reject bad shapes."""

    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, (list, tuple)):
        return None
    try:
        return [float(value) for value in raw]
    except (TypeError, ValueError):
        return None


async def _scalar(engine: AsyncEngine, statement: str, params: dict[str, Any] | None = None) -> Any:
    async with engine.connect() as connection:
        return (await connection.execute(text(statement), params or {})).scalar()


async def check_schema(engine: AsyncEngine) -> str | None:
    """Return an actionable error string, or ``None`` when the V2 column is ready."""

    extension = await _scalar(
        engine, "SELECT 1 FROM pg_extension WHERE extname = 'vector'"
    )
    if extension is None:
        return (
            "pgvector 扩展未安装：先 CREATE EXTENSION vector（或安装 "
            "postgresql-*-pgvector 包）再跑本脚本"
        )
    column = await _scalar(
        engine,
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'knowledge_chunks' AND column_name = :column LIMIT 1",
        {"column": COLUMN},
    )
    if column is None:
        return (
            "knowledge_chunks.embedding_vec 不存在：先 alembic upgrade head "
            "（003_pgvector_embedding_vec）"
        )
    return None


async def _pending_count(engine: AsyncEngine) -> int:
    value = await _scalar(
        engine,
        "SELECT count(*) FROM knowledge_chunks "
        "WHERE embedding IS NOT NULL AND embedding_vec IS NULL",
    )
    return int(value or 0)


async def backfill(
    engine: AsyncEngine,
    *,
    batch_size: int,
    limit: int | None,
    dry_run: bool,
) -> dict[str, int]:
    stats = {"updated": 0, "skipped": 0, "batches": 0}
    statement = text(
        "SELECT id, embedding FROM knowledge_chunks "
        "WHERE embedding IS NOT NULL AND embedding_vec IS NULL "
        "ORDER BY id LIMIT :size"
    )
    update = text(
        "UPDATE knowledge_chunks SET embedding_vec = CAST(:vec AS halfvec) "
        "WHERE id = :chunk_id AND embedding_vec IS NULL"
    )

    while True:
        remaining = None if limit is None else max(0, limit - stats["updated"])
        if remaining == 0:
            break
        size = batch_size if remaining is None else min(batch_size, remaining)
        async with engine.begin() as connection:
            rows = (await connection.execute(statement, {"size": size})).all()
        if not rows:
            break

        stats["batches"] += 1
        for chunk_id, raw in rows:
            vector = normalize_embedding(raw)
            if vector is None or len(vector) != DIMENSIONS:
                stats["skipped"] += 1
                continue
            if not dry_run:
                async with engine.begin() as connection:
                    await connection.execute(
                        update,
                        {"vec": vector_literal(vector), "chunk_id": chunk_id},
                    )
            stats["updated"] += 1
        print(
            f"batch={stats['batches']} rows={len(rows)} "
            f"updated={stats['updated']} skipped={stats['skipped']}",
            flush=True,
        )
    return stats


async def verify(engine: AsyncEngine) -> bool:
    total = int(
        await _scalar(engine, "SELECT count(*) FROM knowledge_chunks") or 0
    )
    with_vector = int(
        await _scalar(
            engine,
            "SELECT count(*) FROM knowledge_chunks WHERE embedding_vec IS NOT NULL",
        )
        or 0
    )
    pending = await _pending_count(engine)
    print(f"total_chunks={total} with_embedding_vec={with_vector} pending={pending}")

    # 维度/模型版本口径：向量只是半成品，必须同时报告来源模型与维度。
    try:
        async with engine.connect() as connection:
            provenance_rows = (await connection.execute(text(PROVENANCE_SQL))).all()
        lines, mismatched = summarize_provenance(provenance_rows)
        for line in lines:
            print(line)
        print(
            f"provenance_dim_mismatch_chunks={mismatched} "
            f"(期望 {DIMENSIONS} 维，与 003 halfvec 一致)"
        )
    except Exception as exc:  # noqa: BLE001 - 007 溯源列缺失时只告警
        print(f"provenance 读取失败（007 列可能缺失）：{exc}", file=sys.stderr)

    sample = (
        await _scalar(
            engine,
            "SELECT embedding_vec FROM knowledge_chunks "
            "WHERE embedding_vec IS NOT NULL LIMIT 1",
        )
    )
    if sample is None:
        print("没有已回填的向量，无法 EXPLAIN HNSW 计划")
        return False

    async with engine.begin() as connection:
        # Small smoke tables otherwise prefer a seq scan and hide a missing index.
        await connection.execute(text("SET LOCAL enable_seqscan = off"))
        plan_rows = (
            await connection.execute(
                text(
                    "EXPLAIN SELECT id FROM knowledge_chunks "
                    "WHERE space_id = (SELECT space_id FROM knowledge_chunks "
                    "WHERE embedding_vec IS NOT NULL LIMIT 1) "
                    "ORDER BY embedding_vec <=> CAST(:query AS halfvec) LIMIT 5"
                ),
                {"query": str(sample)},
            )
        ).scalars().all()
    plan = "\n".join(str(row) for row in plan_rows)
    print(plan)
    uses_index = INDEX in plan or "Index Scan" in plan
    print("HNSW plan:", "OK" if uses_index else "NOT USED (planner may still be right)")
    return pending == 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts.backfill_embedding_vec",
        description="把 JSONB embedding 回填到 pgvector halfvec(1024) 列（幂等，不调用外部模型）",
    )
    parser.add_argument("--database-url", default=None, help="覆盖 APP_DATABASE_URL")
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--limit", type=int, default=None, help="最多回填多少条")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    parser.add_argument("--verify", action="store_true", help="回填后核对计数并 EXPLAIN HNSW")
    return parser


async def _main(args: argparse.Namespace) -> int:
    url = args.database_url or default_database_url()
    if not is_postgres_url(url):
        print(
            f"本脚本只支持 PostgreSQL（当前 {url.split(':', 1)[0]}）。"
            "SQLite 没有 halfvec 列，V1 走 JSONB + Python 余弦。",
            file=sys.stderr,
        )
        return 2
    if args.batch_size <= 0:
        print("--batch-size 必须为正", file=sys.stderr)
        return 2

    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        error = await check_schema(engine)
        if error:
            print(error, file=sys.stderr)
            return 2
        pending = await _pending_count(engine)
        print(f"待回填 {pending} 条（dry_run={args.dry_run}）")
        stats = await backfill(
            engine,
            batch_size=args.batch_size,
            limit=args.limit,
            dry_run=args.dry_run,
        )
        print(
            f"完成：updated={stats['updated']} skipped={stats['skipped']} "
            f"batches={stats['batches']}"
        )
        if args.verify and not args.dry_run:
            return 0 if await verify(engine) else 1
        return 0
    finally:
        await engine.dispose()


def main(argv: Iterable[str] | None = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())