"""Module tests for ``tutor``: LLM client, circuit breaker, ladder, API.

No test touches the network: the gateway adapter is exercised through
``httpx.MockTransport`` and the client through an injected fake gateway.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from app.adapters.llm_gateway import (
    EmbeddingResult,
    GatewayConfig,
    GatewayError,
    GatewayHealth,
    LLMGatewayAdapter,
)
from app.kernel.config.registry import ConfigRegistry
from app.kernel.context import ServiceRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import (
    CachePolicy,
    CostClass,
    EmbedPurpose,
    LLMResponse,
    Message,
    TaskType,
)
from app.kernel.errors import AppError, Forbidden
from app.modules.tutor.billing import compute_cost, lookup_price, month_key
from app.modules.tutor.circuit import (
    CircuitBreakerManager,
    MemoryCircuitStore,
    RedisCircuitStore,
    build_circuit_store,
)
from app.modules.tutor.contracts import (
    LadderAction,
    Policy,
    ProgressReason,
    SolutionView,
    TurnInput,
    TurnRole,
)
from app.modules.tutor.ladder import HintLadder, LadderConfig, level_index
from app.modules.tutor.llm_client import SqlLLMClient
from app.modules.tutor.pii import ScrubOutcome, enforce_pii_policy
from app.modules.tutor.progress import ProgressDetector, TurnSnapshot
from app.modules.tutor.prompts import DEGRADED_REPLY, PROMPT_VERSION
from app.modules.tutor.service import DefaultTutorService
from app.modules.tutor.models import TutorSession, TutorTurn  # noqa: F401 - register tables

# --------------------------------------------------------------------- helpers
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def make_ctx(*, space_id: UUID | None = None, user_id: UUID | None = None, role="owner") -> RequestContext:
    return RequestContext(
        user_id=user_id or uuid4(),
        space_id=space_id or uuid4(),
        role=role,
        request_id="test-request",
        trace_id="test-trace",
    )


def make_response(
    *,
    content: str = "好的，我们一步一步来。",
    model: str = "model-x",
    provider: str | None = "vendor-x",
    input_tokens: int = 100,
    output_tokens: int = 50,
) -> LLMResponse:
    return LLMResponse(
        content=content,
        model=model,
        provider=provider,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=12,
        finish_reason="stop",
    )


@dataclass
class FakeGateway:
    """Duck-typed replacement for ``LLMGatewayAdapter``; records every call."""

    script: list[Any] = field(default_factory=list)
    embed_script: list[Any] = field(default_factory=list)
    response: LLMResponse = field(default_factory=make_response)
    calls: list[dict[str, Any]] = field(default_factory=list)
    embed_calls: list[dict[str, Any]] = field(default_factory=list)
    probe_result: GatewayHealth = field(
        default_factory=lambda: GatewayHealth(reachable=True, models=("model-x",))
    )

    async def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(dict(kwargs))
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            if callable(item):
                return item()
            return item
        return self.response

    async def embed(self, *, model: str, texts: list[str], purpose: str, request_id: str | None = None) -> EmbeddingResult:
        self.embed_calls.append({"model": model, "texts": list(texts), "purpose": purpose})
        if self.embed_script:
            item = self.embed_script.pop(0)
            if isinstance(item, Exception):
                raise item
            if callable(item):
                return item()
            return item
        return EmbeddingResult(
            vectors=[[0.1, 0.2, 0.3] for _ in texts],
            model=model,
            provider="vendor-embed",
            input_tokens=len(texts) * 5,
            latency_ms=7,
        )

    async def probe(self) -> GatewayHealth:
        return self.probe_result


@dataclass
class SlowGateway(FakeGateway):
    """Gateway that yields to the event loop, so a second call can race the first."""

    delay: float = 0.02

    async def chat(self, **kwargs: Any) -> LLMResponse:
        await asyncio.sleep(self.delay)
        return await super().chat(**kwargs)


@dataclass
class SlowEmbedGateway(SlowGateway):
    """Same trick for the embedding path."""

    async def embed(self, **kwargs: Any) -> EmbeddingResult:
        await asyncio.sleep(self.delay)
        return await super().embed(**kwargs)


class FakeScrubber:
    """Records what the client sent to the scrubber before the adapter."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def scrub(self, ctx: RequestContext, text: str) -> ScrubOutcome:
        self.calls.append(text)
        scrubbed = text.replace("13800000000", "[PII:PHONE]")
        count = 1 if scrubbed != text else 0
        return ScrubOutcome(text=scrubbed, pii_found=bool(count), mapping_count=count)

    def restore(self, ctx: RequestContext, text: str) -> str:
        return text


def build_client(
    db: Any,
    config: ConfigRegistry,
    gateway: FakeGateway,
    *,
    breaker: CircuitBreakerManager | None = None,
    scrubber: Any | None = None,
) -> SqlLLMClient:
    return SqlLLMClient(
        "http://gateway.test",
        db=db,
        config=config,
        gateway=gateway,
        breaker=breaker,
        scrubber=scrubber if scrubber is not None else FakeScrubber(),
        probe_on_startup=False,
        cache_size=16,
    )


def llm_override(config: ConfigRegistry, space_id: UUID, **values: Any) -> None:
    base = {"model_alias": "tutor_main", "fallback_alias": None, "temperature": 0.3}
    base.update(values)
    config.set_override(space_id, "llm", base)


def tutor_override(config: ConfigRegistry, space_id: UUID, **values: Any) -> None:
    """Ladder knobs live in ``tutor`` — a different section from ``llm``."""

    config.set_override(space_id, "tutor", values)


@pytest.fixture
def config() -> ConfigRegistry:
    return ConfigRegistry()


# =========================================================== ProgressDetector
class TestProgressDetector:
    def test_same_error_twice_hits(self) -> None:
        detector = ProgressDetector()
        previous = TurnSnapshot.build(error_type="concept_confusion")
        current = TurnSnapshot.build(error_type="concept_confusion")
        verdict = detector.detect(previous, current)
        assert verdict.no_progress is True
        assert ProgressReason.SAME_ERROR_TWICE in verdict.reasons

    def test_different_error_type_does_not_hit(self) -> None:
        detector = ProgressDetector()
        verdict = detector.detect(
            TurnSnapshot.build(error_type="concept_confusion"),
            TurnSnapshot.build(error_type="calculation_slip"),
        )
        assert ProgressReason.SAME_ERROR_TWICE not in verdict.reasons
        assert verdict.no_progress is False

    def test_no_new_steps_hits(self) -> None:
        detector = ProgressDetector()
        previous = TurnSnapshot.build(step_records=[{"id": "a"}, {"id": "b"}])
        current = TurnSnapshot.build(step_records=[{"id": "a"}])
        verdict = detector.detect(previous, current)
        assert ProgressReason.NO_NEW_STEPS in verdict.reasons

    def test_new_step_does_not_hit(self) -> None:
        detector = ProgressDetector()
        previous = TurnSnapshot.build(step_records=[{"id": "a"}])
        current = TurnSnapshot.build(step_records=[{"id": "a"}, {"id": "b"}])
        verdict = detector.detect(previous, current)
        assert ProgressReason.NO_NEW_STEPS not in verdict.reasons

    def test_over_time_hits_when_not_submitted(self) -> None:
        detector = ProgressDetector()
        verdict = detector.detect(
            None,
            TurnSnapshot.build(duration_ms=90_000, expected_duration_ms=30_000, submitted=False),
        )
        assert ProgressReason.OVER_TIME in verdict.reasons

    def test_over_time_miss_when_submitted(self) -> None:
        detector = ProgressDetector()
        verdict = detector.detect(
            None,
            TurnSnapshot.build(duration_ms=90_000, expected_duration_ms=30_000, submitted=True),
        )
        assert ProgressReason.OVER_TIME not in verdict.reasons

    def test_escalates_only_after_two_consecutive_hits(self) -> None:
        detector = ProgressDetector()
        first = detector.detect(TurnSnapshot.build(error_type="x"), TurnSnapshot.build(error_type="x"), streak=0)
        assert first.no_progress is True
        assert first.escalated is False
        second = detector.detect(
            TurnSnapshot.build(error_type="x"),
            TurnSnapshot.build(error_type="x"),
            streak=first.streak,
        )
        assert second.streak == 2
        assert second.escalated is True


# ====================================================================== Ladder
class TestHintLadder:
    def setup_method(self) -> None:
        self.ladder = HintLadder()

    def test_l0_to_l1_is_only_offered_without_consent(self) -> None:
        decision = self.ladder.on_no_progress(
            "L0", streak=2, config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=2)
        )
        assert decision.action is LadderAction.OFFER
        assert decision.next_level == "L1"
        assert decision.requires_consent is True

    def test_l0_to_l1_auto_escalates_when_auto_hint_on(self) -> None:
        decision = self.ladder.on_no_progress(
            "L0",
            streak=2,
            config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=2),
            auto_hint=True,
        )
        assert decision.action is LadderAction.ESCALATE
        assert decision.next_level == "L1"

    def test_l1_to_l2_blocked_when_policy_is_capped(self) -> None:
        decision = self.ladder.on_no_progress(
            "L1", streak=2, config=LadderConfig(policy=Policy.CAPPED_L1.value, max_hint_level=2)
        )
        assert decision.action is LadderAction.STAY
        assert decision.reason == "policy_capped_L1"

    def test_l1_to_l2_blocked_when_max_hint_level_too_low(self) -> None:
        decision = self.ladder.on_no_progress(
            "L1", streak=2, config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=1)
        )
        assert decision.action is LadderAction.STAY
        assert decision.reason == "max_hint_level_lt_2"

    def test_l1_to_l2_escalates_when_both_conditions_hold(self) -> None:
        decision = self.ladder.on_no_progress(
            "L1", streak=2, config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=2)
        )
        assert decision.action is LadderAction.ESCALATE
        assert decision.next_level == "L2"

    def test_l2_to_l3_requires_consent(self) -> None:
        offered = self.ladder.on_no_progress(
            "L2", streak=2, config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=3)
        )
        assert offered.action is LadderAction.OFFER
        assert offered.requires_consent is True
        accepted = self.ladder.on_consent(
            "L2", config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=3)
        )
        assert accepted.action is LadderAction.ESCALATE
        assert accepted.next_level == "L3"
        assert accepted.force_e3 is True

    def test_l4_requires_request_and_max_hint_level(self) -> None:
        closed = self.ladder.on_consent(
            "L2",
            config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=3),
            target_level="L4",
        )
        assert closed.action is LadderAction.STAY
        assert closed.reason == "l4_not_enabled_for_space"

        opened = self.ladder.on_consent(
            "L2",
            config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=4),
            target_level="L4",
        )
        assert opened.action is LadderAction.ESCALATE
        assert opened.next_level == "L4"
        assert opened.force_e3 is True

    def test_l4_is_single_use(self) -> None:
        decision = self.ladder.on_consent(
            "L4",
            config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=4),
            target_level="L4",
        )
        assert decision.action is LadderAction.STAY
        assert decision.reason == "l4_already_used"

    def test_decline_suppresses_further_offers(self) -> None:
        decision = self.ladder.on_no_progress(
            "L0",
            streak=5,
            config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=2),
            declined=True,
        )
        assert decision.action is LadderAction.STAY
        assert decision.reason == "declined_by_learner"

    def test_satisfied_rubric_downgrades_to_l0(self) -> None:
        from app.modules.tutor.contracts import RubricVerdict

        verdict = RubricVerdict(
            root_cause_match=True,
            path_coherent=True,
            confidence=0.9,
            satisfied=True,
        )
        decision = self.ladder.on_progress(
            "L2",
            config=LadderConfig(policy=Policy.ADAPTIVE_L0L3.value, max_hint_level=3),
            rubric=verdict,
        )
        assert decision.action is LadderAction.DOWNGRADE
        assert decision.next_level == "L0"


# =================================================================== Circuit
class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class TestCircuitBreaker:
    async def test_three_consecutive_failures_open_then_half_open_then_closed(self) -> None:
        clock = FakeClock()
        breaker = CircuitBreakerManager(MemoryCircuitStore(), clock=clock)
        key = "provider:vendor-x"

        # --- three consecutive failures -> Open -------------------------------
        for _ in range(3):
            decision = await breaker.acquire(key, "tutor_main")
            assert decision.allowed is True
            await breaker.record_failure(key, "tutor_main")
        snapshot = await breaker.snapshot(key)
        assert snapshot.state == "open"
        denied = await breaker.acquire(key, "tutor_main")
        assert denied.allowed is False
        assert denied.state == "open"

        # --- 30 minutes later -> HalfOpen, exactly one probe -----------------
        clock.advance(30 * 60 + 1)
        probe = await breaker.acquire(key, "tutor_main")
        assert probe.allowed is True
        assert probe.probe is True
        assert probe.state == "half_open"
        second = await breaker.acquire(key, "tutor_main")
        assert second.allowed is False, "HalfOpen must allow only one probe"

        # --- probe success -> Closed -----------------------------------------
        await breaker.record_success(key, "tutor_main")
        snapshot = await breaker.snapshot(key)
        assert snapshot.state == "closed"
        assert snapshot.consecutive_failures == 0
        assert (await breaker.acquire(key, "tutor_main")).allowed is True

    async def test_half_open_failure_backs_off_to_cap(self) -> None:
        clock = FakeClock()
        breaker = CircuitBreakerManager(
            MemoryCircuitStore(),
            clock=clock,
            open_minutes=30,
            backoff_base_minutes=60,
            backoff_cap_minutes=240,
        )
        key = "provider:vendor-y"
        for _ in range(3):
            await breaker.record_failure(key, "tutor_main")
        assert (await breaker.snapshot(key)).state == "open"

        clock.advance(30 * 60 + 1)
        await breaker.acquire(key, "tutor_main")  # take the probe
        await breaker.record_failure(key, "tutor_main")  # probe failed
        snapshot = await breaker.snapshot(key)
        assert snapshot.state == "open"
        assert snapshot.backoff_minutes == 60

        # 60 min later, fail the probe again -> 120 minutes.
        clock.advance(60 * 60 + 1)
        await breaker.acquire(key, "tutor_main")
        await breaker.record_failure(key, "tutor_main")
        assert (await breaker.snapshot(key)).backoff_minutes == 120

        # 120 min later -> 240.
        clock.advance(120 * 60 + 1)
        await breaker.acquire(key, "tutor_main")
        await breaker.record_failure(key, "tutor_main")
        assert (await breaker.snapshot(key)).backoff_minutes == 240

        # 240 min later -> still capped at 240.
        clock.advance(240 * 60 + 1)
        await breaker.acquire(key, "tutor_main")
        await breaker.record_failure(key, "tutor_main")
        assert (await breaker.snapshot(key)).backoff_minutes == 240

    async def test_sliding_window_failure_rate_opens(self) -> None:
        clock = FakeClock()
        breaker = CircuitBreakerManager(
            MemoryCircuitStore(),
            clock=clock,
            consecutive_threshold=10_000,  # isolate the window rule
            min_samples=20,
            window_seconds=300,
            failure_rate_threshold=0.5,
        )
        key = "alias:tutor_main"
        for _ in range(19):
            await breaker.record_failure(key, "tutor_main")
            clock.advance(1)
        assert (await breaker.snapshot(key)).state == "closed", "19 samples is below the minimum"
        await breaker.record_failure(key, "tutor_main")
        assert (await breaker.snapshot(key)).state == "open"

    async def test_samples_outside_window_do_not_count(self) -> None:
        clock = FakeClock()
        breaker = CircuitBreakerManager(
            MemoryCircuitStore(),
            clock=clock,
            consecutive_threshold=10_000,
            min_samples=20,
            window_seconds=300,
        )
        key = "alias:slow"
        for _ in range(20):
            await breaker.record_failure(key, "tutor_main")
            clock.advance(20)  # 400s total: the first samples expire
        snapshot = await breaker.snapshot(key)
        assert len(snapshot.windows["tutor_main"]) < 20
        assert snapshot.state == "closed"

    async def test_latency_alone_never_trips_breaker(self) -> None:
        clock = FakeClock()
        breaker = CircuitBreakerManager(MemoryCircuitStore(), clock=clock)
        key = "provider:fast"
        for _ in range(5):
            await breaker.record_success(key, "tutor_main")
        assert (await breaker.snapshot(key)).state == "closed"


