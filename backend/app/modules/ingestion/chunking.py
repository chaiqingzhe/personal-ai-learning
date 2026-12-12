"""Deterministic chunking of normalized ``DocNode`` objects.

Chunks are the retrieval unit and must keep page/bbox provenance so the 16.1
"source traceability" acceptance item can be verified. Chunking is pure Python
(no AI, no model): hybrid splitting (paragraph → window with overlap) happens on
the already-normalized nodes.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

from app.kernel.contracts.document import BBox, DocNode

#: Scan placeholders are not body text. A scanned page (or a Markdown note that
#: only says it is a scan) must never enter the retrieval index; the pipeline
#: reports ``needs_cloud_parse`` instead of inventing content.
_SCAN_PLACEHOLDER_RES = (
    # "此页为扫描件…" / "本文件是影印件"
    re.compile(
        r"^\s*[（(\[【]?\s*(?:此页|本页|该页|此文件|本文件)\s*(?:为|是|系)?\s*"
        r"(?:扫描件|扫描图片|影印件|图片扫描)[^。\n]{0,24}"
        r"\s*[)）\]】]?\s*[。.]?\s*$"
    ),
    # "扫描件/无文本层" — a scan marker *and* a no-text marker on one short line.
    re.compile(
        r"^\s*[（(\[【]?\s*(?:扫描件|扫描图片|影印件|图片扫描)\s*[)）\]】]?"
        r"\s*[/／、,，]?\s*(?:无文本(?:层)?|无文字|无文本内容|无法提取文字)"
        r"[^。\n]{0,12}\s*[。.]?\s*$"
    ),
    # "此页无文本"
    re.compile(
        r"^\s*[（(\[【]?\s*(?:此页|本页|该页|此文件|本文件)\s*"
        r"(?:无文本(?:层)?|无文字|无文本内容)[^。\n]{0,12}"
        r"\s*[)）\]】]?\s*[。.]?\s*$"
    ),
)
_SCAN_PLACEHOLDER_MAX_CHARS = 60

#: 句末标点：短行以它结尾时认为一段话结束，不再与下一行合并。
_TERMINAL_PUNCTUATION = "。！？；：…!?;:）)]】”\"'."

#: 纯页码行（PDF 文本层会把页脚页码单独抽成一行）。
_PAGE_NUMBER_RE = re.compile(r"\d{1,4}")


def _ends_segment(content: str) -> bool:
    stripped = content.rstrip()
    return bool(stripped) and stripped[-1] in _TERMINAL_PUNCTUATION


def _merge_line_nodes(nodes: list[DocNode], *, max_chars: int) -> list[DocNode]:
    """Merge consecutive same-page ``text`` nodes into paragraph-sized nodes.

    PDF 文本层按"行"返回，一章正文会被切成几十个十几字的短节点；直接一行一
    块会让检索块过碎（实测 51 本教材 24 万块、平均 13 字）。这里把同页的短行
    按句子边界拼回段落，再把段落交给窗口切分：

    * 只合并 ``node_type == "text"``，``heading`` / 表格 / 公式 / 题目保持独立；
    * 不跨页合并（provenance 仍能落到具体页）；
    * 行内重复（同页重复页眉/页脚）跳过；
    * 上一行以句末标点结尾时先断开，下一行起新段；
    * 合并后长度不超过 ``max_chars``。

    合并后的节点沿用第一条节点的 ``source_page`` / ``source_bbox`` / metadata，
    因此不会伪造定位信息。
    """

    merged: list[DocNode] = []
    buffer: list[str] = []
    buffer_source: DocNode | None = None
    buffer_page: int | None = None

    def flush() -> None:
        nonlocal buffer, buffer_source, buffer_page
        if buffer and buffer_source is not None:
            merged.append(
                DocNode(
                    node_id=buffer_source.node_id,
                    node_type=buffer_source.node_type,
                    content="\n".join(buffer),
                    page_no=buffer_source.page_no,
                    source_bbox=buffer_source.source_bbox,
                    source_page=buffer_source.source_page,
                    metadata=buffer_source.metadata,
                )
            )
        buffer = []
        buffer_source = None
        buffer_page = None

    for node in nodes:
        content = _normalize(node.content)
        node_type = (node.node_type or "text").strip().lower()
        if not content or node_type != "text":
            flush()
            merged.append(node)
            continue
        if _PAGE_NUMBER_RE.fullmatch(content):
            # 页脚页码单独成行时丢弃：页码信息已落在 source_page 上。
            continue
        page = node.source_page if node.source_page is not None else node.page_no
        current_size = sum(len(item) + 1 for item in buffer)
        if buffer and (
            _ends_segment(buffer[-1])
            or page != buffer_page
            or current_size + len(content) > max_chars
        ):
            flush()
        if not buffer:
            buffer_source = node
            buffer_page = page
        elif content == buffer[-1]:
            # 同页重复行（页眉/页脚/书眉）直接丢弃，避免污染段落。
            continue
        buffer.append(content)
    flush()
    return merged


@dataclass(frozen=True, slots=True)
class ChunkDraft:
    content: str
    content_hash: str
    chunk_type: str
    title: str | None
    source_page: int | None
    source_bbox: BBox | None
    locator_precision: str = "page"


def build_chunks(
    nodes: list[DocNode],
    *,
    title: str | None,
    max_chars: int,
    overlap_chars: int,
    latex_chunk_type: str,
    latex_heavy: bool,
) -> list[ChunkDraft]:
    """Turn nodes into de-duplicated chunk drafts, preserving provenance."""

    if max_chars <= 0:
        max_chars = 800
    overlap_chars = max(0, min(overlap_chars, max_chars // 2))
    usable = [
        node
        for node in nodes
        if _normalize(node.content)
        and not _is_scan_placeholder(_normalize(node.content))
    ]
    drafts: list[ChunkDraft] = []
    seen: set[str] = set()
    for node in _merge_line_nodes(usable, max_chars=max_chars):
        content = _normalize(node.content)
        if not content:
            continue
        chunk_type = _chunk_type(
            node.node_type,
            content,
            latex_heavy=latex_heavy,
            latex_chunk_type=latex_chunk_type,
        )
        source_page = (
            node.source_page if node.source_page is not None else node.page_no
        )
        locator_precision = _locator_precision(node, source_page=source_page)
        for piece in _split(content, max_chars, overlap_chars):
            normalized_piece = piece.strip()
            if len(normalized_piece) < 2:
                # 单字符残片（PDF 文本层的 ® / 页码残渣）不可检索，丢弃。
                continue
            digest = hashlib.sha256(normalized_piece.encode("utf-8")).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            drafts.append(
                ChunkDraft(
                    content=normalized_piece,
                    content_hash=digest,
                    chunk_type=chunk_type,
                    title=title,
                    source_page=source_page,
                    source_bbox=node.source_bbox,
                    locator_precision=locator_precision,
                )
            )
    return drafts


def _is_scan_placeholder(content: str) -> bool:
    """True only for a short line that *is* a scan placeholder, not a mention."""

    stripped = content.strip()
    if not stripped or len(stripped) > _SCAN_PLACEHOLDER_MAX_CHARS:
        return False
    return any(pattern.match(stripped) for pattern in _SCAN_PLACEHOLDER_RES)


def _locator_precision(node: DocNode, *, source_page: int | None) -> str:
    """Report how precisely the source location is known; never fake a bbox.

    * ``bbox`` — the parser returned real coordinates;
    * ``item`` — an exam item/option (``question_no`` / ``option_label``) with
      page-level provenance;
    * ``section`` — a heading anchor (Markdown chapter title) with page-level
      provenance and no bbox;
    * ``page`` — body text with a page number;
    * ``file`` — the parser could only attribute the chunk to the file.
    """

    if node.source_bbox is not None:
        return "bbox"
    metadata = node.metadata or {}
    if metadata.get("question_no") is not None or metadata.get("option_label") is not None:
        return "item"
    if source_page is None:
        return "file"
    if (node.node_type or "").lower() == "heading":
        return "section"
    return "page"


def _normalize(content: str) -> str:
    return (content or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _split(content: str, max_chars: int, overlap_chars: int) -> list[str]:
    if len(content) <= max_chars:
        return [content]
    pieces: list[str] = []
    start = 0
    length = len(content)
    while start < length:
        end = min(start + max_chars, length)
        if end < length:
            # Prefer a paragraph/sentence boundary in the last 20% of the window.
            window_start = start + int(max_chars * 0.8)
            boundary = max(
                content.rfind("\n\n", window_start, end),
                content.rfind("。", window_start, end),
                content.rfind(". ", window_start, end),
            )
            if boundary > start:
                end = boundary + 1
        pieces.append(content[start:end])
        if end >= length:
            break
        start = max(0, end - overlap_chars)
    return pieces


def _chunk_type(
    node_type: str,
    content: str,
    *,
    latex_heavy: bool,
    latex_chunk_type: str,
) -> str:
    normalized = (node_type or "text").strip().lower()
    if normalized in {"latex", "latex_heavy", "formula", "equation"}:
        return latex_chunk_type
    if latex_heavy and normalized not in {"heading", "code"} and _looks_math(content):
        return latex_chunk_type
    return normalized[:32] or "text"


def _looks_math(content: str) -> bool:
    return any(marker in content for marker in ("$$", "\\frac", "\\sqrt", "\\begin{")) or (
        content.count("$") >= 2
    )


def chunk_summary(drafts: list[ChunkDraft]) -> dict[str, Any]:
    by_type: dict[str, int] = {}
    for draft in drafts:
        by_type[draft.chunk_type] = by_type.get(draft.chunk_type, 0) + 1
    return {"count": len(drafts), "by_type": by_type}