"""``SqlLLMClient`` — the only application-level exit to the LLM gateway.

Implements ``app.kernel.contracts.llm.LLMClient`` (project book 7.1):

1. **PII first** — every outbound message is scrubbed and the call is refused
   unless scrubbing actually ran (CONTRACTS §13: ``pii_scrubbed=FALSE`` never
   leaves the machine).
2. **Exact cache** — only deterministic, non-personal task types; the cache key
   always contains ``space_id`` + ``task_type`` + ``prompt_version``.
   ``SEMANTIC`` is downgraded to ``EXACT`` in V1 (privacy: a 0.90 cosine
   similarity can leak A's explanation to B).
3. **Budget gate** — ``space_cost_monthly`` + ``config.budget``; over budget the
   space either degrades to the cheap tier or is refused (``budget_exceeded``).
4. **Provider circuit breaker** — one retry with the same ``request_id`` (7.1
   failure step 1), then the fallback alias (step 2) while the breaker skips
   providers that are Open. All open → friendly failure (step 6).
5. **Cost accounting** — ``llm_call_logs`` and the monthly aggregate are written
   in the *same* transaction; an unpriced call stores ``NULL``, never 0.

``embed`` goes through the same gates with ``cost_class='embedding'`` and batches
of at most 100 texts.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select

from app.adapters.llm_gateway import (
    GatewayConfig,
    GatewayError,
    GatewayHealth,
    LLMGatewayAdapter,
    ModelCatalog,
)
from app.kernel.config.settings import Settings
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import (
    CachePolicy,
    CostClass,
    EmbedPurpose,
    LLMClient,
    LLMResponse,
    Message,
    TaskType,
)
from app.kernel.errors import AppError
from app.modules.platform.contracts import EgressPolicy, resolve_egress_policy
from app.modules.tutor.billing import (
    BudgetDecision,
    CostAccountant,
    Price,
    compute_cost,
    lookup_price,
    month_key,
    utcnow,
)
from app.modules.tutor.circuit import (
    CircuitBreakerManager,
    CircuitStore,
    build_circuit_store,
)
from app.modules.tutor.contracts import LLMHealth
from app.modules.tutor.models import LLMCallLog, SpaceLLMConfig
from app.modules.tutor.pii import (
    ScrubOutcome,
    apply_scrubber,
    enforce_pii_policy,
    resolve_scrubber,
)
from app.modules.tutor.prompts import PROMPT_VERSION

logger = logging.getLogger(__name__)

#: Project book 1328: tutor dialogue / explanations / reports must never be cached.
CACHE_FORBIDDEN_TASK_TYPES: frozenset[TaskType] = frozenset(
    {TaskType.TUTOR_MAIN, TaskType.TUTOR_ECONOMY, TaskType.TUTOR_QUALITY}
)

MAX_EMBEDDING_BATCH = 100

#: Successful embedding batches kept for caller-retry idempotency. When an
#: ``embed`` call fails on batch N, the retry finds batches 1..N-1 here and
#: skips them: no second gateway call, no second charge.
EMBED_BATCH_CACHE_SIZE = 8

#: Cheap tier alias used when a space is over its monthly budget.
DEFAULT_DEGRADE_ALIAS = "tutor_lite"

#: 配置里的「任务档位别名」——不是网关真实模型名，必须映射后再发出。
#: ``defaults.json`` 的 ``llm.model_alias`` / ``fallback_alias`` 就是这些值；
#: 直接当 ``model`` 发给 OpenAI 兼容网关会被拒（DashScope 返回 400，
#: 落成 ``llm_bad_request``，学生侧表现为「AI 全部不可用」）。
BUILTIN_MODEL_ALIASES: frozenset[str] = frozenset(
    {"default", "tutor_main", "tutor_economy", "tutor_quality", "tutor_lite"}
)

#: 配置里的「向量档位别名」。``defaults.json`` 的 ``llm.embedding.model_alias``
#: 默认是 ``embed``——同样不是网关真实模型名，原样发给 OpenAI 兼容网关的
#: ``/v1/embeddings`` 会 404/400，导致 ``knowledge_chunks`` 永远建不起来。
BUILTIN_EMBED_ALIASES: frozenset[str] = frozenset({"embed", "embedding"})

#: 未注册 ``EgressPolicy``（独立单测 / platform 未启动）时只告警一次。
_EGRESS_FALLBACK_WARNED = False


def _warn_missing_egress_policy() -> None:
    """Log once that the egress gate is missing and this call is let through."""

    global _EGRESS_FALLBACK_WARNED
    if _EGRESS_FALLBACK_WARNED:
        return
    _EGRESS_FALLBACK_WARNED = True
    logger.warning(
        "EgressPolicy 未注册（platform 模块未启动？）：本次 LLM 外发按「仅记录日志并放行」降级；"
        "生产启动必须由 platform.startup 绑定 external_egress 白名单"
    )


@dataclass(frozen=True, slots=True)
class SpaceModelConfig:
    """Effective model settings for one space."""

    model_alias: str
    fallback_alias: str | None
    max_tokens: int | None
    temperature: float | None
    enabled: bool
    prompt_version: str
    embed_alias: str
    embed_batch_size: int


@dataclass(frozen=True, slots=True)
class SpaceLLMConfigState:
    """Read-only snapshot of one space's model preset (``present=False`` = defaults)."""

    model_alias: str
    fallback_alias: str | None
    max_tokens: int | None
    temperature: float | None
    enabled: bool
    updated_at: datetime | None = None
    present: bool = False


class _LruCache:
    """Bounded process-local LRU (V1 has no cross-worker cache)."""

    def __init__(self, maxsize: int = 256) -> None:
        self._maxsize = max(1, int(maxsize))
        self._data: OrderedDict[str, LLMResponse] = OrderedDict()
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> LLMResponse | None:
        with self._lock:
            value = self._data.get(key)
            if value is None:
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def put(self, key: str, value: LLMResponse) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self.hits = 0
            self.misses = 0

    def __len__(self) -> int:
        return len(self._data)