class TestCircuitStore:
    async def test_redis_store_survives_a_restart(self) -> None:
        fake_redis = FakeRedis()
        clock = FakeClock()
        breaker = CircuitBreakerManager(RedisCircuitStore(fake_redis), clock=clock)
        for _ in range(3):
            await breaker.record_failure("provider:vendor-z", "tutor_main")
        assert (await breaker.snapshot("provider:vendor-z")).state == "open"

        # A restart is a brand-new manager with an empty in-process cache.
        restarted = CircuitBreakerManager(RedisCircuitStore(fake_redis), clock=clock)
        assert (await restarted.snapshot("provider:vendor-z")).state == "open", (
            "Redis mode must keep the breaker state across restarts"
        )
        states = await restarted.states()
        assert states["provider:vendor-z"]["state"] == "open"
        assert states["provider:vendor-z"]["retry_after_seconds"] > 0

    async def test_redis_failure_degrades_to_memory_semantics(self) -> None:
        class BrokenRedis(FakeRedis):
            async def get(self, key):  # type: ignore[override]
                raise RuntimeError("redis down")

            async def set(self, key, value, ex=None):  # type: ignore[override]
                raise RuntimeError("redis down")

        clock = FakeClock()
        breaker = CircuitBreakerManager(RedisCircuitStore(BrokenRedis()), clock=clock)
        for _ in range(3):
            await breaker.record_failure("provider:x", "tutor_main")
        # The in-process cache still protects this worker.
        assert (await breaker.snapshot("provider:x")).state == "open"

    def test_build_circuit_store_falls_back_to_memory(self) -> None:
        from app.kernel.config.settings import Settings

        memory = build_circuit_store(None)
        assert isinstance(memory, MemoryCircuitStore)
        # redis is not a project dependency: an unreachable/absent client must
        # not break startup, it must degrade to in-process state.
        settings = Settings(env="test", redis_url="redis://127.0.0.1:6379/0")
        store = build_circuit_store(settings)
        assert isinstance(store, (MemoryCircuitStore, RedisCircuitStore))


