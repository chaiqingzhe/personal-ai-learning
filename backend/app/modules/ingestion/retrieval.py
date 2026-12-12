"""Hybrid retrieval: keyword + vector + metadata recall, fused with RRF.

Hard rules implemented here:

* every SQL statement is scoped by ``ctx.space_id`` through :meth:`_scope_query`
  — there is no code path that drops it, even when a route returns too few rows;
* the process-local LRU key contains ``space_id + index_version + query + top_k
  + filters hash + prompt_version``, and a cache hit is re-verified against the
  space before any chunk is returned (defense in depth);
* missing embeddings or a missing query vector skip the vector route (and say
  so) instead of inventing similarity;
* fusion uses reciprocal rank fusion with a configurable ``k`` (default 60) and
  configurable per-route weights, with a deterministic tie-break;
* the vector route has two engines behind one ranking contract: on PostgreSQL
  with a populated ``knowledge_chunks.embedding_vec`` column it runs
  ``ORDER BY embedding_vec <=> CAST(:query_vec AS halfvec) LIMIT k`` (pgvector,
  HNSW-ready), while SQLite / non-backfilled databases keep the JSONB +
  Python-cosine fallback. Both feed the same RRF fusion;
* the portable (JSONB + Python cosine) engine scores **every** space/filter
  scoped chunk that has an embedding — candidates are never pre-truncated by
  ``created_at`` (that P0 defect made historical chunks permanently
  unreachable). Memory stays bounded by ``retrieval.vector_candidate_cap``
  (default 5000): past the cap the scan walks ``id`` ascending in
  ``retrieval.vector_candidate_batch_size`` pages (default 500), keeps a
  ``top_k``-sized accumulator and reports the truncation in the route metadata
  plus a WARNING log;
* every call writes one ``retrieval_metrics`` row (route / latency / result
  count / cache flag). Metric persistence is best-effort: a missing table or a
  write error must never turn a search into a 5xx.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, bindparam, cast, column, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import UserDefinedType

from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import EmbedPurpose, LLMClient
from app.kernel.contracts.retrieval import (
    RetrievalFilters,
    RetrievalScope,
    RetrievalService,
    RetrievedChunk,
)
from app.kernel.db.database import Database
from app.modules.ingestion import repository as repo
from app.modules.ingestion.models import KnowledgeChunk, RetrievalMetric
from app.modules.ingestion.options import (
    now_utc,
    retrieval_policy,
)
from app.modules.ingestion.state import MissingSpace

logger = logging.getLogger(__name__)

#: Default upper bound on how many JSONB-cosine candidates one portable vector
#: query may score (config: ``retrieval.vector_candidate_cap``). The cap exists
#: to bound memory/CPU on huge spaces, *not* to bias towards recent rows: when
#: it is exceeded the scan is reported as truncated in the route metadata.
VECTOR_CANDIDATE_CAP = 5000

#: Keyset page size for that bounded scan (``retrieval.vector_candidate_batch_size``).
VECTOR_CANDIDATE_BATCH = 500

#: 关键词路把查询拆成词项的上限。整串短语 + 拉丁词 + 中文 n-gram（4/3/2 字窗口，
#: 长窗口优先）；上限是为了让一条查询最多发 8 个 LIKE，避免「一句话 20 个窗口 →
#: 20 次全表扫描」。长窗口优先很关键：``的证明方法`` 这种公共片段命中谁都会中，
#: ``勾股定理`` 才真正指向教材里的那一段。
KEYWORD_MAX_TERMS = 8

_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_LATIN_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9+#._-]*")


def _keyword_terms(query: str, *, max_terms: int = KEYWORD_MAX_TERMS) -> list[str]:
    """把一条中文查询拆成可做 LIKE 的词项（整串 → 拉丁词 → 4/3/2 字中文窗口）。

    早先关键词路只做「整串子串匹配」：``勾股定理的证明方法`` 只有正文里出现
    这 9 个字才命中，教材里写「勾股定理」的地方一条都想不起来。这里改成词项
    召回 + 长度加权重排：命中的窗口越长、命中越多，名次越前，整串命中再加权。
    中文不引入分词词典，用 n-gram 窗口近似——对教材正文足够，且零依赖、可移植。
    """

    terms: list[str] = []

    def add(term: str) -> None:
        lowered = term.strip().lower()
        if len(lowered) >= 2 and lowered not in terms:
            terms.append(lowered)

    add(query)
    for token in _LATIN_TOKEN_RE.findall(query):
        add(token)
    for run in _CJK_RUN_RE.findall(query):
        if len(run) <= 2:
            add(run)
            continue
        if len(run) <= 8:
            add(run)  # 短句整串最可靠，保留为高权重词项
        for size in (4, 3, 2):
            if size > len(run):
                continue
            for index in range(len(run) - size + 1):
                add(run[index : index + size])
                if len(terms) >= max_terms:
                    return terms[:max_terms]
    return terms[:max_terms]


@dataclass(frozen=True, slots=True)
class SearchResult:
    chunks: list[RetrievedChunk]
    routes: dict[str, Any]
    cached: bool
    index_version: int


class RetrievalCache:
    """Small thread-safe LRU used only inside the retrieval process."""

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max(1, int(max_entries))
        self._items: OrderedDict[tuple[Any, ...], list[RetrievedChunk]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: tuple[Any, ...]) -> list[RetrievedChunk] | None:
        with self._lock:
            if key not in self._items:
                self.misses += 1
                return None
            value = self._items.pop(key)
            self._items[key] = value
            self.hits += 1
            return copy.deepcopy(value)

    def put(self, key: tuple[Any, ...], value: list[RetrievedChunk]) -> None:
        with self._lock:
            self._items[key] = copy.deepcopy(value)
            self._items.move_to_end(key)
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)

    def delete(self, key: tuple[Any, ...]) -> None:
        with self._lock:
            self._items.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def keys(self) -> list[tuple[Any, ...]]:
        with self._lock:
            return list(self._items.keys())

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


class HybridRetrievalService(RetrievalService):
    """Space-scoped hybrid search with RRF fusion."""

    def __init__(
        self,
        db: Database,
        config: ConfigRegistry,
        *,
        llm_resolver: Any | None = None,
        clock: Any | None = None,
        cache: RetrievalCache | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._llm_resolver = llm_resolver
        self._clock = clock or now_utc
        policy = retrieval_policy(config, None)
        self._cache = cache or RetrievalCache(int(policy.get("cache_size", 128)))
        #: ``None`` = not probed yet; ``False`` = the V2 column is absent.
        self._pgvector_column: bool | None = None

    # ------------------------------------------------------------------- public
    async def search(
        self,
        ctx: RequestContext,
        query: str,
        *,
        top_k: int = 20,
        filters: RetrievalFilters | None = None,
    ) -> list[RetrievedChunk]:
        result = await self.search_with_meta(
            ctx, query, top_k=top_k, filters=filters
        )
        return result.chunks

    async def search_with_meta(
        self,
        ctx: RequestContext,
        query: str,
        *,
        top_k: int = 20,
        filters: RetrievalFilters | None = None,
        scopes: tuple[RetrievalScope, ...] = (),
    ) -> SearchResult:
        space_id = self._require_space(ctx)
        started = time.perf_counter()
        effective = self._normalize_filters(filters, scopes)
        policy = retrieval_policy(self._config, space_id)
        prompt_version = str(policy.get("prompt_version", "v1"))
        top_k = max(1, min(int(top_k), 100))
        now = self._clock()
        query = (query or "").strip()
        if len(query) < int(policy.get("min_query_chars", 1)):
            await self._record_metric(
                space_id=space_id,
                query=query,
                route=ROUTE_EMPTY_QUERY,
                latency_ms=_elapsed_ms(started),
                result_count=0,
                cached=False,
            )
            return SearchResult(
                chunks=[],
                routes={"status": "empty_query"},
                cached=False,
                index_version=0,
            )

        async with self._db.session() as session:
            result, route_label = await self._search_in_session(
                session,
                ctx,
                query,
                space_id=space_id,
                top_k=top_k,
                effective=effective,
                policy=policy,
                prompt_version=prompt_version,
                now=now,
            )
        # The metric row is written after the search transaction is closed so an
        # analytics write can never contend with (or roll back) the read path.
        await self._record_metric(
            space_id=space_id,
            query=query,
            route=route_label,
            latency_ms=_elapsed_ms(started),
            result_count=len(result.chunks),
            cached=result.cached,
        )
        return result

    async def _search_in_session(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        query: str,
        *,
        space_id: UUID,
        top_k: int,
        effective: RetrievalFilters,
        policy: dict[str, Any],
        prompt_version: str,
        now: Any,
    ) -> tuple[SearchResult, str]:
        index_version = await repo.current_index_version(session, space_id)
        key = _cache_key(
            space_id=space_id,
            index_version=index_version,
            prompt_version=prompt_version,
            query=query,
            top_k=top_k,
            filters=effective,
        )
        cached = self._cache.get(key)
        if cached is not None:
            verified = await self._verify_cached_scope(session, space_id, cached)
            if verified is not None:
                return (
                    SearchResult(
                        chunks=verified,
                        routes={
                            "status": "cache_hit",
                            "cached": True,
                            "index_version": index_version,
                            "prompt_version": prompt_version,
                        },
                        cached=True,
                        index_version=index_version,
                    ),
                    ROUTE_CACHE_HIT,
                )
            self._cache.delete(key)
            logger.warning("检索缓存命中但 space 校验失败，已丢弃缓存条目")

        routes: dict[str, Any] = {
            "rrf_k": int(policy.get("rrf_k", 60)),
            "prompt_version": prompt_version,
            "index_version": index_version,
            "scopes": [scope.value for scope in effective.scopes],
            "ignored_filters": _ignored_filters(effective),
        }
        ranked: dict[str, list[KnowledgeChunk]] = {}

        keyword_rows, keyword_terms = await self._keyword_route(
            session, ctx, query, effective, policy, now
        )
        ranked["keyword"] = keyword_rows
        routes["keyword"] = {
            "status": "ok",
            "candidates": len(keyword_rows),
            "terms": keyword_terms,
        }

        vector_rows, vector_status = await self._vector_route(
            session, ctx, query, effective, policy, now
        )
        if vector_rows is not None:
            ranked["vector"] = vector_rows
        routes["vector"] = vector_status
        if vector_rows is not None:
            routes["vector"]["candidates"] = len(vector_rows)

        metadata_rows, metadata_status = await self._metadata_route(
            session, ctx, effective, policy, now
        )
        if metadata_rows is not None:
            ranked["metadata"] = metadata_rows
        routes["metadata"] = metadata_status
        if metadata_rows is not None:
            routes["metadata"]["candidates"] = len(metadata_rows)

        fused = self._fuse(ranked, policy, top_k)
        routes["fused"] = len(fused)
        routes["cached"] = False
        self._cache.put(key, fused)
        return (
            SearchResult(
                chunks=fused,
                routes=routes,
                cached=False,
                index_version=index_version,
            ),
            _final_route(ranked),
        )

    async def verify_scope(
        self,
        ctx: RequestContext,
        chunks: list[RetrievedChunk],
    ) -> list[RetrievedChunk]:
        """Public hook used by tests/callers to re-check a cached result."""

        async with self._db.session() as session:
            verified = await self._verify_cached_scope(
                session, self._require_space(ctx), chunks
            )
        return verified or []

    # ------------------------------------------------------------------- routes
    async def _keyword_route(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        query: str,
        filters: RetrievalFilters,
        policy: dict[str, Any],
        now: Any,
    ) -> tuple[list[KnowledgeChunk], list[str]]:
        # PostgreSQL note: when pg_trgm is available this predicate can become
        # ``content % :q ORDER BY similarity(content, :q)``; tsvector full-text
        # can replace LIKE as well. The portable ILIKE/LIKE fallback below keeps
        # SQLite tests honest without a dialect-specific second code path.
        #
        # 两段式召回（性能关键）：先用 index-only 的 ``select(id)`` 拿到候选 id，
        # 再按 id 取整行。``(space_id, content)`` 覆盖索引让这一步不读 embedding
        # JSON —— 79k chunk 的库上从 ~30s 降到 ~0.1s。若在 SQL 里同时 OR 上
        # title，SQLite 会为每行回表校验 title，覆盖索引失效（实测 8.6s）。
        # 因此关键词召回只看 content；title 仍参与下面的覆盖率排序（文档名命中
        # 加分），但不再单独作为召回条件。
        terms = _keyword_terms(query)
        if not terms:
            return [], []
        limit = int(policy.get("keyword_limit", 50))
        # 召回窗口要大于最终名额：先按词项捞候选，再按覆盖率排序取前 limit。
        recall_limit = max(limit, min(limit * 4, 400))
        id_stmt = self._scope_query(select(KnowledgeChunk.id), ctx)
        id_stmt = self._apply_filters(id_stmt, filters, now)
        id_stmt = id_stmt.where(
            or_(
                *[
                    KnowledgeChunk.content.icontains(term, autoescape=True)
                    for term in terms
                ]
            )
        )
        id_stmt = id_stmt.order_by(
            KnowledgeChunk.created_at.desc(), KnowledgeChunk.id
        ).limit(recall_limit)
        candidate_ids = list((await session.execute(id_stmt)).scalars().all())
        if not candidate_ids:
            return [], terms
        rows_by_id = {
            row.id: row
            for row in (
                await session.execute(
                    select(KnowledgeChunk).where(
                        KnowledgeChunk.id.in_(candidate_ids)
                    )
                )
            )
            .scalars()
            .all()
        }
        rows = [
            rows_by_id[candidate_id]
            for candidate_id in candidate_ids
            if candidate_id in rows_by_id
        ]
        if len(rows) > 1:
            lowered_query = query.strip().lower()

            def coverage(row: KnowledgeChunk) -> tuple[int, int, int]:
                content = (row.content or "").lower()
                heading = (row.title or "").lower()
                phrase = 1 if lowered_query and lowered_query in content else 0
                # 长词项权重更高：命中「勾股定理」比命中「方法」更能说明对上了这一段。
                title_score = sum(len(term) for term in terms if term in heading)
                body_score = sum(len(term) for term in terms if term in content)
                return phrase, title_score, body_score

            rows.sort(key=coverage, reverse=True)
        return rows[:limit], terms

    async def _vector_route(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        query: str,
        filters: RetrievalFilters,
        policy: dict[str, Any],
        now: Any,
    ) -> tuple[list[KnowledgeChunk] | None, dict[str, Any]]:
        """Vector recall; pgvector first, JSONB + Python cosine as fallback.

        The pgvector arm keeps ``ORDER BY embedding_vec <=> :vec LIMIT k`` (the
        database ranks every scoped row). The portable arm scores the *whole*
        filtered candidate set; see :meth:`_jsonb_vector_route`.
        """

        if not bool(policy.get("vector_enabled", True)):
            return None, {"status": "skipped", "reason": "vector_disabled_by_config"}
        limit = max(1, int(policy.get("vector_limit", 50)))
        space_id = self._require_space(ctx)

        if await self._pgvector_ready(session, space_id):
            query_vector, skipped = await self._resolve_query_vector(ctx, query, filters)
            if skipped is not None:
                return None, skipped
            try:
                async with session.begin_nested():
                    stmt = pgvector_search_statement(
                        space_id=space_id,
                        query_vector=query_vector,
                        filters=filters,
                        now=now,
                        limit=limit,
                    )
                    rows = list((await session.execute(stmt)).scalars().all())
            except Exception as exc:  # noqa: BLE001 - degrade to the portable path
                logger.warning(
                    "pgvector 向量路失败，回退 JSONB+Python 余弦", exc_info=True
                )
                rows, stats = await self._jsonb_vector_route(
                    session, ctx, query_vector, filters, policy, now
                )
                return rows, {
                    "status": "fallback",
                    "engine": "jsonb_python",
                    "reason": "pgvector_query_failed",
                    "error": str(exc)[:200],
                    **stats,
                }
            return rows, {"status": "ok", "engine": "pgvector", "k": limit}

        has_embeddings = (
            await session.execute(
                self._scope_query(
                    select(KnowledgeChunk.id).where(
                        KnowledgeChunk.embedding.is_not(None)
                    ),
                    ctx,
                ).limit(1)
            )
        ).scalar_one_or_none()
        if has_embeddings is None:
            return None, {"status": "skipped", "reason": "no_embeddings"}

        # SQLite 便携回退要按行读 JSONB 向量：真实 79k chunk 库里一条查询要读
        # ~1.7GB、耗时 100s+，交互不可用。超过上限时直接跳过并在路由元数据里
        # 说明原因（生产环境走 pgvector，不受此限）。
        portable_max = int(policy.get("vector_portable_max_chunks", 5000))
        if bool(policy.get("vector_portable_skip_over_cap", True)):
            scoped_total = int(
                (
                    await session.execute(
                        self._scope_query(
                            select(func.count(KnowledgeChunk.id)), ctx
                        )
                    )
                ).scalar_one()
            )
            if scoped_total > portable_max:
                logger.info(
                    "SQLite 便携向量路跳过：scope 内 %s 条 chunk 超过 vector_portable_max_chunks=%s",
                    scoped_total,
                    portable_max,
                )
                return None, {
                    "status": "skipped",
                    "reason": "portable_vector_over_cap",
                    "scoped_chunks": scoped_total,
                    "portable_max_chunks": portable_max,
                    "engine": "jsonb_python",
                }

        query_vector, skipped = await self._resolve_query_vector(ctx, query, filters)
        if skipped is not None:
            return None, skipped
        rows, stats = await self._jsonb_vector_route(
            session, ctx, query_vector, filters, policy, now
        )
        return rows, {"status": "ok", "engine": "jsonb_python", **stats}

    async def _resolve_query_vector(
        self,
        ctx: RequestContext,
        query: str,
        filters: RetrievalFilters,
    ) -> tuple[list[float], dict[str, Any] | None]:
        """Query vector from ``filters.extra`` or the configured embed provider."""

        query_vector = _query_embedding(filters)
        if query_vector is not None:
            return query_vector, None
        llm = self._resolve_llm()
        if llm is None:
            return [], {"status": "skipped", "reason": "no_query_embedding_provider"}
        try:
            vectors = await llm.embed(ctx, [query], purpose=EmbedPurpose.QUERY)
        except Exception as exc:  # noqa: BLE001 - retrieval degrades, never fails hard
            logger.warning("检索 query embedding 失败，跳过向量路", exc_info=True)
            return [], {
                "status": "skipped",
                "reason": "query_embedding_failed",
                "error": str(exc)[:200],
            }
        if not vectors or not vectors[0]:
            return [], {"status": "skipped", "reason": "empty_query_embedding"}
        return [float(value) for value in vectors[0]], None

    async def _jsonb_vector_route(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        query_vector: list[float],
        filters: RetrievalFilters,
        policy: dict[str, Any],
        now: Any,
    ) -> tuple[list[KnowledgeChunk], dict[str, Any]]:
        """Portable fallback: **all** filtered candidates are scored in Python.

        No ``created_at`` predicate or window is applied before scoring — that
        was the P0 recall defect (only the newest ``vector_limit`` chunks could
        ever be recalled). ``retrieval.vector_candidate_cap`` bounds how many
        candidates are examined and ``retrieval.vector_candidate_batch_size``
        paginates the scan; truncation is surfaced in ``stats`` (route metadata)
        and as a WARNING log so it is observable rather than silent.
        """

        stmt = self._scope_query(
            select(KnowledgeChunk).where(KnowledgeChunk.embedding.is_not(None)),
            ctx,
        )
        stmt = self._apply_filters(stmt, filters, now)
        keep = max(1, int(policy.get("vector_limit", 50)))
        ranked, stats = await self._score_vector_candidates(
            session,
            stmt,
            query_vector,
            policy=policy,
            keep=keep,
            route="vector",
        )
        return [row for _, row in ranked], stats

    async def _score_vector_candidates(
        self,
        session: AsyncSession,
        stmt: Any,
        query_vector: list[float],
        *,
        policy: dict[str, Any],
        keep: int,
        route: str,
    ) -> tuple[list[tuple[float, KnowledgeChunk]], dict[str, Any]]:
        """Exact cosine top-``keep`` over every row matched by ``stmt``.

        ``stmt`` must already carry all scope/filter predicates (space, source,
        chunk_type, page range, ...). Rows are read ``id`` ascending in bounded
        pages; only a ``keep``-sized accumulator is retained, so peak memory is
        ``O(page + keep)`` instead of ``O(all chunks)``. Above the cap the scan
        stops early and reports ``truncated=True`` — never because of a
        timestamp window.
        """

        total = int(
            (
                await session.execute(
                    select(func.count()).select_from(stmt.subquery())
                )
            ).scalar_one()
            or 0
        )
        cap = _policy_int(
            policy, "vector_candidate_cap", VECTOR_CANDIDATE_CAP, minimum=1
        )
        batch_size = _policy_int(
            policy, "vector_candidate_batch_size", VECTOR_CANDIDATE_BATCH, minimum=1
        )
        limit = max(1, int(keep))
        scan_limit = min(total, cap)
        best: list[tuple[float, KnowledgeChunk]] = []
        scanned = 0
        batches = 0
        last_id: UUID | None = None
        while scanned < scan_limit:
            page = stmt
            if last_id is not None:
                page = page.where(KnowledgeChunk.id > last_id)
            take = min(batch_size, scan_limit - scanned)
            rows = list(
                (
                    await session.execute(
                        page.order_by(KnowledgeChunk.id.asc()).limit(take)
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                break
            batches += 1
            scanned += len(rows)
            for row in rows:
                similarity = _cosine(query_vector, row.embedding)
                if similarity is None:
                    continue
                best.append((similarity, row))
            best.sort(key=lambda item: (-item[0], str(item[1].id)))
            del best[limit:]
            last_id = rows[-1].id

        truncated = total > cap
        stats: dict[str, Any] = {
            "candidate_total": total,
            "candidate_cap": cap,
            "candidate_scanned": scanned,
            "candidate_batches": batches,
            "candidate_batch_size": batch_size,
            "truncated": truncated,
        }
        if truncated:
            logger.warning(
                "向量候选 %s 条超过 retrieval.vector_candidate_cap=%s，"
                "仅按 id 升序扫描前 %s 条（route=%s，space 已过滤）；"
                "超出部分的历史 chunk 不在候选内，可按需调高该配置",
                total,
                cap,
                scan_limit,
                route,
            )
        return best, stats

    # --------------------------------------------------------------- similar
    async def find_similar_chunks(
        self,
        space_id: UUID,
        chunk_id: UUID,
        top_k: int = 5,
    ) -> list[RetrievedChunk]:
        """Vector nearest neighbours of one chunk, strictly inside ``space_id``.

        ``space_id`` is an explicit argument (not read from ``ctx``) because the
        caller is usually a background planner; it is nevertheless enforced in
        SQL so a guessed ``chunk_id`` can never cross tenants.
        """

        bounded = max(1, min(int(top_k), 50))
        started = time.perf_counter()
        if not space_id:
            raise MissingSpace("space_required", "相似 chunk 检索必须带 space_id")
        results: list[RetrievedChunk] = []
        async with self._db.session() as session:
            target = await session.get(KnowledgeChunk, chunk_id)
            if target is None or target.space_id != space_id:
                return []
            query_vector = _as_vector(target.embedding)
            if query_vector is None:
                return []
            if await self._pgvector_ready(session, space_id):
                try:
                    async with session.begin_nested():
                        stmt = pgvector_similar_statement(
                            space_id=space_id,
                            query_vector=query_vector,
                            limit=bounded,
                            exclude_chunk_id=chunk_id,
                        )
                        rows = (await session.execute(stmt)).all()
                    results = [
                        self._similar_chunk_out(
                            row,
                            score=(
                                round(1.0 - float(distance), 8)
                                if distance is not None
                                else None
                            ),
                            engine="pgvector",
                        )
                        for row, distance in rows
                    ]
                except Exception:  # noqa: BLE001 - fall back to JSONB cosine
                    logger.warning(
                        "pgvector 相似 chunk 查询失败，回退 JSONB", exc_info=True
                    )
                    results = await self._jsonb_similar_chunks(
                        session, space_id, chunk_id, query_vector, bounded
                    )
            else:
                results = await self._jsonb_similar_chunks(
                    session, space_id, chunk_id, query_vector, bounded
                )
        await self._record_metric(
            space_id=space_id,
            query=str(chunk_id),
            route=ROUTE_SIMILAR_CHUNK,
            latency_ms=_elapsed_ms(started),
            result_count=len(results),
            cached=False,
        )
        return results

    async def _jsonb_similar_chunks(
        self,
        session: AsyncSession,
        space_id: UUID,
        chunk_id: UUID,
        query_vector: list[float],
        limit: int,
    ) -> list[RetrievedChunk]:
        # Same P0 rule as the search path: score every sibling chunk, never a
        # recency window (an old-but-closest neighbour must stay findable).
        stmt = select(KnowledgeChunk).where(
            KnowledgeChunk.space_id == space_id,
            KnowledgeChunk.embedding.is_not(None),
            KnowledgeChunk.id != chunk_id,
        )
        ranked, _stats = await self._score_vector_candidates(
            session,
            stmt,
            query_vector,
            policy=retrieval_policy(self._config, space_id),
            keep=max(1, int(limit)),
            route="similar",
        )
        return [
            self._similar_chunk_out(row, score=round(score, 8), engine="jsonb_python")
            for score, row in ranked
        ]

    def _similar_chunk_out(
        self,
        chunk: KnowledgeChunk,
        *,
        score: float | None,
        engine: str,
    ) -> RetrievedChunk:
        return RetrievedChunk(
            chunk_id=str(chunk.id),
            source_id=str(chunk.source_id),
            content=chunk.content,
            score=score if score is not None else 0.0,
            route="vector_similar",
            source_page=chunk.source_page,
            source_bbox=tuple(chunk.source_bbox) if chunk.source_bbox else None,
            metadata={
                "space_id": str(chunk.space_id),
                "chunk_type": chunk.chunk_type,
                "index_version": chunk.index_version,
                "title": chunk.title,
                "engine": engine,
            },
        )

    async def _metadata_route(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        filters: RetrievalFilters,
        policy: dict[str, Any],
        now: Any,
    ) -> tuple[list[KnowledgeChunk] | None, dict[str, Any]]:
        if not _metadata_route_applicable(filters):
            return None, {"status": "skipped", "reason": "no_metadata_filters"}
        stmt = self._scope_query(select(KnowledgeChunk), ctx)
        stmt = self._apply_filters(stmt, filters, now)
        stmt = stmt.order_by(KnowledgeChunk.created_at.desc(), KnowledgeChunk.id).limit(
            int(policy.get("metadata_limit", 50))
        )
        return list((await session.execute(stmt)).scalars().all()), {"status": "ok"}

    # ------------------------------------------------------------------- fusion
    def _fuse(
        self,
        ranked: dict[str, list[KnowledgeChunk]],
        policy: dict[str, Any],
        top_k: int,
    ) -> list[RetrievedChunk]:
        rrf_k = max(1, int(policy.get("rrf_k", 60)))
        weights = policy.get("route_weights") or {}
        scores: dict[UUID, float] = {}
        contributions: dict[UUID, dict[str, float]] = {}
        rows: dict[UUID, KnowledgeChunk] = {}
        for route, chunks in ranked.items():
            try:
                weight = float(weights.get(route, 1.0))
            except (TypeError, ValueError):
                weight = 1.0
            for rank, chunk in enumerate(chunks, start=1):
                chunk_id = chunk.id
                rows[chunk_id] = chunk
                scores[chunk_id] = scores.get(chunk_id, 0.0) + weight / (rrf_k + rank)
                contributions.setdefault(chunk_id, {})[route] = weight / (rrf_k + rank)

        ordered = sorted(scores, key=lambda chunk_id: (-scores[chunk_id], str(chunk_id)))
        results: list[RetrievedChunk] = []
        for chunk_id in ordered[:top_k]:
            chunk = rows[chunk_id]
            routes = sorted(contributions.get(chunk_id, {}))
            results.append(
                RetrievedChunk(
                    chunk_id=str(chunk.id),
                    source_id=str(chunk.source_id),
                    content=chunk.content,
                    score=round(scores[chunk_id], 8),
                    route=routes[0] if len(routes) == 1 else "hybrid",
                    source_page=chunk.source_page,
                    source_bbox=tuple(chunk.source_bbox) if chunk.source_bbox else None,
                    metadata={
                        "space_id": str(chunk.space_id),
                        "chunk_type": chunk.chunk_type,
                        "index_version": chunk.index_version,
                        "parse_generation": chunk.parse_generation,
                        "title": chunk.title,
                        "routes": routes,
                        "route_scores": contributions.get(chunk_id, {}),
                    },
                )
            )
        return results

    # ------------------------------------------------------------------- scoping
    @staticmethod
    def _scope_query(stmt: Any, ctx: RequestContext) -> Any:
        """The single tenant filter; every route MUST start from this helper."""

        return stmt.where(KnowledgeChunk.space_id == ctx.space_id)

    @staticmethod
    def _apply_filters(
        stmt: Any,
        filters: RetrievalFilters,
        now: Any,
    ) -> Any:
        return _apply_chunk_filters(stmt, filters, now)

    async def _verify_cached_scope(
        self,
        session: AsyncSession,
        space_id: UUID,
        chunks: list[RetrievedChunk],
    ) -> list[RetrievedChunk] | None:
        if not chunks:
            return []
        try:
            ids = [UUID(chunk.chunk_id) for chunk in chunks]
        except (ValueError, TypeError):
            return None
        rows = (
            await session.execute(
                select(KnowledgeChunk.id).where(
                    KnowledgeChunk.space_id == space_id,
                    KnowledgeChunk.id.in_(ids),
                )
            )
        ).scalars().all()
        valid = {str(item) for item in rows}
        verified = [chunk for chunk in chunks if chunk.chunk_id in valid]
        if len(verified) != len(chunks):
            return None
        return verified

    # ---------------------------------------------------------------- pgvector
    def _pgvector_dialect(self) -> bool:
        """True only for a real PostgreSQL dialect (SQLite tests stay portable)."""

        dialect = getattr(getattr(self._db, "engine", None), "dialect", None)
        return getattr(dialect, "name", "") == "postgresql"

    async def _pgvector_ready(
        self,
        session: AsyncSession,
        space_id: UUID,
    ) -> bool:
        """pgvector is usable when dialect is PG, the column exists and has data.

        The column is created by ``003_pgvector_embedding_vec`` but stays empty
        until the documented backfill runs; an empty column must fall back to
        the JSONB path instead of silently returning zero rows.
        """

        if not self._pgvector_dialect():
            return False
        if not await self._pgvector_column_present(session):
            return False
        return await self._pgvector_has_vectors(session, space_id)

    async def _pgvector_column_present(self, session: AsyncSession) -> bool:
        if self._pgvector_column is not None:
            return self._pgvector_column
        from sqlalchemy import text as sql_text

        try:
            row = (
                await session.execute(
                    sql_text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = 'knowledge_chunks' "
                        "AND column_name = 'embedding_vec' LIMIT 1"
                    )
                )
            ).scalar_one_or_none()
        except Exception:  # noqa: BLE001 - absence is a supported state
            logger.warning("检测 knowledge_chunks.embedding_vec 失败", exc_info=True)
            row = None
        self._pgvector_column = row is not None
        return self._pgvector_column

    async def _pgvector_has_vectors(
        self,
        session: AsyncSession,
        space_id: UUID,
    ) -> bool:
        stmt = (
            select(literal(1))
            .select_from(KnowledgeChunk)
            .where(
                KnowledgeChunk.space_id == space_id,
                _PGVECTOR_COLUMN.is_not(None),
            )
            .limit(1)
        )
        try:
            return (await session.execute(stmt)).scalar_one_or_none() is not None
        except Exception:  # noqa: BLE001 - e.g. column dropped concurrently
            logger.warning("检测 embedding_vec 数据失败", exc_info=True)
            return False

    # ------------------------------------------------------------------ metrics
    async def _record_metric(
        self,
        *,
        space_id: UUID,
        query: str,
        route: str,
        latency_ms: float,
        result_count: int,
        cached: bool,
    ) -> None:
        """Best-effort metric row; never raises into the retrieval path."""

        try:
            async with self._db.session() as session:
                session.add(
                    RetrievalMetric(
                        id=uuid4(),
                        space_id=space_id,
                        query_hash=_hash_query(query),
                        route=str(route)[:32],
                        latency_ms=max(0.0, float(latency_ms)),
                        result_count=max(0, int(result_count)),
                        cached=bool(cached),
                    )
                )
        except Exception:  # noqa: BLE001 - observability must not break search
            logger.warning("写入 retrieval_metrics 失败（不影响检索）", exc_info=True)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _require_space(ctx: RequestContext) -> UUID:
        if ctx.space_id is None:
            raise MissingSpace("space_required", "检索必须带 space_id")
        return ctx.space_id

    @staticmethod
    def _normalize_filters(
        filters: RetrievalFilters | None,
        scopes: tuple[RetrievalScope, ...],
    ) -> RetrievalFilters:
        if filters is None:
            return RetrievalFilters(scopes=tuple(scopes))
        if filters.scopes or not scopes:
            return filters
        return RetrievalFilters(
            scopes=tuple(scopes),
            source_ids=filters.source_ids,
            stage_tag=filters.stage_tag,
            quality_grade_min=filters.quality_grade_min,
            knowledge_point_ids=filters.knowledge_point_ids,
            exclude_recent_days=filters.exclude_recent_days,
            extra=dict(filters.extra),
        )

    def _resolve_llm(self) -> LLMClient | None:
        if self._llm_resolver is None:
            return None
        try:
            return self._llm_resolver()
        except Exception:  # noqa: BLE001
            logger.warning("LLMClient 解析失败，向量路不可用", exc_info=True)
            return None

    # -------------------------------------------------------------------- cache
    def invalidate_cache(self, *_args: Any) -> None:
        self._cache.clear()

    @property
    def cache(self) -> RetrievalCache:
        return self._cache


def _cache_key(
    *,
    space_id: UUID,
    index_version: int,
    prompt_version: str,
    query: str,
    top_k: int,
    filters: RetrievalFilters,
) -> tuple[Any, ...]:
    if not space_id:
        raise ValueError("检索缓存 key 必须包含 space_id")
    return (
        str(space_id),
        int(index_version),
        prompt_version,
        query,
        int(top_k),
        _filters_digest(filters),
    )


def _filters_digest(filters: RetrievalFilters) -> str:
    payload = {
        "scopes": sorted(scope.value for scope in filters.scopes),
        "source_ids": sorted(str(item) for item in filters.source_ids),
        "stage_tag": filters.stage_tag,
        "quality_grade_min": filters.quality_grade_min,
        "knowledge_point_ids": sorted(str(item) for item in filters.knowledge_point_ids),
        "exclude_recent_days": filters.exclude_recent_days,
        "extra": _stable_json(filters.extra),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _stable_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _stable_json(item) for key, item in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_stable_json(item) for item in value]
    return value


def _metadata_route_applicable(filters: RetrievalFilters) -> bool:
    if filters.source_ids:
        return True
    extra = filters.extra or {}
    return any(
        key in extra
        for key in ("chunk_type", "source_page_min", "source_page_max")
    )


def _ignored_filters(filters: RetrievalFilters) -> list[str]:
    ignored: list[str] = []
    if filters.stage_tag:
        ignored.append("stage_tag")
    if filters.quality_grade_min:
        ignored.append("quality_grade_min")
    if filters.knowledge_point_ids:
        ignored.append("knowledge_point_ids")
    return ignored


def _query_embedding(filters: RetrievalFilters) -> list[float] | None:
    value = (filters.extra or {}).get("query_embedding")
    if not isinstance(value, (list, tuple)) or not value:
        return None
    try:
        return [float(item) for item in value]
    except (TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _policy_int(
    policy: dict[str, Any],
    key: str,
    default: int,
    *,
    minimum: int = 1,
) -> int:
    """Read an int knob from a merged policy dict, tolerating junk values."""

    parsed = _int_or_none(policy.get(key, default))
    if parsed is None:
        parsed = default
    return max(minimum, parsed)


def _cosine(left: list[float], right: Any) -> float | None:
    if not isinstance(right, (list, tuple)) or len(right) != len(left) or not left:
        return None
    try:
        dot = 0.0
        left_norm = 0.0
        right_norm = 0.0
        for a, b in zip(left, right, strict=True):
            x = float(a)
            y = float(b)
            dot += x * y
            left_norm += x * x
            right_norm += y * y
        if left_norm <= 0.0 or right_norm <= 0.0:
            return None
        return dot / (math.sqrt(left_norm) * math.sqrt(right_norm))
    except (TypeError, ValueError):
        return None


def _as_vector(value: Any) -> list[float] | None:
    """JSONB list → float vector (``None`` when unusable, never invented)."""

    if not isinstance(value, (list, tuple)) or not value:
        return None
    try:
        return [float(item) for item in value]
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- pgvector SQL
#: ``knowledge_chunks.embedding_vec`` is a PG-only V2 column that is deliberately
#: **not** mapped in ``ingestion/models.py`` (alembic's autogenerate ignores it).
#: Referencing it through a bare column clause keeps the ORM model portable for
#: SQLite while still emitting real PostgreSQL SQL on the pgvector branch.
_PGVECTOR_COLUMN = column("embedding_vec")


class HalfvecType(UserDefinedType):
    """``halfvec`` cast target so asyncpg receives a plain text vector literal."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:  # noqa: ARG002 - SQLAlchemy signature
        return "halfvec"


