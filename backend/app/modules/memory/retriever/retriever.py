"""账号级记忆检索：关键词 + FTS + 向量三路召回、RRF 融合、token 预算。

设计要点：

* **只按 ``user_id`` 过滤**，``space_id`` 不参与权限（与仓储/门面的账号级
  口径一致）；
* 所有路由共享同一组基础过滤：``user_id`` / ``status`` / ``deleted_at`` /
  时点有效性（``valid_at`` 为空只看当前有效，否则看时间区间）；
* 关键词路由可移植（SQLite 与 PG 都跑）；FTS 路由只在 PG 且查询含 ASCII
  字母/数字时执行；向量路由优先 pgvector（``embedding_vec <=> halfvec``），
  否则回退 JSONB + Python 余弦，绝不臆造相似度；
* 三条路由的排名序列交给 :func:`~.fusion.reciprocal_rank_fusion`，再按
  :func:`~.budget.apply_token_budget` 做整条截断；
* 所有 SQL 都是只读 ``SELECT``，不 import 其他模块的内部实现。
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    bindparam,
    cast,
    column,
    func,
    literal,
    or_,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import UserDefinedType

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Unauthorized
from app.modules.memory.models import MemoryAssertion

from .budget import (
    DEFAULT_BUDGET_TOKENS,
    BudgetReport,
    apply_token_budget,
    estimate_tokens,
)
from .fusion import RRF_K, FusedCandidate, reciprocal_rank_fusion

logger = logging.getLogger(__name__)

#: ``top_k`` 缺省值与硬上限。
DEFAULT_TOP_K = 20
MAX_TOP_K = 100
#: 每条路由最多返回的候选数（融合前）。
ROUTE_CANDIDATE_LIMIT = 50
#: JSONB + Python 余弦最多扫描的候选行数；超出即报 ``truncated``。
VECTOR_SCAN_CAP = 5000
#: JSONB 扫描的分页大小（按 ``id`` 升序翻页）。
_VECTOR_BATCH_SIZE = 500
#: 判定「查询里有可被 ``simple`` 分词器处理的内容」。
_ASCII_ALNUM_RE = re.compile(r"[A-Za-z0-9]")

#: ``memory_assertion.embedding_vec`` 是 PG-only 列，未映射进 ORM 模型；
#: 用裸列引用让 SQLite 侧保持可移植（只有 PG 分支会真正发射它）。
_PGVECTOR_COLUMN = column("embedding_vec")


@dataclass(frozen=True, slots=True)
class MemorySearchHit:
    """一条命中的记忆断言（已融合、已估算 token）。"""

    assertion_id: UUID
    content: str
    assertion_type: str
    status: str
    confidence: float
    authority_level: str
    origin_type: str
    valid_from: datetime
    valid_to: datetime | None
    recorded_at: datetime
    score: float
    routes: tuple[str, ...]
    route_scores: dict[str, float]
    estimated_tokens: int
    subject_type: str = "user"
    academic_subject: str | None = None
    knowledge_point_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class MemorySearchResult:
    """检索结果与可观测元数据。"""

    items: tuple[MemorySearchHit, ...]
    routes: dict[str, Any]
    budget: BudgetReport


class MemoryRetriever:
    """账号级混合检索器；同一实例可复用（pgvector 列探测结果会被缓存）。"""

    def __init__(
        self,
        db: Database,
        *,
        query_embedder: Callable[[str], Awaitable[Sequence[float]]] | None = None,
    ) -> None:
        self._db = db
        self._query_embedder = query_embedder
        #: ``None`` = 尚未探测；``False`` = 列不存在。
        self._pgvector_column: bool | None = None

    async def search(
        self,
        ctx: RequestContext,
        query: str,
        *,
        top_k: int = DEFAULT_TOP_K,
        budget_tokens: int = DEFAULT_BUDGET_TOKENS,
        status: str = "accepted",
        valid_at: datetime | None = None,
        query_vector: Sequence[float] | None = None,
        academic_subject: str | None = None,
        knowledge_point_id: UUID | None = None,
    ) -> MemorySearchResult:
        """检索当前账号的记忆断言。

        Args:
            ctx: 请求上下文；``user_id`` 为空时抛
                :class:`~app.kernel.errors.Unauthorized`。
            query: 自然语言查询；空白字符串直接返回空结果，不查库。
            top_k: 融合后保留的候选数，clamp 到 ``[1, MAX_TOP_K]``。
            budget_tokens: token 预算，由 :func:`apply_token_budget` clamp。
            status: 断言状态过滤，默认 ``accepted``。
            valid_at: 时点语义；为空只看当前有效（``valid_to IS NULL``）。
            query_vector: 显式查询向量；非法时抛 ``ValueError``。
            academic_subject: 归一化学科精确过滤；同时命中学科级与知识点级。
            knowledge_point_id: 仅返回 ``subject_type='knowledge_point'`` 且
                ``subject_id`` 等于该 UUID 的断言。

        Returns:
            :class:`MemorySearchResult`：预算后的命中、路由元数据与预算报告。
        """

        if ctx.user_id is None:
            raise Unauthorized("user_required", "记忆检索需要用户身份")

        cleaned = (query or "").strip()
        if not cleaned:
            return MemorySearchResult(
                items=(),
                routes={"status": "empty_query"},
                budget=BudgetReport(
                    budget_tokens=0,
                    used_tokens=0,
                    candidate_count=0,
                    returned_count=0,
                    truncated=False,
                    dropped_count=0,
                ),
            )

        limit = max(1, min(int(top_k), MAX_TOP_K))
        user_id = ctx.user_id
        ranked: dict[str, list[UUID]] = {}
        rows: dict[UUID, MemoryAssertion] = {}
        routes: dict[str, Any] = {"rrf_k": RRF_K}

        async with self._db.session() as session:
            keyword_rows, keyword_meta = await self._keyword_route(
                session,
                user_id,
                cleaned,
                status=status,
                valid_at=valid_at,
                academic_subject=academic_subject,
                knowledge_point_id=knowledge_point_id,
            )
            routes["keyword"] = keyword_meta
            if keyword_rows:
                ranked["keyword"] = [row.id for row in keyword_rows]
                rows.update({row.id: row for row in keyword_rows})

            fts_ids, fts_meta = await self._fts_route(
                session,
                user_id,
                cleaned,
                status=status,
                valid_at=valid_at,
                academic_subject=academic_subject,
                knowledge_point_id=knowledge_point_id,
            )
            routes["fts"] = fts_meta
            if fts_ids:
                ranked["fts"] = fts_ids

            vector_ids, vector_meta = await self._vector_route(
                session,
                user_id,
                cleaned,
                status=status,
                valid_at=valid_at,
                query_vector=query_vector,
                academic_subject=academic_subject,
                knowledge_point_id=knowledge_point_id,
            )
            routes["vector"] = vector_meta
            if vector_ids:
                ranked["vector"] = vector_ids

            missing = [
                key for key in {*fts_ids, *vector_ids} if key not in rows
            ]
            if missing:
                fetched = (
                    await session.execute(
                        select(MemoryAssertion).where(
                            MemoryAssertion.id.in_(missing),
                            MemoryAssertion.user_id == user_id,
                            MemoryAssertion.deleted_at.is_(None),
                        )
                    )
                ).scalars().all()
                rows.update({row.id: row for row in fetched})

        fused = reciprocal_rank_fusion(ranked, k=RRF_K)
        routes["fused"] = len(fused)
        hits = [
            self._to_hit(candidate, rows[candidate.key])
            for candidate in fused[:limit]
            if candidate.key in rows
        ]
        items, budget = apply_token_budget(hits, budget_tokens=budget_tokens)
        routes["returned"] = len(items)
        return MemorySearchResult(items=tuple(items), routes=routes, budget=budget)

    # ------------------------------------------------------------------ routes
    async def _keyword_route(
        self,
        session: AsyncSession,
        user_id: UUID,
        query: str,
        *,
        status: str,
        valid_at: datetime | None,
        academic_subject: str | None = None,
        knowledge_point_id: UUID | None = None,
    ) -> tuple[list[MemoryAssertion], dict[str, Any]]:
        """可移植关键词路由：``content`` / ``subject_key`` 的大小写不敏感子串。"""

        stmt = (
            select(MemoryAssertion)
            .where(
                *self._base_conditions(
                    user_id,
                    status,
                    valid_at,
                    academic_subject=academic_subject,
                    knowledge_point_id=knowledge_point_id,
                ),
                or_(
                    MemoryAssertion.content.icontains(query, autoescape=True),
                    MemoryAssertion.subject_key.icontains(query, autoescape=True),
                ),
            )
            .order_by(MemoryAssertion.recorded_at.desc(), MemoryAssertion.id.asc())
            .limit(ROUTE_CANDIDATE_LIMIT)
        )
        rows = list((await session.execute(stmt)).scalars().all())
        return rows, {"status": "ok", "candidates": len(rows)}

    async def _fts_route(
        self,
        session: AsyncSession,
        user_id: UUID,
        query: str,
        *,
        status: str,
        valid_at: datetime | None,
        academic_subject: str | None = None,
        knowledge_point_id: UUID | None = None,
    ) -> tuple[list[UUID], dict[str, Any]]:
        """PG FTS 路由；SQLite 或纯 CJK 查询直接跳过并说明原因。"""

        if not self._is_postgresql():
            return [], {"status": "skipped", "reason": "sqlite_no_fts"}
        if _ASCII_ALNUM_RE.search(query) is None:
            return [], {"status": "skipped", "reason": "cjk_query_without_tokenizer"}

        conditions = ["user_id = :user_id", "status = :status", "deleted_at IS NULL"]
        params: dict[str, Any] = {
            "user_id": user_id,
            "status": status,
            "query": query,
            "limit": ROUTE_CANDIDATE_LIMIT,
        }
        if valid_at is None:
            conditions.append("valid_to IS NULL")
        else:
            conditions.append("valid_from <= :valid_at")
            conditions.append("(valid_to IS NULL OR valid_to > :valid_at)")
            params["valid_at"] = valid_at
        if academic_subject is not None:
            conditions.append("academic_subject = :academic_subject")
            params["academic_subject"] = academic_subject
        if knowledge_point_id is not None:
            conditions.append("subject_type = 'knowledge_point'")
            conditions.append("subject_id = :knowledge_point_id")
            params["knowledge_point_id"] = str(knowledge_point_id)

        statement = text(
            "SELECT id FROM memory_assertion WHERE "
            + " AND ".join(conditions)
            + " AND to_tsvector('simple', coalesce(content, '')) @@ "
            "websearch_to_tsquery('simple', :query)"
            " ORDER BY ts_rank_cd(to_tsvector('simple', coalesce(content, '')), "
            "websearch_to_tsquery('simple', :query)) DESC, id ASC LIMIT :limit"
        )
        ids = [row[0] for row in (await session.execute(statement, params)).all()]
        return ids, {"status": "ok", "candidates": len(ids)}

    async def _vector_route(
        self,
        session: AsyncSession,
        user_id: UUID,
        query: str,
        *,
        status: str,
        valid_at: datetime | None,
        query_vector: Sequence[float] | None,
        academic_subject: str | None = None,
        knowledge_point_id: UUID | None = None,
    ) -> tuple[list[UUID], dict[str, Any]]:
        """向量路由：pgvector 优先，JSONB + Python 余弦兜底。"""

        vector, skipped = await self._resolve_query_vector(query, query_vector)
        if skipped is not None:
            return [], skipped

        if self._is_postgresql() and await self._pgvector_available(
            session,
            user_id,
            status=status,
            valid_at=valid_at,
            academic_subject=academic_subject,
            knowledge_point_id=knowledge_point_id,
        ):
            try:
                async with session.begin_nested():
                    stmt = self._pgvector_statement(
                        user_id,
                        vector,
                        status=status,
                        valid_at=valid_at,
                        academic_subject=academic_subject,
                        knowledge_point_id=knowledge_point_id,
                    )
                    ids = [
                        row.id
                        for row in (await session.execute(stmt)).scalars().all()
                    ]
            except Exception:  # noqa: BLE001 - 降级到可移植路径，绝不 500
                logger.warning(
                    "记忆 pgvector 向量路失败，回退 JSONB+Python 余弦", exc_info=True
                )
                ids, stats = await self._jsonb_vector_route(
                    session,
                    user_id,
                    vector,
                    status=status,
                    valid_at=valid_at,
                    academic_subject=academic_subject,
                    knowledge_point_id=knowledge_point_id,
                )
                return ids, {
                    "status": "ok",
                    "engine": "jsonb_python",
                    "reason": "pgvector_query_failed",
                    **stats,
                }
            return ids, {"status": "ok", "engine": "pgvector", "candidates": len(ids)}

        ids, stats = await self._jsonb_vector_route(
            session,
            user_id,
            vector,
            status=status,
            valid_at=valid_at,
            academic_subject=academic_subject,
            knowledge_point_id=knowledge_point_id,
        )
        return ids, {"status": "ok", "engine": "jsonb_python", **stats}

    async def _resolve_query_vector(
        self,
        query: str,
        query_vector: Sequence[float] | None,
    ) -> tuple[list[float], dict[str, Any] | None]:
        """显式向量 → ``query_embedder`` → 跳过；空向量视为无效。"""

        if query_vector is not None:
            return _validated_vector(query_vector), None

        if self._query_embedder is None:
            return [], {"status": "skipped", "reason": "no_query_embedding"}

        try:
            embedded = await self._query_embedder(query)
        except Exception as exc:  # noqa: BLE001 - 检索降级，不硬失败
            logger.warning("记忆检索 query embedding 失败，跳过向量路", exc_info=True)
            return [], {
                "status": "skipped",
                "reason": "query_embedding_failed",
                "error": str(exc)[:200],
            }

        try:
            vector = _validated_vector(embedded)
        except ValueError:
            return [], {"status": "skipped", "reason": "query_embedding_failed"}
        return vector, None

    # ---------------------------------------------------------------- pgvector
    def _is_postgresql(self) -> bool:
        """只有真实 PostgreSQL 方言才允许走 pgvector（SQLite 测试保持可移植）。"""

        dialect = getattr(getattr(self._db, "engine", None), "dialect", None)
        return getattr(dialect, "name", "") == "postgresql"

    async def _pgvector_available(
        self,
        session: AsyncSession,
        user_id: UUID,
        *,
        status: str,
        valid_at: datetime | None,
        academic_subject: str | None = None,
        knowledge_point_id: UUID | None = None,
    ) -> bool:
        """方言是 PG、``embedding_vec`` 列存在、且该账号有非空向量行。"""

        if not await self._pgvector_column_present(session):
            return False
        stmt = (
            select(literal(1))
            .select_from(MemoryAssertion)
            .where(
                *self._base_conditions(
                    user_id,
                    status,
                    valid_at,
                    academic_subject=academic_subject,
                    knowledge_point_id=knowledge_point_id,
                ),
                _PGVECTOR_COLUMN.is_not(None),
            )
            .limit(1)
        )
        try:
            return (await session.execute(stmt)).scalar_one_or_none() is not None
        except Exception:  # noqa: BLE001 - 列被并发删除等
            logger.warning("检测 memory_assertion.embedding_vec 数据失败", exc_info=True)
            return False

    async def _pgvector_column_present(self, session: AsyncSession) -> bool:
        if self._pgvector_column is not None:
            return self._pgvector_column
        try:
            row = (
                await session.execute(
                    text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = 'memory_assertion' "
                        "AND column_name = 'embedding_vec' LIMIT 1"
                    )
                )
            ).scalar_one_or_none()
        except Exception:  # noqa: BLE001 - 缺列是受支持状态
            logger.warning("检测 memory_assertion.embedding_vec 失败", exc_info=True)
            row = None
        self._pgvector_column = row is not None
        return self._pgvector_column

    def _pgvector_statement(
        self,
        user_id: UUID,
        vector: list[float],
        *,
        status: str,
        valid_at: datetime | None,
        academic_subject: str | None = None,
        knowledge_point_id: UUID | None = None,
    ) -> Any:
        """``ORDER BY embedding_vec <=> CAST(:vec AS halfvec) LIMIT k``。"""

        distance = _PGVECTOR_COLUMN.op("<=>")(
            cast(
                bindparam("memory_query_vec", _pgvector_literal(vector)),
                _HalfvecType(),
            )
        )
        return (
            select(MemoryAssertion)
            .where(
                *self._base_conditions(
                    user_id,
                    status,
                    valid_at,
                    academic_subject=academic_subject,
                    knowledge_point_id=knowledge_point_id,
                ),
                _PGVECTOR_COLUMN.is_not(None),
            )
            .order_by(distance.asc(), MemoryAssertion.id.asc())
            .limit(ROUTE_CANDIDATE_LIMIT)
        )

    # ------------------------------------------------------------------- jsonb
    async def _jsonb_vector_route(
        self,
        session: AsyncSession,
        user_id: UUID,
        vector: list[float],
        *,
        status: str,
        valid_at: datetime | None,
        academic_subject: str | None = None,
        knowledge_point_id: UUID | None = None,
    ) -> tuple[list[UUID], dict[str, Any]]:
        """JSONB 向量兜底：按 ``id`` 升序分页扫描，Python 余弦取 top-k。"""

        conditions = [
            *self._base_conditions(
                user_id,
                status,
                valid_at,
                academic_subject=academic_subject,
                knowledge_point_id=knowledge_point_id,
            ),
            MemoryAssertion.embedding.is_not(None),
        ]
        total = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(MemoryAssertion)
                    .where(*conditions)
                )
            ).scalar_one()
            or 0
        )
        scan_limit = min(total, VECTOR_SCAN_CAP)
        best: list[tuple[float, UUID]] = []
        scanned = 0
        last_id: UUID | None = None

        while scanned < scan_limit:
            page = select(MemoryAssertion).where(*conditions)
            if last_id is not None:
                page = page.where(MemoryAssertion.id > last_id)
            take = min(_VECTOR_BATCH_SIZE, scan_limit - scanned)
            rows = list(
                (
                    await session.execute(
                        page.order_by(MemoryAssertion.id.asc()).limit(take)
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                break
            scanned += len(rows)
            for row in rows:
                similarity = _cosine(vector, row.embedding)
                if similarity is None:
                    continue
                best.append((similarity, row.id))
            best.sort(key=lambda item: (-item[0], str(item[1])))
            del best[ROUTE_CANDIDATE_LIMIT:]
            last_id = rows[-1].id

        stats: dict[str, Any] = {"candidates": len(best)}
        if total > VECTOR_SCAN_CAP:
            stats["truncated"] = True
            logger.warning(
                "记忆向量候选 %s 条超过 VECTOR_SCAN_CAP=%s，仅扫描按 id 升序前 %s 条",
                total,
                VECTOR_SCAN_CAP,
                scan_limit,
            )
        return [item[1] for item in best], stats

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _base_conditions(
        user_id: UUID,
        status: str,
        valid_at: datetime | None,
        *,
        academic_subject: str | None = None,
        knowledge_point_id: UUID | None = None,
    ) -> list[Any]:
        """所有路由共享的账号/状态/软删/时点/学科过滤。"""

        conditions: list[Any] = [
            MemoryAssertion.user_id == user_id,
            MemoryAssertion.status == status,
            MemoryAssertion.deleted_at.is_(None),
        ]
        if valid_at is None:
            conditions.append(MemoryAssertion.valid_to.is_(None))
        else:
            conditions.append(MemoryAssertion.valid_from <= valid_at)
            conditions.append(
                or_(
                    MemoryAssertion.valid_to.is_(None),
                    MemoryAssertion.valid_to > valid_at,
                )
            )
        if academic_subject is not None:
            conditions.append(MemoryAssertion.academic_subject == academic_subject)
        if knowledge_point_id is not None:
            conditions.append(MemoryAssertion.subject_type == "knowledge_point")
            conditions.append(
                MemoryAssertion.subject_id == str(knowledge_point_id)
            )
        return conditions

    @staticmethod
    def _to_hit(candidate: FusedCandidate, row: MemoryAssertion) -> MemorySearchHit:
        knowledge_point_id: UUID | None = None
        if row.subject_type == "knowledge_point" and row.subject_id:
            try:
                knowledge_point_id = UUID(str(row.subject_id))
            except (ValueError, TypeError, AttributeError):
                knowledge_point_id = None
        return MemorySearchHit(
            assertion_id=row.id,
            content=row.content,
            assertion_type=row.assertion_type,
            status=row.status,
            confidence=float(row.confidence),
            authority_level=row.authority_level,
            origin_type=row.origin_type,
            valid_from=row.valid_from,
            valid_to=row.valid_to,
            recorded_at=row.recorded_at,
            score=round(candidate.score, 8),
            routes=candidate.routes,
            route_scores=dict(candidate.route_scores),
            estimated_tokens=estimate_tokens(row.content),
            subject_type=row.subject_type,
            academic_subject=row.academic_subject,
            knowledge_point_id=knowledge_point_id,
        )


class _HalfvecType(UserDefinedType):
    """``halfvec`` 转换目标，使 asyncpg 收到 pgvector 的文本向量字面量。"""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:  # noqa: ARG002 - SQLAlchemy 签名
        return "halfvec"


def _pgvector_literal(vector: Sequence[float]) -> str:
    """渲染 ``[1,0.5]``（pgvector 的文本输入格式）。"""

    return "[" + ",".join(format(float(value), ".8g") for value in vector) + "]"


def _validated_vector(value: Any) -> list[float]:
    """校验为非空、有限浮点序列；非法抛 ``ValueError``。"""

    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError("query_vector 必须是浮点序列")
    vector: list[float] = []
    for item in value:
        try:
            number = float(item)
        except (TypeError, ValueError) as exc:
            raise ValueError("query_vector 必须只包含浮点数") from exc
        if not math.isfinite(number):
            raise ValueError("query_vector 不能包含 NaN/Inf")
        vector.append(number)
    if not vector:
        raise ValueError("query_vector 不能为空")
    return vector


def _cosine(query: Sequence[float], value: Any) -> float | None:
    """JSONB 值 → 余弦相似度；不可用（非 list/tuple、维度不符、非有限）返回 None。"""

    if not isinstance(value, (list, tuple)) or len(value) != len(query) or not query:
        return None
    try:
        dot = 0.0
        query_norm = 0.0
        value_norm = 0.0
        for left, right in zip(query, value, strict=True):
            x = float(left)
            y = float(right)
            if not math.isfinite(x) or not math.isfinite(y):
                return None
            dot += x * y
            query_norm += x * x
            value_norm += y * y
    except (TypeError, ValueError):
        return None
    if query_norm <= 0.0 or value_norm <= 0.0:
        return None
    return dot / (math.sqrt(query_norm) * math.sqrt(value_norm))


__all__ = [
    "DEFAULT_TOP_K",
    "MAX_TOP_K",
    "ROUTE_CANDIDATE_LIMIT",
    "VECTOR_SCAN_CAP",
    "MemoryRetriever",
    "MemorySearchHit",
    "MemorySearchResult",
]