class FakeRedis:
    """Minimal async Redis shape used by ``RedisCircuitStore``."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.data[key] = value

    def scan_iter(self, match: str | None = None):
        async def generator():
            for key in list(self.data.keys()):
                yield key

        return generator()


# ================================================================== LLMClient
class CountingConfig(ConfigRegistry):
    """ConfigRegistry that records every ``get``/``snapshot`` for perf asserts."""

    def __init__(self) -> None:
        super().__init__()
        self.get_calls: list[str] = []
        self.snapshot_calls = 0

    def get(self, space_id: Any, section: str, default: Any = None) -> Any:  # noqa: ANN401
        self.get_calls.append(str(section))
        return super().get(space_id, section, default)

    def snapshot(self, space_id: Any = None) -> dict[str, Any]:  # noqa: ANN401
        self.snapshot_calls += 1
        return super().snapshot(space_id)


class GetOnlyConfig:
    """Config adapter without ``snapshot()``: exercises the per-section cache."""

    def __init__(self, registry: ConfigRegistry) -> None:
        self._registry = registry
        self.get_calls: list[str] = []

    def get(self, space_id: Any, section: str, default: Any = None) -> Any:  # noqa: ANN401
        self.get_calls.append(str(section))
        return self._registry.get(space_id, section, default)


def four_messages() -> list[Message]:
    return [
        Message(role="system", content="你是耐心的导师"),
        Message(role="user", content="第一题不会，电话 13800000000"),
        Message(role="assistant", content="先说说你想到哪一步了"),
        Message(role="user", content="我的手机号还是 13800000000"),
    ]


class TestLLMClient:
    async def test_cost_accounting_writes_tokens_and_credits(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        config.set_override(
            ctx.space_id,
            "pricing",
            # RMB credits per **million** tokens (project book 1315).
            {"vendor-x/model-x": {"in": 1.0, "out": 2.0}},
        )
        gateway = FakeGateway()
        client = build_client(db, config, gateway)

        response = await client.chat(
            ctx, [Message(role="user", content="解释一下导数")], task_type=TaskType.TUTOR_MAIN
        )

        # 100 input @1e6 credits/1M + 50 output @2e6/1M = 0.0002
        assert response.input_tokens == 100
        assert response.output_tokens == 50
        assert response.cost_credits == pytest.approx(0.0002)

        from sqlalchemy import select

        from app.modules.tutor.models import LLMCallLog, SpaceCostMonthly

        async with db.session() as session:
            logs = (await session.execute(select(LLMCallLog))).scalars().all()
            usage = (await session.execute(select(SpaceCostMonthly))).scalars().all()
        assert len(logs) == 1
        assert logs[0].task_type == "tutor_main"
        assert logs[0].cost_class == "text"
        assert logs[0].input_tokens == 100
        assert logs[0].cost_credits == pytest.approx(0.0002)
        assert logs[0].provider == "vendor-x"
        assert logs[0].prompt_version == PROMPT_VERSION
        assert logs[0].pii_scrubbed is True
        assert logs[0].circuit_state == "closed"
        assert len(usage) == 1
        assert usage[0].month == month_key()
        assert usage[0].used_credits == pytest.approx(0.0002)

    async def test_unpriced_call_stores_null_never_zero(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        gateway = FakeGateway()
        client = build_client(db, config, gateway)

        response = await client.chat(
            ctx, [Message(role="user", content="x")], task_type=TaskType.CLASSIFY
        )
        assert response.cost_credits is None
        assert lookup_price({}, provider="p", model="m", task_type="t") is None
        assert compute_cost(None, input_tokens=10, output_tokens=10) is None

    async def test_budget_exceeded_rejects_call(self, db, config: ConfigRegistry) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        config.set_override(
            ctx.space_id,
            "budget",
            {"monthly_credits": {"text": 0.0}, "on_exceed": "reject"},
        )
        gateway = FakeGateway()
        client = build_client(db, config, gateway)

        with pytest.raises(AppError) as error:
            await client.chat(
                ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
            )
        assert error.value.code == "budget_exceeded"
        assert error.value.status_code == 402
        assert gateway.calls == []

    async def test_budget_degrade_switches_to_cheap_alias(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        config.set_override(
            ctx.space_id,
            "budget",
            {"monthly_credits": {"text": 0.0}, "on_exceed": "degrade_to_free_tier"},
        )
        gateway = FakeGateway()
        client = build_client(db, config, gateway)

        response = await client.chat(
            ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
        )
        assert gateway.calls[0]["model"] == "tutor_lite"
        assert response.fallback_from == "tutor_main"

    async def test_circuit_opens_after_repeated_5xx_and_fails_friendly(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        clock = FakeClock()
        breaker = CircuitBreakerManager(MemoryCircuitStore(), clock=clock)
        # Pre-open both alias circuits: nothing may be attempted.
        for alias in ("tutor_main", "tutor_lite"):
            for _ in range(3):
                await breaker.record_failure(f"alias:{alias}", "tutor_main")
        gateway = FakeGateway()
        client = build_client(db, config, gateway, breaker=breaker)

        with pytest.raises(AppError) as error:
            await client.chat(
                ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
            )
        assert error.value.code == "llm_unavailable"
        assert gateway.calls == []
        assert "circuit_open" in " ".join(error.value.details["attempted"])

    async def test_retryable_error_retries_once_with_same_request_id(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        gateway = FakeGateway(
            script=[
                GatewayError("boom", status=500, retryable=True),
                make_response(),
            ]
        )
        client = build_client(db, config, gateway)
        response = await client.chat(
            ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
        )
        assert response.content
        assert len(gateway.calls) == 2
        assert gateway.calls[0]["request_id"] == gateway.calls[1]["request_id"]

    async def test_non_retryable_4xx_does_not_retry(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        gateway = FakeGateway(script=[GatewayError("bad", status=400, retryable=False)])
        client = build_client(db, config, gateway)
        with pytest.raises(AppError) as error:
            await client.chat(
                ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
            )
        assert error.value.code == "llm_bad_request"
        assert error.value.status_code == 502
        assert len(gateway.calls) == 1, "4xx must not be retried"

    async def test_cache_key_contains_space_task_and_prompt_version(
        self, db, config: ConfigRegistry
    ) -> None:
        space_a = uuid4()
        space_b = uuid4()
        llm_override(config, space_a)
        llm_override(config, space_b)
        gateway = FakeGateway()
        client = build_client(db, config, gateway)
        messages = [Message(role="user", content="这段代码的复杂度是多少")]

        first = await client.chat(
            make_ctx(space_id=space_a),
            messages,
            task_type=TaskType.CLASSIFY,
            temperature=0.0,
            cache_policy=CachePolicy.EXACT,
        )
        assert first.cached is False
        key = client.build_cache_key(
            space_id=space_a,
            task_type=TaskType.CLASSIFY,
            prompt_version="v-test",
            messages=messages,
            model_alias="tutor_main",
            temperature=0.0,
            max_tokens=None,
            json_schema=None,
        )
        assert str(space_a) in key
        assert "classify" in key
        assert "v-test" in key

        second = await client.chat(
            make_ctx(space_id=space_a),
            messages,
            task_type=TaskType.CLASSIFY,
            temperature=0.0,
            cache_policy=CachePolicy.EXACT,
        )
        assert second.cached is True
        assert len(gateway.calls) == 1, "same space+task+prompt must hit the cache"

        third = await client.chat(
            make_ctx(space_id=space_b),
            messages,
            task_type=TaskType.CLASSIFY,
            temperature=0.0,
            cache_policy=CachePolicy.EXACT,
        )
        assert third.cached is False, "cache must never cross spaces"
        assert len(gateway.calls) == 2

    async def test_tutor_dialogue_is_never_cached(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        gateway = FakeGateway()
        client = build_client(db, config, gateway)
        for _ in range(2):
            await client.chat(
                ctx,
                [Message(role="user", content="同一句话")],
                task_type=TaskType.TUTOR_MAIN,
                temperature=0.0,
                cache_policy=CachePolicy.EXACT,
            )
        assert len(gateway.calls) == 2

    async def test_pii_is_scrubbed_before_the_adapter(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        gateway = FakeGateway()
        scrubber = FakeScrubber()
        client = build_client(db, config, gateway, scrubber=scrubber)

        await client.chat(
            ctx,
            [Message(role="user", content="我的手机号是 13800000000，帮我看看这题")],
            task_type=TaskType.TUTOR_MAIN,
        )
        assert scrubber.calls, "scrubber must run before the gateway"
        sent = gateway.calls[0]["messages"][0]["content"]
        assert "13800000000" not in sent
        assert "[PII:PHONE]" in sent

    async def test_pii_policy_assertion_rejects_unscrubbed_payload(self) -> None:
        with pytest.raises(AppError) as error:
            enforce_pii_policy(policy={"scrub_required": True}, scrubbed=False)
        assert error.value.code == "pii_not_scrubbed"

    async def test_embedding_batches_at_most_100_and_costs_embedding(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id, embedding={"model_alias": "embed-x", "batch_size": 500})
        config.set_override(
            ctx.space_id,
            "pricing",
            {"vendor-embed/embed-x": {"in": 1.0, "out": 0.0}},
        )
        gateway = FakeGateway()
        client = build_client(db, config, gateway)

        vectors = await client.embed(
            ctx, [f"text-{index}" for index in range(250)], purpose=EmbedPurpose.DOCUMENT
        )
        assert len(vectors) == 250
        assert [len(call["texts"]) for call in gateway.embed_calls] == [100, 100, 50]

        from sqlalchemy import select

        from app.modules.tutor.models import LLMCallLog, SpaceCostMonthly

        async with db.session() as session:
            logs = (await session.execute(select(LLMCallLog))).scalars().all()
            usage = (await session.execute(select(SpaceCostMonthly))).scalars().all()
        assert {log.cost_class for log in logs} == {"embedding"}
        assert len(logs) == 3
        assert [row.cost_class for row in usage] == ["embedding"]
        # 100 texts * 5 tokens = 500 input tokens per batch @1 credit/1M
        assert usage[0].used_credits == pytest.approx((500 + 500 + 250) / 1_000_000)

    # ------------------------------------------------- config read hoisting
    # Before the fix a 4-message chat called ``config.get`` 12 times
    # (pii_policy 5×, llm 3×, budget 3×, pricing 1×): each message re-read and
    # deep-copied its section. One call must now resolve the config once.
    async def test_chat_reads_config_once_for_four_messages(
        self, db, config: ConfigRegistry
    ) -> None:
        counted = CountingConfig()
        ctx = make_ctx()
        llm_override(counted, ctx.space_id)
        counted.set_override(ctx.space_id, "pii_policy", {"scrub_required": True})
        gateway = FakeGateway()
        scrubber = FakeScrubber()
        client = build_client(db, counted, gateway, scrubber=scrubber)

        response = await client.chat(
            ctx, four_messages(), task_type=TaskType.TUTOR_MAIN
        )

        assert response.content
        # One snapshot covers llm / pii_policy / budget / pricing; the egress
        # gate is not bound in this isolated client, so no extra get at all.
        assert counted.snapshot_calls == 1
        assert len(counted.get_calls) <= 3, counted.get_calls
        # Scrubbing still runs once per message (PII semantics unchanged).
        assert len(scrubber.calls) == 4

        from sqlalchemy import select

        from app.modules.tutor.models import LLMCallLog

        async with db.session() as session:
            logs = (await session.execute(select(LLMCallLog))).scalars().all()
        assert len(logs) == 1
        assert logs[0].pii_scrubbed is True

    async def test_chat_reads_external_egress_once_when_gate_is_bound(
        self, db, config: ConfigRegistry
    ) -> None:
        from app.modules.platform.contracts import bind_egress_policy
        from app.modules.platform.egress import ConfigEgressPolicy

        counted = CountingConfig()
        bind_egress_policy(counted, ConfigEgressPolicy(counted))
        ctx = make_ctx()
        llm_override(counted, ctx.space_id)
        counted.set_override(ctx.space_id, "pii_policy", {"scrub_required": True})
        client = build_client(db, counted, FakeGateway())

        await client.chat(ctx, four_messages(), task_type=TaskType.TUTOR_MAIN)

        counts = Counter(counted.get_calls)
        # The platform gate reads external_egress exactly once per call; every
        # other section comes from the single snapshot.
        assert counts["external_egress"] == 1
        assert counts["pii_policy"] <= 1
        assert counts["llm"] <= 1
        assert counted.snapshot_calls == 1
        assert len(counted.get_calls) <= 3, counted.get_calls

    async def test_chat_caches_each_config_section_without_snapshot(
        self, db, config: ConfigRegistry
    ) -> None:
        """A ``get``-only config adapter reads every section at most once."""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        config.set_override(ctx.space_id, "pii_policy", {"scrub_required": True})
        get_only = GetOnlyConfig(config)
        client = build_client(db, get_only, FakeGateway())

        await client.chat(ctx, four_messages(), task_type=TaskType.TUTOR_MAIN)

        counts = Counter(get_only.get_calls)
        assert counts["llm"] == 1
        assert counts["pii_policy"] == 1
        assert counts["budget"] == 1
        assert counts["pricing"] == 1
        assert len(get_only.get_calls) == 4
        assert counts["external_egress"] == 0

    async def test_pii_scrubbing_stays_per_message_and_unchanged(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        config.set_override(ctx.space_id, "pii_policy", {"scrub_required": True})
        gateway = FakeGateway()
        scrubber = FakeScrubber()
        client = build_client(db, config, gateway, scrubber=scrubber)
        messages = [
            Message(role="user", content=f"第{index}题，电话 13800000000")
            for index in range(1, 5)
        ]

        await client.chat(ctx, messages, task_type=TaskType.TUTOR_MAIN)

        # Every message still goes through the scrubber exactly once.
        assert scrubber.calls == [message.content for message in messages]
        assert gateway.calls[0]["messages"] == [
            {
                "role": message.role,
                "content": message.content.replace("13800000000", "[PII:PHONE]"),
            }
            for message in messages
        ]

    async def test_embed_reads_config_once_for_all_texts(
        self, db, config: ConfigRegistry
    ) -> None:
        counted = CountingConfig()
        ctx = make_ctx()
        llm_override(
            counted, ctx.space_id, embedding={"model_alias": "embed-x", "batch_size": 100}
        )
        counted.set_override(ctx.space_id, "pii_policy", {"scrub_required": True})
        gateway = FakeGateway()
        scrubber = FakeScrubber()
        client = build_client(db, counted, gateway, scrubber=scrubber)

        texts = [f"我的手机号 13800000000 第{index}条" for index in range(250)]
        vectors = await client.embed(ctx, texts, purpose=EmbedPurpose.DOCUMENT)

        assert len(vectors) == 250
        # Before the fix: 260 config.get (pii_policy once per text!). Now one.
        assert counted.snapshot_calls == 1
        assert len(counted.get_calls) <= 3, counted.get_calls
        # Scrubbing still runs per text and every batch leaves scrubbed.
        assert len(scrubber.calls) == 250
        for call in gateway.embed_calls:
            assert all("13800000000" not in text for text in call["texts"])
            assert all("[PII:PHONE]" in text for text in call["texts"])

    # -------------------------------------------------- breaker / embed retry
    async def test_breaker_counts_one_failure_per_logical_call(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        clock = FakeClock()
        breaker = CircuitBreakerManager(MemoryCircuitStore(), clock=clock)
        failure = GatewayError("boom", status=500, retryable=True)
        gateway = FakeGateway(script=[failure] * 6)
        client = build_client(db, config, gateway, breaker=breaker)

        # Each failed chat is 2 HTTP attempts (one idempotent retry) but exactly
        # one logical failure: the 3-failure threshold is not reached early.
        for expected in (1, 2):
            with pytest.raises(AppError) as error:
                await client.chat(
                    ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
                )
            assert error.value.code == "llm_unavailable"
            snapshot = await breaker.snapshot("alias:tutor_main")
            assert snapshot.consecutive_failures == expected
            assert snapshot.state == "closed"
        assert len(gateway.calls) == 4

        with pytest.raises(AppError):
            await client.chat(
                ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
            )
        snapshot = await breaker.snapshot("alias:tutor_main")
        assert snapshot.consecutive_failures == 3
        assert snapshot.state == "open"

        # Open circuit: the 4th logical call sends nothing to the gateway.
        sent_before = len(gateway.calls)
        with pytest.raises(AppError) as error:
            await client.chat(
                ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
            )
        assert error.value.code == "llm_unavailable"
        assert len(gateway.calls) == sent_before
        assert "circuit_open" in " ".join(error.value.details["attempted"])

    async def test_embed_retry_skips_batches_already_embedded(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(
            config, ctx.space_id, embedding={"model_alias": "embed-x", "batch_size": 100}
        )
        config.set_override(
            ctx.space_id,
            "pricing",
            {"vendor-embed/embed-x": {"in": 1.0, "out": 0.0}},
        )
        first_batch = EmbeddingResult(
            vectors=[[0.1, 0.2, 0.3] for _ in range(100)],
            model="embed-x",
            provider="vendor-embed",
            input_tokens=500,
            latency_ms=7,
        )
        gateway = FakeGateway(
            embed_script=[
                first_batch,
                GatewayError("boom", status=500, retryable=True),
                GatewayError("boom", status=500, retryable=True),
            ]
        )
        client = build_client(db, config, gateway)
        texts = [f"text-{index}" for index in range(250)]

        # Attempt 1: batch#1 succeeds, batch#2 fails (and retries once).
        with pytest.raises(AppError) as error:
            await client.embed(ctx, texts, purpose=EmbedPurpose.DOCUMENT)
        assert error.value.code == "llm_unavailable"
        assert [len(call["texts"]) for call in gateway.embed_calls] == [100, 100, 100]

        # Attempt 2: batch#1 is replayed from the cache, only #2/#3 are sent.
        vectors = await client.embed(ctx, texts, purpose=EmbedPurpose.DOCUMENT)
        assert len(vectors) == 250
        assert [len(call["texts"]) for call in gateway.embed_calls] == [
            100,
            100,
            100,
            100,
            50,
        ]
        sent = Counter(text for call in gateway.embed_calls for text in call["texts"])
        assert sent["text-0"] == 1, "batch#1 must not be re-sent on retry"
        # batch#2 failed twice in attempt 1 (same request_id) and once in
        # attempt 2; batch#3 is only sent by the second attempt.
        assert sent["text-100"] == 3
        assert sent["text-249"] == 1

        from sqlalchemy import select

        from app.modules.tutor.models import LLMCallLog, SpaceCostMonthly

        async with db.session() as session:
            logs = (await session.execute(select(LLMCallLog))).scalars().all()
            usage = (await session.execute(select(SpaceCostMonthly))).scalars().all()
        billed = [log for log in logs if log.status == "ok"]
        assert len(billed) == 3, "each batch must be billed exactly once"
        assert sum(float(log.cost_credits) for log in billed) == pytest.approx(
            0.00125
        )
        assert usage[0].used_credits == pytest.approx(0.00125)
        assert any(log.status == "cached" for log in logs)

    async def test_health_does_not_raise_when_gateway_probe_fails(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        gateway = FakeGateway(probe_result=GatewayHealth(reachable=False, error="down"))
        client = build_client(db, config, gateway)
        health = await client.health()
        assert health.gateway_reachable is False
        assert health.degraded is True

    async def test_startup_probe_failure_does_not_raise(
        self, db, config: ConfigRegistry
    ) -> None:
        gateway = FakeGateway(probe_result=GatewayHealth(reachable=False, error="down"))
        client = SqlLLMClient(
            "http://gateway.test",
            db=db,
            config=config,
            gateway=gateway,
            probe_on_startup=True,
        )
        await client.startup()  # must not raise

    # ------------------------------------------------------------------
    # 2026-12-12 修复：默认档位别名不是真实模型名，直接外发会被网关 400
    # ------------------------------------------------------------------

    def test_builtin_alias_is_resolved_to_default_model(self) -> None:
        settings = SimpleNamespace(gateway_default_model="qwen-plus")
        client = SqlLLMClient(
            "http://gateway.test",
            settings=settings,
            gateway=FakeGateway(),
            probe_on_startup=False,
        )
        assert client._model_name("tutor_economy") == "qwen-plus"
        assert client._model_name("tutor_lite") == "qwen-plus"

    def test_real_model_name_is_kept(self) -> None:
        settings = SimpleNamespace(gateway_default_model="qwen-plus")
        client = SqlLLMClient(
            "http://gateway.test",
            settings=settings,
            gateway=FakeGateway(),
            probe_on_startup=False,
        )
        assert client._model_name("qwen-max") == "qwen-max"

    def test_custom_name_is_kept_even_with_default(self) -> None:
        settings = SimpleNamespace(gateway_default_model="qwen-plus")
        client = SqlLLMClient(
            "http://gateway.test",
            settings=settings,
            gateway=FakeGateway(),
            probe_on_startup=False,
        )
        assert client._model_name("internal-llm-7b") == "internal-llm-7b"

    def test_alias_is_kept_without_default_model(self) -> None:
        client = SqlLLMClient(
            "http://gateway.test",
            gateway=FakeGateway(),
            probe_on_startup=False,
        )
        assert client._model_name("tutor_economy") == "tutor_economy"

    def test_probed_model_name_wins_over_default(self) -> None:
        settings = SimpleNamespace(gateway_default_model="qwen-plus")
        client = SqlLLMClient(
            "http://gateway.test",
            settings=settings,
            gateway=FakeGateway(),
            probe_on_startup=False,
        )
        client._gateway_state["models"] = ("tutor_economy",)
        assert client._model_name("tutor_economy") == "tutor_economy"

    async def test_chat_sends_resolved_model_to_gateway(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)  # model_alias = tutor_main（档位别名）
        gateway = FakeGateway()
        client = SqlLLMClient(
            "http://gateway.test",
            db=db,
            config=config,
            settings=SimpleNamespace(gateway_default_model="qwen-plus"),
            gateway=gateway,
            probe_on_startup=False,
            cache_size=4,
        )
        await client.chat(
            ctx, [Message(role="user", content="解释导数")], task_type=TaskType.TUTOR_MAIN
        )
        assert gateway.calls, "gateway must be called"
        assert gateway.calls[0]["model"] == "qwen-plus"

    # 2026-12-12：embedding 档位别名（embed/embedding）同样不是真实模型名，
    # 不解析就会让所有 /v1/embeddings 调用失败，知识库 chunk 永远建不起来。
    def test_embed_alias_is_resolved_to_configured_embed_model(self) -> None:
        settings = SimpleNamespace(gateway_embed_model="text-embedding-v3")
        client = SqlLLMClient(
            "http://gateway.test",
            settings=settings,
            gateway=FakeGateway(),
            probe_on_startup=False,
        )
        assert client._embed_model_name("embed") == "text-embedding-v3"
        assert client._embed_model_name("embedding") == "text-embedding-v3"
        assert client._embed_model_name("text-embedding-v3") == "text-embedding-v3"

    def test_embed_alias_is_kept_without_embed_model(self) -> None:
        client = SqlLLMClient(
            "http://gateway.test",
            gateway=FakeGateway(),
            probe_on_startup=False,
        )
        assert client._embed_model_name("embed") == "embed"

    def test_custom_embed_model_name_is_kept(self) -> None:
        settings = SimpleNamespace(gateway_embed_model="text-embedding-v3")
        client = SqlLLMClient(
            "http://gateway.test",
            settings=settings,
            gateway=FakeGateway(),
            probe_on_startup=False,
        )
        assert client._embed_model_name("bge-m3") == "bge-m3"

    async def test_embed_sends_resolved_model_to_gateway(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)  # embedding.model_alias 默认是 embed
        gateway = FakeGateway()
        client = SqlLLMClient(
            "http://gateway.test",
            db=db,
            config=config,
            settings=SimpleNamespace(gateway_embed_model="text-embedding-v3"),
            gateway=gateway,
            probe_on_startup=False,
            cache_size=4,
        )
        vectors = await client.embed(ctx, ["有理数的乘方"], purpose=EmbedPurpose.DOCUMENT)
        assert len(vectors) == 1
        assert gateway.embed_calls, "gateway embed must be called"
        assert gateway.embed_calls[0]["model"] == "text-embedding-v3"


# ===================================================================== Rubric
class BoomLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, ctx, messages, **kwargs):
        self.calls += 1
        raise AppError("llm_unavailable", "AI 服务暂时不可用，已记录", status_code=503)


class JsonLLM:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    async def chat(self, ctx, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        return make_response(content=json.dumps(self.payload))


class TestRubric:
    async def test_rubric_is_conservative_when_llm_unavailable(self) -> None:
        from app.modules.tutor.contracts import RubricVerdict
        from app.modules.tutor.rubric import RubricEvaluator

        evaluator = RubricEvaluator()
        ctx = make_ctx()
        verdict = await evaluator.evaluate(
            ctx, BoomLLM(), self_explanation="我把两边都除以了 x"
        )
        assert isinstance(verdict, RubricVerdict)
        assert verdict.satisfied is False
        assert verdict.degraded is True
        assert verdict.confidence == 0.0

    async def test_rubric_satisfied_only_with_both_conditions_and_confidence(self) -> None:
        from app.modules.tutor.rubric import RubricEvaluator, parse_rubric_payload, verdict_from_payload

        payload = {"root_cause_match": True, "path_coherent": True, "confidence": 0.9}
        verdict = verdict_from_payload(payload, threshold=0.6)
        assert verdict.satisfied is True

        low = verdict_from_payload(
            {"root_cause_match": True, "path_coherent": True, "confidence": 0.2},
            threshold=0.6,
        )
        assert low.satisfied is False, "confidence below threshold is not satisfied"

        only_cause = verdict_from_payload(
            {"root_cause_match": True, "path_coherent": False, "confidence": 0.9},
            threshold=0.6,
        )
        assert only_cause.satisfied is False

        assert parse_rubric_payload('```json\n{"a": 1}\n```') == {"a": 1}
        assert parse_rubric_payload("not json") is None

        evaluator = RubricEvaluator()
        response = await evaluator.evaluate(
            make_ctx(), JsonLLM(payload), self_explanation="先判断定义域，再求导"
        )
        assert response.satisfied is True
        assert response.confidence == pytest.approx(0.9)

    async def test_rubric_call_carries_prompt_version_and_schema(self) -> None:
        from app.modules.tutor.rubric import RubricEvaluator

        llm = JsonLLM({"root_cause_match": True, "path_coherent": True, "confidence": 0.8})
        await RubricEvaluator().evaluate(make_ctx(), llm, self_explanation="x")
        assert llm.calls[0]["json_schema"] is not None
        assert llm.calls[0]["cache_policy"] is CachePolicy.NONE

    def test_rubric_parses_boolean_flags_strictly(self) -> None:
        """N2: ``bool("false") is True`` — string flags must not read as "yes"."""

        from app.modules.tutor.rubric import verdict_from_payload

        falsey = verdict_from_payload(
            {"root_cause_match": "false", "path_coherent": "false", "confidence": 0.95}
        )
        assert falsey.root_cause_match is False
        assert falsey.path_coherent is False
        assert falsey.satisfied is False
        assert falsey.degraded is False, "explicit 'false' is a valid answer, not a failure"

        truthy = verdict_from_payload(
            {"root_cause_match": "true", "path_coherent": "TRUE", "confidence": "0.9"}
        )
        assert truthy.satisfied is True

        numeric = verdict_from_payload(
            {"root_cause_match": 1, "path_coherent": 0, "confidence": 0.9}
        )
        assert numeric.satisfied is False
        assert numeric.path_coherent is False

        junk = verdict_from_payload(
            {"root_cause_match": "maybe", "path_coherent": True, "confidence": 0.9}
        )
        assert junk.degraded is True, "an unparseable flag invalidates the rubric"
        assert junk.satisfied is False


# ================================================================= TutorService
@dataclass
class FakeQuestion:
    question_id: UUID
    knowledge_point_ids: tuple[UUID, ...]
    stem: str = "求函数 f(x)=x^2 在 x=1 处的导数"
    answer: dict[str, Any] = field(default_factory=lambda: {"value": "2"})
    solution_steps: list[dict[str, Any]] = field(
        default_factory=lambda: [{"text": "先写出导函数"}, {"text": "代入 x=1"}]
    )
    version: int = 1


class FakeQuestionBank:
    def __init__(self, question: FakeQuestion | None) -> None:
        self.question = question

    async def get_question(self, ctx: RequestContext, question_id: UUID) -> FakeQuestion:
        if self.question is None or self.question.question_id != question_id:
            from app.kernel.errors import NotFound

            raise NotFound("question_not_found", "题目不存在")
        return self.question


class FakeRetestTrigger:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def create_retest_task(self, ctx, *, user_id, knowledge_point_id, due_at=None, reason="E3"):
        self.calls.append(
            {
                "user_id": user_id,
                "knowledge_point_id": knowledge_point_id,
                "reason": reason,
            }
        )
        return {"task_id": uuid4()}


class FailingRetestTrigger:
    async def create_retest_task(self, *args, **kwargs):
        raise RuntimeError("planning down")


def build_service(
    db,
    config: ConfigRegistry,
    *,
    llm: Any | None = None,
    question: FakeQuestion | None = None,
    retest: Any | None = None,
) -> DefaultTutorService:
    return DefaultTutorService(
        db=db,
        config=config,
        events=_EventsRecorder(),
        services=ServiceRegistry(),
        llm=llm,
        question_service=FakeQuestionBank(question) if question is not None else None,
        retest_trigger=retest,
    )


class _EventsRecorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    async def publish(self, topic: str, payload: Any = None) -> int:
        self.events.append((topic, payload))
        return 0


class TestTutorService:
    async def test_l0_session_starts_without_llm_call(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        service = build_service(db, config)
        view = await service.create_session(ctx)
        assert view.current_hint_level == "L0"
        assert view.policy in {policy.value for policy in Policy}

        result = await service.respond(ctx, view.session_id, TurnInput(message="我先算一下"))
        assert result.hint_level == "L0"
        assert result.reply_source == "rule"
        assert result.evidence_type == "E1"
        assert result.progress.no_progress is False

    async def test_two_no_progress_turns_offer_l1_and_accept_escalates(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, policy="adaptive_L0L3", max_hint_level=2)
        service = build_service(db, config, llm=build_client(db, config, FakeGateway()))
        view = await service.create_session(ctx)

        first = await service.respond(
            ctx, view.session_id, TurnInput(message="算错了", error_type="concept_error")
        )
        assert first.upgrade_offered is False, "one error alone carries no signal"

        second = await service.respond(
            ctx, view.session_id, TurnInput(message="还是不对", error_type="concept_error")
        )
        assert second.progress.no_progress is True
        assert second.progress.streak == 1
        assert second.upgrade_offered is False, "one no-progress hit is not enough"

        third = await service.respond(
            ctx, view.session_id, TurnInput(message="又错了", error_type="concept_error")
        )
        assert third.progress.streak == 0, "the streak resets once the offer is made"
        assert third.progress.escalated is True
        assert third.upgrade_offered is True
        assert third.offered_level == "L1"
        assert third.hint_level == "L0", "an offer must not raise the level by itself"

        accepted = await service.accept_hint(ctx, view.session_id)
        assert accepted.hint_level == "L1"
        assert accepted.evidence_type == "E2"

        reloaded = await service.get_session(ctx, view.session_id)
        assert reloaded.hint_offered is False

    async def test_auto_hint_space_config_escalates_l0_to_l1(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(
            config,
            ctx.space_id,
            policy="adaptive_L0L3",
            max_hint_level=2,
            auto_hint=True,
        )
        service = build_service(db, config, llm=build_client(db, config, FakeGateway()))
        view = await service.create_session(ctx)
        assert view.auto_hint is True

        result = None
        for message in ("a", "b", "c"):
            result = await service.respond(
                ctx, view.session_id, TurnInput(message=message, error_type="concept_error")
            )
        assert result is not None
        assert result.hint_level == "L1", "auto hint escalates without asking"
        assert result.upgrade_offered is False

    async def test_decline_blocks_further_offers_for_the_question(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        service = build_service(db, config)
        view = await service.create_session(ctx)
        await service.respond(ctx, view.session_id, TurnInput(message="a", error_type="e"))
        await service.respond(ctx, view.session_id, TurnInput(message="b", error_type="e"))
        await service.respond(ctx, view.session_id, TurnInput(message="c", error_type="e"))
        await service.decline_hint(ctx, view.session_id)
        third = await service.respond(ctx, view.session_id, TurnInput(message="d", error_type="e"))
        fourth = await service.respond(ctx, view.session_id, TurnInput(message="e", error_type="e"))
        fifth = await service.respond(ctx, view.session_id, TurnInput(message="f", error_type="e"))
        assert third.upgrade_offered is False
        assert fourth.upgrade_offered is False
        assert fifth.upgrade_offered is False
        reloaded = await service.get_session(ctx, view.session_id)
        assert reloaded.hint_declined is True
        assert reloaded.current_hint_level == "L0"

    async def test_explicit_accept_lifts_a_previous_decline(
        self, db, config: ConfigRegistry
    ) -> None:
        """#10: documented semantics — a refusal silences *automatic* escalation.

        Product decision (2026-12-07): refusing means "stop asking me for the
        rest of this question". The learner asking for help is not the system
        asking, so ``accept_hint`` still works and re-arms the ladder. This test
        pins that documented behaviour instead of leaving it to chance.
        """
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, policy="adaptive_L0L3", max_hint_level=3)
        service = build_service(db, config, llm=build_client(db, config, FakeGateway()))
        view = await service.create_session(ctx)

        await service.decline_hint(ctx, view.session_id)
        assert (await service.get_session(ctx, view.session_id)).hint_declined is True

        accepted = await service.accept_hint(ctx, view.session_id, target_level="L1")
        assert accepted.hint_level == "L1"
        assert (await service.get_session(ctx, view.session_id)).hint_declined is False

        latest = None
        for message in ("还是不会", "再想想", "完全卡住"):
            latest = await service.respond(
                ctx, view.session_id, TurnInput(message=message, error_type="concept_error")
            )
        assert latest is not None
        assert latest.hint_level == "L2", "automatic escalation resumes after the lift"

    async def test_pause_stops_escalation_but_records(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        service = build_service(db, config)
        view = await service.create_session(ctx)
        await service.pause(ctx, view.session_id)
        for _ in range(3):
            result = await service.respond(
                ctx, view.session_id, TurnInput(message="x", error_type="concept_error")
            )
        assert result.hint_level == "L0"
        assert result.upgrade_offered is False
        report = await service.progress(ctx, view.session_id)
        assert report.paused is True
        assert report.total_no_progress_events > 0

    async def test_l3_forces_e3(self, db, config: ConfigRegistry) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, policy="adaptive_L0L3", max_hint_level=3)
        service = build_service(db, config, llm=build_client(db, config, FakeGateway()))
        view = await service.create_session(ctx)
        await service.accept_hint(ctx, view.session_id, target_level="L1")
        await service.accept_hint(ctx, view.session_id, target_level="L2")
        result = await service.accept_hint(ctx, view.session_id, target_level="L3")
        assert result.hint_level == "L3"
        assert result.e3_required is True
        assert result.evidence_type == "E3"
        assert result.force_e3 is True
        reloaded = await service.get_session(ctx, view.session_id)
        assert reloaded.force_e3 is True

        nxt = await service.respond(ctx, view.session_id, TurnInput(message="我来试着讲一遍"))
        assert nxt.evidence_type == "E3"

    async def test_l4_requires_max_level_and_is_single_use(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, policy="adaptive_L0L3", max_hint_level=4)
        service = build_service(db, config)
        view = await service.create_session(ctx)
        result = await service.accept_hint(ctx, view.session_id, target_level="L4")
        assert result.hint_level == "L4"
        assert result.e3_required is True
        with pytest.raises(AppError) as error:
            await service.accept_hint(ctx, view.session_id, target_level="L4")
        assert error.value.code == "l4_already_used"

        low_ctx = make_ctx()
        llm_override(config, low_ctx.space_id)
        tutor_override(config, low_ctx.space_id, policy="adaptive_L0L3", max_hint_level=2)
        low_service = build_service(db, config)
        low_view = await low_service.create_session(low_ctx)
        with pytest.raises(AppError) as error:
            await low_service.accept_hint(low_ctx, low_view.session_id, target_level="L4")
        assert error.value.code == "l4_not_enabled_for_space"

    async def test_solution_on_request_is_allowed_and_marks_e3(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        retest = FakeRetestTrigger()
        service = build_service(db, config, question=question, retest=retest)
        view = await service.create_session(ctx, question_id=question.question_id)

        result = await service.view_solution(ctx, view.session_id)
        assert result.available is True
        assert result.solution_view == "on_request"
        assert result.evidence_type == "E3"
        assert result.e3_required is True
        assert result.retest_triggered is True
        assert retest.calls[0]["reason"] == "E3"
        assert retest.calls[0]["knowledge_point_id"] == question.knowledge_point_ids[0]

        reloaded = await service.get_session(ctx, view.session_id)
        assert reloaded.viewed_solution_before_answer is True
        assert reloaded.force_e3 is True
        assert reloaded.retest_pending is False, "planning accepted it, nothing to retry"

    async def test_solution_after_attempt_requires_an_attempt(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="after_attempt")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        service = build_service(db, config, question=question)
        view = await service.create_session(ctx, question_id=question.question_id)

        with pytest.raises(AppError) as error:
            await service.view_solution(ctx, view.session_id)
        assert error.value.code == "solution_not_available"

        await service.respond(
            ctx,
            view.session_id,
            TurnInput(message="我的答案是 2", submitted=True),
        )
        allowed = await service.view_solution(ctx, view.session_id)
        assert allowed.available is True

    async def test_solution_after_hint_ladder_requires_l2(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(
            config, ctx.space_id, solution_view="after_hint_ladder", max_hint_level=3
        )
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        service = build_service(db, config, llm=build_client(db, config, FakeGateway()), question=question)
        view = await service.create_session(ctx, question_id=question.question_id)
        with pytest.raises(AppError):
            await service.view_solution(ctx, view.session_id)

        await service.accept_hint(ctx, view.session_id, target_level="L1")
        await service.accept_hint(ctx, view.session_id, target_level="L2")
        allowed = await service.view_solution(ctx, view.session_id)
        assert allowed.available is True

    async def test_solution_retest_degrades_to_event_when_planning_missing(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        events = _EventsRecorder()
        service = DefaultTutorService(
            db=db,
            config=config,
            events=events,
            services=ServiceRegistry(),
            question_service=FakeQuestionBank(question),
            retest_trigger=None,
        )
        view = await service.create_session(ctx, question_id=question.question_id)
        result = await service.view_solution(ctx, view.session_id)
        assert result.retest_triggered is False, "degraded path publishes attempt.e3 instead"
        topics = [topic for topic, _ in events.events]
        assert "attempt.e3" in topics

    async def test_solution_retest_failure_falls_back_to_event(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        events = _EventsRecorder()
        service = DefaultTutorService(
            db=db,
            config=config,
            events=events,
            services=ServiceRegistry(),
            question_service=FakeQuestionBank(question),
            retest_trigger=FailingRetestTrigger(),
        )
        view = await service.create_session(ctx, question_id=question.question_id)
        result = await service.view_solution(ctx, view.session_id)
        assert result.retest_triggered is False
        assert "attempt.e3" in [topic for topic, _ in events.events]

    # --------------------------------------------------- N2 / #5 / N1 回归
    async def test_string_false_rubric_does_not_downgrade_the_level(
        self, db, config: ConfigRegistry
    ) -> None:
        """N2: a model answering ``"false"`` must not be read as mastery."""

        ctx = make_ctx()
        llm_override(config, ctx.space_id, max_hint_level=3)
        llm = JsonLLM(
            {"root_cause_match": "false", "path_coherent": "false", "confidence": 0.95}
        )
        service = build_service(db, config, llm=llm)
        view = await service.create_session(ctx)
        await service.accept_hint(ctx, view.session_id, target_level="L1")
        await service.accept_hint(ctx, view.session_id, target_level="L2")

        result = await service.evaluate_self_explanation(ctx, view.session_id, "我懂了")
        assert result.verdict.satisfied is False
        assert result.verdict.degraded is False
        assert result.downgraded is False
        assert result.hint_level == "L2"

    async def test_accepted_hint_reaches_the_next_prompt_as_assistant(
        self, db, config: ConfigRegistry
    ) -> None:
        """#5: the model must see its own explanation instead of re-explaining."""

        ctx = make_ctx()
        llm_override(config, ctx.space_id, max_hint_level=3)
        llm = JsonLLM(
            {"root_cause_match": True, "path_coherent": True, "confidence": 0.9}
        )
        service = build_service(db, config, llm=llm)
        view = await service.create_session(ctx)

        hint = await service.accept_hint(ctx, view.session_id, target_level="L1")
        assert hint.degraded is False
        await service.respond(
            ctx,
            view.session_id,
            TurnInput(message="我卡在这一步", error_type="concept_error"),
        )

        messages = llm.calls[-1]["messages"]
        replayed = [
            message
            for message in messages
            if message.role == "assistant" and message.content == hint.reply
        ]
        assert replayed, "the accepted hint must be replayed as an assistant turn"
        assert "system" in [message.role for message in messages]

    async def test_missing_planning_leaves_a_durable_pending_retest(
        self, db, config: ConfigRegistry
    ) -> None:
        """N1: the fallback event is a dead letter, so the obligation is stored."""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        events = _EventsRecorder()
        service = DefaultTutorService(
            db=db,
            config=config,
            events=events,
            services=ServiceRegistry(),
            question_service=FakeQuestionBank(question),
            retest_trigger=None,
        )
        view = await service.create_session(ctx, question_id=question.question_id)
        result = await service.view_solution(ctx, view.session_id)

        assert result.retest_triggered is False
        session = await service.get_session(ctx, view.session_id)
        assert session.retest_pending is True
        assert "attempt.e3" in [topic for topic, _ in events.events]

    async def test_pending_retest_is_retried_on_the_next_turn(
        self, db, config: ConfigRegistry
    ) -> None:
        """N1: once planning is back, the next turn creates the missing retest."""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        broken = DefaultTutorService(
            db=db,
            config=config,
            events=_EventsRecorder(),
            services=ServiceRegistry(),
            question_service=FakeQuestionBank(question),
            retest_trigger=None,
        )
        view = await broken.create_session(ctx, question_id=question.question_id)
        await broken.view_solution(ctx, view.session_id)

        retest = FakeRetestTrigger()
        repaired = build_service(db, config, question=question, retest=retest)
        await repaired.respond(ctx, view.session_id, TurnInput(message="继续"))

        assert len(retest.calls) == 1
        assert retest.calls[0]["knowledge_point_id"] == question.knowledge_point_ids[0]
        session = await repaired.get_session(ctx, view.session_id)
        assert session.retest_pending is False

    async def test_l3_retest_failure_is_remembered_and_retried(
        self, db, config: ConfigRegistry
    ) -> None:
        """N1: reaching L3 with failing planning leaves the same durable obligation."""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, max_hint_level=3)
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        service = build_service(
            db,
            config,
            llm=build_client(db, config, FakeGateway()),
            question=question,
            retest=FailingRetestTrigger(),
        )
        view = await service.create_session(ctx, question_id=question.question_id)
        await service.accept_hint(ctx, view.session_id, target_level="L1")
        await service.accept_hint(ctx, view.session_id, target_level="L2")
        await service.accept_hint(ctx, view.session_id, target_level="L3")
        assert (await service.get_session(ctx, view.session_id)).retest_pending is True

        retest = FakeRetestTrigger()
        repaired = build_service(
            db,
            config,
            llm=build_client(db, config, FakeGateway()),
            question=question,
            retest=retest,
        )
        await repaired.respond(ctx, view.session_id, TurnInput(message="我来讲一遍"))
        assert len(retest.calls) == 1
        assert (await repaired.get_session(ctx, view.session_id)).retest_pending is False

    async def test_retest_without_knowledge_point_is_not_left_pending(
        self, db, config: ConfigRegistry
    ) -> None:
        """N1: nothing can be scheduled without a knowledge point — no endless retry."""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=())
        service = build_service(db, config, question=question, retest=FakeRetestTrigger())
        view = await service.create_session(ctx, question_id=question.question_id)

        result = await service.view_solution(ctx, view.session_id)
        assert result.retest_triggered is False
        session = await service.get_session(ctx, view.session_id)
        assert session.retest_pending is False, "无法补建的义务不能永远挂着"

    async def test_transient_question_read_failure_keeps_the_pending_flag(
        self, db, config: ConfigRegistry
    ) -> None:
        """P2: 读题失败 ≠ "题目没有知识点"——不能把已经记下的欠条清掉。"""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        broken = build_service(db, config, question=question, retest=None)
        view = await broken.create_session(ctx, question_id=question.question_id)
        await broken.view_solution(ctx, view.session_id)
        assert (await broken.get_session(ctx, view.session_id)).retest_pending is True

        # 题库服务此刻读不到这道题（同一个 question_id，返回 None）
        retest = FakeRetestTrigger()
        unreadable = build_service(
            db,
            config,
            question=FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),)),
            retest=retest,
        )
        await unreadable.respond(ctx, view.session_id, TurnInput(message="继续"))

        assert retest.calls == [], "读不到题时不能假装建了复测"
        assert (await unreadable.get_session(ctx, view.session_id)).retest_pending is True

    async def test_pending_retest_retry_does_not_republish_the_event(
        self, db, config: ConfigRegistry
    ) -> None:
        """N1: ``attempt.e3`` 只在第一次失败时发一次，重试不重复发。"""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        events = _EventsRecorder()
        service = DefaultTutorService(
            db=db,
            config=config,
            events=events,
            services=ServiceRegistry(),
            question_service=FakeQuestionBank(question),
            retest_trigger=None,
        )
        view = await service.create_session(ctx, question_id=question.question_id)
        await service.view_solution(ctx, view.session_id)
        assert [topic for topic, _ in events.events].count("attempt.e3") == 1

        await service.respond(ctx, view.session_id, TurnInput(message="继续"))
        assert [topic for topic, _ in events.events].count("attempt.e3") == 1, (
            "重试不应再发一次事件"
        )

    async def test_rejected_turn_does_not_create_a_retest(
        self, db, config: ConfigRegistry
    ) -> None:
        """P3: 会话已关闭 → 请求被 409 拒绝，不应顺手建出复测任务。"""

        from sqlalchemy import update

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        broken = build_service(db, config, question=question, retest=None)
        view = await broken.create_session(ctx, question_id=question.question_id)
        await broken.view_solution(ctx, view.session_id)
        async with db.session() as session:
            await session.execute(
                update(TutorSession).where(TutorSession.id == view.session_id).values(status="closed")
            )

        retest = FakeRetestTrigger()
        rejected = build_service(db, config, question=question, retest=retest)
        with pytest.raises(AppError) as error:
            await rejected.respond(ctx, view.session_id, TurnInput(message="继续"))
        assert error.value.code == "session_closed"
        assert retest.calls == [], "被拒绝的请求不该有建任务的副作用"
        assert (await rejected.get_session(ctx, view.session_id)).retest_pending is True

    async def test_closed_session_cannot_view_the_solution(
        self, db, config: ConfigRegistry
    ) -> None:
        """reviewer P4: 看解析也要先过 ACTIVE 校验，不能给已关闭会话记 E3。"""

        from sqlalchemy import update

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        service = build_service(db, config, question=question)
        view = await service.create_session(ctx, question_id=question.question_id)
        async with db.session() as session:
            await session.execute(
                update(TutorSession).where(TutorSession.id == view.session_id).values(status="closed")
            )

        with pytest.raises(AppError) as error:
            await service.view_solution(ctx, view.session_id)
        assert error.value.code == "session_closed"
        reloaded = await service.get_session(ctx, view.session_id)
        assert reloaded.force_e3 is False
        assert reloaded.viewed_solution_before_answer is False

    async def test_free_form_session_cannot_view_a_solution(
        self, db, config: ConfigRegistry
    ) -> None:
        """#9: 没有题目就没有解析，不能记成“看过答案”。"""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        service = build_service(db, config, question=None)
        view = await service.create_session(ctx)

        with pytest.raises(AppError) as error:
            await service.view_solution(ctx, view.session_id)
        assert error.value.code == "solution_unavailable"
        reloaded = await service.get_session(ctx, view.session_id)
        assert reloaded.viewed_solution_before_answer is False
        assert reloaded.force_e3 is False

    async def test_free_form_session_does_not_leave_a_pending_retest(
        self, db, config: ConfigRegistry
    ) -> None:
        """N1 的新分支：会话没有题目时，欠条不置位（重试永远不可能成功）。"""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, max_hint_level=3)
        retest = FakeRetestTrigger()
        service = build_service(
            db,
            config,
            llm=build_client(db, config, FakeGateway()),
            question=None,
            retest=retest,
        )
        view = await service.create_session(ctx)

        for level in ("L1", "L2", "L3"):
            await service.accept_hint(ctx, view.session_id, target_level=level)
        assert retest.calls == [], "没有题目就不该硬猜知识点去建任务"
        assert (await service.get_session(ctx, view.session_id)).retest_pending is False

    async def test_model_failure_leaves_no_turn_and_no_index_hole(
        self, db, config: ConfigRegistry
    ) -> None:
        """N4: 模型非降级异常时，学习者回合不能先落库。"""

        from sqlalchemy import select

        class BlockedLLM:
            async def chat(self, ctx, messages, **kwargs):
                raise AppError("content_blocked", "内容被拦截", status_code=422)

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, max_hint_level=4)
        service = build_service(
            db,
            config,
            llm=build_client(db, config, FakeGateway()),
            question=None,
            retest=None,
        )
        view = await service.create_session(ctx)
        await service.accept_hint(ctx, view.session_id, target_level="L1")
        assert (await service.get_session(ctx, view.session_id)).current_hint_level == "L1"

        blocked = build_service(db, config, question=None, retest=None, llm=BlockedLLM())
        with pytest.raises(AppError) as error:
            await blocked.respond(ctx, view.session_id, TurnInput(message="再讲一遍"))
        assert error.value.code == "content_blocked"

        async with db.session() as session:
            turns = (
                (
                    await session.execute(
                        select(TutorTurn)
                        .where(TutorTurn.session_id == view.session_id)
                        .order_by(TutorTurn.turn_index)
                    )
                )
                .scalars()
                .all()
            )
        assert [turn.role for turn in turns] == ["system"], "失败的回合不该留下 user 半截"
        assert (await blocked.get_session(ctx, view.session_id)).current_hint_level == "L1"

        ok = build_service(db, config, question=None, retest=None)
        result = await ok.respond(ctx, view.session_id, TurnInput(message="再讲一遍"))
        assert result.turn_id is not None
        async with db.session() as session:
            indexes = (
                (
                    await session.execute(
                        select(TutorTurn.turn_index)
                        .where(TutorTurn.session_id == view.session_id)
                        .order_by(TutorTurn.turn_index)
                    )
                )
                .scalars()
                .all()
            )
        assert list(indexes) == list(range(min(indexes), min(indexes) + 3)), {
            "失败的那轮不该在 turn_index 上留空洞": list(indexes)
        }

    async def test_rejected_hint_request_does_not_create_a_retest(
        self, db, config: ConfigRegistry
    ) -> None:
        """P3: accept_hint 的重试也在全部校验之后——被拒的请求没有建任务副作用。"""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request", max_hint_level=3)
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        broken = build_service(
            db,
            config,
            llm=build_client(db, config, FakeGateway()),
            question=question,
            retest=None,
        )
        view = await broken.create_session(ctx, question_id=question.question_id)
        await broken.accept_hint(ctx, view.session_id, target_level="L1")
        await broken.view_solution(ctx, view.session_id)
        assert (await broken.get_session(ctx, view.session_id)).retest_pending is True

        retest = FakeRetestTrigger()
        rejected = build_service(
            db,
            config,
            llm=build_client(db, config, FakeGateway()),
            question=question,
            retest=retest,
        )
        # Already at L1 and asking for L1: the ladder answers STAY, the service 403s.
        with pytest.raises(Forbidden) as error:
            await rejected.accept_hint(ctx, view.session_id, target_level="L1")
        assert error.value.code == "hint_level_not_allowed"
        assert retest.calls == [], "被拒绝的提示请求不该顺手补建复测"
        assert (await rejected.get_session(ctx, view.session_id)).retest_pending is True

    async def test_solution_read_failure_is_reported_as_an_outage(
        self, db, config: ConfigRegistry
    ) -> None:
        """题库瞬时读失败 ≠ “这道题没有解析”，不能让学生以为要放弃。"""

        from app.modules.tutor.service import DefaultTutorService

        calls = {"n": 0}

        class FlakyBank:
            def __init__(self, question: FakeQuestion) -> None:
                self.question = question

            async def get_question(self, ctx, question_id):
                calls["n"] += 1
                if calls["n"] > 1:
                    raise RuntimeError("question bank 503")
                return self.question

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        retest = FakeRetestTrigger()
        bank = FlakyBank(question)
        service = DefaultTutorService(
            db=db,
            config=config,
            events=_EventsRecorder(),
            services=ServiceRegistry(),
            llm=None,
            question_service=bank,
            retest_trigger=retest,
        )
        view = await service.create_session(ctx, question_id=question.question_id)

        with pytest.raises(AppError) as error:
            await service.view_solution(ctx, view.session_id)
        assert error.value.code == "question_unavailable"
        assert error.value.status_code == 503
        reloaded = await service.get_session(ctx, view.session_id)
        assert reloaded.viewed_solution_before_answer is False
        assert reloaded.force_e3 is False
        assert reloaded.retest_pending is False
        assert retest.calls == []

    async def test_closed_session_rejects_every_learner_write(
        self, db, config: ConfigRegistry
    ) -> None:
        """关闭后 decline / pause / 自述评分 也必须 409，且不留下任何写入。"""

        from sqlalchemy import func, select, update

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        service = build_service(
            db, config, llm=build_client(db, config, FakeGateway()), question=question
        )
        view = await service.create_session(ctx, question_id=question.question_id)
        async with db.session() as session:
            await session.execute(
                update(TutorSession)
                .where(TutorSession.id == view.session_id)
                .values(status="closed")
            )

        async def snapshot() -> tuple[Any, ...]:
            async with db.session() as session:
                row = await session.get(TutorSession, view.session_id)
                turns = int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(TutorTurn)
                            .where(TutorTurn.session_id == view.session_id)
                        )
                    ).scalar()
                    or 0
                )
                assert row is not None
                return (
                    row.current_hint_level,
                    row.hint_declined,
                    row.paused,
                    row.retest_pending,
                    turns,
                )

        before = await snapshot()
        checks = (
            ("decline", lambda: service.decline_hint(ctx, view.session_id)),
            ("pause", lambda: service.pause(ctx, view.session_id)),
            (
                "rubric",
                lambda: service.evaluate_self_explanation(
                    ctx, view.session_id, "先求导再代入"
                ),
            ),
        )
        for label, call in checks:
            with pytest.raises(AppError) as error:
                await call()
            assert error.value.code == "session_closed", label
        assert await snapshot() == before, "被拒绝的请求不该留下任何写入"

    async def test_blank_solution_is_treated_as_missing(
        self, db, config: ConfigRegistry
    ) -> None:
        """空解析（空列表/空字典/空白串）等于“没有解析”，不能 200 返回空文本还记 E3。"""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(
            question_id=uuid4(),
            knowledge_point_ids=(uuid4(),),
            solution_steps=[],
            answer={},
        )
        retest = FakeRetestTrigger()
        service = build_service(db, config, question=question, retest=retest)
        view = await service.create_session(ctx, question_id=question.question_id)

        with pytest.raises(AppError) as error:
            await service.view_solution(ctx, view.session_id)
        assert error.value.code == "solution_unavailable"
        reloaded = await service.get_session(ctx, view.session_id)
        assert reloaded.viewed_solution_before_answer is False
        assert reloaded.force_e3 is False
        assert retest.calls == []

    async def test_respond_uses_the_reallocated_turn_index(
        self, db, config: ConfigRegistry
    ) -> None:
        """N6a: 撞号重试后必须用实际写入的序号，assistant 必须紧跟本轮 user。"""

        from sqlalchemy import select

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        service = build_service(db, config, question=None, retest=None)
        view = await service.create_session(ctx)
        for index in (1, 2, 4):
            await service._add_turn(
                session_id=view.session_id,
                turn_index=index,
                role=TurnRole.USER,
                content="旧回合",
                hint_level="L0",
            )

        real = service._next_turn_index
        calls = {"n": 0}

        async def once_stale(session_id):  # noqa: ANN001
            calls["n"] += 1
            if calls["n"] == 1:
                return 2  # already taken: _add_turn must re-allocate
            return await real(session_id)

        service._next_turn_index = once_stale  # type: ignore[method-assign]

        result = await service.respond(ctx, view.session_id, TurnInput(message="我来讲一遍"))

        async with db.session() as session:
            rows = (
                (
                    await session.execute(
                        select(TutorTurn)
                        .where(TutorTurn.session_id == view.session_id)
                        .order_by(TutorTurn.turn_index)
                    )
                )
                .scalars()
                .all()
            )
        mine = next(row for row in rows if row.content == "我来讲一遍")
        assistant = next(row for row in rows if row.content == result.reply)
        assert mine.turn_index == 5, "重试后应落到 max+1"
        assert assistant.turn_index == mine.turn_index + 1, "assistant 必须紧跟本轮 user"

    async def test_closed_session_cannot_accept_a_hint(
        self, db, config: ConfigRegistry
    ) -> None:
        """reviewer 三轮：accept_hint 也必须先过 ACTIVE 校验（否则会写回合、清欠条）。"""

        from sqlalchemy import func, select, update

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request", max_hint_level=3)
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        broken = build_service(db, config, question=question, retest=None)
        view = await broken.create_session(ctx, question_id=question.question_id)
        await broken.view_solution(ctx, view.session_id)
        async with db.session() as session:
            await session.execute(
                update(TutorSession)
                .where(TutorSession.id == view.session_id)
                .values(status="closed")
            )

        async def turn_count() -> int:
            async with db.session() as session:
                return int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(TutorTurn)
                            .where(TutorTurn.session_id == view.session_id)
                        )
                    ).scalar()
                    or 0
                )

        before = await turn_count()
        retest = FakeRetestTrigger()
        rejected = build_service(
            db,
            config,
            llm=build_client(db, config, FakeGateway()),
            question=question,
            retest=retest,
        )
        with pytest.raises(AppError) as error:
            await rejected.accept_hint(ctx, view.session_id, target_level="L1")
        assert error.value.code == "session_closed"
        assert retest.calls == [], "已关闭会话不该建复测任务"
        assert await turn_count() == before, "已关闭会话不该再写回合"
        assert (await rejected.get_session(ctx, view.session_id)).retest_pending is True

    async def test_retest_failure_logs_one_error_not_one_per_turn(
        self, db, config: ConfigRegistry, caplog
    ) -> None:
        """P3: planning 长时间不可用时，ERROR 只报一次（重试降为 debug）。"""

        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        service = build_service(db, config, question=question, retest=None)
        view = await service.create_session(ctx, question_id=question.question_id)

        with caplog.at_level(logging.ERROR, logger="app.modules.tutor.service"):
            await service.view_solution(ctx, view.session_id)
            for _ in range(3):
                await service.respond(ctx, view.session_id, TurnInput(message="继续"))

        errors = [
            record
            for record in caplog.records
            if record.levelno >= logging.ERROR and "复测任务未创建" in record.getMessage()
        ]
        assert len(errors) == 1, [record.getMessage() for record in errors]

    async def test_degraded_turns_are_never_replayed(
        self, db, config: ConfigRegistry
    ) -> None:
        """#5: 兜底文案不是"导师讲过的话"，不能进历史。"""

        ctx = make_ctx()
        llm_override(config, ctx.space_id, max_hint_level=3)
        broken = build_service(db, config, llm=None)
        view = await broken.create_session(ctx)
        await broken.accept_hint(ctx, view.session_id, target_level="L1")

        llm = JsonLLM(
            {"root_cause_match": True, "path_coherent": True, "confidence": 0.9}
        )
        working = build_service(db, config, llm=llm)
        await working.accept_hint(ctx, view.session_id, target_level="L1")

        messages = llm.calls[-1]["messages"]
        assert [m.role for m in messages].count("system") == 1, "只剩当前等级提示"
        assert all(DEGRADED_REPLY not in m.content for m in messages)

    async def test_rubric_downgrades_l2_to_l0_with_fake_llm(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id, max_hint_level=3)
        llm = JsonLLM({"root_cause_match": True, "path_coherent": True, "confidence": 0.95})
        service = build_service(db, config, llm=llm)
        view = await service.create_session(ctx)
        await service.accept_hint(ctx, view.session_id, target_level="L1")
        await service.accept_hint(ctx, view.session_id, target_level="L2")
        assert (await service.get_session(ctx, view.session_id)).current_hint_level == "L2"

        result = await service.evaluate_self_explanation(
            ctx, view.session_id, "我错在把条件当成结论，应该先代入再化简"
        )
        assert result.verdict.satisfied is True
        assert result.downgraded is True
        assert result.hint_level == "L0"

    async def test_rubric_unavailable_keeps_level(self, db, config: ConfigRegistry) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id, max_hint_level=3)
        healthy = build_service(db, config, llm=build_client(db, config, FakeGateway()))
        view = await healthy.create_session(ctx)
        await healthy.accept_hint(ctx, view.session_id, target_level="L1")
        await healthy.accept_hint(ctx, view.session_id, target_level="L2")
        # Grading with a broken model must not move the level either way.
        broken = build_service(db, config, llm=BoomLLM())
        result = await broken.evaluate_self_explanation(ctx, view.session_id, "我懂了")
        assert result.verdict.satisfied is False
        assert result.verdict.degraded is True
        assert result.downgraded is False
        assert result.hint_level == "L2"

    async def test_self_directed_progress_downgrades_l2_to_l1(
        self, db, config: ConfigRegistry
    ) -> None:
        ctx = make_ctx()
        llm_override(config, ctx.space_id, max_hint_level=3)
        service = build_service(db, config, llm=build_client(db, config, FakeGateway()))
        view = await service.create_session(ctx)
        await service.accept_hint(ctx, view.session_id, target_level="L1")
        await service.accept_hint(ctx, view.session_id, target_level="L2")
        # Two no-progress rounds put the streak back on the board.
        await service.respond(ctx, view.session_id, TurnInput(message="a", error_type="e"))
        await service.respond(ctx, view.session_id, TurnInput(message="b", error_type="e"))
        progressed = await service.respond(
            ctx,
            view.session_id,
            TurnInput(message="我推进了一步", step_records=[{"id": "new-step"}]),
        )
        assert progressed.hint_level == "L1"

    # --------------------------------------------------- #7 / #13a / #17 回归
    async def test_submitted_attempt_discharges_force_e3(
        self, db, config: ConfigRegistry
    ) -> None:
        """#7: the E3 obligation must not stick for the rest of the session."""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        service = build_service(db, config, question=question, retest=FakeRetestTrigger())
        view = await service.create_session(ctx, question_id=question.question_id)

        await service.view_solution(ctx, view.session_id)
        assert (await service.get_session(ctx, view.session_id)).force_e3 is True

        submitted = await service.respond(
            ctx, view.session_id, TurnInput(message="我的答案", submitted=True)
        )
        # This turn is still graded at E3 strength ...
        assert submitted.evidence_type == "E3"
        assert submitted.e3_required is True
        # ... but the standing obligation is discharged.
        assert (await service.get_session(ctx, view.session_id)).force_e3 is False

    async def test_non_submission_keeps_force_e3_pending(
        self, db, config: ConfigRegistry
    ) -> None:
        """#7: only an actual submission discharges the obligation."""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, solution_view="on_request")
        question = FakeQuestion(question_id=uuid4(), knowledge_point_ids=(uuid4(),))
        service = build_service(db, config, question=question, retest=FakeRetestTrigger())
        view = await service.create_session(ctx, question_id=question.question_id)

        await service.view_solution(ctx, view.session_id)
        await service.respond(ctx, view.session_id, TurnInput(message="再看一下题"))
        assert (await service.get_session(ctx, view.session_id)).force_e3 is True

    def test_prompt_labels_learner_supplied_error_type_as_unverified(self) -> None:
        """#13a: a self-reported label must not read as a verdict."""
        from app.modules.tutor.prompts import build_tutor_messages

        messages = build_tutor_messages(
            level="L1", learner_message="我不会", error_type="concept_error"
        )
        joined = "\n".join(item.content for item in messages)
        assert "学习者自报" in joined
        assert "已落库" not in joined

    def test_overlong_question_stem_is_truncated_before_the_prompt(self, caplog) -> None:
        """#19: an uncapped stem turns into a prompt-size explosion."""
        from app.modules.tutor.prompts import (
            MAX_QUESTION_STEM_CHARS,
            build_rubric_messages,
            build_tutor_messages,
            clip_question_stem,
        )

        stem = "题" * 50_000
        with caplog.at_level(logging.WARNING, logger="app.modules.tutor.prompts"):
            messages = build_tutor_messages(
                level="L1", learner_message="不会", question_stem=stem
            )
        question_message = next(
            item for item in messages if item.content.startswith("【题目】")
        )
        assert question_message.content == "【题目】\n" + "题" * MAX_QUESTION_STEM_CHARS
        # The cut must stay invisible to the learner: no "已截断" marker can ride
        # along in a system message and get echoed back in an answer.
        assert "截断" not in question_message.content
        assert "题干过长" in caplog.text, "operators still need a signal"

        rubric_messages = build_rubric_messages(
            self_explanation="因为所以", question_stem=stem
        )
        rubric_payload = "\n".join(item.content for item in rubric_messages)
        assert len(rubric_payload) <= MAX_QUESTION_STEM_CHARS + 600
        assert "截断" not in rubric_payload

        # A normal stem is returned untouched: no trimming of the tail.
        short = "已知 x+1=2，求 x。"
        assert clip_question_stem(short) == short

    def test_overlong_history_is_trimmed_to_the_newest_turns(self, caplog) -> None:
        """#19 sibling: 12 turns x 8000 chars still blows the prompt budget."""
        from app.modules.tutor.prompts import MAX_HISTORY_CHARS, build_tutor_messages

        history = [
            Message(role="user" if index % 2 == 0 else "assistant", content="旧" * 4000)
            for index in range(40)
        ]
        with caplog.at_level(logging.WARNING, logger="app.modules.tutor.prompts"):
            messages = build_tutor_messages(
                level="L1", learner_message="现在呢", history=history
            )
        replayed = [item for item in messages if item.role in ("user", "assistant")]
        assert replayed[-1].content == "现在呢"
        past = replayed[:-1]
        assert past, "the newest turn is always kept"
        assert sum(len(item.content) for item in past) <= MAX_HISTORY_CHARS
        assert past[-1].content == history[-1].content, "newest turns win"
        assert "历史消息超出预算" in caplog.text

    async def test_space_only_context_cannot_open_a_session(
        self, db, config: ConfigRegistry
    ) -> None:
        """N3: space-only callers used to read any session in the space."""
        owner = make_ctx()
        service = build_service(db, config)
        view = await service.create_session(owner)

        space_only = RequestContext(
            user_id=None,
            space_id=owner.space_id,
            role="owner",
            request_id="test-request",
            trace_id="test-trace",
        )
        with pytest.raises(AppError) as error:
            await service.get_session(space_only, view.session_id)
        assert error.value.code == "user_required"
        assert error.value.status_code == 401

    async def test_another_user_in_the_same_space_gets_not_found(
        self, db, config: ConfigRegistry
    ) -> None:
        """N3: same space, different learner → the row must not be reachable."""
        owner = make_ctx()
        service = build_service(db, config)
        view = await service.create_session(owner)
        intruder = make_ctx(space_id=owner.space_id)

        with pytest.raises(AppError) as error:
            await service.get_session(intruder, view.session_id)
        assert error.value.code == "tutor_session_not_found"

    async def test_degraded_reply_is_persisted_on_the_turn(
        self, db, config: ConfigRegistry
    ) -> None:
        """#17: a canned fallback must stay distinguishable in storage."""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, policy="adaptive_L0L3", max_hint_level=2)
        service = build_service(db, config)  # llm=None -> every L1+ reply degrades

        view = await service.create_session(ctx)
        plain = await service.respond(ctx, view.session_id, TurnInput(message="先看看题"))
        assert plain.reply_source == "rule"  # L0 never calls the model
        degraded = await service.accept_hint(ctx, view.session_id, target_level="L1")
        assert degraded.degraded is True

        from sqlalchemy import select

        from app.modules.tutor.models import TutorTurn

        async with db.session() as session:
            turns = (
                (
                    await session.execute(
                        select(TutorTurn)
                        .where(TutorTurn.session_id == view.session_id)
                        .order_by(TutorTurn.turn_index)
                    )
                )
                .scalars()
                .all()
            )
        by_role: dict[str, list[TutorTurn]] = {}
        for turn in turns:
            by_role.setdefault(turn.role, []).append(turn)
        assert by_role["user"][0].degraded is False
        assert by_role["assistant"][0].degraded is False  # rule reply
        assert by_role["system"][0].degraded is True  # canned fallback

    # --------------------------------------------------------- #11 回归
    async def test_degraded_reply_does_not_advance_the_hint_level(
        self, db, config: ConfigRegistry
    ) -> None:
        """#11: 兜底文案不是提示，等级不能跟着升，但"卡住"的进度要留下。"""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(
            config,
            ctx.space_id,
            policy="adaptive_L0L3",
            max_hint_level=2,
            consecutive_triggers=1,
        )

        healthy = build_service(db, config, llm=build_client(db, config, FakeGateway()))
        view = await healthy.create_session(ctx)
        await healthy.accept_hint(ctx, view.session_id, target_level="L1")

        down = build_service(db, config)  # llm=None: every L1+ reply degrades
        await down.respond(
            ctx, view.session_id, TurnInput(message="还是不会", error_type="concept_error")
        )
        degraded = await down.respond(
            ctx, view.session_id, TurnInput(message="还是不会", error_type="concept_error")
        )
        assert degraded.degraded is True
        assert degraded.reply_source == "degraded"
        assert degraded.hint_level == "L1", "没送出去的提示不能算拿到"
        assert degraded.previous_hint_level == "L1"
        assert degraded.progress.escalated is False

        stuck = await down.get_session(ctx, view.session_id)
        assert stuck.current_hint_level == "L1"
        assert stuck.no_progress_streak == 1, "进度要留着，模型恢复后再升"

        # 降级只是把升级推迟，不是吞掉：模型恢复后同一条升级照常发生。
        recovered = await healthy.respond(
            ctx, view.session_id, TurnInput(message="还是不会", error_type="concept_error")
        )
        assert recovered.degraded is False
        assert recovered.hint_level == "L2"

    async def test_accept_hint_keeps_the_level_when_the_model_is_down(
        self, db, config: ConfigRegistry
    ) -> None:
        """#11: 学生主动要提示但模型没答上来，等级同样不能前进。"""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, policy="adaptive_L0L3", max_hint_level=2)
        service = build_service(db, config)  # llm=None -> degraded
        view = await service.create_session(ctx)

        await service.decline_hint(ctx, view.session_id)
        result = await service.accept_hint(ctx, view.session_id, target_level="L1")
        assert result.degraded is True
        assert result.hint_level == "L0"
        assert result.previous_hint_level == "L0"

        session = await service.get_session(ctx, view.session_id)
        assert session.current_hint_level == "L0"
        assert session.hint_declined is False, "主动要提示仍然算撤销了拒绝"

        # 模型恢复后，同一次主动请求正常兑现。
        healthy = build_service(db, config, llm=build_client(db, config, FakeGateway()))
        done = await healthy.accept_hint(ctx, view.session_id, target_level="L1")
        assert done.degraded is False
        assert done.hint_level == "L1"

    # --------------------------------------------- N7 / N8 / N6a / N6b 回归
    async def test_turn_response_carries_the_created_turn_id(
        self, db, config: ConfigRegistry
    ) -> None:
        """N7: ``turn_id`` used to be hard-coded to ``None``."""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        service = build_service(db, config)
        view = await service.create_session(ctx)

        turn = await service.respond(ctx, view.session_id, TurnInput(message="你好"))
        assert turn.turn_id is not None
        hinted = await service.accept_hint(ctx, view.session_id, target_level="L1")
        assert hinted.turn_id is not None
        assert hinted.turn_id != turn.turn_id

        from sqlalchemy import select

        async with db.session() as session:
            rows = (
                (
                    await session.execute(
                        select(TutorTurn).where(
                            TutorTurn.id.in_([turn.turn_id, hinted.turn_id])
                        )
                    )
                )
                .scalars()
                .all()
            )
        by_id = {row.id: row for row in rows}
        assert by_id[turn.turn_id].role == "assistant"
        assert by_id[hinted.turn_id].role == "system"

    async def test_empty_model_reply_is_not_reported_as_normal(
        self, db, config: ConfigRegistry
    ) -> None:
        """N8: blank model output must degrade, not pass as source="llm"."""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        tutor_override(config, ctx.space_id, policy="adaptive_L0L3", max_hint_level=2)
        client = build_client(db, config, FakeGateway(response=make_response(content="   ")))
        service = build_service(db, config, llm=client)

        view = await service.create_session(ctx)
        result = await service.accept_hint(ctx, view.session_id, target_level="L1")
        assert result.reply_source == "degraded"
        assert result.degraded is True
        assert result.reply == DEGRADED_REPLY

        # ...and the stored turn must carry it too. Without this assertion,
        # dropping ``degraded=degraded`` from ``_add_turn`` keeps the test green.
        from sqlalchemy import select

        async with db.session() as session:
            row = (
                await session.execute(
                    select(TutorTurn).where(TutorTurn.id == result.turn_id)
                )
            ).scalar_one()
        assert row.degraded is True

    async def test_colliding_turn_index_is_reallocated(
        self, db, config: ConfigRegistry
    ) -> None:
        """N6a: the loser of a max+1 race retries instead of duplicating a slot."""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        service = build_service(db, config)
        view = await service.create_session(ctx)

        first = await service._add_turn(
            session_id=view.session_id,
            turn_index=1,
            role=TurnRole.USER,
            content="a",
            hint_level="L0",
        )
        # The stale index that two racing requests both computed.
        second = await service._add_turn(
            session_id=view.session_id,
            turn_index=1,
            role=TurnRole.ASSISTANT,
            content="b",
            hint_level="L0",
        )
        assert first.turn_index == 1
        assert second.turn_index == 2

    async def test_concurrent_calls_cannot_overspend(
        self, db, config: ConfigRegistry
    ) -> None:
        """N6b: check-then-write must not let two calls spend one budget."""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        # One priced call costs 0.0002; the limit allows exactly one.
        config.set_override(
            ctx.space_id,
            "pricing",
            {"vendor-x/model-x": {"in": 1.0, "out": 2.0}},
        )
        config.set_override(
            ctx.space_id,
            "budget",
            {"monthly_credits": {"text": 0.0001}, "on_exceed": "reject"},
        )
        gateway = SlowGateway()
        client = build_client(db, config, gateway)

        results = await asyncio.gather(
            client.chat(
                ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
            ),
            client.chat(
                ctx, [Message(role="user", content="x")], task_type=TaskType.TUTOR_MAIN
            ),
            return_exceptions=True,
        )
        ok = [item for item in results if not isinstance(item, BaseException)]
        failed = [item for item in results if isinstance(item, BaseException)]
        assert len(ok) == 1
        assert len(failed) == 1
        assert getattr(failed[0], "code", None) == "budget_exceeded"
        assert len(gateway.calls) == 1

    async def test_concurrent_embeds_cannot_overspend(
        self, db, config: ConfigRegistry
    ) -> None:
        """N6b must cover ``embed()`` too, not only ``chat()``."""
        ctx = make_ctx()
        llm_override(config, ctx.space_id)
        config.set_override(
            ctx.space_id, "pricing", {"vendor-embed/embed": {"in": 1.0, "out": 0.0}}
        )
        # 5 input tokens per text @1e6/1M = 0.000005 per batch: room for one.
        config.set_override(
            ctx.space_id,
            "budget",
            {"monthly_credits": {"embedding": 0.000001}, "on_exceed": "reject"},
        )
        gateway = SlowEmbedGateway()
        client = build_client(db, config, gateway)

        results = await asyncio.gather(
            client.embed(ctx, ["a"], purpose=EmbedPurpose.DOCUMENT),
            client.embed(ctx, ["b"], purpose=EmbedPurpose.DOCUMENT),
            return_exceptions=True,
        )
        ok = [item for item in results if not isinstance(item, BaseException)]
        failed = [item for item in results if isinstance(item, BaseException)]
        assert len(ok) == 1
        assert len(failed) == 1
        assert getattr(failed[0], "code", None) == "budget_exceeded"
        assert len(gateway.embed_calls) == 1

    async def test_embed_stops_when_budget_runs_out_midway(
        self, db, config: ConfigRegistry
    ) -> None:
        """One embed call must re-check between batches, not spend them all."""
        ctx = make_ctx()
        llm_override(config, ctx.space_id, embedding={"batch_size": 1})
        config.set_override(
            ctx.space_id, "pricing", {"vendor-embed/embed": {"in": 1.0, "out": 0.0}}
        )
        config.set_override(
            ctx.space_id,
            "budget",
            {"monthly_credits": {"embedding": 0.000001}, "on_exceed": "reject"},
        )
        gateway = FakeGateway()
        client = build_client(db, config, gateway)

        with pytest.raises(AppError) as error:
            await client.embed(ctx, ["a", "b", "c"], purpose=EmbedPurpose.DOCUMENT)
        assert error.value.code == "budget_exceeded"
        # Only the first batch was paid for; batches 2 and 3 never went out.
        assert len(gateway.embed_calls) == 1


