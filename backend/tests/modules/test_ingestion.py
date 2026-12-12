"""Ingestion module tests: routing, state machine, PII, budget, chunks, retrieval.

The API tests use the shared ``client`` fixture (full application) so the mounted
prefix and service registration are exercised for real. Pure pipeline tests use
the isolated ``db`` fixture and inject fake providers/scrubbers — no network.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.adapters.parse import (
    LOCAL_TEXT_CHANNEL,
    ParsePollResult,
    ParseProviderRegistry,
    ParseSource,
)
from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.document import DocumentParser, SourceRef
from app.kernel.contracts.llm import LLMClient
from app.kernel.contracts.retrieval import RetrievalFilters, RetrievedChunk
from app.modules.ingestion import repository as repo
from app.modules.ingestion import worker
from app.modules.ingestion.models import (
    KnowledgeChunk,
    ParseTask,
    PiiScrubLog,
    SourceDocument,
)
from app.modules.ingestion.pipeline import DocumentPipeline
from app.modules.ingestion.retrieval import HybridRetrievalService, _keyword_terms
from app.modules.ingestion.routing import select_route
from app.kernel.errors import Conflict
from app.modules.ingestion.state import (
    InvalidTaskTransition,
    MissingSpace,
    assert_transition,
)

DEFAULT_NODE = {
    "nodes": [
        {
            "node_type": "text",
            "content": "默认解析内容",
            "page_no": 1,
            "source_bbox": [0.0, 0.0, 10.0, 10.0],
        }
    ]
}


# --------------------------------------------------------------------- fakes
@dataclass
class FakeProvider:
    """Deterministic in-process parse channel for state machine tests."""

    channel: str
    external: bool = False
    confidence: float | None = 0.99
    cost_credits: float = 0.0
    estimate: float = 0.0
    payload: dict = field(default_factory=lambda: dict(DEFAULT_NODE))
    fail_submit: bool = False
    poll_statuses: list[str] = field(default_factory=list)
    submit_calls: int = 0
    poll_calls: int = 0
    submitted: list[ParseSource] = field(default_factory=list)

    def estimate_credits(self, source: ParseSource, channel_conf: dict) -> float:
        return self.estimate

    def submit(self, source: ParseSource, channel_conf: dict) -> str:
        self.submit_calls += 1
        self.submitted.append(source)
        if self.fail_submit:
            raise RuntimeError("provider submit boom")
        return f"{self.channel}-task-1"

    def poll(self, external_task_id: str) -> ParsePollResult:
        self.poll_calls += 1
        status = "succeeded"
        if self.poll_statuses:
            status = self.poll_statuses[min(self.poll_calls - 1, len(self.poll_statuses) - 1)]
        if status == "succeeded":
            return ParsePollResult(
                status="succeeded",
                payload=self.payload,
                confidence=self.confidence,
                cost_credits=self.cost_credits,
            )
        if status == "pending":
            return ParsePollResult(status="pending")
        return ParsePollResult(status=status, error="provider says no")


class FakeScrubber:
    def __init__(
        self,
        *,
        scrubbed: bool = True,
        pii_found: bool = True,
        entity_count: int = 1,
        replace: tuple[str, str] | None = None,
    ) -> None:
        self.scrubbed = scrubbed
        self.pii_found = pii_found
        self.entity_count = entity_count
        self.replace = replace
        self.calls = 0
        self.restore_calls = 0

    def scrub(self, ctx: RequestContext, text: str):
        self.calls += 1
        scrubbed_text = text
        if self.replace is not None:
            scrubbed_text = text.replace(self.replace[0], self.replace[1])
        return SimpleNamespace(
            text=scrubbed_text,
            pii_found=self.pii_found,
            mapping_count=self.entity_count,
            pii_scrubbed=self.scrubbed,
        )

    def restore(self, ctx: RequestContext, text: str) -> str:
        self.restore_calls += 1
        if self.replace is not None:
            return text.replace(self.replace[1], self.replace[0])
        return text


@pytest.fixture
def config() -> ConfigRegistry:
    return ConfigRegistry()


@pytest.fixture
def space_id() -> UUID:
    return uuid4()


def make_ctx(space_id: UUID | None, *, user_id: UUID | None = None) -> RequestContext:
    return RequestContext(
        user_id=user_id or uuid4(),
        space_id=space_id,
        role="owner",
        request_id="test-request",
        trace_id="test-trace",
    )


def make_pipeline(
    db,
    config: ConfigRegistry,
    *,
    providers: dict | None = None,
    scrubber=None,
    http_factory=None,
) -> DocumentPipeline:
    if http_factory is None:

        def http_factory(channel: str, conf: dict):
            raise AssertionError("cloud provider must not be instantiated")

    registry = ParseProviderRegistry(config, http_provider_factory=http_factory)
    return DocumentPipeline(
        db,
        config,
        provider_registry=registry,
        provider_overrides=providers or {},
        scrubber=scrubber,
    )


def fake_routing(*, primary: str, fallback: str | None = None, min_confidence: float | None = None) -> dict:
    entry: dict = {"primary": primary}
    if fallback:
        entry["fallback"] = fallback
    if min_confidence is not None:
        entry["min_confidence"] = min_confidence
    return {"test_profile": entry}


async def create_text_doc(pipeline: DocumentPipeline, ctx: RequestContext, text: str, *, mime: str = "text/markdown", name: str = "doc.md"):
    return await pipeline.create_document(
        ctx,
        name=name,
        mime=mime,
        content=text.encode("utf-8"),
        storage_uri=None,
        metadata={},
    )


async def insert_source_and_chunks(
    db,
    space_id: UUID,
    chunks: list[dict],
    *,
    name: str = "book.md",
) -> tuple[UUID, list[UUID]]:
    async with db.session() as session:
        document = SourceDocument(
            space_id=space_id,
            user_id=uuid4(),
            name=name,
            mime="text/markdown",
            size_bytes=10,
            sha256=hashlib.sha256(f"{space_id}:{name}:{uuid4()}".encode()).hexdigest(),
            status="parsed",
            parse_generation=1,
            index_version=max((item.get("index_version", 1) for item in chunks), default=1),
            doc_metadata={},
        )
        session.add(document)
        await session.flush()
        ids: list[UUID] = []
        for item in chunks:
            content = item["content"]
            row = KnowledgeChunk(
                space_id=space_id,
                source_id=document.id,
                parse_generation=item.get("parse_generation", 1),
                index_version=item.get("index_version", 1),
                chunk_type=item.get("chunk_type", "text"),
                title=item.get("title"),
                content=content,
                content_hash=hashlib.sha256(content.encode()).hexdigest(),
                source_page=item.get("source_page", 1),
                source_bbox=item.get("source_bbox"),
                embedding=item.get("embedding"),
            )
            session.add(row)
            await session.flush()
            ids.append(row.id)
        return document.id, ids


async def count_rows(db, model) -> int:
    async with db.session() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


# --------------------------------------------------------------------- routing
async def test_routing_profile_comes_from_config(config: ConfigRegistry, space_id: UUID) -> None:
    routing = config.get(space_id, "parse_routing")
    assert isinstance(routing, dict)

    decision = select_route(routing, requested_profile="k12", stage="unused")
    assert decision.primary == routing["k12"]["primary"]
    assert decision.fallback == routing["k12"]["fallback"]
    assert decision.min_confidence == routing["k12"]["min_confidence"]
    assert decision.selected == routing["k12"]["primary"]
    assert "requested_profile" in decision.reason

    # The same table drives a college profile without any code branch on "college".
    other = select_route(routing, requested_profile="college")
    assert other.primary == routing["college"]["primary"]
    assert other.latex_heavy is bool(routing["college"].get("latex_heavy"))
    assert other.fallback == routing["college"]["fallback"]


async def test_routing_college_profile_produces_latex_chunks(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    pipeline = make_pipeline(db, config)
    ctx = make_ctx(space_id)
    record = await create_text_doc(
        pipeline,
        ctx,
        "# 物理\n\n质能方程 $E=mc^2$ 很重要。",
    )
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)
    snapshot = await pipeline.enqueue(ctx, source, profile="college")
    snapshot = await pipeline.process_task(snapshot.id)
    assert snapshot.status == "succeeded"
    assert snapshot.payload["router_decision"]["latex_heavy"] is True

    async with db.session() as session:
        rows = (
            await session.execute(select(KnowledgeChunk).where(KnowledgeChunk.space_id == space_id))
        ).scalars().all()
    assert any(chunk.chunk_type == "latex_heavy" for chunk in rows)


async def test_low_confidence_switches_to_configured_fallback(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    primary = FakeProvider(
        channel="fake_primary",
        confidence=0.10,
        payload={"nodes": [{"node_type": "text", "content": "primary result", "page_no": 1}]},
    )
    fallback = FakeProvider(
        channel="fake_fallback",
        confidence=0.99,
        payload={"nodes": [{"node_type": "text", "content": "fallback result", "page_no": 2}]},
    )
    config.replace_override(
        space_id,
        "parse_routing",
        fake_routing(primary="fake_primary", fallback="fake_fallback", min_confidence=0.75),
    )
    pipeline = make_pipeline(
        db,
        config,
        providers={"fake_primary": primary, "fake_fallback": fallback},
    )
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "低置信度回退测试")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "succeeded"
    assert snapshot.channel == "fake_fallback"
    assert snapshot.payload["confidence_retry_used"] is True
    assert snapshot.payload["router_decision"]["fallback_reason"] == "low_confidence"
    assert snapshot.payload["result"]["channel_used"] == "fake_fallback"
    assert primary.poll_calls == 1
    assert fallback.submit_calls == 1
    assert snapshot.attempt_count == 4  # submit+poll for both channels


# ------------------------------------------------------------- state machine
async def test_enqueue_is_idempotent_per_generation(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    pipeline = make_pipeline(db, config)
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "幂等键测试")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    first = await pipeline.enqueue(ctx, source, parse_generation=1)
    second = await pipeline.enqueue(ctx, source, parse_generation=1)
    assert first.id == second.id
    assert await count_rows(db, ParseTask) == 1

    # A new generation is a different idempotency key.
    third = await pipeline.enqueue(ctx, source, parse_generation=2)
    assert third.id != first.id
    assert await count_rows(db, ParseTask) == 2


def test_illegal_state_transitions_are_rejected() -> None:
    with pytest.raises(InvalidTaskTransition):
        assert_transition("queued", "succeeded")
    with pytest.raises(InvalidTaskTransition):
        assert_transition("succeeded", "polling")
    assert_transition("queued", "submitted")
    assert_transition("polling", "succeeded")
    assert_transition("failed", "queued")


async def test_retry_limit_ends_in_failed_terminal(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    failing = FakeProvider(channel="fake_failing", fail_submit=True)
    config.replace_override(space_id, "parse_routing", fake_routing(primary="fake_failing"))
    config.set_override(
        space_id,
        "parse_polling",
        {"max_attempts": 2, "backoff_seconds": [0]},
    )
    pipeline = make_pipeline(db, config, providers={"fake_failing": failing})
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "失败重试上限")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "failed"
    assert snapshot.attempt_count == 2
    assert snapshot.max_attempts == 2
    assert "max_attempts_exceeded" in (snapshot.last_error or "")
    assert failing.submit_calls == 2

    again = await pipeline.process_task(snapshot.id)
    assert again.status == "failed"
    with pytest.raises(Conflict):
        await pipeline.retry(ctx, snapshot.id)


async def test_document_parser_contract_returns_full_provenance(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    provider = FakeProvider(
        channel="fake_provenance",
        confidence=0.93,
        cost_credits=0.25,
        payload={
            "nodes": [
                {
                    "node_id": "node-1",
                    "node_type": "paragraph",
                    "content": "带溯源的段落",
                    "page_no": 4,
                    "source_bbox": [0.1, 0.2, 0.3, 0.4],
                }
            ],
            "page_bboxes": [{"page": 4, "x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0}],
            "page_count": 4,
        },
    )
    config.replace_override(space_id, "parse_routing", fake_routing(primary="fake_provenance"))
    # ``parse()`` has no profile argument (kernel contract), so point the stage at
    # the fake routing profile through configuration instead.
    config.set_override(space_id, "stage_profiles", {"middle": {"parse_profile": "test_profile"}})
    pipeline = make_pipeline(db, config, providers={"fake_provenance": provider})
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "溯源契约测试")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    parsed = await pipeline.parse(ctx, source, parse_generation=1)

    assert parsed.doc_id == str(record.id)
    assert parsed.parse_generation == 1
    assert parsed.channel_used == "fake_provenance"
    assert parsed.root_sha256 == record.sha256
    assert parsed.router_decision["primary"] == "fake_provenance"
    assert parsed.parser_confidence == pytest.approx(0.93)
    assert parsed.cost_credits == pytest.approx(0.25)
    assert parsed.pii_scrubbed is False
    assert parsed.source_page == 4
    assert parsed.source_bbox == (0.1, 0.2, 0.3, 0.4)
    assert parsed.page_bboxes[0]["page"] == 4
    assert parsed.nodes[0].node_type == "paragraph"


async def test_repeated_poll_is_idempotent(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    pipeline = make_pipeline(db, config)
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "轮询幂等")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source)
    succeeded = await pipeline.process_task(snapshot.id)
    assert succeeded.status == "succeeded"
    chunks_after_first = await count_rows(db, KnowledgeChunk)

    repeated = await pipeline.process_task(succeeded.id)
    assert repeated.status == "succeeded"
    assert repeated.cost_credits == succeeded.cost_credits
    assert await count_rows(db, KnowledgeChunk) == chunks_after_first


# ------------------------------------------------------------------------ PII
async def test_pii_unscrubbed_result_blocks_external_egress(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    scrubber = FakeScrubber(scrubbed=False, pii_found=True, entity_count=3)
    provider = FakeProvider(channel="fake_external", external=True)
    config.replace_override(space_id, "parse_routing", fake_routing(primary="fake_external"))
    pipeline = make_pipeline(
        db,
        config,
        providers={"fake_external": provider},
        scrubber=scrubber,
    )
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "张三的手机号 13800000000")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "failed"
    assert snapshot.payload["error_code"] == "pii_scrubbed_required"
    assert provider.submit_calls == 0
    assert scrubber.calls == 1
    assert scrubber.pii_found is True


class NonMaskingScrubber:
    """Reports PII but returns the original text (must be refused externally)."""

    def __init__(self) -> None:
        self.calls = 0

    def scrub(self, ctx: RequestContext, text: str):
        self.calls += 1
        return SimpleNamespace(text=text, pii_found=True, mapping_count=2)

    def restore(self, ctx: RequestContext, text: str) -> str:
        return text


async def test_pii_scrubber_that_reports_but_does_not_mask_is_refused(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    scrubber = NonMaskingScrubber()
    provider = FakeProvider(channel="fake_external", external=True)
    config.replace_override(space_id, "parse_routing", fake_routing(primary="fake_external"))
    pipeline = make_pipeline(
        db,
        config,
        providers={"fake_external": provider},
        scrubber=scrubber,
    )
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "张三 13800000000")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "failed"
    assert snapshot.payload["error_code"] == "pii_scrubbed_required"
    assert scrubber.calls == 1
    assert provider.submit_calls == 0


async def test_external_provider_receives_masked_text_and_chunks_are_restored(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    scrubber = FakeScrubber(
        scrubbed=True,
        pii_found=True,
        entity_count=2,
        replace=("张三", "[PII_1]"),
    )
    provider = FakeProvider(
        channel="fake_external",
        external=True,
        payload={
            "nodes": [
                {
                    "node_type": "text",
                    "content": "[PII_1]的试卷内容",
                    "page_no": 1,
                    "source_bbox": [0, 0, 100, 20],
                }
            ]
        },
    )
    config.replace_override(space_id, "parse_routing", fake_routing(primary="fake_external"))
    pipeline = make_pipeline(
        db,
        config,
        providers={"fake_external": provider},
        scrubber=scrubber,
    )
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "张三的试卷内容")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "succeeded", snapshot.last_error
    assert provider.submitted[0].text == "[PII_1]的试卷内容"
    assert "张三" not in (provider.submitted[0].text or "")
    async with db.session() as session:
        chunks = (
            await session.execute(select(KnowledgeChunk).where(KnowledgeChunk.space_id == space_id))
        ).scalars().all()
        logs = (await session.execute(select(PiiScrubLog))).scalars().all()
    assert chunks[0].content == "张三的试卷内容"
    assert logs and logs[0].entity_count == 2


# --------------------------------------------------------------------- budget
async def test_budget_limit_fails_before_submit(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    provider = FakeProvider(channel="fake_costly", estimate=5.0)
    config.replace_override(space_id, "parse_routing", fake_routing(primary="fake_costly"))
    config.set_override(space_id, "budget", {"per_doc_max_credits": 0.1})
    pipeline = make_pipeline(db, config, providers={"fake_costly": provider})
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "预算超限")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    assert snapshot.status == "failed"
    assert snapshot.payload["error_code"] == "budget_exceeded"
    assert provider.submit_calls == 0

    with pytest.raises(Exception) as excinfo:
        await pipeline.parse(ctx, source, parse_generation=1)
    assert "budget_exceeded" in str(excinfo.value)


# --------------------------------------------------------------------- chunks
async def test_chunks_keep_page_bbox_and_dedupe_duplicate_content(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    provider = FakeProvider(
        channel="fake_layout",
        payload={
            "nodes": [
                {
                    "node_type": "text",
                    "content": "重复内容",
                    "page_no": 2,
                    "source_bbox": [1.0, 2.0, 3.0, 4.0],
                },
                {
                    "node_type": "text",
                    "content": "重复内容",
                    "page_no": 2,
                    "source_bbox": [1.0, 2.0, 3.0, 4.0],
                },
                {"node_type": "text", "content": "另一段", "page_no": 3},
            ],
            "page_bboxes": [{"page": 2}],
        },
    )
    config.replace_override(space_id, "parse_routing", fake_routing(primary="fake_layout"))
    pipeline = make_pipeline(db, config, providers={"fake_layout": provider})
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "切块测试")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)
    assert snapshot.status == "succeeded", snapshot.last_error

    async with db.session() as session:
        chunks = (
            await session.execute(
                select(KnowledgeChunk)
                .where(KnowledgeChunk.space_id == space_id)
                .order_by(KnowledgeChunk.source_page)
            )
        ).scalars().all()
    assert len(chunks) == 2  # duplicate content deduped
    dup = next(chunk for chunk in chunks if chunk.content == "重复内容")
    assert dup.source_page == 2
    assert dup.source_bbox == [1.0, 2.0, 3.0, 4.0]
    constraints = {constraint.name for constraint in KnowledgeChunk.__table__.constraints}
    assert "uq_knowledge_chunks_source_gen_hash" in constraints


# ------------------------------------------------------------------ retrieval
async def test_retrieval_is_space_isolated(db, config: ConfigRegistry) -> None:
    space_a, space_b = uuid4(), uuid4()
    _, ids_a = await insert_source_and_chunks(
        db, space_a, [{"content": "photosynthesis in space A"}], name="a.md"
    )
    _, ids_b = await insert_source_and_chunks(
        db, space_b, [{"content": "photosynthesis in space B"}], name="b.md"
    )
    retrieval = HybridRetrievalService(db, config)

    result_a = await retrieval.search_with_meta(make_ctx(space_a), "photosynthesis")
    result_b = await retrieval.search_with_meta(make_ctx(space_b), "photosynthesis")

    assert [chunk.chunk_id for chunk in result_a.chunks] == [str(ids_a[0])]
    assert [chunk.chunk_id for chunk in result_b.chunks] == [str(ids_b[0])]
    assert result_a.routes["keyword"]["candidates"] == 1
    assert result_b.routes["keyword"]["candidates"] == 1

    filtered = await retrieval.search_with_meta(
        make_ctx(space_a),
        "photosynthesis",
        filters=RetrievalFilters(source_ids=(str(ids_a[0]),)),
    )
    assert filtered.routes["metadata"]["status"] == "ok"


def test_keyword_terms_cover_phrase_latin_and_chinese_windows() -> None:
    terms = _keyword_terms("DNA 双螺旋结构")

    assert terms[0] == "dna 双螺旋结构"  # 整串短语优先，命中即高权重
    assert "dna" in terms
    assert {"双螺旋结构", "双螺旋"} <= set(terms)  # 长窗口优先于二元组
    assert _keyword_terms("a") == []  # 单字不召回：噪声远大于收益
    assert "勾股定理" in _keyword_terms("勾股定理的证明方法")
    assert len(_keyword_terms("勾股定理的证明方法")) <= 8


async def test_keyword_route_matches_chinese_terms_not_just_whole_phrase(
    db, config: ConfigRegistry
) -> None:
    """一条中文问句要能命中「只是部分字面相同」的教材段落。

    回归点：早先关键词路只做整串 ``LIKE '%勾股定理的证明方法%'``，正文写「勾股定理的
    证明」也算不命中，检索结果经常是 0 条。
    """

    space_id = uuid4()
    _, (proof_id, application_id, unrelated_id) = await insert_source_and_chunks(
        db,
        space_id,
        [
            {
                "content": "勾股定理的证明：用四个全等直角三角形拼出正方形，面积法可证。",
                "title": "数学八年级上册.pdf",
            },
            {
                "content": "勾股定理的应用：已知两条直角边，求斜边长度。",
                "title": "数学八年级上册.pdf",
            },
            {"content": "三角形内角和是 180 度，与本题无关。"},
        ],
        name="数学八年级上册.pdf",
    )
    retrieval = HybridRetrievalService(db, config)

    result = await retrieval.search_with_meta(make_ctx(space_id), "勾股定理的证明方法")

    ids = [chunk.chunk_id for chunk in result.chunks]
    assert str(proof_id) in ids
    assert str(application_id) in ids
    assert str(unrelated_id) not in ids
    assert ids[0] == str(proof_id)  # 「证明」也命中的段落排最前
    assert result.routes["keyword"]["terms"][0] == "勾股定理的证明方法"
    assert "勾股定理" in result.routes["keyword"]["terms"]


async def test_portable_vector_route_skips_when_space_exceeds_chunk_cap(
    db, config: ConfigRegistry
) -> None:
    """SQLite 便携向量路超过 chunk 上限时跳过，而不是读 100s 才返回。"""

    space_id = uuid4()
    await insert_source_and_chunks(
        db,
        space_id,
        [{"content": "photosynthesis light reaction", "embedding": [1.0, 0.0]}],
        name="cap.md",
    )
    config.set_override(space_id, "retrieval", {"vector_portable_max_chunks": 0})
    retrieval = HybridRetrievalService(db, config)

    result = await retrieval.search_with_meta(
        make_ctx(space_id),
        "photosynthesis",
        filters=RetrievalFilters(extra={"query_embedding": [1.0, 0.0]}),
    )

    assert result.routes["vector"]["status"] == "skipped"
    assert result.routes["vector"]["reason"] == "portable_vector_over_cap"
    assert result.routes["vector"]["scoped_chunks"] == 1
    assert result.routes["keyword"]["candidates"] == 1


async def test_cache_key_includes_space_id(db, config: ConfigRegistry) -> None:
    space_a, space_b = uuid4(), uuid4()
    await insert_source_and_chunks(db, space_a, [{"content": "cache alpha"}], name="a.md")
    await insert_source_and_chunks(db, space_b, [{"content": "cache beta"}], name="b.md")
    retrieval = HybridRetrievalService(db, config)

    first = await retrieval.search_with_meta(make_ctx(space_a), "cache")
    second = await retrieval.search_with_meta(make_ctx(space_a), "cache")
    other = await retrieval.search_with_meta(make_ctx(space_b), "cache")

    assert first.cached is False
    assert second.cached is True
    assert other.cached is False
    assert first.chunks[0].chunk_id != other.chunks[0].chunk_id
    keys = retrieval.cache.keys()
    assert any(key[0] == str(space_a) for key in keys)
    assert any(key[0] == str(space_b) for key in keys)
    assert all(len(key) >= 6 for key in keys)


async def test_index_version_change_invalidates_cache(db, config: ConfigRegistry) -> None:
    space_id = uuid4()
    _, ids = await insert_source_and_chunks(
        db, space_id, [{"content": "index version one"}], name="v1.md"
    )
    retrieval = HybridRetrievalService(db, config)
    first = await retrieval.search_with_meta(make_ctx(space_id), "index")
    assert first.cached is False
    assert (await retrieval.search_with_meta(make_ctx(space_id), "index")).cached is True

    await insert_source_and_chunks(
        db,
        space_id,
        [{"content": "index version two", "index_version": 2}],
        name="v2.md",
    )
    refreshed = await retrieval.search_with_meta(make_ctx(space_id), "index")
    assert refreshed.cached is False
    assert refreshed.index_version == 2
    refreshed_ids = {chunk.chunk_id for chunk in refreshed.chunks}
    assert str(ids[0]) in refreshed_ids


async def test_rrf_fusion_order_is_stable(db, config: ConfigRegistry) -> None:
    space_id = uuid4()
    _, (a_id, b_id, c_id) = await insert_source_and_chunks(
        db,
        space_id,
        [
            {
                "content": "photosynthesis light reaction",
                "embedding": [1.0, 0.0],
                "source_page": 1,
            },
            {
                "content": "photosynthesis dark reaction",
                "embedding": [0.0, 1.0],
                "source_page": 2,
            },
            {"content": "unrelated note", "embedding": [0.5, 0.5], "source_page": 3},
        ],
        name="rrf.md",
    )
    retrieval = HybridRetrievalService(db, config)
    filters = RetrievalFilters(extra={"query_embedding": [1.0, 0.0]})

    first = await retrieval.search_with_meta(make_ctx(space_id), "photosynthesis", filters=filters)
    retrieval.invalidate_cache()
    second = await retrieval.search_with_meta(make_ctx(space_id), "photosynthesis", filters=filters)

    first_ids = [chunk.chunk_id for chunk in first.chunks]
    second_ids = [chunk.chunk_id for chunk in second.chunks]
    assert first_ids == second_ids
    assert first_ids[0] == str(a_id)  # present in keyword + vector routes
    assert str(c_id) in first_ids
    scores = [chunk.score for chunk in first.chunks]
    assert scores == sorted(scores, reverse=True)
    assert set(first_ids) >= {str(a_id), str(b_id), str(c_id)}


async def test_cache_hit_cannot_bypass_space_verification(
    db,
    config: ConfigRegistry,
) -> None:
    space_a, space_b = uuid4(), uuid4()
    _, ids_a = await insert_source_and_chunks(db, space_a, [{"content": "scope check alpha"}], name="a.md")
    _, ids_b = await insert_source_and_chunks(db, space_b, [{"content": "scope check beta"}], name="b.md")
    retrieval = HybridRetrievalService(db, config)
    first = await retrieval.search_with_meta(make_ctx(space_a), "scope")
    assert first.cached is False

    # Poison the cache entry for space A with a chunk that belongs to space B.
    key = retrieval.cache.keys()[0]
    leaked = RetrievedChunk(
        chunk_id=str(ids_b[0]),
        source_id="foreign",
        content="scope check beta",
        score=0.99,
        route="keyword",
    )
    retrieval.cache.put(key, [leaked])

    second = await retrieval.search_with_meta(make_ctx(space_a), "scope")
    assert second.cached is False  # verification failed -> recomputed
    ids = [chunk.chunk_id for chunk in second.chunks]
    assert ids == [str(ids_a[0])]
    assert str(ids_b[0]) not in ids


async def test_manual_retry_after_budget_failure(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    provider = FakeProvider(channel="fake_costly", estimate=5.0)
    config.replace_override(space_id, "parse_routing", fake_routing(primary="fake_costly"))
    config.set_override(space_id, "budget", {"per_doc_max_credits": 0.1})
    pipeline = make_pipeline(db, config, providers={"fake_costly": provider})
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "预算修复后手动重试")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)
    failed = await pipeline.enqueue(ctx, source, profile="test_profile")
    assert failed.status == "failed"

    await pipeline.retry(ctx, failed.id)
    config.set_override(space_id, "budget", {"per_doc_max_credits": 10.0})
    retried = await pipeline.enqueue(ctx, source, profile="test_profile")
    assert retried.id == failed.id  # idempotency key reused, not a second task
    snapshot = await pipeline.process_task(failed.id)
    assert snapshot.status == "succeeded"


async def test_missing_space_is_rejected(db, config: ConfigRegistry) -> None:
    retrieval = HybridRetrievalService(db, config)
    with pytest.raises(MissingSpace):
        await retrieval.search(make_ctx(None), "anything")


# ------------------------------------------------------------------- provider
async def test_disabled_provider_never_instantiates_network_adapter(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    calls: list[str] = []

    def exploding_factory(channel: str, conf: dict):
        calls.append(channel)
        raise AssertionError("disabled provider must not be instantiated")

    config.replace_override(
        space_id,
        "parse_routing",
        fake_routing(primary="disabled_cloud", fallback="disabled_cloud_2"),
    )
    pipeline = make_pipeline(db, config, http_factory=exploding_factory)
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "禁用通道不发网络请求")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "succeeded"
    assert snapshot.channel == LOCAL_TEXT_CHANNEL
    assert calls == []
    assert snapshot.payload["channel_skipped"]["disabled_cloud"] == "not_configured"


async def test_binary_source_without_enabled_provider_fails(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    config.replace_override(space_id, "parse_routing", fake_routing(primary="disabled_cloud"))
    pipeline = make_pipeline(db, config)
    ctx = make_ctx(space_id)
    record = await pipeline.create_document(
        ctx,
        name="scan.pdf",
        mime="application/pdf",
        content=b"%PDF-1.7 fake scan",
        storage_uri="s3://bucket/scan.pdf",
        metadata={"page_count": 3},
    )
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "failed"
    assert snapshot.payload["error_code"] == "provider_disabled"


# ------------------------------------------------------------------ worker
async def test_worker_service_mode_wires_platform_dependencies(settings) -> None:
    """``--with-services`` must boot the same registry the API process uses.

    Regression: the resident worker ran without services, so the platform PII
    scrubber was missing (external egress gate closed) and failed tasks could
    not enter 待确认; ``embed_chunk`` also had no LLM gateway.
    """

    from app.modules.platform.contracts import (
        PendingConfirmationService,
        PiiScrubber,
    )

    runtime = await worker.build_worker_runtime(
        with_services=True, settings=settings
    )
    try:
        assert runtime.services is not None
        assert runtime.registry is not None
        # The parser registered by ingestion is the very pipeline the worker runs.
        parser = runtime.services.get(DocumentParser, requester="test-worker")
        assert parser is runtime.pipeline
        # Platform services required by the pipeline and by 待确认 落库.
        assert runtime.services.get(PiiScrubber, requester="test-worker") is not None
        assert (
            runtime.services.get(
                PendingConfirmationService, requester="test-worker"
            )
            is not None
        )
        # One scan over the freshly created schema must complete without error.
        summary = await worker.run_once(
            pipeline=runtime.pipeline,
            database=runtime.database,
            config=runtime.config,
            limit=5,
        )
        assert summary["status"] == "ok"
        assert summary["errors"] == []
    finally:
        await runtime.aclose()


async def test_worker_interval_mode_honours_with_services(settings) -> None:
    """Interval mode is no longer hard-wired to the bare pipeline."""

    bare = await worker.build_worker_runtime(settings=settings)
    try:
        assert bare.services is None
        assert bare.registry is None
    finally:
        await bare.aclose()

    wired = await worker.run_loop(
        limit=5,
        interval=0.0,
        with_services=True,
        settings=settings,
        max_rounds=1,
    )
    assert wired["status"] == "ok"
    assert wired["round"] == 1
    assert wired["errors"] == []

    # No flag → unchanged bare behaviour, one round still succeeds.
    plain = await worker.run_loop(
        limit=5,
        interval=0.0,
        settings=settings,
        max_rounds=1,
    )
    assert plain["status"] == "ok"
    assert plain["round"] == 1


def test_worker_cli_accepts_with_services_for_interval() -> None:
    args = worker.build_parser().parse_args(["--interval", "30", "--with-services"])
    assert args.with_services is True
    assert args.interval == 30.0
    assert (
        worker.build_parser().parse_args(["--interval", "30"]).with_services is False
    )


async def test_worker_once_advances_due_task(
    db,
    config: ConfigRegistry,
    space_id: UUID,
) -> None:
    pipeline = make_pipeline(db, config)
    ctx = make_ctx(space_id)
    record = await create_text_doc(pipeline, ctx, "worker 测试")
    source = SourceRef(source_type="document", source_id=str(record.id), sha256=record.sha256)
    snapshot = await pipeline.enqueue(ctx, source)

    summary = await worker.run_once(pipeline=pipeline, database=db, config=config)

    assert summary["status"] == "ok"
    assert summary["scanned"] >= 1
    assert summary["advanced"] >= 1
    async with db.session() as session:
        task = await repo.get_task(session, snapshot.id)
    assert task is not None
    assert task.status == "succeeded"


# ---------------------------------------------------------------------- API
def _doc_payload(text: str, name: str = "doc.md") -> dict:
    return {
        "name": name,
        "mime": "text/markdown",
        "content_base64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


def _headers(space_id: UUID, user_id: UUID | None = None) -> dict[str, str]:
    return {
        "X-Space-Id": str(space_id),
        "X-User-Id": str(user_id or uuid4()),
        "X-Role": "owner",
    }


def test_api_document_parse_and_search_flow(client) -> None:
    space_id = uuid4()
    headers = _headers(space_id)

    created = client.post("/api/v1/ingestion/documents", json=_doc_payload("光合作用把光能转为化学能。"), headers=headers)
    assert created.status_code == 201, created.text
    document = created.json()
    assert document["status"] == "pending"
    assert document["sha256"]

    submitted = client.post(
        f"/api/v1/ingestion/documents/{document['id']}/parse",
        json={},
        headers=headers,
    )
    assert submitted.status_code == 202, submitted.text
    task_id = submitted.json()["task_id"]

    task = client.get(f"/api/v1/ingestion/parse-tasks/{task_id}", headers=headers)
    assert task.status_code == 200
    task_body = task.json()
    assert task_body["status"] == "succeeded", task_body
    assert task_body["router_decision"]

    fetched = client.get(f"/api/v1/ingestion/documents/{document['id']}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "parsed"
    assert fetched.json()["index_version"] == 2

    documents = client.get("/api/v1/ingestion/documents", headers=headers)
    assert documents.status_code == 200
    assert documents.json()["count"] == 1
    assert documents.json()["items"][0]["id"] == document["id"]

    listed = client.get("/api/v1/ingestion/parse-tasks", params={"status": "succeeded"}, headers=headers)
    assert listed.status_code == 200
    assert listed.json()["count"] == 1

    searched = client.post(
        "/api/v1/ingestion/retrieval/search",
        json={"query": "光合作用", "top_k": 5},
        headers=headers,
    )
    assert searched.status_code == 200, searched.text
    body = searched.json()
    assert body["chunks"]
    assert body["cached"] is False
    assert body["chunks"][0]["source_page"] == 1

    cached = client.post(
        "/api/v1/ingestion/retrieval/search",
        json={"query": "光合作用", "top_k": 5},
        headers=headers,
    )
    assert cached.status_code == 200
    assert cached.json()["cached"] is True


def test_api_parse_config_hides_secrets(client, app) -> None:
    space_id = uuid4()
    app.state.config.set_override(
        space_id,
        "parse_providers",
        {
            "cn_doc_parse": {
                "enabled": True,
                "adapter": "adapters.parse.cn",
                "api_key": "super-secret-value",
                "base_url": "https://internal.example/v1",
            }
        },
    )
    response = client.get("/api/v1/ingestion/parse/config", headers=_headers(space_id))
    assert response.status_code == 200, response.text
    body = response.json()
    assert "routing" in body and "providers" in body
    assert "super-secret-value" not in response.text
    assert "api_key" not in response.text
    assert "internal.example" not in response.text
    provider = next(item for item in body["providers"] if item["channel"] == "cn_doc_parse")
    assert provider["enabled"] is True
    assert provider["adapter"] == "adapters.parse.cn"


def test_api_embed_returns_503_without_provider(client, app) -> None:
    space_id = uuid4()
    headers = _headers(space_id)
    created = client.post("/api/v1/ingestion/documents", json=_doc_payload("向量化测试文本"), headers=headers)
    document = created.json()
    submitted = client.post(
        f"/api/v1/ingestion/documents/{document['id']}/parse",
        json={},
        headers=headers,
    )
    assert submitted.status_code == 202
    searched = client.post(
        "/api/v1/ingestion/retrieval/search",
        json={"query": "向量化"},
        headers=headers,
    )
    assert searched.status_code == 200
    chunk_id = searched.json()["chunks"][0]["chunk_id"]

    # Hide the LLM contract to emulate a deployment without an embedding provider.
    app.state.services._services.pop(LLMClient, None)
    response = client.post(f"/api/v1/ingestion/chunks/{chunk_id}/embed", headers=headers)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "embedding_provider_unavailable"