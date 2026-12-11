"""Local-first document parsing for PDF and DOCX — no network, no model weights.

Why this adapter exists
-----------------------
The original design routed every binary source to a cloud vision channel. That
made "upload a textbook PDF" unusable whenever the four vendor channels are
disabled (which is the shipped default, because no API key / price list /
compliance answer exists yet). This adapter parses the common, text-bearing
formats **on the machine** and only reports that a document *needs* cloud help
when local extraction cannot do the job (e.g. a scanned PDF without a text
layer).

It is deliberately deterministic: no OCR, no LLM, no "guessing" of missing
content. Anything that cannot be recovered locally is either marked
``needs_review`` in node metadata or surfaced through the ``quality`` block, so
the pipeline can decide to escalate to a cloud channel instead of silently
storing fabricated text.

Node contract
-------------
The payload matches what ``DocumentPipeline._normalize_nodes`` expects::

    {"nodes": [{"node_id", "node_type", "content", "page_no",
                "source_page", "source_bbox", "metadata"}],
     "page_bboxes": [...],
     "page_count": int,
     "quality": {...},
     "parser": "local_pdf" | "local_docx",
     "structure_version": "parse-node-v1"}

``node_type`` is one of ``heading / text / table / formula / figure /
question / option / code``. ``metadata`` always carries
``{"parser", "confidence", "needs_review"}`` plus type-specific fields
(``level`` for headings, ``rows``/``cols`` for tables, ``question_no`` /
``option_label`` for exam structure, ``bbox_available`` for geometry).
"""

from __future__ import annotations

import hashlib
import io
import re
from collections import OrderedDict
from statistics import median
from typing import Any

from app.adapters.parse.base import (
    ParsePollResult,
    ParseProvider,
    ParseSource,
    ProviderDisabled,
)

LOCAL_DOCUMENT_CHANNEL = "local_document"

#: Mime types this adapter can parse without any external service.
PDF_MIMES: frozenset[str] = frozenset({"application/pdf"})
DOCX_MIMES: frozenset[str] = frozenset(
    {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-word.document.macroenabled.12",
    }
)
SUPPORTED_MIMES: frozenset[str] = PDF_MIMES | DOCX_MIMES

_MAX_BUFFERED = 64

#: Per-page text below this many characters means "no usable text layer".
_MIN_PAGE_CHARS = 15
#: Below this ratio of text-bearing pages the whole document is "needs cloud".
_MIN_TEXT_PAGE_RATIO = 0.5
#: Fewer extracted characters than this means there is no text layer at all.
_MIN_TOTAL_CHARS = 20

#: Hard caps for in-process parsing. A 20 MB upload can still expand to a huge
#: page count (PDF) or a huge decompressed archive (DOCX); both are rejected
#: instead of pinning a worker thread (and the memory it holds) for minutes.
#: Hitting a cap is reported as ``ProviderDisabled`` by ``submit`` so a
#: configured cloud channel can still take over.
_MAX_PAGES = 300
_MAX_DOCX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
_MAX_DOCX_ENTRIES = 5000

_HEADING_NUMBERED = re.compile(
    # "第X章/节" or multi-level numbering ("1.1", "2.3.4"); a bare "1." is a
    # question number in exam papers, never a heading.
    r"^\s*(?:第\s*[0-9一二三四五六七八九十百]+\s*[章节讲课篇部]|[0-9]+(?:\.[0-9]+)+[\s、.．])"
)
_QUESTION_STEM = re.compile(r"^\s*(\d{1,3})\s*[.．、)）]\s*")
_OPTION_LABEL = re.compile(r"^\s*([A-DＡ-Ｄ])\s*[.．、)）]\s*")
_MATH_MARKERS = (
    "\\frac",
    "\\sqrt",
    "\\sum",
    "\\int",
    "\\begin{",
    "$$",
    "\\(",
    "∑",
    "∫",
    "√",
    "±",
    "≤",
    "≥",
    "π",
    "Δ",
    "θ",
    "α",
    "β",
)


def supported_document_mime(mime: str, name: str = "") -> str | None:
    """Return ``"pdf"`` / ``"docx"`` for a locally parseable source, else ``None``."""

    lowered = (mime or "").lower().strip()
    if lowered in PDF_MIMES:
        return "pdf"
    if lowered in DOCX_MIMES:
        return "docx"
    lower_name = (name or "").lower()
    if not lowered and lower_name.endswith(".pdf"):
        return "pdf"
    if not lowered and lower_name.endswith(".docx"):
        return "docx"
    return None