# ====================================================================== API
def api_headers(space_id: UUID | None = None, user_id: UUID | None = None, role: str = "owner") -> dict[str, str]:
    return {
        "X-Space-Id": str(space_id or uuid4()),
        "X-User-Id": str(user_id or uuid4()),
        "X-Role": role,
    }


class TestTutorAPI:
    def test_session_turn_progress_flow(self, client) -> None:
        headers = api_headers()
        created = client.post("/api/v1/tutor/sessions", headers=headers)
        assert created.status_code == 200, created.text
        session = created.json()
        assert session["current_hint_level"] == "L0"

        turn = client.post(
            f"/api/v1/tutor/sessions/{session['session_id']}/turn",
            json={"message": "我先试着做", "error_type": "concept_error"},
            headers=headers,
        )
        assert turn.status_code == 200, turn.text
        payload = turn.json()
        assert payload["hint_level"] == "L0"
        assert payload["progress"]["no_progress"] is False
        assert payload["evidence_type"] == "E1"

        second_turn = client.post(
            f"/api/v1/tutor/sessions/{session['session_id']}/turn",
            json={"message": "还是不对", "error_type": "concept_error"},
            headers=headers,
        )
        assert second_turn.status_code == 200, second_turn.text
        second_payload = second_turn.json()
        assert second_payload["progress"]["no_progress"] is True
        assert "same_error_twice" in second_payload["progress"]["reasons"]

        progress = client.get(
            f"/api/v1/tutor/sessions/{session['session_id']}/progress", headers=headers
        )
        assert progress.status_code == 200
        assert progress.json()["total_no_progress_events"] >= 1

        paused = client.post(
            f"/api/v1/tutor/sessions/{session['session_id']}/pause", headers=headers
        )
        assert paused.status_code == 200
        assert paused.json()["paused"] is True

        declined = client.post(
            f"/api/v1/tutor/sessions/{session['session_id']}/hint/decline", headers=headers
        )
        assert declined.status_code == 200
        assert declined.json()["hint_declined"] is True

    def test_session_reads_are_scoped_to_the_owner(self, client) -> None:
        """N3: a session is personal data even inside the same space."""
        owner = api_headers()
        created = client.post("/api/v1/tutor/sessions", headers=owner)
        assert created.status_code == 200, created.text
        session_id = created.json()["session_id"]
        space_id = owner["X-Space-Id"]

        same_space_other_user = {
            "X-Space-Id": space_id,
            "X-User-Id": str(uuid4()),
            "X-Role": "owner",
        }
        hidden = client.get(
            f"/api/v1/tutor/sessions/{session_id}", headers=same_space_other_user
        )
        assert hidden.status_code == 404, hidden.text
        assert hidden.json()["error"]["code"] == "tutor_session_not_found"

        space_only = {"X-Space-Id": space_id, "X-Role": "owner"}
        anonymous = client.get(
            f"/api/v1/tutor/sessions/{session_id}", headers=space_only
        )
        assert anonymous.status_code == 401, anonymous.text
        assert anonymous.json()["error"]["code"] == "user_required"

        # The write path funnels through the same guard, not just GET.
        turn = client.post(
            f"/api/v1/tutor/sessions/{session_id}/turn",
            json={"message": "我还是不会"},
            headers=space_only,
        )
        assert turn.status_code == 401, turn.text

    def test_llm_health_does_not_500(self, client) -> None:
        response = client.get("/api/v1/tutor/llm/health", headers=api_headers())
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["ok"] is True
        assert isinstance(payload["circuits"], dict)

    def test_llm_cost_and_config(self, client, monkeypatch) -> None:
        # Hermetic: this case must not depend on a live gateway. When a real
        # APP_GATEWAY_API_KEY is configured the catalog becomes available and
        # would reject the alias "tutor_main" with unknown_model; this test is
        # about cost/config persistence, so force the catalog-unavailable path
        # (same behaviour as CI / a machine without a gateway key).
        from app.adapters.llm_gateway import ModelCatalog
        from app.modules.tutor import api as tutor_api

        async def _unavailable(request, *, force=False):
            return ModelCatalog(available=False, reason="gateway_unreachable")

        monkeypatch.setattr(tutor_api, "_models_catalog", _unavailable)

        headers = api_headers()
        cost = client.get("/api/v1/tutor/llm/cost?month=2026-12", headers=headers)
        assert cost.status_code == 200, cost.text
        body = cost.json()
        assert body["month"] == "2026-12"
        assert body["lines"] == []
        assert body["total_credits"] == 0.0

        forbidden = client.put(
            "/api/v1/tutor/llm/config",
            json={"model_alias": "tutor_main"},
            headers=api_headers(space_id=UUID(headers["X-Space-Id"]), user_id=UUID(headers["X-User-Id"]), role="member"),
        )
        assert forbidden.status_code == 403

        ok = client.put(
            "/api/v1/tutor/llm/config",
            json={"model_alias": "tutor_main", "fallback_alias": "tutor_lite", "max_tokens": 900},
            headers=headers,
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["model_alias"] == "tutor_main"

    def test_solution_blocked_then_allowed_with_question(self, client, monkeypatch) -> None:
        # No questions module question exists here; a session without question_id
        # still enforces the policy gate.
        headers = api_headers()
        created = client.post("/api/v1/tutor/sessions", json={}, headers=headers).json()
        response = client.post(
            f"/api/v1/tutor/sessions/{created['session_id']}/solution", headers=headers
        )
        # default solution_view == after_attempt and no attempt yet
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "solution_not_available"


# ================================================================== Adapter
class TestGatewayAdapter:
    async def test_chat_parses_model_and_provider_from_body(self) -> None:
        seen: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content)
            seen["path"] = request.url.path
            return httpx.Response(
                200,
                json={
                    "model": "actual-model-42",
                    "provider": "vendor-b",
                    "choices": [
                        {"message": {"content": "hi"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 9},
                },
            )

        adapter = LLMGatewayAdapter(
            GatewayConfig(base_url="http://gateway.test"),
            transport=httpx.MockTransport(handler),
        )
        response = await adapter.chat(
            model="tutor_main",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert seen["path"] == "/v1/chat/completions"
        assert seen["body"]["model"] == "tutor_main"
        assert response.model == "actual-model-42"
        assert response.provider == "vendor-b"
        assert response.input_tokens == 7
        assert response.output_tokens == 9
        assert response.finish_reason == "stop"
        await adapter.aclose()

    async def test_chat_falls_back_to_headers_and_alias(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"x-provider": "vendor-h", "x-model": "header-model"},
                json={
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )

        adapter = LLMGatewayAdapter(
            GatewayConfig(base_url="http://gateway.test"), transport=httpx.MockTransport(handler)
        )
        response = await adapter.chat(model="alias-1", messages=[{"role": "user", "content": "x"}])
        assert response.model == "header-model"
        assert response.provider == "vendor-h"

        def plain(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {},
                },
            )

        adapter2 = LLMGatewayAdapter(
            GatewayConfig(base_url="http://gateway.test"), transport=httpx.MockTransport(plain)
        )
        response2 = await adapter2.chat(
            model="alias-2", messages=[{"role": "user", "content": "x"}]
        )
        assert response2.model == "alias-2"
        assert response2.provider is None
        await adapter.aclose()
        await adapter2.aclose()

    async def test_5xx_is_retryable_and_never_retried_here(self) -> None:
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            return httpx.Response(503, text="upstream down")

        adapter = LLMGatewayAdapter(
            GatewayConfig(base_url="http://gateway.test"), transport=httpx.MockTransport(handler)
        )
        with pytest.raises(GatewayError) as error:
            await adapter.chat(model="m", messages=[{"role": "user", "content": "x"}])
        assert error.value.status == 503
        assert error.value.retryable is True
        assert calls["count"] == 1, "the adapter must not retry"
        await adapter.aclose()

    async def test_4xx_is_not_retryable(self) -> None:
        adapter = LLMGatewayAdapter(
            GatewayConfig(base_url="http://gateway.test"),
            transport=httpx.MockTransport(lambda request: httpx.Response(400, text="bad")),
        )
        with pytest.raises(GatewayError) as error:
            await adapter.chat(model="m", messages=[{"role": "user", "content": "x"}])
        assert error.value.status == 400
        assert error.value.retryable is False
        await adapter.aclose()

    async def test_transport_error_is_retryable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route")

        adapter = LLMGatewayAdapter(
            GatewayConfig(base_url="http://gateway.test"), transport=httpx.MockTransport(handler)
        )
        with pytest.raises(GatewayError) as error:
            await adapter.chat(model="m", messages=[{"role": "user", "content": "x"}])
        assert error.value.retryable is True
        assert error.value.code == "gateway_unreachable"
        await adapter.aclose()

    async def test_probe_failure_is_not_an_exception(self) -> None:
        adapter = LLMGatewayAdapter(
            GatewayConfig(base_url="http://gateway.test"),
            transport=httpx.MockTransport(lambda request: httpx.Response(500, text="down")),
        )
        health = await adapter.probe()
        assert health.reachable is False
        assert health.status_code == 500
        await adapter.aclose()

    async def test_probe_lists_models(self) -> None:
        adapter = LLMGatewayAdapter(
            GatewayConfig(base_url="http://gateway.test"),
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"data": [{"id": "tutor_main"}]})
            ),
        )
        health = await adapter.probe()
        assert health.reachable is True
        assert health.models == ("tutor_main",)
        await adapter.aclose()

    async def test_embeddings_preserve_order(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "model": "embed-model",
                    "data": [
                        {"index": 1, "embedding": [2.0, 2.0]},
                        {"index": 0, "embedding": [1.0, 1.0]},
                    ],
                    "usage": {"prompt_tokens": 4},
                },
            )

        adapter = LLMGatewayAdapter(
            GatewayConfig(base_url="http://gateway.test"), transport=httpx.MockTransport(handler)
        )
        result = await adapter.embed(
            model="embed", texts=["a", "b"], purpose="document"
        )
        assert result.vectors == [[1.0, 1.0], [2.0, 2.0]]
        assert result.input_tokens == 4
        await adapter.aclose()


