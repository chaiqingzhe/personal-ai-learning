"""Deterministic question tagging rules (019 migration companion).

These tests pin the **pure** tagging rules used both by the import pipeline and
by ``scripts/backfill_question_tags.py``:

* grade / semester / edition normalization, including "七年级上册" and the
  legacy "七上" chapter prefix;
* subject-family folding for the 300+ university subject labels;
* Bloom ability level fallbacks (``source_ref.bloom`` → verbs → question type);
* knowledge-node matching by label / chapter / textbook root, and the guarantee
  that a coarse fallback still yields a node key.

No database is touched here: the rules are pure functions over ``source_ref``.
"""

from __future__ import annotations

from app.modules.questions.tagging import (
    ABILITY_LEVELS,
    KnowledgeIndex,
    KnowledgeNodeRef,
    build_question_tags,
    clean_coarse_label,
    derive_ability_level,
    normalize_edition,
    normalize_grade,
    normalize_label,
    normalize_semester,
    split_labels,
    subject_display_name,
    subject_family,
)


# ---------------------------------------------------------------- 年级 / 学期
def test_normalize_grade_keeps_chinese_grade_label() -> None:
    assert normalize_grade("七年级", "middle") == "七年级"
    assert normalize_grade("八年级", "middle") == "八年级"
    assert normalize_grade("九年级", "middle") == "九年级"


def test_normalize_grade_strips_semester_and_maps_university_aliases() -> None:
    assert normalize_grade("七年级上册", "middle") == "七年级"
    assert normalize_grade("高一下册", "high") == "高一"
    assert normalize_grade("大学数学类", "college") == "大学"
    assert normalize_grade("计算机408", "college") == "大学"
    assert normalize_grade("考研数学二", "college") == "大学"


def test_normalize_grade_falls_back_by_stage_without_raw_value() -> None:
    assert normalize_grade(None, "college") == "大学"
    assert normalize_grade("", "middle") == "未分年级"
    assert normalize_grade("未知写法", "middle") == "未分年级"


def test_normalize_semester_and_edition() -> None:
    assert normalize_semester("上册") == "上册"
    assert normalize_semester("下册") == "下册"
    assert normalize_semester("全一册") == "全一册"
    assert normalize_semester("") is None
    assert normalize_edition("人教版") == "人教版"
    assert normalize_edition("通用") is None


# ---------------------------------------------------------------- 学科大类
def test_subject_family_folds_university_labels() -> None:
    assert subject_family("math") == "math"
    assert subject_family("medical_内科学") == "medicine"
    assert subject_family("medical_护理学") == "medicine"
    assert subject_family("prox_math") == "math"
    assert subject_family("prox_law") == "law"
    assert subject_family("college_economics") == "economics"
    assert subject_family("college_programming") == "computer_science"
    assert subject_family("advanced_mathematics") == "math"
    assert subject_family("jurisprudence") == "law"
    assert subject_family("") == "general"
    assert subject_family("no_such_subject") == "general"


def test_subject_display_name_prefers_specific_chinese_name() -> None:
    assert subject_display_name("math") == "数学"
    assert subject_display_name("data_structures") == "数据结构"
    assert subject_display_name("professional_accounting") == "会计"
    assert subject_display_name("medical_内科学") == "内科学"
    assert subject_display_name("no_such_subject") == "综合"
    assert subject_display_name(None) == "综合"


# ---------------------------------------------------------------- Bloom 能力
def test_derive_ability_prefers_source_bloom() -> None:
    assert derive_ability_level("应用", "choice") == "应用"
    assert derive_ability_level("综合", "essay") == "创造"
    assert derive_ability_level("analyze", "choice") == "分析"


def test_derive_ability_uses_stem_verbs_when_bloom_missing() -> None:
    assert derive_ability_level(None, "choice", stem="证明：三角形内角和为180度") == "分析"
    assert derive_ability_level(None, "choice", stem="计算该物体的密度") == "应用"
    assert derive_ability_level(None, "choice", stem="设计一个实验方案") == "创造"


def test_derive_ability_falls_back_to_question_type() -> None:
    assert derive_ability_level(None, "fill", stem="水的沸点是____") == "识记"
    assert derive_ability_level(None, "choice", stem="以下哪项正确") == "理解"
    assert derive_ability_level(None, "proof", stem="试说明理由") == "分析"
    for level in ABILITY_LEVELS:
        assert derive_ability_level(level, "choice") == level