class _CallConfigView:
    """One logical LLM call's read-only view of the config registry.

    ``config.get`` deep-copies the whole section on every call, and a single
    ``chat``/``embed`` used to read ``llm`` / ``pii_policy`` / ``budget`` /
    ``pricing`` repeatedly (once per message, per batch, per alias). The view
    resolves the space's config **once**: a registry that offers ``snapshot()``
    is read with a single snapshot, otherwise each section is fetched at most
    once and cached for the rest of the call.

    It also implements ``ConfigRegistryProtocol.get`` so the call-scoped
    ``CostAccountant`` can read the cached ``budget`` section without touching
    the registry again.
    """

    __slots__ = ("_config", "_space_id", "_sections", "_snapshot", "_snapshot_read")

    def __init__(self, config: Any, space_id: UUID) -> None:
        self._config = config
        self._space_id = space_id
        self._sections: dict[str, dict[str, Any]] = {}
        self._snapshot: Mapping[str, Any] | None = None
        self._snapshot_read = False

    def section(self, name: str) -> dict[str, Any]:
        cached = self._sections.get(name)
        if cached is not None:
            return cached
        value = self._raw_section(name)
        resolved = dict(value) if isinstance(value, Mapping) else {}
        self._sections[name] = resolved
        return resolved

    def get(
        self,
        space_id: Any = None,
        section: str = "",
        default: Any = None,
    ) -> Any:
        """``ConfigRegistryProtocol.get`` shape for the scoped accountant."""

        return self.section(section)

    def _raw_section(self, name: str) -> Any:
        if self._config is None:
            return {}
        snapshot = self._snapshot_of_config()
        if snapshot is not None:
            return snapshot.get(name) or {}
        return self._config.get(self._space_id, name)

    def _snapshot_of_config(self) -> Mapping[str, Any] | None:
        if self._snapshot_read:
            return self._snapshot
        self._snapshot_read = True
        loader = getattr(self._config, "snapshot", None)
        if not callable(loader):
            return None
        try:
            value = loader(self._space_id)
        except Exception:  # noqa: BLE001 - fall back to per-section reads
            logger.warning("读取配置快照失败，本次调用退回按段读取", exc_info=True)
            return None
        if isinstance(value, Mapping):
            self._snapshot = value
        return self._snapshot


@dataclass(frozen=True, slots=True)
class _EmbeddingBatch:
    """One successful embedding batch, replayable without a gateway call."""

    vectors: tuple[tuple[float, ...], ...]
    model: str
    provider: str | None
    input_tokens: int
    latency_ms: int


class _EmbeddingBatchCache:
    """Bounded ``(space, alias, purpose, texts) -> vectors`` LRU."""

    def __init__(self, maxsize: int = EMBED_BATCH_CACHE_SIZE) -> None:
        self._maxsize = max(1, int(maxsize))
        self._data: OrderedDict[str, _EmbeddingBatch] = OrderedDict()
        self._lock = threading.RLock()
        self.hits = 0

    def get(self, key: str) -> _EmbeddingBatch | None:
        with self._lock:
            value = self._data.get(key)
            if value is None:
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def put(self, key: str, value: _EmbeddingBatch) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)


