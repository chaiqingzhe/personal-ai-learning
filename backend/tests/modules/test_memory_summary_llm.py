"""摘要生成器的模型边界（阶段 5B）：只消费 ``LLMClient``。

fake ``chat`` 成功 → 模型摘要；抛错 / 非 JSON / ``ServiceNotFound`` → 规则兜底
+ ``degraded=True``，不 500、不阻塞。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select

from app.kernel.context import ServiceRegistry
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
from app.kernel.errors import ServiceNotFound
from app.modules.memory.models import MemoryAssertion, MemoryDerivationRun
from app.modules.memory.summary.generator import RULE_SUFFIX, MemorySummaryService


@dataclass(frozen=True, slots=True)
class _FakeResponse:
    content: str
    model: str = "fake-llm-1"
    model_version: str = "2026-01"
    provider: str | None = "fake"


class FakeLLM(LLMClient):
    def __init__(
        self,
        *,
        content: str = '{"content": "模型生成的摘要"}',
        error: BaseException | None = None,
    ) -> None:
        self.content = content
        self.error = error
        self.calls: list[dict[str, Any]] = []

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
        self.calls.append(
            {
                "task_type": task_type,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "json_schema": json_schema,
                "messages": messages,
            }
        )
        if self.error is not None:
            raise self.error
        return _FakeResponse(content=self.content)  # type: ignore[return-value]

    async def embed(
        self,
        ctx: RequestContext,
        texts: list[str],
        *,
        purpose: EmbedPurpose,
    ) -> list[list[float]]:
        return []


def _ctx(user_id: UUID) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=uuid4(),
        role="student",
        request_id="summary-llm",
        trace_id="summary-llm",
    )


async def _seed_assertion(db, user_id: UUID) -> UUID:
    row = MemoryAssertion(
        user_id=user_id,
        assertion_type="preference",
        origin_type="user_stated",
        authority_level="self_report",
        subject_type="subject",
        subject_id="数学",
        academic_subject="数学",
        subject_key="subject:数学",
        predicate="preferred_example_order",
        object_value="偏好先看例题",
        object_type="text",
        content="偏好先看例题",
        fact_type="preference",
        confidence=0.6,
        status="accepted",
        version=1,
        created_by="user",
    )
    async with db.session() as session:
        session.add(row)
    return row.id


def _registry(client: LLMClient) -> ServiceRegistry:
    services = ServiceRegistry()
    services.register(LLMClient, client)
    return services


async def _run(db, services: ServiceRegistry):  # noqa: ANN001
    user_id = uuid4()
    await _seed_assertion(db, user_id)
    return user_id, await MemorySummaryService(db, services).rebuild(
        _ctx(user_id), scope_type="subject", academic_subject="数学", tier="mid"
    )


async def test_fake_llm_summary_is_used_and_run_records_model(db) -> None:
    fake = FakeLLM()
    user_id, result = await _run(db, _registry(fake))

    assert result.degraded is False
    assert result.summary.content == "模型生成的摘要"
    assert result.summary.generator_version == "memory-summary/v1+llm:fake-llm-1"

    call = fake.calls[0]
    assert call["task_type"] is TaskType.SUMMARIZE
    assert call["temperature"] == 0.2
    assert call["max_tokens"] == 800
    assert call["json_schema"] is not None
    assert [message.role for message in call["messages"]] == ["system", "user"]

    async with db.session() as session:
        run = await session.get(MemoryDerivationRun, result.derivation_run_id)
        assert run.model_name == "fake-llm-1"
        assert run.model_version == "2026-01"
        assert run.error_code is None


async def test_llm_error_falls_back_to_rule(db) -> None:
    fake = FakeLLM(error=RuntimeError("gateway boom"))
    _, result = await _run(db, _registry(fake))

    assert result.degraded is True
    assert result.summary.generator_version.endswith(RULE_SUFFIX)
    assert "偏好先看例题" in result.summary.content
    async with db.session() as session:
        run = await session.get(MemoryDerivationRun, result.derivation_run_id)
        assert run.status == "succeeded"
        assert run.model_name is None
        assert run.error_code == "llm_error"
        assert "boom" in (run.error_detail or "")


async def test_non_json_response_falls_back_to_rule(db) -> None:
    fake = FakeLLM(content="这不是 JSON")
    _, result = await _run(db, _registry(fake))

    assert result.degraded is True
    assert result.summary.generator_version.endswith(RULE_SUFFIX)
    async with db.session() as session:
        run = await session.get(MemoryDerivationRun, result.derivation_run_id)
        assert run.error_code == "llm_invalid_response"


async def test_service_not_found_falls_back_to_rule(db) -> None:
    fake = FakeLLM(error=ServiceNotFound("llm", "not registered"))
    _, result = await _run(db, _registry(fake))

    assert result.degraded is True
    async with db.session() as session:
        run = await session.get(MemoryDerivationRun, result.derivation_run_id)
        assert run.error_code == "llm_unavailable"


async def test_llm_summary_does_not_write_summary_assertion(db) -> None:
    fake = FakeLLM()
    user_id, _ = await _run(db, _registry(fake))

    async with db.session() as session:
        rows = (
            await session.execute(
                select(MemoryAssertion).where(
                    MemoryAssertion.user_id == user_id,
                    MemoryAssertion.assertion_type == "summary",
                )
            )
        ).scalars().all()
    assert rows == []