def _pgvector_literal(vector: list[float]) -> str:
    """Render ``[1,0.5]`` (pgvector's text input format for halfvec/vector)."""

    return "[" + ",".join(format(float(value), ".8g") for value in vector) + "]"


def _pgvector_distance(query_vector: list[float]) -> Any:
    """``embedding_vec <=> CAST(:query_vec AS halfvec)`` (cosine distance)."""

    return _PGVECTOR_COLUMN.op("<=>")(
        cast(bindparam("query_vec", _pgvector_literal(query_vector)), HalfvecType())
    )


def pgvector_search_statement(
    *,
    space_id: UUID,
    query_vector: list[float],
    filters: RetrievalFilters,
    now: Any,
    limit: int,
) -> Any:
    """``SELECT ... WHERE space_id=:sid ORDER BY embedding_vec <=> :vec LIMIT k``.

    The tenant predicate is applied first-class (not post-filtered), so the
    HNSW index can be used while multi-tenancy stays intact.
    """

    stmt = select(KnowledgeChunk).where(
        KnowledgeChunk.space_id == space_id,
        _PGVECTOR_COLUMN.is_not(None),
    )
    stmt = _apply_chunk_filters(stmt, filters, now)
    return stmt.order_by(
        _pgvector_distance(query_vector).asc(),
        KnowledgeChunk.id.asc(),
    ).limit(max(1, int(limit)))