class SqlLLMClient(LLMClient):
    """Kernel ``LLMClient`` implementation backed by the self-hosted gateway."""

    def __init__(
        self,
        gateway_base_url: str,
        timeout: float = 60.0,
        *,
        db: Any | None = None,
        config: Any | None = None,
        settings: Settings | None = None,
        gateway: Any | None = None,
        circuit_store: CircuitStore | None = None,
        breaker: CircuitBreakerManager | None = None,
        scrubber: Any | None = None,
        scrubber_resolver: Any | None = None,
        events: Any | None = None,
        accountant: CostAccountant | None = None,
        cache_size: int = 256,
        embed_cache_batches: int = EMBED_BATCH_CACHE_SIZE,
        clock=time.monotonic,
        now_fn=utcnow,
        probe_on_startup: bool | None = None,
    ) -> None:
        self.gateway_base_url = gateway_base_url
        self.timeout = float(timeout)
        self.db = db
        self.config = config
        self.settings = settings
        self.events = events
        self._gateway = gateway or LLMGatewayAdapter(
            GatewayConfig(
                base_url=gateway_base_url,
                api_key=getattr(settings, "gateway_api_key", None) if settings else None,
                timeout=timeout,
                models_ttl_s=_models_ttl(settings),
            )
        )
        self._owns_gateway = gateway is None
        self._breaker = breaker or CircuitBreakerManager(
            circuit_store or build_circuit_store(settings),
            clock=clock,
        )
        self._scrubber = scrubber
        self._scrubber_resolver = scrubber_resolver
        # The default accountant is stateless (db + config + clock), so the hot
        # path can rebuild it per call around this call's config snapshot; an
        # injected one is kept untouched.
        self._owns_accountant = accountant is None
        self._accountant = accountant or (
            CostAccountant(db, config, now_fn=now_fn) if db is not None else None
        )
        self._clock = clock
        self._now_fn = now_fn
        self._cache = _LruCache(cache_size)
        self._embed_cache = _EmbeddingBatchCache(embed_cache_batches)
        # N6b: the budget check and the usage write are separate statements, so
        # two concurrent calls for the same (space, cost class) can both pass the
        # check before either records the cost. One lock per key covers *both*
        # chat() and embed(), so no two such calls interleave check→spend→record
        # inside this process. What it cannot do: keep the one call that is
        # already past the check from pushing usage over the limit (its cost is
        # only known after the gateway answers), and it does not span processes —
        # multi-worker deployments need a shared store (see README).
        self._budget_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._alias_provider: dict[str, str] = {}
        self._probe_enabled = (
            bool(probe_on_startup)
            if probe_on_startup is not None
            else bool(getattr(settings, "gateway_api_key", None) if settings else False)
        )
        self._gateway_state: dict[str, Any] = {
            "reachable": None,
            "checked_at": None,
            "models": (),
            "error": None,
            "latency_ms": None,
        }

    # ------------------------------------------------------------- lifecycle
    async def startup(self) -> None:
        """Probe ``/v1/models``; a dead gateway only logs a warning."""

        if not self._probe_enabled:
            logger.info(
                "未配置网关 Key（或显式关闭探活）：跳过启动探活，调用时按熔断处理"
            )
            self._gateway_state["checked_at"] = self._now_fn()
            return
        health = await self._safe_probe()
        self._apply_health(health)
        if not health.reachable:
            logger.warning(
                "LLM 网关探活失败（应用继续启动，调用将走熔断/友好失败）：%s",
                health.error,
            )
        else:
            logger.info("LLM 网关探活成功：%s 个模型别名", health.model_count)

    async def close(self) -> None:
        aclose = getattr(self._gateway, "aclose", None)
        if self._owns_gateway and aclose is not None:
            await aclose()

    async def _safe_probe(self) -> GatewayHealth:
        probe = getattr(self._gateway, "probe", None)
        if probe is None:
            return GatewayHealth(reachable=False, error="gateway 未实现 probe()")
        try:
            return await probe()
        except Exception as exc:  # noqa: BLE001 - probe never breaks startup
            logger.warning("网关探活异常：%s", exc, exc_info=True)
            return GatewayHealth(reachable=False, error=str(exc))

    def _apply_health(self, health: GatewayHealth) -> None:
        self._gateway_state.update(
            {
                "reachable": health.reachable,
                "checked_at": self._now_fn(),
                "models": tuple(health.models),
                "error": health.error,
                "latency_ms": health.latency_ms,
            }
        )

    # ------------------------------------------------------------------ chat
    async def chat(
        self,
        ctx: RequestContext,
        messages: list[Message],
        *,
        task_type: TaskType,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_schema: dict[str, Any] | None = None,
        cache_policy: CachePolicy = CachePolicy.NONE,
        cost_class: CostClass = CostClass.TEXT,
    ) -> LLMResponse:
        """Budget-guarded entry point; see :meth:`_budget_lock` (N6b)."""

        async with self._budget_lock(ctx.space_id, cost_class):
            return await self._chat(
                ctx,
                messages,
                task_type=task_type,
                temperature=temperature,
                max_tokens=max_tokens,
                json_schema=json_schema,
                cache_policy=cache_policy,
                cost_class=cost_class,
            )

    def _budget_lock(self, space_id: UUID | None, cost_class: CostClass) -> asyncio.Lock:
        """One in-flight ``chat``/``embed`` per ``(space, cost class)``.

        The lock spans check → gateway call → usage write, because the race is
        exactly the gap between the check and the write (N6b). It is process-local
        and therefore only closes the window for a single worker; it does not
        prevent the in-flight call itself from ending up above the limit.
        """

        key = ("-" if space_id is None else str(space_id), cost_class.value)
        lock = self._budget_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._budget_locks[key] = lock
        return lock

    async def _chat(
        self,
        ctx: RequestContext,
        messages: list[Message],
        *,
        task_type: TaskType,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_schema: dict[str, Any] | None = None,
        cache_policy: CachePolicy = CachePolicy.NONE,
        cost_class: CostClass = CostClass.TEXT,
    ) -> LLMResponse:
        if not messages:
            raise AppError(
                code="validation_failed",
                message="messages 不能为空",
                status_code=422,
            )
        space_id = self._require_space(ctx)
        # One config read per logical call: every later section lookup below is
        # served from this snapshot (a 4-message chat used to deep-copy
        # ``llm``/``pii_policy`` per message).
        config_view = _CallConfigView(self.config, space_id)
        accountant = self._call_accountant(config_view)
        cfg = await self._space_model_config(space_id, view=config_view)
        if not cfg.enabled:
            raise AppError(
                code="llm_disabled",
                message="该 space 已禁用 LLM 调用",
                status_code=403,
            )

        # external_egress 白名单：真正调用网关之前的硬闸门（项目书 12.4）。
        self._assert_egress_allowed(
            ctx,
            channel=self._egress_channel(cost_class),
            purpose=task_type.value,
        )

        payload, pii_meta = self._scrub_messages(
            ctx,
            space_id,
            messages,
            policy=config_view.section("pii_policy"),
        )
        effective_temp = cfg.temperature if temperature is None else temperature
        effective_max = cfg.max_tokens if max_tokens is None else max_tokens
        effective_cache = self._effective_cache_policy(cache_policy, task_type)
        request_id = f"{task_type.value}-{uuid4().hex}"

        cache_key: str | None = None
        if effective_cache is not CachePolicy.NONE:
            cache_key = self.build_cache_key(
                space_id=space_id,
                task_type=task_type,
                prompt_version=cfg.prompt_version,
                messages=payload,
                model_alias=cfg.model_alias,
                temperature=effective_temp,
                max_tokens=effective_max,
                json_schema=json_schema,
            )
            cached = self._cache.get(cache_key)
            if cached is not None:
                await self._persist_call(
                    space_id=space_id,
                    user_id=ctx.user_id,
                    task_type=task_type,
                    cost_class=cost_class,
                    response=cached,
                    cost_credits=0.0,
                    fallback_from=None,
                    prompt_version=cfg.prompt_version,
                    request_id=request_id,
                    circuit_state="closed",
                    status="cached",
                    cached=True,
                    pii_meta=pii_meta,
                    accountant=accountant,
                )
                return replace(cached, cached=True, cost_credits=0.0)

        budget = await self._guard_budget(space_id, cost_class, accountant)
        if not budget.allowed:
            raise AppError(
                code="budget_exceeded",
                message="本月 AI 预算已用尽，已拒绝本次调用",
                status_code=402,
                details={
                    "cost_class": cost_class.value,
                    "used_credits": budget.used_credits,
                    "limit_credits": budget.limit_credits,
                    "on_exceed": budget.on_exceed,
                },
            )

        candidates, degraded_alias = self._candidates(
            space_id, cfg, budget, view=config_view
        )
        last_error: GatewayError | None = None
        fatal_error: GatewayError | None = None
        last_state = "closed"
        attempted: list[str] = []

        for alias in candidates:
            key = self._circuit_key(alias)
            decision = await self._breaker.acquire(key, task_type.value)
            last_state = decision.state
            if not decision.allowed:
                attempted.append(f"{alias}:circuit_open")
                continue
            attempted.append(alias)
            try:
                response = await self._call_alias(
                    alias=alias,
                    key=key,
                    task_type=task_type,
                    messages=payload,
                    temperature=effective_temp,
                    max_tokens=effective_max,
                    json_schema=json_schema,
                    request_id=request_id,
                )
            except GatewayError as exc:
                if exc.retryable:
                    last_error = exc
                else:
                    # Our request is malformed for this gateway; another alias
                    # may still accept it, but this is not "service unavailable".
                    fatal_error = exc
                continue

            fallback_from, reason = self._fallback_provenance(
                used_alias=alias,
                cfg=cfg,
                degraded_alias=degraded_alias,
            )
            self._note_latency(
                space_id, task_type, response.latency_ms, view=config_view
            )
            price = self._price_for(
                space_id,
                provider=response.provider,
                model=response.model,
                task_type=task_type.value,
                view=config_view,
            )
            cost = compute_cost(
                price,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
            )
            final = replace(response, cost_credits=cost, fallback_from=fallback_from)
            if cache_key is not None:
                self._cache.put(cache_key, final)
            await self._persist_call(
                space_id=space_id,
                user_id=ctx.user_id,
                task_type=task_type,
                cost_class=cost_class,
                response=final,
                cost_credits=cost,
                fallback_from=fallback_from,
                prompt_version=cfg.prompt_version,
                request_id=request_id,
                circuit_state=last_state,
                status="degraded" if reason else "ok",
                cached=False,
                pii_meta=pii_meta,
                accountant=accountant,
            )
            if reason:
                logger.warning(
                    "LLM 降级回答：alias=%s fallback_from=%s reason=%s request_id=%s",
                    alias,
                    fallback_from,
                    reason,
                    request_id,
                )
            return final

        if fatal_error is not None and last_error is None:
            await self._persist_failure(
                space_id=space_id,
                user_id=ctx.user_id,
                task_type=task_type,
                cost_class=cost_class,
                request_id=request_id,
                prompt_version=cfg.prompt_version,
                circuit_state=last_state,
                error_code="llm_bad_request",
            )
            raise AppError(
                code="llm_bad_request",
                message="AI 网关拒绝了本次请求（请求格式问题），已记录",
                status_code=502,
                details={"attempted": attempted, "status": fatal_error.status},
            )
        await self._persist_failure(
            space_id=space_id,
            user_id=ctx.user_id,
            task_type=task_type,
            cost_class=cost_class,
            request_id=request_id,
            prompt_version=cfg.prompt_version,
            circuit_state=last_state,
            error_code="llm_unavailable",
        )
        raise AppError(
            code="llm_unavailable",
            message="AI 服务暂时不可用，已记录",
            status_code=503,
            details={
                "attempted": attempted,
                "circuit_state": last_state,
                "last_error": str(last_error) if last_error else None,
            },
        )

    # ----------------------------------------------------------------- embed
    async def embed(
        self,
        ctx: RequestContext,
        texts: list[str],
        *,
        purpose: EmbedPurpose,
    ) -> list[list[float]]:
        """Budget-guarded entry point; see :meth:`_budget_lock` (N6b)."""

        async with self._budget_lock(ctx.space_id, CostClass.EMBEDDING):
            return await self._embed(ctx, texts, purpose=purpose)

    async def _embed(
        self,
        ctx: RequestContext,
        texts: list[str],
        *,
        purpose: EmbedPurpose,
    ) -> list[list[float]]:
        if not texts:
            return []
        space_id = self._require_space(ctx)
        # Same rule as ``chat``: one config read for the whole embed call, not
        # one per text/batch (250 texts used to mean 250 ``pii_policy`` copies).
        config_view = _CallConfigView(self.config, space_id)
        accountant = self._call_accountant(config_view)
        cfg = await self._space_model_config(space_id, view=config_view)
        if not cfg.enabled:
            raise AppError(
                code="llm_disabled",
                message="该 space 已禁用 LLM 调用",
                status_code=403,
            )

        # external_egress 白名单：embedding 走独立通道名（12.4）。
        self._assert_egress_allowed(
            ctx,
            channel="embedding",
            purpose=TaskType.EMBED.value,
        )

        policy = config_view.section("pii_policy")
        scrubbed: list[str] = []
        total_pii = 0
        for text in texts:
            outcome = self._scrub_text(ctx, text, policy=policy)
            scrubbed.append(outcome.text)
            total_pii += outcome.mapping_count
        pii_meta = {"pii_found": total_pii > 0, "mapping_count": total_pii, "pii_scrubbed": True}

        budget = await self._guard_budget(
            space_id, CostClass.EMBEDDING, accountant
        )
        if not budget.allowed:
            raise AppError(
                code="budget_exceeded",
                message="本月 embedding 预算已用尽，已拒绝本次调用",
                status_code=402,
                details={
                    "cost_class": CostClass.EMBEDDING.value,
                    "used_credits": budget.used_credits,
                    "limit_credits": budget.limit_credits,
                    "on_exceed": budget.on_exceed,
                },
            )

        alias = cfg.embed_alias
        batch_size = max(1, min(cfg.embed_batch_size, MAX_EMBEDDING_BATCH))
        vectors: list[list[float]] = []
        for start in range(0, len(scrubbed), batch_size):
            if start:
                # Each batch is billed on its own, but the budget was only
                # checked once before the loop: a 3-batch call on a nearly
                # exhausted budget used to spend all 3 (N6b). Re-check before
                # every batch after the first so the overshoot stays bounded by
                # the one batch already in flight.
                again = await self._guard_budget(
                    space_id, CostClass.EMBEDDING, accountant
                )
                if not again.allowed:
                    raise AppError(
                        code="budget_exceeded",
                        message="本月 embedding 预算在本次调用中途用尽，已停止后续批次",
                        status_code=402,
                        details={
                            "cost_class": CostClass.EMBEDDING.value,
                            "used_credits": again.used_credits,
                            "limit_credits": again.limit_credits,
                            "on_exceed": again.on_exceed,
                            "stopped_at_batch": start // batch_size,
                        },
                    )
            chunk = scrubbed[start : start + batch_size]
            batch_key = self._embed_batch_key(space_id, alias, purpose, chunk)
            replay = self._embed_cache.get(batch_key)
            if replay is not None:
                # A previous attempt already paid for this exact batch (the
                # caller retried after a later batch failed): reuse the vectors
                # and record a zero-cost cached row instead of re-billing.
                await self._persist_call(
                    space_id=space_id,
                    user_id=ctx.user_id,
                    task_type=TaskType.EMBED,
                    cost_class=CostClass.EMBEDDING,
                    response=LLMResponse(
                        content="",
                        model=replay.model,
                        provider=replay.provider,
                        input_tokens=replay.input_tokens,
                        output_tokens=0,
                        latency_ms=replay.latency_ms,
                        finish_reason="stop",
                        cost_credits=0.0,
                    ),
                    cost_credits=0.0,
                    fallback_from=None,
                    prompt_version=cfg.prompt_version,
                    request_id=f"embed-{uuid4().hex}",
                    circuit_state="closed",
                    status="cached",
                    cached=True,
                    pii_meta=pii_meta,
                    accountant=accountant,
                )
                vectors.extend([list(vector) for vector in replay.vectors])
                continue
            key = self._circuit_key(alias)
            decision = await self._breaker.acquire(key, TaskType.EMBED.value)
            if not decision.allowed:
                raise AppError(
                    code="llm_unavailable",
                    message="AI 服务暂时不可用，已记录",
                    status_code=503,
                    details={"alias": alias, "circuit_state": decision.state},
                )
            request_id = f"embed-{uuid4().hex}"
            try:
                result = await self._call_embed(
                    alias=alias,
                    key=key,
                    texts=chunk,
                    purpose=purpose,
                    request_id=request_id,
                )
            except GatewayError as exc:
                await self._persist_failure(
                    space_id=space_id,
                    user_id=ctx.user_id,
                    task_type=TaskType.EMBED,
                    cost_class=CostClass.EMBEDDING,
                    request_id=request_id,
                    prompt_version=cfg.prompt_version,
                    circuit_state=decision.state,
                    error_code=exc.code,
                )
                raise AppError(
                    code="llm_unavailable",
                    message="AI 服务暂时不可用，已记录",
                    status_code=503,
                    details={"alias": alias, "error": str(exc)},
                ) from exc

            price = self._price_for(
                space_id,
                provider=result_payload_provider(result),
                model=result_payload_model(result),
                task_type=TaskType.EMBED.value,
                view=config_view,
            )
            cost = compute_cost(
                price,
                input_tokens=int(result_payload_tokens(result)),
                output_tokens=0,
            )
            response = LLMResponse(
                content="",
                model=result_payload_model(result),
                provider=result_payload_provider(result),
                input_tokens=int(result_payload_tokens(result)),
                output_tokens=0,
                latency_ms=int(result_payload_latency(result)),
                finish_reason="stop",
                cost_credits=cost,
            )
            await self._persist_call(
                space_id=space_id,
                user_id=ctx.user_id,
                task_type=TaskType.EMBED,
                cost_class=CostClass.EMBEDDING,
                response=response,
                cost_credits=cost,
                fallback_from=None,
                prompt_version=cfg.prompt_version,
                request_id=request_id,
                circuit_state=decision.state,
                status="ok",
                cached=False,
                pii_meta=pii_meta,
                accountant=accountant,
            )
            batch_vectors = [list(vector) for vector in result_payload_vectors(result)]
            # Remember the paid batch so a caller-level retry skips it.
            self._embed_cache.put(
                batch_key,
                _EmbeddingBatch(
                    vectors=tuple(
                        tuple(float(value) for value in vector)
                        for vector in batch_vectors
                    ),
                    model=result_payload_model(result),
                    provider=result_payload_provider(result),
                    input_tokens=int(result_payload_tokens(result)),
                    latency_ms=int(result_payload_latency(result)),
                ),
            )
            vectors.extend(batch_vectors)
        return vectors

    # -------------------------------------------------------------- internals
    @staticmethod
    def _egress_channel(cost_class: CostClass) -> str:
        """Map a cost class to its ``external_egress.allow_list[].channel``."""

        if cost_class == CostClass.EMBEDDING:
            return "embedding"
        if cost_class == CostClass.VISION:
            return "llm_vision"
        return "llm_text"

    def _assert_egress_allowed(
        self,
        ctx: RequestContext,
        *,
        channel: str,
        purpose: str,
    ) -> None:
        """Run the platform whitelist gate before anything leaves the machine.

        When ``platform`` never bound a policy (isolated unit test), log once and
        let the call through — production startup always binds it.
        """

        policy: EgressPolicy | None = resolve_egress_policy(self.config)
        if policy is None:
            _warn_missing_egress_policy()
            return
        policy.assert_allowed(ctx, channel=channel, purpose=purpose)

    @staticmethod
    def _require_space(ctx: RequestContext) -> UUID:
        if ctx.space_id is None:
            raise AppError(
                code="space_required",
                message="LLM 调用必须带 space_id",
                status_code=401,
            )
        return ctx.space_id

    def _section(self, space_id: UUID, section: str) -> dict[str, Any]:
        if self.config is None:
            return {}
        value = self.config.get(space_id, section)
        return dict(value) if isinstance(value, Mapping) else {}

    def _prompt_version(self, space_id: UUID, *, view: _CallConfigView | None = None) -> str:
        llm_section = (view or _CallConfigView(self.config, space_id)).section("llm")
        raw = llm_section.get("prompt_version")
        return str(raw) if raw else PROMPT_VERSION

    async def _space_model_config(
        self,
        space_id: UUID,
        *,
        view: _CallConfigView | None = None,
    ) -> SpaceModelConfig:
        config_view = view or _CallConfigView(self.config, space_id)
        llm_section = config_view.section("llm")
        embedding = llm_section.get("embedding")
        embedding = dict(embedding) if isinstance(embedding, Mapping) else {}

        model_alias = str(llm_section.get("model_alias") or "default")
        fallback_alias = llm_section.get("fallback_alias")
        max_tokens = llm_section.get("max_tokens")
        temperature = llm_section.get("temperature")
        enabled = True

        row: SpaceLLMConfig | None = None
        if self.db is not None:
            async with self.db.session() as session:
                row = (
                    await session.execute(
                        select(SpaceLLMConfig).where(SpaceLLMConfig.space_id == space_id)
                    )
                ).scalars().first()
        if row is not None:
            model_alias = row.model_alias or model_alias
            fallback_alias = row.fallback_alias or fallback_alias
            max_tokens = row.max_tokens if row.max_tokens is not None else max_tokens
            temperature = row.temperature if row.temperature is not None else temperature
            enabled = bool(row.enabled)

        try:
            max_tokens_value = int(max_tokens) if max_tokens is not None else None
        except (TypeError, ValueError):
            max_tokens_value = None
        try:
            temperature_value = float(temperature) if temperature is not None else None
        except (TypeError, ValueError):
            temperature_value = None
        try:
            batch = int(embedding.get("batch_size", MAX_EMBEDDING_BATCH))
        except (TypeError, ValueError):
            batch = MAX_EMBEDDING_BATCH

        return SpaceModelConfig(
            model_alias=model_alias,
            fallback_alias=str(fallback_alias) if fallback_alias else None,
            max_tokens=max_tokens_value,
            temperature=temperature_value,
            enabled=enabled,
            prompt_version=self._prompt_version(space_id, view=config_view),
            embed_alias=str(embedding.get("model_alias") or "embed"),
            embed_batch_size=max(1, min(batch, MAX_EMBEDDING_BATCH)),
        )

    def _scrubber_instance(self) -> Any:
        if self._scrubber is None:
            # Resolved lazily: another module (platform) may register the real
            # scrubber after this client was constructed at startup.
            if self._scrubber_resolver is not None:
                try:
                    candidate = self._scrubber_resolver()
                except Exception:  # noqa: BLE001
                    candidate = None
                if candidate is not None:
                    self._scrubber = candidate
                    return self._scrubber
            self._scrubber = resolve_scrubber(None)
        return self._scrubber

    def _scrub_text(
        self,
        ctx: RequestContext,
        text: str,
        *,
        policy: Mapping[str, Any],
    ) -> ScrubOutcome:
        """Scrub one message; ``policy`` is resolved once per call by the caller."""

        outcome = apply_scrubber(self._scrubber_instance(), ctx, text)
        enforce_pii_policy(policy=policy, scrubbed=True)
        return outcome

    def _scrub_messages(
        self,
        ctx: RequestContext,
        space_id: UUID,
        messages: Sequence[Message],
        *,
        policy: Mapping[str, Any],
    ) -> tuple[list[Message], dict[str, Any]]:
        scrubbed: list[Message] = []
        found = 0
        mappings = 0
        for message in messages:
            # Scrubbing still runs once per message: only the *policy lookup*
            # is hoisted out of the loop, the PII semantics are unchanged.
            outcome = self._scrub_text(ctx, message.content, policy=policy)
            scrubbed.append(Message(role=message.role, content=outcome.text))
            found += 1 if outcome.pii_found else 0
            mappings += outcome.mapping_count
        # Hard assertion: reaching this line means every message was scrubbed.
        enforce_pii_policy(policy=policy, scrubbed=True)
        return scrubbed, {
            "pii_found": found > 0,
            "mapping_count": mappings,
            "pii_scrubbed": True,
        }

    @staticmethod
    def _effective_cache_policy(
        cache_policy: CachePolicy,
        task_type: TaskType,
    ) -> CachePolicy:
        if cache_policy is CachePolicy.NONE:
            return CachePolicy.NONE
        if task_type in CACHE_FORBIDDEN_TASK_TYPES:
            logger.warning(
                "任务类型 %s 禁止缓存（导师对话/解析/报告），已按 NONE 处理",
                task_type.value,
            )
            return CachePolicy.NONE
        if cache_policy is CachePolicy.SEMANTIC:
            # V1: no semantic cache. A 0.90-cosine hit can leak one learner's
            # explanation to another; privacy review is a V2 prerequisite, so we
            # degrade to the exact (hash) cache instead of silently enabling it.
            logger.debug("SEMANTIC 缓存 V1 降级为 EXACT（隐私未评审）")
            return CachePolicy.EXACT
        return CachePolicy.EXACT

    def build_cache_key(
        self,
        *,
        space_id: UUID,
        task_type: TaskType,
        prompt_version: str,
        messages: Sequence[Message],
        model_alias: str,
        temperature: float | None,
        max_tokens: int | None,
        json_schema: dict[str, Any] | None,
    ) -> str:
        """Exact cache key: ``space`` + ``task`` + ``prompt_version`` + hash.

        The three identifying components stay readable so a log line or a test
        can prove the key triple (CONTRACTS §1.4).
        """

        payload = {
            "space_id": str(space_id),
            "task_type": task_type.value,
            "prompt_version": str(prompt_version),
            "messages": [[message.role, message.content] for message in messages],
            "model_alias": model_alias,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "json_schema": json_schema,
        }
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        return f"{space_id}:{task_type.value}:{prompt_version}:{digest}"

    def _call_accountant(self, view: _CallConfigView) -> CostAccountant | None:
        """Accountant bound to this call's config snapshot (budget read once).

        The default accountant is stateless; rebuilding it around the view keeps
        its behaviour identical while making ``budget``/``pricing`` come from the
        already-resolved snapshot. An injected accountant is never replaced.
        """

        if self._accountant is None:
            return None
        if not self._owns_accountant:
            return self._accountant
        return CostAccountant(self.db, view, now_fn=self._now_fn)

    async def _guard_budget(
        self,
        space_id: UUID,
        cost_class: CostClass,
        accountant: CostAccountant | None,
    ) -> BudgetDecision:
        if accountant is None:
            return BudgetDecision(
                allowed=True,
                degraded=False,
                used_credits=0.0,
                limit_credits=None,
                on_exceed="",
                reason="no_accounting",
            )
        return await accountant.guard(space_id, cost_class.value)

    def _candidates(
        self,
        space_id: UUID,
        cfg: SpaceModelConfig,
        budget: BudgetDecision,
        *,
        view: _CallConfigView,
    ) -> tuple[list[str], str | None]:
        candidates: list[str] = []
        degraded_alias: str | None = None
        if budget.degraded:
            # Over budget: the only allowed route is the cheap tier, and the
            # answer is tagged so the UI can say "本次由备用模型回答".
            degraded_alias = str(
                view.section("llm").get("degrade_alias")
                or DEFAULT_DEGRADE_ALIAS
            )
            candidates.append(degraded_alias)
        else:
            candidates.append(cfg.model_alias)
        fallback = cfg.fallback_alias
        if fallback and fallback not in candidates and not budget.degraded:
            candidates.append(fallback)
        return candidates, degraded_alias

    @staticmethod
    def _fallback_provenance(
        *,
        used_alias: str,
        cfg: SpaceModelConfig,
        degraded_alias: str | None,
    ) -> tuple[str | None, str | None]:
        if degraded_alias is not None and used_alias == degraded_alias:
            return cfg.model_alias, "budget_degraded"
        if used_alias != cfg.model_alias:
            return cfg.model_alias, "provider_fallback"
        return None, None

    def _circuit_key(self, alias: str) -> str:
        provider = self._alias_provider.get(alias)
        if provider:
            return f"provider:{provider}"
        # The gateway did not report a provider (or we never called it yet):
        # aggregate by alias, exactly as the project book allows (1236–1237).
        return f"alias:{alias}"

    def _embed_batch_key(
        self,
        space_id: UUID,
        alias: str,
        purpose: EmbedPurpose,
        texts: Sequence[str],
    ) -> str:
        """Stable identity of one embedding batch for retry replay."""

        payload = {
            "space_id": str(space_id),
            "alias": alias,
            "purpose": purpose.value,
            "texts": list(texts),
        }
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        return f"{space_id}:{alias}:{digest}"

    def _model_name(self, alias: str) -> str:
        """把配置里的档位别名解析成网关真实模型名。

        ``space_llm_config.model_alias`` 允许直接写真实模型名（如 ``qwen-plus``，
        能在 ``/v1/models`` 探测结果里查到）；但 ``defaults.json`` 给的是任务档位
        别名（``tutor_economy`` 等），不是模型名——旧代码原样发给 OpenAI 兼容网关，
        DashScope 直接回 400 ``llm_bad_request``，学生侧看到「AI 服务暂时不可用」。
        规则：探测到的模型列表里有 → 原样用；是内置档位别名 → 用
        ``APP_GATEWAY_DEFAULT_MODEL``；其余自定义名字 → 原样（交给网关注验）。
        """

        name = (alias or "").strip()
        default = ""
        if self.settings is not None:
            default = str(getattr(self.settings, "gateway_default_model", "") or "").strip()
        if not name:
            return default or name
        models = tuple(self._gateway_state.get("models") or ())
        if name in models:
            return name
        if default and name in BUILTIN_MODEL_ALIASES:
            return default
        return name

    def _embed_model_name(self, alias: str) -> str:
        """把 ``llm.embedding.model_alias`` 解析成网关真实向量模型名。

        与 :meth:`_model_name` 同一套规则：探测到的模型名原样用；内置档位别名
        （``embed`` / ``embedding``）映射到 ``APP_GATEWAY_EMBED_MODEL``；其余自定义
        名字原样交给网关注验。未配置 ``APP_GATEWAY_EMBED_MODEL`` 时保留别名，
        让网关返回可读的 400，而不是在校验层伪造一个模型名。
        """

        name = (alias or "").strip()
        embed_model = ""
        if self.settings is not None:
            embed_model = str(getattr(self.settings, "gateway_embed_model", "") or "").strip()
        if not name:
            return embed_model or name
        models = tuple(self._gateway_state.get("models") or ())
        if name in models:
            return name
        if embed_model and name in BUILTIN_EMBED_ALIASES:
            return embed_model
        return name

    async def _call_alias(
        self,
        *,
        alias: str,
        key: str,
        task_type: TaskType,
        messages: Sequence[Message],
        temperature: float | None,
        max_tokens: int | None,
        json_schema: dict[str, Any] | None,
        request_id: str,
    ) -> LLMResponse:
        schema = json_schema
        model = self._model_name(alias)
        attempt = 0
        while True:
            try:
                response = await self._gateway.chat(
                    model=model,
                    messages=[
                        {"role": message.role, "content": message.content}
                        for message in messages
                    ],
                    temperature=temperature,
                    max_tokens=max_tokens,
                    json_schema=schema,
                    request_id=request_id,
                )
            except GatewayError as exc:
                if exc.retryable:
                    if attempt == 0:
                        # Same-request idempotent retry once (7.1 step 1); the
                        # request_id is reused so the gateway can deduplicate.
                        # The breaker counts the *logical* call once, so a retry
                        # must not add a second consecutive failure (3 logical
                        # failures open the circuit, not 2).
                        attempt = 1
                        logger.warning(
                            "LLM 可重试失败，同 request_id 重试一次：alias=%s error=%s",
                            alias,
                            exc,
                        )
                        continue
                    await self._breaker.record_failure(key, task_type.value)
                    raise
                if schema is not None and exc.status in (400, 422):
                    # Gateway without structured-output support: degrade the
                    # *request format*, not the capability tier.
                    logger.warning(
                        "网关拒绝 json_schema（status=%s），去掉 response_format 重试",
                        exc.status,
                    )
                    schema = None
                    attempt = 1
                    continue
                # 4xx: our request is wrong, the provider is healthy.
                await self._breaker.record_success(key, task_type.value)
                raise
            else:
                await self._breaker.record_success(key, task_type.value)
                if response.provider:
                    self._alias_provider[alias] = response.provider
                return response

    async def _call_embed(
        self,
        *,
        alias: str,
        key: str,
        texts: list[str],
        purpose: EmbedPurpose,
        request_id: str,
    ) -> Any:
        embed = getattr(self._gateway, "embed")
        model = self._embed_model_name(alias)
        attempt = 0
        while True:
            try:
                result = await embed(
                    model=model,
                    texts=texts,
                    purpose=purpose.value,
                    request_id=request_id,
                )
            except GatewayError as exc:
                if exc.retryable:
                    if attempt == 0:
                        attempt = 1
                        continue
                    # One logical embed call = one breaker failure, even though
                    # the same batch was attempted twice.
                    await self._breaker.record_failure(key, TaskType.EMBED.value)
                    raise
                await self._breaker.record_success(key, TaskType.EMBED.value)
                raise
            else:
                await self._breaker.record_success(key, TaskType.EMBED.value)
                provider = getattr(result, "provider", None)
                if provider:
                    self._alias_provider[alias] = provider
                return result

    def _price_for(
        self,
        space_id: UUID,
        *,
        provider: str | None,
        model: str | None,
        task_type: str,
        view: _CallConfigView | None = None,
    ) -> Price | None:
        pricing = (view or _CallConfigView(self.config, space_id)).section("pricing")
        return lookup_price(
            pricing,
            provider=provider,
            model=model,
            task_type=task_type,
        )

    def _note_latency(
        self,
        space_id: UUID,
        task_type: TaskType,
        latency_ms: int,
        *,
        view: _CallConfigView | None = None,
    ) -> None:
        """Latency never trips the breaker (§1.3): it only raises ``slow_call``."""

        llm_section = (view or _CallConfigView(self.config, space_id)).section("llm")
        raw = llm_section.get("latency_budget_ms")
        try:
            budget = int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            budget = 0
        if budget and latency_ms > budget:
            logger.warning(
                "slow_call: task=%s latency=%sms budget=%sms（不触发熔断，仅告警）",
                task_type.value,
                latency_ms,
                budget,
            )

    # ------------------------------------------------------------- accounting
    async def _persist_call(
        self,
        *,
        space_id: UUID,
        user_id: UUID | None,
        task_type: TaskType,
        cost_class: CostClass,
        response: LLMResponse,
        cost_credits: float | None,
        fallback_from: str | None,
        prompt_version: str,
        request_id: str,
        circuit_state: str,
        status: str,
        cached: bool,
        pii_meta: Mapping[str, Any],
        accountant: CostAccountant | None = None,
    ) -> None:
        if self.db is None:
            return
        ledger = accountant if accountant is not None else self._accountant
        month = month_key(self._now_fn())
        log = LLMCallLog(
            space_id=space_id,
            user_id=user_id,
            task_type=task_type.value,
            model=response.model,
            provider=response.provider,
            input_tokens=int(response.input_tokens),
            output_tokens=int(response.output_tokens),
            latency_ms=int(response.latency_ms),
            cost_credits=cost_credits,
            cost_class=cost_class.value,
            cached=cached,
            fallback_from=fallback_from,
            finish_reason=response.finish_reason,
            request_id=request_id,
            prompt_version=prompt_version,
            circuit_state=circuit_state,
            status=status,
            error_code=None,
            pii_scrubbed=bool(pii_meta.get("pii_scrubbed", False)),
        )
        # One transaction: audit row + monthly aggregate (§1.5 / 项目书 1319).
        try:
            async with self.db.session() as session:
                session.add(log)
                if not cached and ledger is not None:
                    limit = ledger.monthly_limit(space_id, cost_class.value)
                    await ledger.add_usage(
                        session,
                        space_id=space_id,
                        month=month,
                        cost_class=cost_class.value,
                        cost_credits=cost_credits,
                        limit_credits=limit,
                    )
        except Exception:  # noqa: BLE001 - never lose a paid answer to a DB hiccup
            logger.exception(
                "LLM 调用记账失败（响应仍返回）：space=%s task=%s request=%s",
                space_id,
                task_type.value,
                request_id,
            )

    async def _persist_failure(
        self,
        *,
        space_id: UUID,
        user_id: UUID | None,
        task_type: TaskType,
        cost_class: CostClass,
        request_id: str,
        prompt_version: str,
        circuit_state: str,
        error_code: str,
    ) -> None:
        if self.db is None:
            return
        log = LLMCallLog(
            space_id=space_id,
            user_id=user_id,
            task_type=task_type.value,
            model="",
            provider=None,
            input_tokens=0,
            output_tokens=0,
            latency_ms=0,
            cost_credits=None,
            cost_class=cost_class.value,
            cached=False,
            fallback_from=None,
            finish_reason=None,
            request_id=request_id,
            prompt_version=prompt_version,
            circuit_state=circuit_state,
            status="error",
            error_code=error_code,
        )
        try:
            async with self.db.session() as session:
                session.add(log)
        except Exception:  # noqa: BLE001
            logger.exception("LLM 失败调用记账失败（忽略）")

    # ------------------------------------------------------------- ai config
    async def list_models(self, *, force: bool = False) -> ModelCatalog:
        """Model discovery for the settings page; cached by the adapter, never raises."""

        lister = getattr(self._gateway, "list_models", None)
        if lister is None:
            return ModelCatalog(
                available=False,
                reason="gateway_not_configured",
                hint="当前网关适配器未实现 list_models()：请升级到支持模型发现的后端版本。",
            )
        try:
            return await lister(force=force)
        except Exception as exc:  # noqa: BLE001 - settings page must not 500
            logger.warning("模型发现异常：%s（不记录 Key）", type(exc).__name__)
            return ModelCatalog(
                available=False,
                reason="gateway_unreachable",
                hint="读取网关模型列表失败：检查 APP_GATEWAY_BASE_URL 与网关日志。",
            )

    async def read_space_config(self, space_id: UUID) -> SpaceLLMConfigState:
        """Current space preset from ``space_llm_config`` (env/config fallback)."""

        row: SpaceLLMConfig | None = None
        if self.db is not None:
            async with self.db.session() as session:
                row = (
                    await session.execute(
                        select(SpaceLLMConfig).where(SpaceLLMConfig.space_id == space_id)
                    )
                ).scalars().first()
        if row is not None:
            return SpaceLLMConfigState(
                model_alias=row.model_alias or "",
                fallback_alias=row.fallback_alias,
                max_tokens=row.max_tokens,
                temperature=row.temperature,
                enabled=bool(row.enabled),
                updated_at=row.updated_at,
                present=True,
            )
        llm_section = self._section(space_id, "llm")
        fallback = llm_section.get("fallback_alias")
        return SpaceLLMConfigState(
            model_alias=str(llm_section.get("model_alias") or ""),
            fallback_alias=str(fallback) if fallback else None,
            max_tokens=_coerce_int(llm_section.get("max_tokens")),
            temperature=_coerce_float(llm_section.get("temperature")),
            enabled=True,
            present=False,
        )

    # ----------------------------------------------------------------- health
    async def health(self, *, probe: bool = True) -> LLMHealth:
        circuits: dict[str, dict[str, Any]] = {}
        try:
            circuits = await self._breaker.states()
        except Exception:  # noqa: BLE001 - health endpoint must not 500
            logger.warning("读取熔断状态失败", exc_info=True)
        if probe and self._probe_enabled:
            health = await self._safe_probe()
            self._apply_health(health)
        reachable = self._gateway_state.get("reachable")
        return LLMHealth(
            gateway_reachable=bool(reachable),
            gateway_models=tuple(self._gateway_state.get("models") or ()),
            circuits=circuits,
            checked_at=self._gateway_state.get("checked_at"),
            degraded=not bool(reachable),
        )

    async def gateway_probe(self) -> GatewayHealth:
        return await self._safe_probe()


# ``embed`` returns the adapter's EmbeddingResult; these helpers keep the client
# duck-typed for injected fakes used in tests.
def result_payload_vectors(result: Any) -> list[list[float]]:
    return [list(vector) for vector in getattr(result, "vectors", [])]


def result_payload_model(result: Any) -> str:
    return str(getattr(result, "model", "") or "")


def result_payload_provider(result: Any) -> str | None:
    value = getattr(result, "provider", None)
    return str(value) if value else None


def result_payload_tokens(result: Any) -> int:
    try:
        return int(getattr(result, "input_tokens", 0) or 0)
    except (TypeError, ValueError):
        return 0


def result_payload_latency(result: Any) -> int:
    try:
        return int(getattr(result, "latency_ms", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _models_ttl(settings: Settings | None) -> float:
    """``APP_GATEWAY_MODELS_TTL_S`` → seconds; never negative."""

    raw = getattr(settings, "gateway_models_ttl_s", 60) if settings is not None else 60
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 60.0


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "CACHE_FORBIDDEN_TASK_TYPES",
    "DEFAULT_DEGRADE_ALIAS",
    "MAX_EMBEDDING_BATCH",
    "SpaceLLMConfigState",
    "SpaceModelConfig",
    "SqlLLMClient",
]