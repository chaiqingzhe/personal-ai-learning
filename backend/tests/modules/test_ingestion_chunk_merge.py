"""``chunking.build_chunks`` 的短行合并（行→段）行为测试。

PDF 文本层按行返回，教材正文会被切成十几字的短节点。直接一行一块会让检索块
过碎；这里锁定合并规则：同页短行按句末标点拼段、标题/表格/公式独立、不跨页、
丢弃重复页眉与纯页码行、丢弃单字符残片。
"""

from __future__ import annotations

from app.kernel.contracts.document import DocNode
from app.modules.ingestion.chunking import build_chunks


def _node(
    node_id: str,
    content: str,
    *,
    node_type: str = "text",
    page: int | None = 1,
    bbox: tuple[float, ...] | None = None,
    metadata: dict | None = None,
) -> DocNode:
    return DocNode(
        node_id=node_id,
        node_type=node_type,
        content=content,
        page_no=page,
        source_page=page,
        source_bbox=bbox,
        metadata=metadata or {},
    )


def _drafts(nodes: list[DocNode], *, max_chars: int = 800):
    return build_chunks(
        nodes,
        title="book.pdf",
        max_chars=max_chars,
        overlap_chars=0,
        latex_chunk_type="latex_heavy",
        latex_heavy=False,
    )


def test_short_lines_merge_into_one_paragraph() -> None:
    drafts = _drafts(
        [
            _node("a", "7世纪以前，阿拉伯半岛还很落后，", page=60),
            _node("b", "社会发展缓慢。然而到8世纪中期，", page=60),
            _node("c", "阿拉伯人建立起地跨三大洲的大帝国。", page=60),
        ]
    )

    assert len(drafts) == 1
    content = drafts[0].content
    assert content.startswith("7世纪以前")
    assert "社会发展缓慢" in content
    assert content.endswith("大帝国。")
    assert drafts[0].source_page == 60


def test_terminal_punctuation_starts_a_new_chunk() -> None:
    drafts = _drafts(
        [
            _node("a", "第一段结束。", page=2),
            _node("b", "第二段开始，内容独立。", page=2),
        ]
    )

    assert [draft.content for draft in drafts] == ["第一段结束。", "第二段开始，内容独立。"]


def test_page_break_never_merges() -> None:
    drafts = _drafts(
        [
            _node("a", "上一页没有句号的结尾", page=1),
            _node("b", "下一页的开头", page=2),
        ]
    )

    assert [(draft.source_page, draft.content) for draft in drafts] == [
        (1, "上一页没有句号的结尾"),
        (2, "下一页的开头"),
    ]


def test_heading_breaks_paragraph_and_keeps_section_precision() -> None:
    drafts = _drafts(
        [
            _node("t1", "正文第一行", page=3),
            _node("h", "第二章 陆地和海洋", node_type="heading", page=3, metadata={"level": 1}),
            _node("t2", "正文第二段第一行", page=3),
        ]
    )

    contents = [draft.content for draft in drafts]
    assert contents == ["正文第一行", "第二章 陆地和海洋", "正文第二段第一行"]
    heading = next(draft for draft in drafts if draft.content.startswith("第二章"))
    assert heading.locator_precision == "section"


def test_repeated_header_line_is_dropped_once() -> None:
    drafts = _drafts(
        [
            _node("a", "第一行正文，", page=4),
            _node("b", "第一行正文，", page=4),
            _node("c", "第二行正文。", page=4),
        ]
    )

    assert len(drafts) == 1
    assert drafts[0].content.count("第一行正文") == 1
    assert "第二行正文" in drafts[0].content


def test_pure_page_number_line_is_dropped() -> None:
    drafts = _drafts(
        [
            _node("n", "42", page=5),
            _node("a", "日本是东亚的一个岛国，", page=5),
            _node("b", "由四个大岛及数千个小岛组成。", page=5),
        ]
    )

    assert len(drafts) == 1
    assert not drafts[0].content.startswith("42")
    assert drafts[0].content.startswith("日本是东亚的一个岛国")


def test_single_character_fragment_is_dropped() -> None:
    drafts = _drafts([_node("x", "®", page=1)])

    assert drafts == []


def test_long_node_is_still_split_by_window() -> None:
    paragraph = "".join(f"第{index:03d}行内容。" for index in range(300))  # 唯一长文本
    assert len(paragraph) > 1200

    drafts = _drafts([_node("long", paragraph, page=1)], max_chars=400)

    assert len(drafts) >= 3
    assert all(len(draft.content) <= 400 for draft in drafts)
    combined = "".join(draft.content for draft in drafts)
    assert combined.count("第000行内容") == 1


def test_bbox_comes_from_first_line_of_merged_paragraph() -> None:
    drafts = _drafts(
        [
            _node("a", "带坐标的第一行，", page=7, bbox=(1.0, 2.0, 3.0, 4.0)),
            _node("b", "同一段的第二行。", page=7),
        ]
    )

    assert len(drafts) == 1
    assert drafts[0].source_bbox == (1.0, 2.0, 3.0, 4.0)
    assert drafts[0].locator_precision == "bbox"


def test_chunk_title_uses_document_name_not_a_noise_heading() -> None:
    """本地 PDF 的首个 heading 常是水印行（如「网」），不能拿它当 chunk 标题。

    标题会进关键词检索的 LIKE 条件和引用展示，必须是稳定的文档名。
    """

    from app.modules.ingestion.pipeline import _document_title

    nodes = [_node("h", "网", node_type="heading"), _node("t", "正文第一段。")]
    assert _document_title(nodes, "世界历史九年级上册.pdf") == "世界历史九年级上册.pdf"
    assert _document_title([], "书名.pdf") == "书名.pdf"
    assert len(_document_title([], "x" * 600)) == 512