def pgvector_similar_statement(
    *,
    space_id: UUID,
    query_vector: list[float],
    limit: int,
    exclude_chunk_id: UUID,
) -> Any:
    """Nearest-neighbour SELECT that also returns the cosine distance column."""

    distance = _pgvector_distance(query_vector)
    stmt = select(KnowledgeChunk, distance.label("cosine_distance")).where(
        KnowledgeChunk.space_id == space_id,
        KnowledgeChunk.id != exclude_chunk_id,
        _PGVECTOR_COLUMN.is_not(None),
    )
    return stmt.order_by(distance.asc(), KnowledgeChunk.id.asc()).limit(
        max(1, int(limit))
    )


def _apply_chunk_filters(
    stmt: Any,
    filters: RetrievalFilters,
    now: Any,
) -> Any:
    """Portable filter set shared by every route (incl. the pgvector SQL)."""

    if filters.source_ids:
        source_ids = []
        for value in filters.source_ids:
            try:
                source_ids.append(UUID(str(value)))
            except (ValueError, TypeError):
                continue
        if source_ids:
            stmt = stmt.where(KnowledgeChunk.source_id.in_(source_ids))
    extra = filters.extra or {}
    chunk_types = extra.get("chunk_type")
    if isinstance(chunk_types, str):
        chunk_types = [chunk_types]
    if isinstance(chunk_types, (list, tuple)) and chunk_types:
        stmt = stmt.where(
            KnowledgeChunk.chunk_type.in_([str(item) for item in chunk_types])
        )
    page_min = _int_or_none(extra.get("source_page_min"))
    if page_min is not None:
        stmt = stmt.where(KnowledgeChunk.source_page >= page_min)
    page_max = _int_or_none(extra.get("source_page_max"))
    if page_max is not None:
        stmt = stmt.where(KnowledgeChunk.source_page <= page_max)
    if filters.exclude_recent_days and filters.exclude_recent_days > 0:
        cutoff = now - timedelta(days=int(filters.exclude_recent_days))
        stmt = stmt.where(KnowledgeChunk.created_at <= cutoff)
    return stmt


