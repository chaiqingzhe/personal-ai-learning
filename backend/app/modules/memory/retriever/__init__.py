"""记忆检索层（阶段 3A）：关键词 / FTS / 向量召回、RRF 融合、token 预算。"""

from __future__ import annotations

from .budget import (
    DEFAULT_BUDGET_TOKENS,
    MAX_BUDGET_TOKENS,
    BudgetReport,
    apply_token_budget,
    estimate_tokens,
)
from .fusion import RRF_K, FusedCandidate, reciprocal_rank_fusion
from .retriever import (
    DEFAULT_TOP_K,
    MAX_TOP_K,
    ROUTE_CANDIDATE_LIMIT,
    VECTOR_SCAN_CAP,
    MemoryRetriever,
    MemorySearchHit,
    MemorySearchResult,
)

__all__ = [
    "DEFAULT_BUDGET_TOKENS",
    "DEFAULT_TOP_K",
    "MAX_BUDGET_TOKENS",
    "MAX_TOP_K",
    "ROUTE_CANDIDATE_LIMIT",
    "RRF_K",
    "VECTOR_SCAN_CAP",
    "BudgetReport",
    "FusedCandidate",
    "MemoryRetriever",
    "MemorySearchHit",
    "MemorySearchResult",
    "apply_token_budget",
    "estimate_tokens",
    "reciprocal_rank_fusion",
]
