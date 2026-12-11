"""Space-scoped persistence helpers.

Every function that can return tenant data takes ``space_id`` and applies it in
SQL. ``parse_tasks`` lookups by primary key are exposed in two flavours: scoped
(for request handlers) and global (for the worker, which resumes tasks from the
database and has no request context).
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ingestion.chunking import ChunkDraft
from app.modules.ingestion.models import (
    KnowledgeChunk,
    ParseTask,
    PiiScrubLog,
    SourceDocument,
)
from app.modules.ingestion.state import ACTIVE_TASK_STATUSES


async def get_document(
    session: AsyncSession,
    space_id: UUID,
    document_id: UUID,
) -> SourceDocument | None:
    stmt = select(SourceDocument).where(
        SourceDocument.space_id == space_id,
        SourceDocument.id == document_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_document_by_sha(
    session: AsyncSession,
    space_id: UUID,
    sha256: str,
) -> SourceDocument | None:
    stmt = select(SourceDocument).where(
        SourceDocument.space_id == space_id,
        SourceDocument.sha256 == sha256,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_documents(
    session: AsyncSession,
    space_id: UUID,
    *,
    limit: int = 50,
    offset: int = 0,
) -> list[SourceDocument]:
    stmt = (
        select(SourceDocument)
        .where(SourceDocument.space_id == space_id)
        .order_by(SourceDocument.created_at.desc(), SourceDocument.id)
        .limit(limit)
        .offset(offset)
    )
    return list((await session.execute(stmt)).scalars().all())


async def count_documents(session: AsyncSession, space_id: UUID) -> int:
    """Total document count in a space (ignores limit/offset) for list pagination."""
    stmt = select(func.count()).select_from(SourceDocument).where(
        SourceDocument.space_id == space_id
    )
    return int((await session.execute(stmt)).scalar_one())


async def get_task_scoped(
    session: AsyncSession,
    space_id: UUID,
    task_id: UUID,
) -> ParseTask | None:
    stmt = select(ParseTask).where(
        ParseTask.space_id == space_id,
        ParseTask.id == task_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_task(session: AsyncSession, task_id: UUID) -> ParseTask | None:
    stmt = select(ParseTask).where(ParseTask.id == task_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_task_by_key(session: AsyncSession, idempotency_key: str) -> ParseTask | None:
    stmt = select(ParseTask).where(ParseTask.idempotency_key == idempotency_key)
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_tasks(
    session: AsyncSession,
    space_id: UUID,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[ParseTask]:
    stmt = select(ParseTask).where(ParseTask.space_id == space_id)
    if status:
        stmt = stmt.where(ParseTask.status == status)
    stmt = (
        stmt.order_by(ParseTask.created_at.desc(), ParseTask.id)
        .limit(limit)
        .offset(offset)
    )
    return list((await session.execute(stmt)).scalars().all())


async def due_task_ids(
    session: AsyncSession,
    now: datetime,
    *,
    limit: int = 50,
) -> list[UUID]:
    stmt = (
        select(ParseTask.id)
        .where(
            ParseTask.status.in_(ACTIVE_TASK_STATUSES),
            or_(ParseTask.next_poll_at.is_(None), ParseTask.next_poll_at <= now),
        )
        .order_by(ParseTask.next_poll_at.asc().nulls_first())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def monthly_parse_spend(
    session: AsyncSession,
    space_id: UUID,
    start: datetime,
) -> float:
    stmt = select(func.coalesce(func.sum(ParseTask.cost_credits), 0.0)).where(
        ParseTask.space_id == space_id,
        ParseTask.created_at >= start,
    )
    value = (await session.execute(stmt)).scalar_one()
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


async def current_index_version(session: AsyncSession, space_id: UUID) -> int:
    """Effective index version for cache invalidation.

    It is the max of chunk versions *and* document versions: re-parsing bumps
    both, and a caller that only bumps ``source_documents.index_version`` must
    still invalidate the retrieval cache.
    """

    chunk_stmt = select(func.max(KnowledgeChunk.index_version)).where(
        KnowledgeChunk.space_id == space_id
    )
    document_stmt = select(func.max(SourceDocument.index_version)).where(
        SourceDocument.space_id == space_id
    )
    chunk_value = (await session.execute(chunk_stmt)).scalar_one()
    document_value = (await session.execute(document_stmt)).scalar_one()
    return int(max(chunk_value or 0, document_value or 0))


async def get_chunk_scoped(
    session: AsyncSession,
    space_id: UUID,
    chunk_id: UUID,
) -> KnowledgeChunk | None:
    stmt = select(KnowledgeChunk).where(
        KnowledgeChunk.space_id == space_id,
        KnowledgeChunk.id == chunk_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def replace_chunks(
    session: AsyncSession,
    *,
    space_id: UUID,
    source_id: UUID,
    parse_generation: int,
    index_version: int,
    drafts: list[ChunkDraft],
) -> int:
    """Transactionally replace one generation's chunks (no version residue).

    ``source_version`` is frozen here as ``f"{parse_generation}:{index_version}"``
    (see ``KnowledgeChunk.source_version``): parse attempt + chunk-index
    generation. It is provenance of *this* parse, not of a later embedding bump.
    """

    existing = (
        await session.execute(
            select(KnowledgeChunk).where(
                KnowledgeChunk.source_id == source_id,
                KnowledgeChunk.parse_generation == parse_generation,
            )
        )
    ).scalars().all()
    for row in existing:
        await session.delete(row)
    source_version = f"{int(parse_generation)}:{int(index_version)}"
    for draft in drafts:
        session.add(
            KnowledgeChunk(
                space_id=space_id,
                source_id=source_id,
                parse_generation=parse_generation,
                index_version=index_version,
                chunk_type=draft.chunk_type,
                title=draft.title,
                content=draft.content,
                content_hash=draft.content_hash,
                source_version=source_version,
                source_page=draft.source_page,
                source_bbox=list(draft.source_bbox) if draft.source_bbox else None,
                locator_precision=draft.locator_precision,
            )
        )
    await session.flush()
    return len(drafts)


def add_pii_log(
    session: AsyncSession,
    *,
    space_id: UUID,
    document_id: UUID,
    entity_count: int,
    policy: str,
) -> None:
    session.add(
        PiiScrubLog(
            space_id=space_id,
            document_id=document_id,
            entity_count=max(0, int(entity_count)),
            policy=policy[:32],
        )
    )


# ---------------------------------------------------------------- embedding vec
def _dialect_name(session: AsyncSession) -> str:
    bind = session.get_bind() if hasattr(session, "get_bind") else None
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    return str(dialect or "")


async def write_embedding_vec(
    session: AsyncSession,
    chunk_id: UUID,
    vector: list[float],
) -> bool:
    """Mirror ``embedding`` into the PG-only ``embedding_vec`` column (003).

    Returns ``False`` on SQLite (no such column, JSONB path is authoritative
    there) and on any driver-level failure — the caller must treat a ``False``
    on PostgreSQL as "vector search will not see this chunk", never as success.
    """

    if _dialect_name(session) != "postgresql":
        return False
    literal = "[" + ",".join(f"{float(value):.8f}" for value in vector) + "]"
    from sqlalchemy import text as sql_text

    try:
        # A savepoint keeps a failed mirror (missing extension, dimension
        # mismatch, permissions) from aborting the caller's transaction: the
        # JSONB vector is still valid and must still be committed.
        async with session.begin_nested():
            await session.execute(
                sql_text(
                    "UPDATE knowledge_chunks "
                    "SET embedding_vec = CAST(:vec AS halfvec) "
                    "WHERE id = CAST(:chunk_id AS uuid)"
                ),
                {"vec": literal, "chunk_id": str(chunk_id)},
            )
    except Exception:  # noqa: BLE001 - missing extension/column must not crash embed
        import logging

        logging.getLogger(__name__).warning(
            "写入 embedding_vec 失败（向量检索将不可用）: chunk=%s", chunk_id, exc_info=True
        )
        return False
    return True


async def set_embedding_error(
    session: AsyncSession,
    chunk_id: UUID,
    message: str,
) -> None:
    """Persist the last embedding failure on the chunk (never plaintext input)."""

    chunk = await session.get(KnowledgeChunk, chunk_id)
    if chunk is None:
        return
    chunk.embedding_error = message[:512]
    await session.flush()