class LocalDocumentProvider(ParseProvider):
    """Parse PDF / DOCX in-process and report a quality verdict.

    ``submit`` parses eagerly (the file is already in memory) and buffers the
    payload; ``poll`` then simply returns it. The buffer is only an
    optimisation: a worker restart makes ``poll`` report a retryable failure and
    the pipeline re-submits from object storage, so durability never depends on
    this process (same contract as ``TextPassthroughProvider``).
    """

    channel = LOCAL_DOCUMENT_CHANNEL
    external = False

    def __init__(self) -> None:
        self._buffered: OrderedDict[str, dict[str, Any]] = OrderedDict()

    # ------------------------------------------------------------------ budget
    def estimate_credits(self, source: ParseSource, channel_conf: dict[str, Any]) -> float:
        return 0.0

    # ------------------------------------------------------------------ submit
    def submit(self, source: ParseSource, channel_conf: dict[str, Any]) -> str:
        kind = supported_document_mime(source.mime, source.name)
        if kind is None:
            raise ProviderDisabled(
                self.channel,
                f"本地解析不支持 {source.mime or source.name!r}；请改用文本通道或云解析",
            )
        if not source.content:
            raise ProviderDisabled(
                self.channel,
                "本地解析需要原始字节；对象存储不可读或内容为空",
            )
        external_task_id = "loc-" + hashlib.sha256(
            f"{source.source_id}:{source.sha256}:{len(source.content)}".encode("utf-8")
        ).hexdigest()[:32]
        try:
            payload = (
                parse_pdf_bytes(source.content, name=source.name)
                if kind == "pdf"
                else parse_docx_bytes(source.content, name=source.name)
            )
        except Exception as exc:  # noqa: BLE001 - a corrupt file is not a crash
            # Reported as "channel unavailable" so the pipeline can fall back to a
            # configured cloud channel; retrying the same bytes locally cannot
            # help, so this must not be a transient ``submit_failed`` retry loop.
            raise ProviderDisabled(
                self.channel,
                f"local_parse_failed: {type(exc).__name__}: {str(exc)[:200]}",
                details={"mime": source.mime, "name": source.name},
            ) from exc
        self._buffered[external_task_id] = payload
        self._buffered.move_to_end(external_task_id)
        while len(self._buffered) > _MAX_BUFFERED:
            self._buffered.popitem(last=False)
        return external_task_id

    # -------------------------------------------------------------------- poll
    def poll(self, external_task_id: str) -> ParsePollResult:
        payload = self._buffered.pop(external_task_id, None)
        if payload is None:
            return ParsePollResult(
                status="failed",
                error="unknown_local_task: 本地解析缓冲已失效，需要重新提交",
            )
        quality = payload["quality"]
        return ParsePollResult(
            status="succeeded",
            payload=payload,
            confidence=float(quality["confidence"]),
            cost_credits=0.0,
        )


