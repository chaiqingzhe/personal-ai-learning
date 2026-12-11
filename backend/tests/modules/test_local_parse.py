"""Local-first document parsing + embedding provenance.

Covers the requirements added on 2026-12-06:

* PDF / DOCX are parsed **in-process** (``local_document``), with no network;
* structure is preserved (pages, heading levels, tables, formulas, exam
  question/option relations) and unreliable parts are flagged ``needs_review``;
* a scanned PDF is *not* fabricated: quality says ``needs_cloud`` and the
  pipeline either escalates to a configured cloud channel or fails with a
  readable ``needs_cloud_parse``;
* ``embed_chunk`` records model/dimension/time, is idempotent, rejects a
  dimension mismatch and mirrors the vector into ``embedding_vec`` on PG only.

Every cloud channel here is an in-process fake: nothing in this file proves a
real vendor is connected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.adapters.parse import (
    LOCAL_DOCUMENT_CHANNEL,
    ParsePollResult,
    ParseProviderRegistry,
    ParseSource,
    ProviderDisabled,
)
from app.adapters.parse.local_document import (
    parse_docx_bytes,
    parse_pdf_bytes,
    supported_document_mime,
)
from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.document import SourceRef
from app.kernel.contracts.llm import EmbedPurpose, LLMClient
from app.modules.ingestion.models import KnowledgeChunk
from app.modules.ingestion.pipeline import DocumentPipeline
from app.modules.ingestion.state import EmbeddingUnavailable
from app.modules.ingestion.storage import LocalObjectStorage

PDF_MIME = "application/pdf"
DOCX_MIME = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def config() -> ConfigRegistry:
    return ConfigRegistry()


@pytest.fixture
def space_id() -> UUID:
    return uuid4()


@pytest.fixture
def store(tmp_path) -> LocalObjectStorage:
    return LocalObjectStorage(tmp_path / "objects")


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
    storage: LocalObjectStorage | None = None,
    llm=None,
) -> DocumentPipeline:
    def http_factory(channel: str, conf: dict):
        raise AssertionError("cloud provider must not be instantiated")

    registry = ParseProviderRegistry(config, http_provider_factory=http_factory)
    return DocumentPipeline(
        db,
        config,
        provider_registry=registry,
        provider_overrides=providers or {},
        storage=storage,
        llm_resolver=(lambda: llm) if llm is not None else None,
    )


def fake_routing(
    *,
    primary: str,
    fallback: str | None = None,
    min_confidence: float | None = None,
) -> dict:
    entry: dict[str, Any] = {"primary": primary}
    if fallback:
        entry["fallback"] = fallback
    if min_confidence is not None:
        entry["min_confidence"] = min_confidence
    return {"test_profile": entry}


# -------------------------------------------------------------------- helpers


async def create_binary_doc(
    pipeline: DocumentPipeline,
    ctx: RequestContext,
    data: bytes,
    *,
    name: str = "doc.pdf",
    mime: str = PDF_MIME,
):
    return await pipeline.create_document(
        ctx,
        name=name,
        mime=mime,
        content=data,
        storage_uri=None,
        metadata={},
    )
def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _content_stream(lines: list[str], *, font_size: int = 12) -> bytes:
    parts = [f"BT /F1 {font_size} Tf 72 720 Td 14 TL".encode("ascii")]
    for line in lines:
        parts.append(f"({_escape_pdf_text(line)}) Tj T*".encode("latin-1"))
    parts.append(b"ET")
    return b"\n".join(parts)


def make_pdf_bytes(pages: list[list[str]]) -> bytes:
    """Build a minimal, spec-valid PDF with one text block per requested line."""

    page_ids = [4 + index for index in range(len(pages))]
    content_ids = [4 + len(pages) + index for index in range(len(pages))]
    objects: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: (
            b"<< /Type /Pages /Count %d /Kids [%s] >>"
            % (
                len(pages),
                b" ".join(f"{pid} 0 R".encode("ascii") for pid in page_ids),
            )
        ),
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    for index, lines in enumerate(pages):
        stream = _content_stream(lines)
        objects[page_ids[index]] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> "
            b"/Contents %d 0 R >>" % content_ids[index]
        )
        objects[content_ids[index]] = (
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for object_id in sorted(objects):
        offsets[object_id] = len(out)
        out += b"%d 0 obj\n" % object_id + objects[object_id] + b"\nendobj\n"
    xref_position = len(out)
    largest = max(objects)
    out += b"xref\n0 %d\n" % (largest + 1)
    out += b"0000000000 65535 f \n"
    for object_id in range(1, largest + 1):
        out += b"%010d 00000 n \n" % offsets[object_id]
    out += (
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (largest + 1, xref_position)
    )
    return bytes(out)


def make_docx_bytes() -> bytes:
    """DOCX with heading / paragraph / table / exam structure / formula text."""

    import io

    import docx

    document = docx.Document()
    document.add_heading("第一章 集合与函数", level=1)
    document.add_paragraph("集合是数学中最基本的概念之一。")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "符号"
    table.cell(0, 1).text = "含义"
    table.cell(1, 0).text = "∈"
    table.cell(1, 1).text = "属于"
    document.add_paragraph("1. 已知集合 A={1,2}，则 A 的子集个数是（  ）")
    document.add_paragraph("A. 2")
    document.add_paragraph("B. 3")
    document.add_paragraph(r"$\frac{1}{2} + \sqrt{3}$ 的取值范围是")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class FakeCloudProvider:
    """In-process vision channel; proves wiring only, never a real vendor."""

    def __init__(self, channel: str = "cloud_ok", *, confidence: float = 0.95) -> None:
        self.channel = channel
        self.external = False
        self.confidence = confidence
        self.submit_calls = 0

    def estimate_credits(self, source: ParseSource, channel_conf: dict[str, Any]) -> float:
        return 0.0

    def submit(self, source: ParseSource, channel_conf: dict[str, Any]) -> str:
        self.submit_calls += 1
        return f"{self.channel}-1"

    def poll(self, external_task_id: str) -> ParsePollResult:
        return ParsePollResult(
            status="succeeded",
            payload={
                "nodes": [
                    {
                        "node_type": "text",
                        "content": "云端通道解析出的扫描件正文",
                        "page_no": 1,
                    }
                ],
                "page_count": 1,
            },
            confidence=self.confidence,
            cost_credits=0.0,
        )


class FakeEmbeddingLLM(LLMClient):
    def __init__(self, *, dim: int = 3, value: float = 0.5) -> None:
        self.dim = dim
        self.value = value
        self.embed_calls = 0

    async def chat(self, *args, **kwargs):  # pragma: no cover - not used here
        raise NotImplementedError

    async def embed(
        self,
        ctx: RequestContext,
        texts: list[str],
        *,
        purpose: EmbedPurpose,
    ) -> list[list[float]]:
        self.embed_calls += 1
        return [[self.value] * self.dim for _ in texts]


# ------------------------------------------------------------------ unit: PDF
def test_supported_document_mime() -> None:
    assert supported_document_mime(PDF_MIME) == "pdf"
    assert supported_document_mime(DOCX_MIME) == "docx"
    assert supported_document_mime("application/vnd.ms-excel") is None
    assert supported_document_mime("", "note.pdf") == "pdf"


def test_pdf_local_parse_preserves_structure() -> None:
    data = make_pdf_bytes(
        [
            [
                "1.1 Sets and Numbers",
                "A set is a collection of distinct objects.",
                "symbol    meaning    example    note",
                r"\frac{1}{2} + \sqrt{3} = x",
            ]
        ]
    )
    payload = parse_pdf_bytes(data, name="textbook.pdf")

    assert payload["parser"] == "local_pdf"
    assert payload["page_count"] == 1
    types = [node["node_type"] for node in payload["nodes"]]
    assert "heading" in types
    assert "table" in types
    assert "formula" in types
    heading = next(node for node in payload["nodes"] if node["node_type"] == "heading")
    assert heading["metadata"]["level"] >= 1
    formula = next(node for node in payload["nodes"] if node["node_type"] == "formula")
    assert formula["metadata"]["needs_review"] is True
    assert formula["metadata"]["latex"] is None
    assert payload["quality"]["needs_cloud"] is False


def test_scanned_pdf_reports_needs_cloud_without_inventing_text() -> None:
    data = make_pdf_bytes([[]])  # a page with no text layer at all
    payload = parse_pdf_bytes(data, name="scan.pdf")

    assert payload["nodes"] == []
    quality = payload["quality"]
    assert quality["needs_cloud"] is True
    assert quality["reasons"] == ["scanned_pages"]
    assert quality["blank_pages"] == [1]
    assert quality["confidence"] <= 0.2


# ----------------------------------------------------------------- unit: DOCX
def test_docx_local_parse_preserves_order_and_exam_structure() -> None:
    payload = parse_docx_bytes(make_docx_bytes(), name="lesson.docx")

    assert payload["parser"] == "local_docx"
    nodes = payload["nodes"]
    types = [node["node_type"] for node in nodes]
    assert types[0] == "heading"
    heading = nodes[0]
    assert heading["metadata"]["level"] == 1
    assert heading["metadata"]["heading_source"] == "style"
    assert "table" in types
    table = next(node for node in nodes if node["node_type"] == "table")
    assert table["metadata"]["rows"] == 2
    assert table["metadata"]["cols"] == 2
    assert "∈" in table["content"]
    assert "question" in types
    question = next(node for node in nodes if node["node_type"] == "question")
    assert question["metadata"]["question_no"] == 1
    assert "option" in types
    options = [node for node in nodes if node["node_type"] == "option"]
    assert [node["metadata"]["option_label"] for node in options] == ["A", "B"]
    assert [node["metadata"]["question_no"] for node in options] == [1, 1]
    assert any(node["node_type"] == "formula" for node in nodes)
    assert payload["quality"]["needs_cloud"] is False


def test_local_provider_rejects_unsupported_mime() -> None:
    provider = __import__(
        "app.adapters.parse.local_document", fromlist=["LocalDocumentProvider"]
    ).LocalDocumentProvider()
    source = ParseSource(
        source_type="document",
        source_id="x",
        name="sheet.xlsx",
        mime="application/vnd.ms-excel",
        size_bytes=3,
        sha256="0" * 64,
        content=b"abc",
    )
    with pytest.raises(ProviderDisabled):
        provider.submit(source, {})


# ------------------------------------------------------------- pipeline: local
async def test_pipeline_parses_pdf_locally_without_cloud(
    db,
    config: ConfigRegistry,
    space_id: UUID,
    store: LocalObjectStorage,
) -> None:
    config.set_override(
        space_id, "parse_routing", fake_routing(primary=LOCAL_DOCUMENT_CHANNEL)
    )
    pipeline = make_pipeline(db, config, storage=store)
    ctx = make_ctx(space_id)
    data = make_pdf_bytes([["1.1 Rational Numbers", "A rational number is a fraction."]])
    record = await create_binary_doc(pipeline, ctx, data, name="math.pdf")
    source = SourceRef(
        source_type="document", source_id=str(record.id), sha256=record.sha256
    )

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "succeeded", snapshot.last_error
    assert snapshot.channel == LOCAL_DOCUMENT_CHANNEL
    assert snapshot.cost_credits == 0.0
    chunks = await _chunks(db, space_id, record.id)
    assert chunks, "local parse must produce retrievable chunks"
    assert any("Rational Numbers" in chunk.content or "rational number" in chunk.content for chunk in chunks)


async def test_pipeline_scanned_pdf_without_cloud_fails_readably(
    db,
    config: ConfigRegistry,
    space_id: UUID,
    store: LocalObjectStorage,
) -> None:
    config.set_override(
        space_id, "parse_routing", fake_routing(primary=LOCAL_DOCUMENT_CHANNEL)
    )
    pipeline = make_pipeline(db, config, storage=store)
    ctx = make_ctx(space_id)
    record = await create_binary_doc(pipeline, ctx, make_pdf_bytes([[]]), name="scan.pdf")
    source = SourceRef(
        source_type="document", source_id=str(record.id), sha256=record.sha256
    )

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "failed"
    assert snapshot.payload["error_code"] == "needs_cloud_parse"
    assert snapshot.payload["quality"]["needs_cloud"] is True
    assert await _chunks(db, space_id, record.id) == []


async def test_scanned_pdf_escalates_to_configured_cloud_channel(
    db,
    config: ConfigRegistry,
    space_id: UUID,
    store: LocalObjectStorage,
) -> None:
    config.set_override(
        space_id,
        "parse_routing",
        fake_routing(
            primary=LOCAL_DOCUMENT_CHANNEL,
            fallback="cloud_ok",
            min_confidence=0.55,
        ),
    )
    cloud = FakeCloudProvider()
    pipeline = make_pipeline(db, config, providers={"cloud_ok": cloud}, storage=store)
    ctx = make_ctx(space_id)
    record = await create_binary_doc(pipeline, ctx, make_pdf_bytes([[]]), name="scan.pdf")
    source = SourceRef(
        source_type="document", source_id=str(record.id), sha256=record.sha256
    )

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "succeeded", snapshot.last_error
    assert snapshot.channel == "cloud_ok"
    assert cloud.submit_calls == 1
    assert snapshot.payload["fallback_reason"] == "local_quality"


async def test_local_first_disabled_falls_back_to_cloud_disabled_path(
    db,
    config: ConfigRegistry,
    space_id: UUID,
    store: LocalObjectStorage,
) -> None:
    config.set_override(space_id, "parse_routing", fake_routing(primary="disabled_cloud"))
    config.set_override(
        space_id,
        "parse_policy",
        {"local_first": False, "local_mimes": [], "local_channels": []},
    )
    pipeline = make_pipeline(db, config, storage=store)
    ctx = make_ctx(space_id)
    record = await create_binary_doc(pipeline, ctx, make_pdf_bytes([["body text"]]), name="scan.pdf")
    source = SourceRef(
        source_type="document", source_id=str(record.id), sha256=record.sha256
    )

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "failed"
    assert snapshot.payload["error_code"] == "provider_disabled"


# --------------------------------------------------------- pipeline: embedding
async def test_embed_chunk_records_provenance_and_is_idempotent(
    db,
    config: ConfigRegistry,
    space_id: UUID,
    store: LocalObjectStorage,
) -> None:
    config.set_override(
        space_id, "parse_routing", fake_routing(primary=LOCAL_DOCUMENT_CHANNEL)
    )
    config.set_override(space_id, "llm", {"embedding": {"model_alias": "test-emb", "dim": 3}})
    llm = FakeEmbeddingLLM(dim=3)
    pipeline = make_pipeline(db, config, storage=store, llm=llm)
    ctx = make_ctx(space_id)
    record = await create_binary_doc(pipeline, ctx, make_pdf_bytes([["embedding body text"]]), name="math.pdf")
    source = SourceRef(
        source_type="document", source_id=str(record.id), sha256=record.sha256
    )
    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    await pipeline.process_task(snapshot.id)
    chunk = (await _chunks(db, space_id, record.id))[0]

    chunk_id, dim = await pipeline.embed_chunk(ctx, chunk.id)
    assert dim == 3
    assert llm.embed_calls == 1
    stored = await _chunk_row(db, chunk.id)
    assert stored.embedding == [0.5, 0.5, 0.5]
    assert stored.embedding_model == "test-emb"
    assert stored.embedding_dim == 3
    assert stored.embedded_at is not None
    assert stored.embedding_error is None

    # Second call: same model/dimension → no second provider call (no second bill).
    await pipeline.embed_chunk(ctx, chunk_id)
    assert llm.embed_calls == 1


async def test_embed_chunk_rejects_dimension_mismatch(
    db,
    config: ConfigRegistry,
    space_id: UUID,
    store: LocalObjectStorage,
) -> None:
    config.set_override(
        space_id, "parse_routing", fake_routing(primary=LOCAL_DOCUMENT_CHANNEL)
    )
    config.set_override(space_id, "llm", {"embedding": {"model_alias": "test-emb", "dim": 3}})
    llm = FakeEmbeddingLLM(dim=2)  # provider returns 2, config expects 3
    pipeline = make_pipeline(db, config, storage=store, llm=llm)
    ctx = make_ctx(space_id)
    record = await create_binary_doc(pipeline, ctx, make_pdf_bytes([["dimension mismatch text"]]), name="math.pdf")
    source = SourceRef(
        source_type="document", source_id=str(record.id), sha256=record.sha256
    )
    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    await pipeline.process_task(snapshot.id)
    chunk = (await _chunks(db, space_id, record.id))[0]

    with pytest.raises(EmbeddingUnavailable) as excinfo:
        await pipeline.embed_chunk(ctx, chunk.id)
    assert excinfo.value.code == "embedding_dim_mismatch"
    stored = await _chunk_row(db, chunk.id)
    assert stored.embedding is None
    assert stored.embedding_error is not None
    assert "维度" in stored.embedding_error


async def test_embedding_vec_write_is_sqlite_noop(db, space_id: UUID) -> None:
    from app.modules.ingestion import repository as repo

    async with db.session() as session:
        chunk = KnowledgeChunk(
            space_id=space_id,
            source_id=uuid4(),
            parse_generation=1,
            index_version=1,
            chunk_type="text",
            content="x",
            content_hash="0" * 64,
        )
        session.add(chunk)
        await session.flush()
        written = await repo.write_embedding_vec(session, chunk.id, [0.1, 0.2])
    assert written is False, "SQLite has no embedding_vec column; JSONB is authoritative"



# --------------------------------------------------- regression: reviewer findings
def test_decimal_sentence_is_not_a_heading_and_not_a_table() -> None:
    payload = parse_pdf_bytes(
        make_pdf_bytes([["3.14 is the value of pi.", "a   b   c."]]), name="x.pdf"
    )
    types = [node["node_type"] for node in payload["nodes"]]
    assert "heading" not in types
    assert "table" not in types


def test_image_only_docx_needs_cloud(tmp_path) -> None:
    import base64
    import io

    import docx

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    image_path = tmp_path / "pixel.png"
    image_path.write_bytes(png)
    document = docx.Document()
    document.add_picture(str(image_path))
    buffer = io.BytesIO()
    document.save(buffer)

    payload = parse_docx_bytes(buffer.getvalue(), name="scan.docx")
    assert payload["quality"]["needs_cloud"] is True
    assert payload["quality"]["confidence"] <= 0.2
    assert "no_text_layer" in payload["quality"]["reasons"]


async def test_disabled_cloud_fallback_yields_needs_cloud_parse(
    db,
    config: ConfigRegistry,
    space_id: UUID,
    store: LocalObjectStorage,
) -> None:
    # Fallback is *configured* but the channel is disabled (shipped default).
    config.set_override(
        space_id,
        "parse_routing",
        fake_routing(
            primary=LOCAL_DOCUMENT_CHANNEL, fallback="cn_doc_parse", min_confidence=0.55
        ),
    )
    pipeline = make_pipeline(db, config, storage=store)
    ctx = make_ctx(space_id)
    record = await create_binary_doc(pipeline, ctx, make_pdf_bytes([[]]), name="scan.pdf")
    source = SourceRef(
        source_type="document", source_id=str(record.id), sha256=record.sha256
    )

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "failed"
    assert snapshot.payload["error_code"] == "needs_cloud_parse"


async def test_external_escalation_is_blocked_by_pii_gate(
    db,
    config: ConfigRegistry,
    space_id: UUID,
    store: LocalObjectStorage,
) -> None:
    """A real external channel cannot receive unscrubbed binary bytes."""

    class ExternalCloud(FakeCloudProvider):
        pass

    config.set_override(
        space_id,
        "parse_routing",
        fake_routing(
            primary=LOCAL_DOCUMENT_CHANNEL, fallback="cloud_ext", min_confidence=0.55
        ),
    )
    cloud = ExternalCloud("cloud_ext")
    cloud.external = True  # instance attr: FakeCloudProvider.__init__ sets False
    pipeline = make_pipeline(db, config, providers={"cloud_ext": cloud}, storage=store)
    ctx = make_ctx(space_id)
    record = await create_binary_doc(pipeline, ctx, make_pdf_bytes([[]]), name="scan.pdf")
    source = SourceRef(
        source_type="document", source_id=str(record.id), sha256=record.sha256
    )

    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    snapshot = await pipeline.process_task(snapshot.id)

    assert snapshot.status == "failed"
    assert snapshot.payload["error_code"] == "pii_binary_unscrubbed"
    assert cloud.submit_calls == 0


async def test_embedding_without_configured_dim_records_actual_width(
    db,
    config: ConfigRegistry,
    space_id: UUID,
    store: LocalObjectStorage,
) -> None:
    config.set_override(
        space_id, "parse_routing", fake_routing(primary=LOCAL_DOCUMENT_CHANNEL)
    )
    config.set_override(space_id, "llm", {"embedding": {"model_alias": "test-emb", "dim": 0}})
    llm = FakeEmbeddingLLM(dim=3)
    pipeline = make_pipeline(db, config, storage=store, llm=llm)
    ctx = make_ctx(space_id)
    record = await create_binary_doc(
        pipeline, ctx, make_pdf_bytes([["embedding dim fallback"]]), name="math.pdf"
    )
    source = SourceRef(
        source_type="document", source_id=str(record.id), sha256=record.sha256
    )
    snapshot = await pipeline.enqueue(ctx, source, profile="test_profile")
    await pipeline.process_task(snapshot.id)
    chunk = (await _chunks(db, space_id, record.id))[0]

    chunk_id, dim = await pipeline.embed_chunk(ctx, chunk.id)
    assert dim == 3
    stored = await _chunk_row(db, chunk_id)
    assert stored.embedding_dim == 3


# ------------------------------------------------------- review hardening
def test_default_upload_policy_accepts_pdf_and_docx() -> None:
    """The upload gate must actually let DOCX reach the local parser."""

    from app.modules.ingestion.upload import assert_upload_allowed

    config = ConfigRegistry()
    for mime, name in ((PDF_MIME, "a.pdf"), (DOCX_MIME, "a.docx")):
        policy = assert_upload_allowed(
            config, None, mime=mime, name=name, size_bytes=1024
        )
        assert mime in policy["mime_whitelist"]


def test_docm_macro_variant_is_still_rejected() -> None:
    """``.docm`` is parseable in principle but deliberately not uploadable."""

    from app.kernel.errors import ValidationFailed
    from app.modules.ingestion.upload import assert_upload_allowed

    with pytest.raises(ValidationFailed) as excinfo:
        assert_upload_allowed(
            ConfigRegistry(),
            None,
            mime="application/vnd.ms-word.document.macroenabled.12",
            name="a.docm",
            size_bytes=1024,
        )
    assert excinfo.value.code == "unsupported_mime"


def test_pdf_page_cap_rejects_oversized_document(monkeypatch) -> None:
    """A 20 MB PDF can still contain thousands of pages; cap it explicitly."""

    from app.adapters.parse import local_document

    monkeypatch.setattr(local_document, "_MAX_PAGES", 1)
    data = make_pdf_bytes([["page one"], ["page two"]])
    with pytest.raises(ValueError, match="页数"):
        parse_pdf_bytes(data, name="big.pdf")


def test_docx_uncompressed_cap_rejects_zip_bomb(monkeypatch) -> None:
    """Declared uncompressed sizes are checked before any XML is parsed."""

    from app.adapters.parse import local_document

    monkeypatch.setattr(local_document, "_MAX_DOCX_UNCOMPRESSED_BYTES", 100)
    with pytest.raises(ValueError, match="解压后"):
        parse_docx_bytes(make_docx_bytes(), name="bomb.docx")


# -------------------------------------------------------------------- helpers
async def _chunks(db, space_id: UUID, document_id: UUID) -> list[KnowledgeChunk]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(KnowledgeChunk).where(
                    KnowledgeChunk.space_id == space_id,
                    KnowledgeChunk.source_id == document_id,
                )
            )
        ).scalars().all()
    return list(rows)


async def _chunk_row(db, chunk_id: UUID) -> KnowledgeChunk:
    async with db.session() as session:
        row = await session.get(KnowledgeChunk, chunk_id)
    assert row is not None
    return row
