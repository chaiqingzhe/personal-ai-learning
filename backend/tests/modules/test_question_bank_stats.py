"""``scripts.question_bank_stats`` 的答案标签归一化与报表渲染单测。"""

from __future__ import annotations

from scripts.question_bank_stats import _expand_labels, render_markdown


def test_expand_labels_handles_compound_and_list_answers() -> None:
    assert _expand_labels("AC") == ["A", "C"]
    assert _expand_labels(["A", "C"]) == ["A", "C"]
    assert _expand_labels("a c") == ["A C"]  # 带空格的写法不拆，留给人工复核
    assert _expand_labels("B") == ["B"]
    assert _expand_labels(None) == []
    assert _expand_labels([]) == []


def test_render_markdown_contains_key_metrics() -> None:
    stats = {
        "generated_at": "2026-12-13T00:00:00+00:00",
        "database": "dev.db",
        "total": 100,
        "by_stage": {"middle": 60, "college": 40},
        "by_subject": {"math": 100},
        "by_type": {"choice": 80, "fill": 20},
        "by_grade": {"九年级": 60, "大学": 40},
        "by_ability": {"理解": 100},
        "by_quality": {"B": 90, "C": 10},
        "by_status": {"published": 100},
        "by_license": {"MIT": 100},
        "by_source_type": {"open_bank": 30},
        "choice": {
            "total": 80,
            "missing_options": 2,
            "answer_not_matching_options": 1,
            "missing_options_ratio": 0.025,
            "bad_answer_ratio": 0.0125,
        },
        "empty_answer": 0,
        "empty_answer_ratio": 0.0,
        "stem": {
            "shorter_than_10": 3,
            "longer_than_800": 5,
            "short_ratio": 0.03,
            "long_ratio": 0.05,
        },
        "knowledge": {
            "nodes": 20,
            "node_links": 150,
            "questions_without_knowledge": 0,
            "capability_links": 100,
            "avg_knowledge_per_question": 1.5,
        },
        "assets": {
            "bound_images": 3,
            "bound_questions": 2,
            "missing_placeholder": 1,
            "missing_questions": 1,
        },
        "open_bank": {"questions": 30, "ratio": 0.3},
    }
    markdown = render_markdown(stats)
    assert "# 题库质量体检报告" in markdown
    assert "**100**" in markdown
    assert "选择题缺选项" in markdown
    assert "开源题库题占比" in markdown
    assert "| MIT | 100 |" in markdown
