"""``scripts.import_open_question_bank`` 的纯函数单测（不碰数据库）。"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.import_open_question_bank import (
    QUESTION_COLUMNS,
    answer_payload,
    build_question_row,
    dedupe_key,
    difficulty_value,
    grade_name,
    iter_bank_files,
    normalize_stem,
    options_payload,
    question_asset_rows,
    solution_steps,
)

BANK = {"id": "taxonomy-primary-math", "meta": {"title": "小学数学", "stage": "primary"}}
COLLECTION = {
    "source": "cn-math-taxonomy",
    "license": "CC-BY-NC-4.0",
    "sourceUrl": "https://example.test/taxonomy",
}


def _item(**overrides):
    base = {
        "id": "q1",
        "stage": "primary",
        "subjectKey": "math",
        "grade": "3",
        "semester": "上",
        "questionType": "single_choice",
        "difficultyStars": "2",
        "text": "  下面的数中，哪个是偶数？ ",
        "options": {"A": "3", "B": "4", "C": "5", "D": "7"},
        "answer": "B",
        "analysis": "4 能被 2 整除。",
        "knowledgePoints": ["偶数", " 2 的倍数 "],
        "source": "三上 第一章 数的认识",
    }
    base.update(overrides)
    return base


def test_normalize_and_dedupe_key_collapse_layout_noise() -> None:
    assert normalize_stem(" 1 +  2  = 3 ") == "1 + 2 = 3"
    # NFKC：全角符号先归一，再去空白/标点算去重键。
    assert dedupe_key("1 ＋ 2 ＝ 3") == dedupe_key("1+2=3")
    assert dedupe_key("1 + 2 = 3") != dedupe_key("1 + 2 = 4")


def test_grade_name_maps_numbers_and_passthrough() -> None:
    assert grade_name(3) == "三年级"
    assert grade_name("7") == "七年级"
    assert grade_name("高一") == "高一"
    assert grade_name(None) is None


def test_options_and_answer_payloads() -> None:
    assert options_payload({"A": "3", "B": "4"}) == [
        {"key": "A", "text": "3"},
        {"key": "B", "text": "4"},
    ]
    assert options_payload(["甲", "乙"]) == [
        {"key": "A", "text": "甲"},
        {"key": "B", "text": "乙"},
    ]
    assert options_payload(None) is None
    assert answer_payload("AB", "choice") == {"value": ["A", "B"]}
    assert answer_payload("B", "choice") == {"value": "B"}
    assert answer_payload(42, "fill") == {"value": "42"}


def test_solution_steps_and_difficulty() -> None:
    assert solution_steps("先算括号。") == [{"step": 1, "text": "先算括号。"}]
    assert solution_steps("  ") == []
    assert difficulty_value("2") == 0.4
    assert difficulty_value(5) == 1.0
    assert difficulty_value(None) is None


def test_build_question_row_fills_tags_provenance_and_license() -> None:
    row = build_question_row(
        bank=BANK,
        collection=COLLECTION,
        stage_tag="primary",
        subject="math",
        item=_item(),
        import_batch="20261213",
    )
    assert row is not None
    assert set(row) | set(QUESTION_COLUMNS) == set(QUESTION_COLUMNS)
    assert row["stage_tag"] == "primary"
    assert row["question_type"] == "choice"
    assert row["grade"] == "三年级"
    assert row["semester"] == "上册"
    assert row["subject_family"] == "math"
    assert row["ability_level"] in {"识记", "理解", "应用", "分析", "评价", "创造"}
    assert row["status"] == "published"
    assert json.loads(row["answer"]) == {"value": "B"}
    ref = json.loads(row["source_ref"])
    assert ref["license"] == "CC-BY-NC-4.0"
    assert ref["import_key"] == "taxonomy-primary-math:q1"
    assert ref["knowledge_points"] == ["偶数", "2 的倍数"]
    assert ref["chapter"] == "三上 第一章 数的认识"
    assert ref["bulk_import"] == "20261213"


def test_build_question_row_rejects_empty_stem_and_missing_answer() -> None:
    assert (
        build_question_row(
            bank=BANK,
            collection=COLLECTION,
            stage_tag="primary",
            subject="math",
            item=_item(text="   "),
            import_batch="x",
        )
        is None
    )
    assert (
        build_question_row(
            bank=BANK,
            collection=COLLECTION,
            stage_tag="primary",
            subject="math",
            item=_item(options=None, answer=None),
            import_batch="x",
        )
        is None
    )


def test_question_asset_rows_are_content_addressed(tmp_path: Path) -> None:
    svg = '<svg xmlns="http://www.w3.org/2000/svg"><circle r="5"/></svg>'
    first = question_asset_rows(
        question_id="q-1",
        svg=svg,
        item_id="q1",
        bank_id="bank",
        asset_root=tmp_path,
    )
    second = question_asset_rows(
        question_id="q-2",
        svg=svg,
        item_id="q2",
        bank_id="bank",
        asset_root=tmp_path,
    )
    assert first is not None and second is not None
    row_a, path_a = first
    row_b, path_b = second
    assert row_a["sha256"] == row_b["sha256"]
    assert path_a == path_b
    assert path_a == tmp_path / row_a["storage_relpath"]
    assert path_a.suffix == ".svg"
    assert row_a["role"] == "stem" and row_a["status"] == "bound"
    assert row_a["mime"] == "image/svg+xml"


def test_iter_bank_files_skips_collection(tmp_path: Path) -> None:
    (tmp_path / "banks" / "a").mkdir(parents=True)
    (tmp_path / "banks" / "a" / "collection.json").write_text("{}", encoding="utf-8")
    (tmp_path / "banks" / "a" / "bank.json").write_text("{}", encoding="utf-8")
    paths = list(iter_bank_files(tmp_path))
    assert [path.name for path in paths] == ["bank.json"]