# --------------------------------------------------------------------- shared
def _node(
    *,
    node_type: str,
    content: str,
    page_no: int,
    index: int,
    parser: str,
    confidence: float,
    bbox: tuple[float, float, float, float] | None = None,
    needs_review: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    text = content.strip()
    node_id = hashlib.sha256(
        f"{parser}:{page_no}:{index}:{text}".encode("utf-8")
    ).hexdigest()[:24]
    metadata: dict[str, Any] = {
        "parser": parser,
        "element_index": index,
        "confidence": round(confidence, 3),
        "needs_review": needs_review,
        "bbox_available": bbox is not None,
    }
    metadata.update(extra)
    return {
        "node_id": node_id,
        "node_type": node_type,
        "content": text,
        "page_no": page_no,
        "source_page": page_no,
        "source_bbox": list(bbox) if bbox else None,
        "metadata": metadata,
    }


def _link_question_options(nodes: list[dict[str, Any]]) -> None:
    """Attach each option to the most recent question (explicit relation).

    Exam structure is a two-level relation (question → options). Chunks are built
    per node, so the link must live in node metadata: without it an ``option``
    node is orphaned and downstream question assembly cannot rebuild the item.
    """

    current: int | None = None
    for node in nodes:
        meta = node.get("metadata") or {}
        if node.get("node_type") == "question":
            value = meta.get("question_no")
            current = value if isinstance(value, int) else current
        elif node.get("node_type") == "option":
            meta["question_no"] = current
            meta["parent_question_no"] = current


def _looks_like_math(text: str) -> bool:
    return any(marker in text for marker in _MATH_MARKERS)


def _looks_like_table(text: str) -> bool:
    """Conservative table heuristic: pipe rows or >=3 wide whitespace columns."""

    if text.count("|") >= 2:
        return True
    stripped = text.strip()
    if stripped.endswith((".", "。", "!", "！", "?", "？", ";", "；")):
        return False
    return bool(re.search(r"\S+(?: {3,}\S+){2,}", text))


def _heading_level(text: str, *, font_ratio: float | None = None) -> int | None:
    """Return a heading level (1..6) or ``None`` when the line is body text."""

    stripped = text.strip()
    if not stripped:
        return None
    hashes = re.match(r"^(#{1,6})\s+\S", stripped)
    if hashes:
        return len(hashes.group(1))
    if _HEADING_NUMBERED.match(stripped) and len(stripped) <= 80:
        # "3.14 is the value of pi." parses as a decimal, not a section number.
        if stripped.endswith((".", "。", "!", "！", "?", "？", ";", "；")):
            return None
        return 2
    if font_ratio is not None and font_ratio >= 1.6 and len(stripped) <= 80:
        return 1
    if font_ratio is not None and font_ratio >= 1.25 and len(stripped) <= 80:
        return 2
    return None


def _split_paragraphs(lines: list[str]) -> list[str]:
    blocks: list[str] = []
    current: list[str] = []
    for line in lines:
        if not line.strip():
            if current:
                blocks.append("\n".join(current).strip())
                current = []
            continue
        current.append(line.rstrip())
    if current:
        blocks.append("\n".join(current).strip())
    return [block for block in blocks if block]


# ------------------------------------------------------------------------ PDF
def parse_pdf_bytes(data: bytes, *, name: str = "") -> dict[str, Any]:
    """Parse a PDF using ``pypdf`` (pure-Python, BSD-3-Clause).

    The text layer is read per page; pages without one are counted, not
    invented. Font sizes, when the extractor reports them, are used only as a
    heading hint — geometry is reported as unavailable instead of guessed.
    """

    from pypdf import PdfReader  # local import: adapter is optional at import time

    parser = "local_pdf"
    reader = PdfReader(io.BytesIO(data))
    page_count = len(reader.pages)
    if page_count > _MAX_PAGES:
        raise ValueError(
            f"PDF 页数 {page_count} 超过本地解析上限 {_MAX_PAGES} 页；"
            "请拆分文件或启用云解析通道"
        )
    nodes: list[dict[str, Any]] = []
    page_bboxes: list[dict[str, Any]] = []
    blank_pages: list[int] = []
    image_pages: list[int] = []
    sizes_seen: list[float] = []
    warnings: list[str] = []
    index = 0

    for page_number, page in enumerate(reader.pages, start=1):
        text = page.extract_text() or ""
        try:
            width = float(page.mediabox.width)
            height = float(page.mediabox.height)
        except Exception:  # noqa: BLE001 - malformed page box is not fatal
            width = height = 0.0
        page_bboxes.append(
            {
                "page": page_number,
                "width": round(width, 2),
                "height": round(height, 2),
                "bbox_available": False,
            }
        )
        if len(text.strip()) < _MIN_PAGE_CHARS:
            blank_pages.append(page_number)
            continue

        font_sizes = _pdf_font_sizes(page)
        sizes_seen.extend(font_sizes)
        body_font = median(sizes_seen) if sizes_seen else None

        for block in _pdf_blocks(page):
            block_text = block["text"].strip()
            if not block_text:
                continue
            ratio = None
            if body_font and block.get("font_size"):
                ratio = float(block["font_size"]) / float(body_font)
            level = _heading_level(block_text, font_ratio=ratio)
            if level is not None and len(block_text) <= 120:
                nodes.append(
                    _node(
                        node_type="heading",
                        content=block_text,
                        page_no=page_number,
                        index=index,
                        parser=parser,
                        confidence=0.75 if block.get("font_size") else 0.65,
                        level=level,
                        heading_source=(
                            "font_size" if block.get("font_size") else "numbering"
                        ),
                    )
                )
                index += 1
                continue
            if _looks_like_table(block_text):
                nodes.append(
                    _node(
                        node_type="table",
                        content=block_text,
                        page_no=page_number,
                        index=index,
                        parser=parser,
                        confidence=0.5,
                        needs_review=True,
                        table_detected_by="whitespace_columns",
                        cells=None,
                    )
                )
                index += 1
                continue
            if _looks_like_math(block_text):
                nodes.append(
                    _node(
                        node_type="formula",
                        content=block_text,
                        page_no=page_number,
                        index=index,
                        parser=parser,
                        confidence=0.4,
                        needs_review=True,
                        latex=None,
                        note="需要公式识别（本地不做 LaTeX 还原）",
                    )
                )
                index += 1
                continue
            role, question_no, option_label = _exam_role(block_text)
            nodes.append(
                _node(
                    node_type=role or "text",
                    content=block_text,
                    page_no=page_number,
                    index=index,
                    parser=parser,
                    confidence=0.9,
                    question_no=question_no,
                    option_label=option_label,
                )
            )
            index += 1

        try:
            images = list(page.images)
        except Exception:  # noqa: BLE001 - image enumeration is best-effort
            images = []
        if images:
            image_pages.append(page_number)
            for image in images:
                label = getattr(image, "name", None) or "image"
                nodes.append(
                    _node(
                        node_type="figure",
                        content=f"[图片：{label}]",
                        page_no=page_number,
                        index=index,
                        parser=parser,
                        confidence=0.8,
                        image_name=str(label),
                        ocr=None,
                    )
                )
                index += 1

    _link_question_options(nodes)
    quality = _quality(
        parser=parser,
        page_count=page_count,
        text_pages=page_count - len(blank_pages),
        blank_pages=blank_pages,
        warnings=warnings,
        text_chars=sum(len(node["content"]) for node in nodes if node["node_type"] != "figure"),
    )
    if quality["needs_cloud"]:
        warnings.append(
            "扫描件/无文本层：本地解析无法可靠还原内容，需要 OCR 或云解析通道"
        )
    return {
        "nodes": nodes,
        "page_bboxes": page_bboxes,
        "page_count": page_count,
        "quality": quality,
        "parser": parser,
        "structure_version": "parse-node-v1",
        "document_name": name,
        "warnings": warnings,
        "image_pages": image_pages,
    }


def _pdf_font_sizes(page: Any) -> list[float]:
    """Collect font sizes page-wide (best effort; returns ``[]`` when absent)."""

    sizes: list[float] = []

    def _visitor(text: str, cm: Any, tm: Any, font: Any, size: float) -> None:
        if text and text.strip() and size:
            try:
                sizes.append(float(size))
            except (TypeError, ValueError):
                return None
        return None

    try:
        page.extract_text(visitor_text=_visitor)
    except Exception:  # noqa: BLE001 - visitor support varies by pypdf version
        return []
    return sizes


def _pdf_blocks(page: Any) -> list[dict[str, Any]]:
    """Split one page into paragraph blocks, attaching a dominant font size."""

    try:
        fragments: list[tuple[str, float | None]] = []

        def _visitor(text: str, cm: Any, tm: Any, font: Any, size: float) -> None:
            if text:
                try:
                    fragments.append((text, float(size) if size else None))
                except (TypeError, ValueError):
                    fragments.append((text, None))
            return None

        page.extract_text(visitor_text=_visitor)
        if fragments:
            blocks: list[dict[str, Any]] = []
            for text, size in fragments:
                pieces = text.split("\n")
                for piece in pieces:
                    blocks.append({"text": piece, "font_size": size})
            return blocks
    except Exception:  # noqa: BLE001 - fall back to plain extraction
        pass

    text = page.extract_text() or ""
    return [{"text": block, "font_size": None} for block in _split_paragraphs(text.split("\n"))]


# ----------------------------------------------------------------------- DOCX
def _assert_docx_size(data: bytes) -> None:
    """Reject DOCX archives that would expand beyond the in-process budget.

    A DOCX is a zip; ``python-docx`` (via ``lxml``) materialises the whole
    document. Without this check a 20 MB upload of highly compressible XML can
    inflate to gigabytes and take a worker thread down with it, so the
    *declared* uncompressed sizes are summed before any XML is parsed.
    """

    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
    except zipfile.BadZipFile as exc:
        raise ValueError("DOCX 不是有效的 zip 容器") from exc
    if len(infos) > _MAX_DOCX_ENTRIES:
        raise ValueError(
            f"DOCX 条目数 {len(infos)} 超过本地解析上限 {_MAX_DOCX_ENTRIES}"
        )
    total = sum(info.file_size for info in infos)
    if total > _MAX_DOCX_UNCOMPRESSED_BYTES:
        raise ValueError(
            f"DOCX 解压后 {total} 字节超过本地解析上限 "
            f"{_MAX_DOCX_UNCOMPRESSED_BYTES} 字节"
        )


def parse_docx_bytes(data: bytes, *, name: str = "") -> dict[str, Any]:
    """Parse a DOCX preserving body order (paragraphs and tables interleaved)."""

    import docx  # python-docx: MIT, pure Python
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    _assert_docx_size(data)
    parser = "local_docx"
    document = docx.Document(io.BytesIO(data))
    nodes: list[dict[str, Any]] = []
    warnings: list[str] = []
    page_no = 1
    index = 0
    table_count = 0
    formula_count = 0
    image_count = 0

    for child in document.element.body.iterchildren():
        tag = str(child.tag).rsplit("}", 1)[-1]
        if tag == "p":
            paragraph = Paragraph(child, document)
            text = (paragraph.text or "").strip()
            math_runs = _omml_texts(child)
            images = _blip_ids(child)
            level = _docx_heading_level(paragraph)
            if images:
                image_count += len(images)
                for rel_id in images:
                    nodes.append(
                        _node(
                            node_type="figure",
                            content=f"[图片：{_docx_image_name(document, rel_id)}]",
                            page_no=page_no,
                            index=index,
                            parser=parser,
                            confidence=0.8,
                            image_rel_id=rel_id,
                            ocr=None,
                        )
                    )
                    index += 1
            if math_runs:
                formula_count += 1
                latex = None
                nodes.append(
                    _node(
                        node_type="formula",
                        content="[公式] " + "".join(math_runs),
                        page_no=page_no,
                        index=index,
                        parser=parser,
                        confidence=0.5,
                        needs_review=True,
                        latex=latex,
                        source="omml",
                    )
                )
                index += 1
            if text:
                if level is not None:
                    nodes.append(
                        _node(
                            node_type="heading",
                            content=text,
                            page_no=page_no,
                            index=index,
                            parser=parser,
                            confidence=0.95,
                            level=level,
                            style=paragraph.style.name if paragraph.style else None,
                            heading_source="style",
                        )
                    )
                    index += 1
                else:
                    role, question_no, option_label = _exam_role(text)
                    node_type = role or "text"
                    confidence = 0.95
                    needs_review = False
                    if _looks_like_math(text):
                        node_type = "formula" if len(text) <= 120 else "text"
                        if node_type == "formula":
                            confidence = 0.45
                            needs_review = True
                    nodes.append(
                        _node(
                            node_type=node_type,
                            content=text,
                            page_no=page_no,
                            index=index,
                            parser=parser,
                            confidence=confidence,
                            needs_review=needs_review,
                            question_no=question_no,
                            option_label=option_label,
                            style=paragraph.style.name if paragraph.style else None,
                        )
                    )
                    index += 1
            if _has_page_break(child):
                page_no += 1
        elif tag == "tbl":
            table = Table(child, document)
            rows = len(table.rows)
            cols = max((len(row.cells) for row in table.rows), default=0)
            grid: list[list[str]] = []
            for row in table.rows:
                grid.append([(cell.text or "").strip().replace("\n", " ") for cell in row.cells])
            content = "\n".join("\t".join(cells) for cells in grid).strip()
            if content:
                table_count += 1
                nodes.append(
                    _node(
                        node_type="table",
                        content=content,
                        page_no=page_no,
                        index=index,
                        parser=parser,
                        confidence=0.9,
                        rows=rows,
                        cols=cols,
                        cells=grid,
                        format="tsv",
                    )
                )
                index += 1

    if formula_count:
        warnings.append(
            f"{formula_count} 处 OMML 公式仅保留文本，未还原 LaTeX（标记 needs_review）"
        )
    _link_question_options(nodes)
    page_count = max(page_no, 1)
    quality = _quality(
        parser=parser,
        page_count=page_count,
        text_pages=page_count,
        blank_pages=[],
        warnings=warnings,
        text_chars=sum(len(node["content"]) for node in nodes if node["node_type"] != "figure"),
        force_confidence=0.92 if nodes else 0.0,
    )
    return {
        "nodes": nodes,
        "page_bboxes": [
            {"page": number, "bbox_available": False} for number in range(1, page_count + 1)
        ],
        "page_count": page_count,
        "quality": quality,
        "parser": parser,
        "structure_version": "parse-node-v1",
        "document_name": name,
        "warnings": warnings,
        "table_count": table_count,
        "formula_count": formula_count,
        "image_count": image_count,
    }


def _docx_heading_level(paragraph: Any) -> int | None:
    style = getattr(paragraph, "style", None)
    name = (getattr(style, "name", "") or "").strip()
    match = re.match(r"^(?:Heading|标题)\s*([1-6])$", name, re.IGNORECASE)
    if match:
        return int(match.group(1))
    text = (paragraph.text or "").strip()
    if _exam_role(text)[0] in {"question", "option"}:
        return None
    return _heading_level(text)


def _omml_texts(paragraph_element: Any) -> list[str]:
    try:
        nodes = paragraph_element.findall(
            ".//{http://schemas.openxmlformats.org/officeDocument/2006/math}t"
        )
    except Exception:  # noqa: BLE001
        return []
    return [node.text for node in nodes if node.text]


def _blip_ids(paragraph_element: Any) -> list[str]:
    try:
        blips = paragraph_element.findall(
            ".//{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
        )
    except Exception:  # noqa: BLE001
        return []
    ids: list[str] = []
    for blip in blips:
        rel_id = blip.get(
            "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
        )
        if rel_id:
            ids.append(rel_id)
    return ids


def _docx_image_name(document: Any, rel_id: str) -> str:
    try:
        part = document.part.related_parts[rel_id]
        return str(getattr(part, "partname", "") or rel_id).rsplit("/", 1)[-1]
    except Exception:  # noqa: BLE001
        return rel_id


def _has_page_break(paragraph_element: Any) -> bool:
    try:
        breaks = paragraph_element.findall(
            ".//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}br"
        )
    except Exception:  # noqa: BLE001
        return False
    return any(
        br.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}type")
        == "page"
        for br in breaks
    )