# --------------------------------------------------------------------- metrics
#: Final route label stored in ``retrieval_metrics.route``.
ROUTE_CACHE_HIT = "cache_hit"
ROUTE_EMPTY_QUERY = "empty_query"
ROUTE_EMPTY = "empty"
ROUTE_HYBRID = "hybrid"
ROUTE_SIMILAR_CHUNK = "similar_chunk"
_METRIC_SCAN_CAP = 50_000


def _hash_query(query: str) -> str:
    return hashlib.sha256((query or "").strip().encode("utf-8")).hexdigest()


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 3)


def _final_route(ranked: dict[str, list[KnowledgeChunk]]) -> str:
    """Classify one search by which routes actually contributed rows."""

    contributing = [name for name, rows in ranked.items() if rows]
    if not contributing:
        return ROUTE_EMPTY
    if len(contributing) == 1:
        return contributing[0]
    return ROUTE_HYBRID


def _nearest_rank(values: list[float], percentile: float) -> float:
    """Nearest-rank percentile (no interpolation) — P95 documented as approximate."""

    if not values:
        return 0.0
    ordered = sorted(values)
    rank = math.ceil((percentile / 100.0) * len(ordered))
    index = min(max(rank - 1, 0), len(ordered) - 1)
    return float(ordered[index])