# ---------------------------------------------------------------- 标签组装
def test_build_question_tags_from_source_ref() -> None:
    tags = build_question_tags(
        stage_tag="middle",
        subject="math",
        question_type="choice",
        stem="下列不等式组正确的是（ ）",
        source_ref={
            "grade": "七年级上册",
            "semester": "上册",
            "edition": "人教版",
            "domain": "数与代数",
            "chapter": "不等式与不等式组",
            "unit": "不等式与不等式组",
            "bloom": "应用",
        },
    )
    assert tags.grade == "七年级"
    assert tags.semester == "上册"
    assert tags.edition == "人教版"
    assert tags.domain == "数与代数"
    assert tags.chapter == "不等式与不等式组"
    assert tags.unit == "不等式与不等式组"
    assert tags.subject_family == "math"
    assert tags.ability_level == "应用"
    assert set(tags.as_columns()) == {
        "grade",
        "semester",
        "edition",
        "domain",
        "chapter",
        "unit",
        "subject_family",
        "ability_level",
    }


# ---------------------------------------------------------------- 名称归一
def test_normalize_label_strips_chapter_prefix_and_codes() -> None:
    assert normalize_label("第三章 一元一次方程") == "一元一次方程"
    assert normalize_label("七上 第一章 有理数 1.2.1") == "有理数"
    assert normalize_label("第1单元 生物和细胞") == "生物和细胞"
    assert normalize_label("Unit 3 This is my friend") == "unit3thisismyfriend"


def test_clean_coarse_label_prefers_specific_chapter() -> None:
    assert clean_coarse_label("多元函数微分学", None, None) == "多元函数微分学"
    # 只剩「数学」这类通用词时不出粗节点——调用方会退到学科根节点「数学」。
    assert clean_coarse_label("数学（MMLU-ProX）", None, None) is None
    assert clean_coarse_label("综合与实践", None, None) is None


def test_split_labels_accepts_string_and_list() -> None:
    assert split_labels("有理数;数轴，绝对值") == ["有理数", "数轴", "绝对值"]
    assert split_labels(["有理数", " ", "数轴"]) == ["有理数", "数轴"]
    assert split_labels(None) == []


# ---------------------------------------------------------------- 节点匹配
def _nodes() -> list[KnowledgeNodeRef]:
    return [
        KnowledgeNodeRef(
            id="n1", code="math_7b_rjb", name="七年级下册", stage_tag="middle",
            subject="math", parent_id=None,
        ),
        KnowledgeNodeRef(
            id="n2", code="math_7b_rjb_ch9", name="第九章 不等式与不等式组",
            stage_tag="middle", subject="math", parent_id="n1",
        ),
        KnowledgeNodeRef(
            id="n3", code="math_7b_rjb_skl1", name="不等式组的应用",
            stage_tag="middle", subject="math", parent_id="n2",
        ),
        KnowledgeNodeRef(
            id="n4", code="english_7a_wys", name="英语七年级上册",
            stage_tag="middle", subject="english", parent_id=None,
        ),
    ]


def test_knowledge_index_matches_labels_chapter_and_text() -> None:
    index = KnowledgeIndex(_nodes())
    matched = index.match_labels(
        ["不等式组的应用"], stage_tag="middle", subject="math"
    )
    assert [node.id for node in matched] == ["n3"]

    chapter = index.match_labels(
        ["不等式与不等式组"], stage_tag="middle", subject="math"
    )
    assert chapter and chapter[0].id == "n2"

    text = index.match_text(
        "解不等式组并把解集在数轴上表示出来", stage_tag="middle", subject="math"
    )
    assert text
    assert "n3" in {node.id for node in text}

    # 别的学科不串味。
    assert (
        index.match_labels(["不等式组的应用"], stage_tag="middle", subject="english")
        == []
    )


def test_knowledge_index_textbook_root_by_grade_and_semester() -> None:
    index = KnowledgeIndex(_nodes())
    root = index.textbook_root(
        stage_tag="middle", subject="math", grade="七年级", semester="下册"
    )
    assert root is not None and root.id == "n1"
    # 大学没有教材根节点。
    assert (
        index.textbook_root(
            stage_tag="middle", subject="math", grade="大学", semester=None
        )
        is None
    )