# =================================================================== Config
def test_level_index_and_policy_values() -> None:
    assert level_index("L0") == 0
    assert level_index("L4") == 4
    assert level_index("garbage") == 0
    assert Policy.ADAPTIVE_L0L3.value == "adaptive_L0L3"
    assert SolutionView.AFTER_ATTEMPT.value == "after_attempt"
# ============================================== B3: 选题原因 / 材料定位 / 对话恢复
class TestTutorSelectionAndTurns:
    """B3 验收 3、4：会话要能自证选题原因与材料位置，刷新后能读回对话。"""

    def test_session_carries_selection_reason_and_material(self, client) -> None:
        headers = api_headers()
        created = client.post(
            "/api/v1/tutor/sessions",
            json={
                "selection_reason": "来自课程节点「一元一次方程」：上次卡在去分母",
                "material": {
                    "title": "人教版七上 · 3.1 从算式到方程",
                    "locator": "P82 例 1",
                },
            },
            headers=headers,
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["selection_reason"].startswith("来自课程节点")
        assert body["material"]["title"].startswith("人教版七上")
        assert body["material"]["locator"] == "P82 例 1"

        fetched = client.get(
            f"/api/v1/tutor/sessions/{body['session_id']}", headers=headers
        )
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["selection_reason"] == body["selection_reason"]
        assert fetched.json()["material"]["locator"] == "P82 例 1"

    def test_free_session_has_no_selection_context(self, client) -> None:
        headers = api_headers()
        free = client.post("/api/v1/tutor/sessions", json={}, headers=headers).json()
        assert free["selection_reason"] is None
        assert free["material"] is None
        assert free["node_id"] is None

        # 全空白不算理由，落库为 None，前端不会显示一个空气泡。
        blank = client.post(
            "/api/v1/tutor/sessions",
            json={"selection_reason": "   "},
            headers=headers,
        ).json()
        assert blank["selection_reason"] is None

    def test_session_carries_knowledge_node_id(self, client) -> None:
        """B3 验收 1：从课程节点进来时，会话真的挂在那个节点上。"""

        headers = api_headers()
        created = client.post(
            "/api/v1/tutor/sessions",
            json={
                "node_id": str(self._create_node(client, headers)),
                "selection_reason": "按学习路径学「一元一次方程」（第 1 步）",
            },
            headers=headers,
        )
        assert created.status_code == 200, created.text
        node_id = created.json()["node_id"]
        assert node_id == str(self._node_id)
        fetched = client.get(
            f"/api/v1/tutor/sessions/{created.json()['session_id']}", headers=headers
        )
        assert fetched.json()["node_id"] == node_id

    def test_unknown_knowledge_node_is_rejected(self, client) -> None:
        headers = api_headers()
        created = client.post(
            "/api/v1/tutor/sessions",
            json={"node_id": str(uuid4())},
            headers=headers,
        )
        assert created.status_code == 404, created.text
        assert created.json()["error"]["code"] == "knowledge_node_not_found"

    def _create_node(self, client, headers) -> UUID:
        response = client.post(
            "/api/v1/knowledge/nodes",
            json={
                "stage_tag": "middle",
                "subject": "math",
                "code": f"b3-{uuid4().hex[:8]}",
                "name": "一元一次方程",
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        self._node_id = UUID(response.json()["id"])
        return self._node_id

    def test_turns_endpoint_restores_dialogue_in_order(self, client) -> None:
        headers = api_headers()
        session = client.post("/api/v1/tutor/sessions", headers=headers).json()
        sid = session["session_id"]
        for message in ("我先试着做", "还是不对"):
            reply = client.post(
                f"/api/v1/tutor/sessions/{sid}/turn",
                json={"message": message, "error_type": "concept_error"},
                headers=headers,
            )
            assert reply.status_code == 200, reply.text

        turns = client.get(f"/api/v1/tutor/sessions/{sid}/turns", headers=headers)
        assert turns.status_code == 200, turns.text
        payload = turns.json()
        assert payload["session_id"] == sid
        assert payload["total"] == len(payload["items"])
        assert payload["total"] >= 4, payload
        roles = [item["role"] for item in payload["items"]]
        assert roles[0] == "user"
        assert "assistant" in roles
        indexes = [item["turn_index"] for item in payload["items"]]
        assert indexes == sorted(indexes)
        assert any("我先试着做" in item["content"] for item in payload["items"])

        # after：只回比它新的回合
        first_index = payload["items"][0]["turn_index"]
        tail = client.get(
            f"/api/v1/tutor/sessions/{sid}/turns?after={first_index}",
            headers=headers,
        )
        assert tail.status_code == 200, tail.text
        assert len(tail.json()["items"]) == payload["total"] - 1

        last_index = payload["items"][-1]["turn_index"]
        empty = client.get(
            f"/api/v1/tutor/sessions/{sid}/turns?after={last_index}",
            headers=headers,
        )
        assert empty.json()["items"] == []

    def test_turns_are_scoped_to_the_learner(self, client) -> None:
        owner = api_headers()
        sid = client.post("/api/v1/tutor/sessions", headers=owner).json()["session_id"]

        # 同空间、另一个用户：拿不到别人的对话
        other_user = api_headers(
            space_id=UUID(owner["X-Space-Id"]), user_id=uuid4()
        )
        assert (
            client.get(f"/api/v1/tutor/sessions/{sid}/turns", headers=other_user).status_code
            == 404
        )

        # 同用户、另一个空间：也拿不到
        other_space = api_headers(
            space_id=uuid4(), user_id=UUID(owner["X-User-Id"])
        )
        assert (
            client.get(f"/api/v1/tutor/sessions/{sid}/turns", headers=other_space).status_code
            == 404
        )