async def aggregate_retrieval_metrics(
    db: Database,
    *,
    days: int = 7,
    space_id: UUID | None = None,
) -> dict[str, Any]:
    """Per-route count / P95 latency / hit-rate aggregation (read model).

    P95 is computed with the nearest-rank method in Python over a bounded window
    so the query stays portable (no ``percentile_cont`` on SQLite) and cheap.
    ``hit_rate`` = share of calls that returned at least one chunk; the cache
    hit share is reported separately as ``cached_rate``.
    """

    window = max(1, min(int(days), 90))
    cutoff = datetime.now(UTC) - timedelta(days=window)
    clauses = [RetrievalMetric.created_at >= cutoff]
    if space_id is not None:
        clauses.append(RetrievalMetric.space_id == space_id)
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(RetrievalMetric)
                    .where(*clauses)
                    .order_by(RetrievalMetric.created_at.desc())
                    .limit(_METRIC_SCAN_CAP)
                )
            )
            .scalars()
            .all()
        )

    buckets: dict[str, list[RetrievalMetric]] = {}
    for row in rows:
        buckets.setdefault(row.route, []).append(row)

    routes: list[dict[str, Any]] = []
    for route in sorted(buckets):
        items = buckets[route]
        latencies = [float(item.latency_ms) for item in items]
        result_counts = [int(item.result_count) for item in items]
        count = len(items)
        cached_count = sum(1 for item in items if item.cached)
        hit_count = sum(1 for item in items if item.result_count > 0)
        routes.append(
            {
                "route": route,
                "count": count,
                "cached_count": cached_count,
                "cached_rate": round(cached_count / count, 6) if count else 0.0,
                "hit_count": hit_count,
                "hit_rate": round(hit_count / count, 6) if count else 0.0,
                "latency_p50_ms": round(_nearest_rank(latencies, 50.0), 3),
                "latency_p95_ms": round(_nearest_rank(latencies, 95.0), 3),
                "latency_avg_ms": (
                    round(sum(latencies) / count, 3) if count else 0.0
                ),
                "result_count_avg": (
                    round(sum(result_counts) / count, 3) if count else 0.0
                ),
            }
        )

    total = len(rows)
    cached_total = sum(1 for row in rows if row.cached)
    hit_total = sum(1 for row in rows if row.result_count > 0)
    return {
        "days": window,
        "space_id": str(space_id) if space_id is not None else None,
        "total": total,
        "cached_rate": round(cached_total / total, 6) if total else 0.0,
        "hit_rate": round(hit_total / total, 6) if total else 0.0,
        "routes": routes,
    }


__all__ = [
    "HybridRetrievalService",
    "RetrievalCache",
    "SearchResult",
    "aggregate_retrieval_metrics",
    "pgvector_search_statement",
    "pgvector_similar_statement",
]