# ---------------------------------------------------------------------- shared
def _exam_role(text: str) -> tuple[str | None, int | None, str | None]:
    """Detect exam structure: question stem vs option (deterministic only)."""

    option = _OPTION_LABEL.match(text)
    if option and len(text) <= 200:
        label = option.group(1)
        normalized = {"Ａ": "A", "Ｂ": "B", "Ｃ": "C", "Ｄ": "D"}.get(label, label)
        return "option", None, normalized
    stem = _QUESTION_STEM.match(text)
    if stem and len(text) > 4:
        return "question", int(stem.group(1)), None
    return None, None, None


def _quality(
    *,
    parser: str,
    page_count: int,
    text_pages: int,
    blank_pages: list[int],
    warnings: list[str],
    text_chars: int = 0,
    force_confidence: float | None = None,
) -> dict[str, Any]:
    """Build the quality verdict the pipeline reads before accepting a result."""

    ratio = (text_pages / page_count) if page_count else 0.0
    needs_cloud = page_count > 0 and ratio < _MIN_TEXT_PAGE_RATIO
    if page_count > 0 and text_chars < _MIN_TOTAL_CHARS:
        # Image-only DOCX (or a PDF whose pages are all figures) has no text
        # layer to analyse: it needs OCR, so it must not be accepted as 0.92.
        needs_cloud = True
    if force_confidence is not None:
        confidence = force_confidence
    else:
        confidence = 0.9 * ratio if page_count else 0.0
    if needs_cloud:
        # A document without a usable text layer is never "high confidence",
        # even when the caller forced a baseline (DOCX defaults to 0.92).
        confidence = min(confidence, 0.2)
    reasons: list[str] = []
    if needs_cloud:
        reasons.append("scanned_pages" if ratio < _MIN_TEXT_PAGE_RATIO else "no_text_layer")
    return {
        "parser": parser,
        "page_count": page_count,
        "text_pages": text_pages,
        "blank_pages": blank_pages,
        "text_page_ratio": round(ratio, 3),
        "confidence": round(float(confidence), 3),
        "needs_cloud": bool(needs_cloud),
        "reasons": reasons,
        "warnings": list(warnings),
        "bbox_available": False,
        "ocr_available": False,
    }


__all__ = [
    "DOCX_MIMES",
    "LOCAL_DOCUMENT_CHANNEL",
    "LocalDocumentProvider",
    "PDF_MIMES",
    "SUPPORTED_MIMES",
    "parse_docx_bytes",
    "parse_pdf_bytes",
    "supported_document_mime",
]
