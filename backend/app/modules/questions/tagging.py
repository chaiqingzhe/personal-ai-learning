"""题目的规范化标签：年级 / 学期 / 版本 / 领域 / 章节 / 单元 / 学科大类 / 能力层级。

背景
----
题库里可查询的标签原本只有 ``stage_tag`` / ``subject`` /
``knowledge_point_ids``；「年级」「章节」「教材版本」「能力要求」只存在于
``source_ref`` 的 JSON 里，导致「按年级+学科+知识点+能力配卷」只能全表解析
JSON。本模块把这些信号整理成**确定性的**规范化标签（写入 019 迁移新增的列），
并把「知识点名 → 图谱节点」的匹配规则集中在一处：

* 新题导入：``SqlQuestionService._create_in_session`` 调用
  :func:`build_question_tags`，导入即带标签；
* 存量回填：``scripts/backfill_question_tags.py`` 用同一套规则批量回填；
* 后续扩容：任何新题库都走同一条导入链路，因此自动获得同样的标签。

设计原则
--------
1. **确定性优先**：全部规则可复现、可解释，不依赖 LLM，不因调用次数漂移；
2. **不猜**：能确定的才写（章节名、Bloom 层级、知识点名），不确定就留空或
   落到「学科/教材」这一级粗粒度节点，绝不编造具体知识点；
3. **可重入**：规则只读 ``source_ref`` + 题目字段，重复执行结果一致。

标签口径
--------
* ``grade``：七年级…九年级 / 高一…高三 / 大学 / 未分年级。``source_ref.grade``
  缺失时按学段兜底（college → 大学；middle/high → 未分年级）。
* ``semester``：上册 / 下册 / 全一册。
* ``edition``：人教版 / 部编版 / 外研版…；占位值「通用」不落库。
* ``domain``：课标领域，如「数与代数」「图形与几何」。
* ``chapter`` / ``unit``：章节 / 单元原名（保留来源写法，供追溯）。
* ``subject_family``：学科大类。把 300+ 个大学科目原始标签（C-Eval 的
  ``medical_内科学``、MMLU-ProX 的 ``prox_math`` 等）归并到 ~30 个大类，
  让「同学科大过滤」可行。
* ``ability_level``：Bloom 六层——识记 / 理解 / 应用 / 分析 / 评价 / 创造。
  优先取 ``source_ref.bloom``；没有就按题型兜底（见
  :data:`QUESTION_TYPE_ABILITY`）。明细写 ``question_capability_links``。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "ABILITY_LEVELS",
    "BLOOM_ALIASES",
    "GRADES",
    "KnowledgeIndex",
    "KnowledgeNodeRef",
    "QUESTION_TYPE_ABILITY",
    "QuestionTags",
    "build_question_tags",
    "clean_coarse_label",
    "derive_ability_level",
    "normalize_edition",
    "normalize_grade",
    "normalize_label",
    "normalize_semester",
    "split_labels",
    "subject_family",
]

# ---------------------------------------------------------------- 常量：能力
#: Bloom 六层（从低阶到高阶），也是 ``questions.ability_level`` 的取值域。
ABILITY_LEVELS: tuple[str, ...] = ("识记", "理解", "应用", "分析", "评价", "创造")

#: 上游 ``source_ref.bloom`` 出现的写法和 Bloom 六层的对应关系。
BLOOM_ALIASES: Mapping[str, str] = {
    "识记": "识记",
    "记忆": "识记",
    "了解": "识记",
    "知道": "识记",
    "理解": "理解",
    "领会": "理解",
    "应用": "应用",
    "运用": "应用",
    "分析": "分析",
    "评价": "评价",
    "综合": "创造",  # 老课标「综合」对应 Bloom 的创造（synthesis → create）
    "创造": "创造",
    "创新": "创造",
}

#: 没有 Bloom 标注时按题型兜底：选择题考辨析（理解），填空考回忆（识记），
#: 计算/证明/解答分别对应应用和分析。
QUESTION_TYPE_ABILITY: Mapping[str, str] = {
    "choice": "理解",
    "judge": "理解",
    "fill": "识记",
    "simple_calc": "应用",
    "complex_calc": "应用",
    "proof": "分析",
    "essay": "分析",
}

#: 题干里的行为动词 → Bloom 层级（没有来源标注时用，按顺序先命中先生效）。
#: 只取明确的信号词，避免把「下列计算正确的是」这种选择题一律判成「应用」。
_ABILITY_VERB_RULES: tuple[tuple[str, str], ...] = (
    ("设计", "创造"),
    ("提出方案", "创造"),
    ("自主探究", "创造"),
    ("证明", "分析"),
    ("求证", "分析"),
    ("推导", "分析"),
    ("判断", "理解"),
    ("下列说法", "理解"),
    ("以下说法", "理解"),
    ("计算", "应用"),
    ("求值", "应用"),
    ("化简", "应用"),
    ("解方程", "应用"),
    ("求解", "应用"),
    ("应用", "应用"),
)

# ---------------------------------------------------------------- 常量：年级
GRADES: tuple[str, ...] = (
    "一年级",
    "二年级",
    "三年级",
    "四年级",
    "五年级",
    "六年级",
    "七年级",
    "八年级",
    "九年级",
    "高一",
    "高二",
    "高三",
    "大学",
    "未分年级",
)

_CN_DIGITS = "一二三四五六七八九"
_GRADE_RE = re.compile(rf"^([{_CN_DIGITS}])年级")
_HIGH_GRADE_RE = re.compile(rf"^(高[{_CN_DIGITS}])")
_GRADE_SEMESTER_PREFIX_RE = re.compile(
    rf"^(?:[一二三四五六七八九]年级|高[{_CN_DIGITS}]|[一二三四五六七八九][上下])"
    r"\s*(?:上|下|全一)?册?\s*"
)
#: 年级原始值里出现的「非年级」写法 → 规范年级。考研/本科课程一律归到大学。
_GRADE_ALIASES: Mapping[str, str] = {
    "大学": "大学",
    "大学课程": "大学",
    "大学数学类": "大学",
    "大学英语": "大学",
    "大学物理": "大学",
    "大学化学": "大学",
    "本科": "大学",
    "考研": "大学",
    "计算机408": "大学",
    "未分年级": "未分年级",
    "不分年级": "未分年级",
    "综合": "未分年级",
    "通用": "未分年级",
}

# ---------------------------------------------------------------- 常量：学科
#: 学科大类 → 中文名（用于粗粒度知识点节点命名与报表）。
SUBJECT_FAMILY_NAMES: Mapping[str, str] = {
    "chinese": "语文",
    "math": "数学",
    "english": "英语",
    "physics": "物理",
    "chemistry": "化学",
    "biology": "生物",
    "history": "历史",
    "geography": "地理",
    "politics": "政治",
    "science": "科学",
    "information_technology": "信息技术",
    "computer_science": "计算机",
    "engineering": "工程技术",
    "medicine": "医学",
    "economics": "经济",
    "business": "管理",
    "law": "法学",
    "education": "教育",
    "humanities": "人文社科",
    "agriculture": "农林",
    "health": "健康",
    "arts": "艺术",
    "general": "综合",
}

#: 常见科目代码 → 展示名（比学科大类更细，用于粗粒度知识点根节点命名）。
SUBJECT_DISPLAY_NAMES: Mapping[str, str] = {
    # 数学
    "advanced_mathematics": "高等数学",
    "linear_algebra": "线性代数",
    "probability_and_statistics": "概率统计",
    "discrete_mathematics": "离散数学",
    "college_mathematics": "高等数学",
    "math2_question_bank": "高等数学",
    # 计算机
    "computer_science": "计算机科学",
    "data_structures": "数据结构",
    "operating_system": "操作系统",
    "computer_architecture": "计算机组成",
    "computer_network": "计算机网络",
    "computer_security": "网络安全",
    "machine_learning": "机器学习",
    "college_programming": "程序设计",
    "software_engineering": "软件工程",
    # 物理 / 化学 / 生物
    "college_physics": "大学物理",
    "conceptual_physics": "概念物理",
    "college_chemistry": "大学化学",
    "genetics": "遗传学",
    "virology": "病毒学",
    "botany": "植物学",
    "zoology": "动物学",
    "microbiology": "微生物学",
    # 医学
    "physician": "医师",
    "professional_medicine": "医学",
    "clinical_medicine": "临床医学",
    "clinical_knowledge": "临床知识",
    "basic_medicine": "基础医学",
    "college_medicine": "医学",
    "traditional_chinese_medicine": "中医学",
    "medical_statistics": "医学统计",
    "nursing": "护理学",
    "anatomy": "解剖学",
    # 经济 / 管理
    "economics": "经济学",
    "college_economics": "经济学",
    "accountant": "会计",
    "tax_accountant": "税务会计",
    "professional_accounting": "会计",
    "business_administration": "工商管理",
    "business_ethics": "商业伦理",
    "management": "管理学",
    "marketing": "市场营销",
    "public_relations": "公共关系",
    # 法学 / 政治
    "law": "法学",
    "jurisprudence": "法理学",
    "international_law": "国际法",
    "professional_law": "法学",
    "legal_professional": "法律职业",
    "legal_and_moral_basis": "法律与道德",
    "marxism": "马克思主义",
    "marxist_theory": "马克思主义理论",
    "mao_zedong_thought": "毛泽东思想",
    "ideological_and_moral_cultivation": "思想道德修养",
    "security_study": "安全研究",
    "civil_servant": "公务员",
    "chinese_civil_service_exam": "公务员考试",
    # 教育
    "education": "教育学",
    "education_science": "教育科学",
    "college_education": "教育学",
    "teacher_qualification": "教师资格",
    "chinese_teacher_qualification": "语文教师资格",
    # 工程
    "electrical_engineering": "电气工程",
    "civil_engineering": "土木工程",
    # 人文社科 / 艺术
    "world_history": "世界史",
    "chinese_history": "中国史",
    "world_religions": "宗教学",
    "chinese_foreign_policy": "中国外交",
    "chinese_food_culture": "中国饮食文化",
    "philosophy": "哲学",
    "logic": "逻辑学",
    "sociology": "社会学",
    "ethnology": "民族学",
    "human_sexuality": "人类性学",
    "journalism": "新闻学",
    "arts": "艺术",
    "art_studies": "艺术研究",
    "sports_science": "体育科学",
    "nutrition": "营养学",
    "food_science": "食品科学",
    "agronomy": "农学",
    "plant_protection": "植物保护",
    "veterinary_medicine": "兽医学",
    "astronomy": "天文学",
    "professional_psychology": "心理学",
    "professional_tour_guide": "导游",
}


#: 中文原始科目标签的英文数据集前缀（``medical_内科学`` → ``内科学``）。
_SUBJECT_PREFIX_RE = re.compile(
    r"^(?:medical|professional|college|prox|k12|math2)_", re.IGNORECASE
)


def subject_display_name(subject: Any) -> str:
    """科目代码的展示名：细粒度展示名 → 中文学科大类 → 原样兜底。"""

    text = _clean(subject)
    if not text:
        return SUBJECT_FAMILY_NAMES["general"]
    if text in SUBJECT_DISPLAY_NAMES:
        return SUBJECT_DISPLAY_NAMES[text]
    # 已经是中文原始标签（如 ``medical_内科学``）就剥掉前缀直接展示。
    if any(ord(char) > 127 for char in text):
        return _SUBJECT_PREFIX_RE.sub("", text) or text
    family = subject_family(text)
    return SUBJECT_FAMILY_NAMES.get(family, text)

#: 基础学科（中/高考科目）本身就是大类。
_K12_SUBJECTS: Mapping[str, str] = {
    "chinese": "chinese",
    "math": "math",
    "english": "english",
    "physics": "physics",
    "chemistry": "chemistry",
    "biology": "biology",
    "history": "history",
    "geography": "geography",
    "politics": "politics",
    "science": "science",
    "information_technology": "information_technology",
    "moral_education": "politics",
    "ideology": "politics",
}

#: 常见大学科目的精确归并（不在表里的走前缀/关键词规则）。
_SUBJECT_FAMILY_EXACT: Mapping[str, str] = {
    # 数学
    "advanced_mathematics": "math",
    "linear_algebra": "math",
    "probability_and_statistics": "math",
    "discrete_mathematics": "math",
    "college_mathematics": "math",
    "math2_question_bank": "math",
    # 计算机
    "computer_science": "computer_science",
    "data_structures": "computer_science",
    "operating_system": "computer_science",
    "computer_architecture": "computer_science",
    "computer_network": "computer_science",
    "computer_security": "computer_science",
    "machine_learning": "computer_science",
    "college_programming": "computer_science",
    # 物理 / 化学 / 生物
    "conceptual_physics": "physics",
    "college_physics": "physics",
    "college_chemistry": "chemistry",
    "genetics": "biology",
    "virology": "biology",
    "anatomy": "medicine",
    "botany": "biology",
    "zoology": "biology",
    "microbiology": "biology",
    # 医学
    "physician": "medicine",
    "professional_medicine": "medicine",
    "clinical_medicine": "medicine",
    "clinical_knowledge": "medicine",
    "basic_medicine": "medicine",
    "college_medicine": "medicine",
    "traditional_chinese_medicine": "medicine",
    "medical_statistics": "medicine",
    "nursing": "medicine",
    # 经济 / 管理
    "economics": "economics",
    "college_economics": "economics",
    "accountant": "economics",
    "tax_accountant": "economics",
    "professional_accounting": "economics",
    "business_administration": "business",
    "business_ethics": "business",
    "management": "business",
    "marketing": "business",
    "public_relations": "business",
    # 法学 / 政治
    "law": "law",
    "jurisprudence": "law",
    "international_law": "law",
    "professional_law": "law",
    "legal_professional": "law",
    "legal_and_moral_basis": "law",
    "marxism": "politics",
    "marxist_theory": "politics",
    "mao_zedong_thought": "politics",
    "ideological_and_moral_cultivation": "politics",
    "security_study": "politics",
    "civil_servant": "politics",
    "chinese_civil_service_exam": "politics",
    # 教育
    "education": "education",
    "education_science": "education",
    "college_education": "education",
    "teacher_qualification": "education",
    "chinese_teacher_qualification": "education",
    # 工程
    "electrical_engineering": "engineering",
    "electrical_engineer": "engineering",
    "fire_engineer": "engineering",
    "metrology_engineer": "engineering",
    "urban_and_rural_planner": "engineering",
    "environmental_impact_assessment_engineer": "engineering",
    "construction_project_management": "engineering",
    "college_engineering_hydrology": "engineering",
    "software_engineering": "engineering",
    "civil_engineering": "engineering",
    # 人文社科 / 艺术
    "philosophy": "humanities",
    "logic": "humanities",
    "sociology": "humanities",
    "ethnology": "humanities",
    "world_religions": "humanities",
    "human_sexuality": "humanities",
    "journalism": "humanities",
    "chinese_food_culture": "humanities",
    "arts": "arts",
    "art_studies": "arts",
    "sports_science": "health",
    "nutrition": "health",
    "food_science": "agriculture",
    "agronomy": "agriculture",
    "plant_protection": "agriculture",
    "veterinary_medicine": "agriculture",
    "global_facts": "general",
    "professional_tour_guide": "business",
    "professional_psychology": "humanities",
    "astronomy": "science",
    "logical": "humanities",
    "prox_other": "general",
}

#: ``prox_*``（MMLU-ProX 学科后缀）→ 学科大类。
_PROX_FAMILY: Mapping[str, str] = {
    "math": "math",
    "physics": "physics",
    "chemistry": "chemistry",
    "biology": "biology",
    "history": "history",
    "economics": "economics",
    "business": "business",
    "law": "law",
    "psychology": "humanities",
    "philosophy": "humanities",
    "health": "health",
    "engineering": "engineering",
    "computer_science": "computer_science",
    "other": "general",
}

#: ``college_*``（C-Eval 学科后缀）→ 学科大类。
_COLLEGE_FAMILY: Mapping[str, str] = {
    "economics": "economics",
    "physics": "physics",
    "chemistry": "chemistry",
    "medicine": "medicine",
    "medical_statistics": "medicine",
    "law": "law",
    "mathematics": "math",
    "programming": "computer_science",
    "education": "education",
    "engineering_hydrology": "engineering",
    "actuarial_science": "math",
    "law_school": "law",
    "computer_science": "computer_science",
}

#: 学科原始标签里的关键词 → 学科大类（按顺序命中即返回）。
_SUBJECT_FAMILY_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("medical", "medicine"),
    ("nursing", "medicine"),
    ("medicine", "medicine"),
    ("physician", "medicine"),
    ("anatomy", "medicine"),
    ("clinical", "medicine"),
    ("pharmac", "medicine"),
    ("dentist", "medicine"),
    ("math", "math"),
    ("algebra", "math"),
    ("geometry", "math"),
    ("calculus", "math"),
    ("statistic", "math"),
    ("physics", "physics"),
    ("chemistry", "chemistry"),
    ("biolog", "biology"),
    ("history", "history"),
    ("geograph", "geography"),
    ("politic", "politics"),
    ("philosoph", "humanities"),
    ("sociolog", "humanities"),
    ("literature", "chinese"),
    ("chinese", "chinese"),
    ("english", "english"),
    ("computer", "computer_science"),
    ("programming", "computer_science"),
    ("software", "computer_science"),
    ("engineering", "engineering"),
    ("electric", "engineering"),
    ("mechanic", "engineering"),
    ("account", "economics"),
    ("econom", "economics"),
    ("finance", "economics"),
    ("business", "business"),
    ("management", "business"),
    ("marketing", "business"),
    ("law", "law"),
    ("legal", "law"),
    ("education", "education"),
    ("teacher", "education"),
    ("agricultur", "agriculture"),
    ("agronom", "agriculture"),
    ("veterinar", "agriculture"),
    ("food", "agriculture"),
    ("nutrition", "health"),
    ("sport", "health"),
    ("art", "arts"),
    ("music", "arts"),
    ("soci", "humanities"),
)


def _clean(value: Any) -> str:
    """NFKC 归一（全角括号/数字统一）+ 去首尾空白。"""

    if value is None:
        return ""
    return unicodedata.normalize("NFKC", str(value)).strip()


def normalize_grade(raw: Any, stage_tag: str | None = None) -> str:
    """把 ``source_ref.grade`` 的任意写法规范成 :data:`GRADES` 之一。

    未知写法但能从中抽出「X年级/X年级上册/高一」的，抽出来；完全缺失时按学段
    兜底：大学段 → 大学，中学段 → 未分年级（不猜具体年级）。
    """

    text = _clean(raw)
    if text in _GRADE_ALIASES:
        return _GRADE_ALIASES[text]
    match = _GRADE_RE.match(text)
    if match:
        return f"{match.group(1)}年级"
    match = _HIGH_GRADE_RE.match(text)
    if match:
        return match.group(1)
    # 「七年级上册」这类写法：先剥学期再判年级。
    stripped = _GRADE_SEMESTER_PREFIX_RE.match(text)
    if stripped:
        stripped_text = stripped.group(0).strip()
        match = _GRADE_RE.match(stripped_text)
        if match:
            return f"{match.group(1)}年级"
        match = _HIGH_GRADE_RE.match(stripped_text)
        if match:
            return match.group(1)
    for alias, grade in _GRADE_ALIASES.items():
        if alias and alias in text:
            return grade
    stage = _clean(stage_tag).lower()
    if stage in {"college", "university", "higher"}:
        return "大学"
    return "未分年级"


_SEMESTER_ALIASES: Mapping[str, str] = {
    "上册": "上册",
    "下半册": "下册",
    "下册": "下册",
    "全一册": "全一册",
    "全册": "全一册",
    "上": "上册",
    "下": "下册",
}


def normalize_semester(raw: Any) -> str | None:
    """``上册`` / ``下册`` / ``全一册``；识别不出返回 None。"""

    text = _clean(raw)
    if not text:
        return None
    for key, value in _SEMESTER_ALIASES.items():
        if text == key:
            return value
    return text if text in {"上册", "下册", "全一册"} else None


_PLACEHOLDER_EDITIONS = {"通用", "无", "未知", "其他", "不分版本", "综合"}


def normalize_edition(raw: Any) -> str | None:
    """教材版本；占位写法（通用/无/未知）不落库。"""

    text = _clean(raw)
    if not text or text in _PLACEHOLDER_EDITIONS:
        return None
    return text


def subject_family(subject: Any) -> str:
    """把任意学科标签归并到学科大类（math / medicine / law …）。

    顺序：基础学科精确表 → 大学科目精确表 → ``medical_`` / ``prox_`` /
    ``college_`` 前缀 → 关键词 → ``general``。任何输入都有返回值。
    """

    text = _clean(subject).lower()
    if not text:
        return "general"
    if text in _K12_SUBJECTS:
        return _K12_SUBJECTS[text]
    if text in _SUBJECT_FAMILY_EXACT:
        return _SUBJECT_FAMILY_EXACT[text]
    if text.startswith("medical_"):
        return "medicine"
    if text.startswith("prox_"):
        return _PROX_FAMILY.get(text[len("prox_") :], "general")
    if text.startswith("college_"):
        return _COLLEGE_FAMILY.get(text[len("college_") :], "engineering")
    for keyword, family in _SUBJECT_FAMILY_KEYWORDS:
        if keyword in text:
            return family
    return "general"


def derive_ability_level(
    bloom: Any,
    question_type: Any,
    *,
    stem: Any = None,
) -> str:
    """Bloom 层级：来源标注 → 题干行为动词 → 题型兜底。

    ``source_ref.bloom`` 最可靠（上游已标好）；没有时用题干里的「证明/计算/
    设计」等行为动词判断；再退到题型默认值，保证任何题都有能力层级。
    """

    text = _clean(bloom)
    if text in BLOOM_ALIASES:
        return BLOOM_ALIASES[text]
    # 兼容英文 bloom 词（apply / analyze …）。
    lowered = text.lower()
    english = {
        "remember": "识记",
        "understand": "理解",
        "apply": "应用",
        "analyze": "分析",
        "analyse": "分析",
        "evaluate": "评价",
        "create": "创造",
    }
    if lowered in english:
        return english[lowered]
    stem_text = _clean(stem)
    if stem_text:
        for keyword, level in _ABILITY_VERB_RULES:
            if keyword in stem_text:
                return level
    return QUESTION_TYPE_ABILITY.get(_clean(question_type).lower(), "理解")


# ---------------------------------------------------------------- 标签组装
@dataclass(frozen=True, slots=True)
class QuestionTags:
    """一道题的规范化标签（对应 ``questions`` 的 8 个标签列）。"""

    grade: str
    semester: str | None
    edition: str | None
    domain: str | None
    chapter: str | None
    unit: str | None
    subject_family: str
    ability_level: str

    def as_columns(self) -> dict[str, Any]:
        """``{列名: 值}``，便于 ``update(Question).values(**tags.as_columns())``。"""

        return {
            "grade": self.grade,
            "semester": self.semester,
            "edition": self.edition,
            "domain": self.domain,
            "chapter": self.chapter,
            "unit": self.unit,
            "subject_family": self.subject_family,
            "ability_level": self.ability_level,
        }


def build_question_tags(
    *,
    stage_tag: str | None,
    subject: str | None,
    question_type: str | None,
    source_ref: Mapping[str, Any] | None,
    stem: str | None = None,
) -> QuestionTags:
    """由题目字段 + ``source_ref`` 计算规范化标签（纯函数，无 IO）。"""

    ref: Mapping[str, Any] = source_ref or {}
    chapter = _clean(ref.get("chapter")) or None
    unit = _clean(ref.get("unit")) or None
    domain = _clean(ref.get("domain")) or None
    return QuestionTags(
        grade=normalize_grade(ref.get("grade"), stage_tag),
        semester=normalize_semester(ref.get("semester")),
        edition=normalize_edition(ref.get("edition")),
        domain=domain,
        chapter=chapter,
        unit=unit,
        subject_family=subject_family(subject),
        ability_level=derive_ability_level(
            ref.get("bloom"), question_type, stem=stem
        ),
    )


# ---------------------------------------------------------------- 知识点匹配
@dataclass(frozen=True, slots=True)
class KnowledgeNodeRef:
    """参与匹配的知识点节点（只保留匹配需要的字段）。"""

    id: str
    code: str
    name: str
    stage_tag: str
    subject: str
    parent_id: str | None = None


_LEADING_PREFIX_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百零〇\d]+(?:章|节|讲|课|单元)\s*"
    r"|单元\s*[一二三四五六七八九十百零〇\d]+\s*"
    r"|[一二三四五六七八九十]+、\s*"
    r"|\d+(?:\.\d+)*[、.．:：]?\s*"
    r")"
)
_TRAILING_CODE_RE = re.compile(r"[\s\-_]*\d+(?:\.\d+)*$")
_LABEL_NOISE_RE = re.compile(r"[\s\u3000（）()【】\[\]《》〈〉，,。.、；;：:·•\-—~～/\\|！!？?\"'“”‘’]+")


def normalize_label(text: Any) -> str:
    """知识点/章节名归一：NFKC → 去前导编号 → 去标点空白 → 去尾部编号。

    例：「第五章 相交线与平行线 5.1」→「相交线与平行线」；
    「Unit 3 This is my friend」保持英文单词（标点被抹平）。
    """

    raw = _clean(text)
    if not raw:
        return ""
    raw = _GRADE_SEMESTER_PREFIX_RE.sub("", raw)
    raw = _LEADING_PREFIX_RE.sub("", raw)
    raw = _TRAILING_CODE_RE.sub("", raw)
    raw = _LABEL_NOISE_RE.sub("", raw)
    return raw.lower()


#: 太泛、不能当具体知识点的章节名（落到学科级粗节点时直接跳过）。
GENERIC_LABELS = frozenset(
    {
        "综合与实践",
        "综合与实践活动",
        "综合",
        "其他",
        "其它",
        "未知",
        "无",
        "复习",
        "总复习",
        "期中复习",
        "期末复习",
        "选择题",
        "填空题",
        "解答题",
        "练习",
        "习题",
        "数学",
        "语文",
        "英语",
        "物理",
        "化学",
        "生物",
        "历史",
        "地理",
        "政治",
        "科学",
    }
)


def clean_coarse_label(*candidates: Any) -> str | None:
    """从 chapter / unit / domain 里挑一个可读的粗粒度标签。

    去掉数据集括注（如「数学（MMLU-ProX）」→「数学」）与泛化标签；都不可用时
    返回 None（由调用方回落到学科节点）。
    """

    for candidate in candidates:
        text = _clean(candidate)
        if not text:
            continue
        text = re.sub(r"[（(][^）)]*[）)]", "", text).strip()
        text = _GRADE_SEMESTER_PREFIX_RE.sub("", text)
        text = _LEADING_PREFIX_RE.sub("", text)
        text = _TRAILING_CODE_RE.sub("", text).strip()
        if not text or len(text) < 2:
            continue
        if normalize_label(text) in {normalize_label(item) for item in GENERIC_LABELS}:
            continue
        return text
    return None


@dataclass(frozen=True, slots=True)
class _NormalizedNode:
    normalized: str
    terms: frozenset[str]
    node: KnowledgeNodeRef


#: 描述性节点名的常见后缀；去掉后剩下的「核心术语」可用于题干匹配。
_NODE_NAME_SUFFIXES: tuple[str, ...] = (
    "的应用",
    "的计算",
    "的求解",
    "的判断",
    "的理解",
    "的掌握",
    "的认识",
    "的方法",
    "的流程",
    "的步骤",
    "的概念",
    "的定义",
    "的性质",
    "的规律",
    "的模型",
    "的思想",
    "的应用与拓展",
    "求解流程",
    "计算流程",
    "基本概念",
    "基本性质",
)


def _node_terms(name: Any) -> frozenset[str]:
    """节点名的匹配词集合：全名 + 「的/与/和」切开的核心术语 + 去后缀词干。

    例：「不等式组的应用」→ {不等式组的应用, 不等式组}；「有理数的乘方」→
    {有理数的乘方, 有理数, 乘方}。核心术语只保留 ≥3 个字，避免「力」「电」误命中。
    """

    base = normalize_label(name)
    if not base:
        return frozenset()
    terms: set[str] = {base}
    for chunk in re.split(r"[的与和及、]", base):
        if len(chunk) >= 3:
            terms.add(chunk)
    for suffix in _NODE_NAME_SUFFIXES:
        normalized_suffix = normalize_label(suffix)
        if base.endswith(normalized_suffix):
            stem = base[: -len(normalized_suffix)]
            if len(stem) >= 3:
                terms.add(stem)
            break
    return frozenset(terms)


class KnowledgeIndex:
    """按 (学段, 学科) 分组的节点索引，供标签回填与新题导入共用。

    匹配策略（从准到粗）：

    1. ``match_labels``：来源知识点名 / 章节名，与节点名做「归一后相等或包含」
       匹配（长名优先）；
    2. ``match_text``：题干+选项里出现的节点名（只接受 ≥4 字的节点名，避免
       「力」「电」这种单字误命中）；
    3. ``textbook_root``：按年级+学期找教材根节点（如「七年级下册」），作为
       兜底粗粒度知识点。
    """

    def __init__(self, nodes: Iterable[KnowledgeNodeRef]) -> None:
        self._by_group: dict[tuple[str, str], list[_NormalizedNode]] = {}
        self._roots: dict[tuple[str, str], list[KnowledgeNodeRef]] = {}
        for node in nodes:
            group = (node.stage_tag, node.subject)
            normalized = normalize_label(node.name)
            self._by_group.setdefault(group, []).append(
                _NormalizedNode(
                    normalized=normalized,
                    terms=_node_terms(node.name),
                    node=node,
                )
            )
            if node.parent_id is None:
                self._roots.setdefault(group, []).append(node)

    def groups(self) -> Iterable[tuple[str, str]]:
        return self._by_group.keys()

    def match_labels(
        self,
        labels: Sequence[Any],
        *,
        stage_tag: str,
        subject: str,
        limit: int = 3,
    ) -> list[KnowledgeNodeRef]:
        """按来源知识点名 / 章节名匹配节点（归一后相等或互相包含）。"""

        candidates = self._by_group.get((stage_tag, subject), [])
        if not candidates:
            return []
        matched: dict[str, KnowledgeNodeRef] = {}
        for label in labels:
            normalized = normalize_label(label)
            if len(normalized) < 2:
                continue
            for item in candidates:
                node_norm = item.normalized
                if not node_norm:
                    continue
                if node_norm == normalized:
                    matched[item.node.id] = item.node
                    continue
                shorter = min(len(node_norm), len(normalized))
                if shorter < 3:
                    continue
                if node_norm in normalized or normalized in node_norm:
                    matched[item.node.id] = item.node
            if len(matched) >= limit:
                break
        ordered = sorted(
            matched.values(),
            key=lambda node: len(normalize_label(node.name)),
            reverse=True,
        )
        return ordered[:limit]

    def match_text(
        self,
        text: Any,
        *,
        stage_tag: str,
        subject: str,
        min_chars: int = 4,
        limit: int = 3,
    ) -> list[KnowledgeNodeRef]:
        """题干里直接出现的节点名或其核心术语（全名 ≥``min_chars``，核心 ≥3 字）。"""

        normalized_text = _LABEL_NOISE_RE.sub("", _clean(text)).lower()
        if not normalized_text:
            return []
        candidates = self._by_group.get((stage_tag, subject), [])
        hits: list[tuple[int, KnowledgeNodeRef]] = []
        for item in candidates:
            best = 0
            for term in item.terms:
                threshold = min_chars if term == item.normalized else 3
                if len(term) < threshold:
                    continue
                if term in normalized_text:
                    best = max(best, len(term))
            if best:
                hits.append((best, item.node))
        if not hits:
            return []
        hits.sort(key=lambda pair: pair[0], reverse=True)
        seen: dict[str, KnowledgeNodeRef] = {}
        for _length, node in hits:
            seen.setdefault(node.id, node)
            if len(seen) >= limit:
                break
        return list(seen.values())

    def textbook_root(
        self,
        *,
        stage_tag: str,
        subject: str,
        grade: str,
        semester: str | None,
    ) -> KnowledgeNodeRef | None:
        """按年级（+学期）找教材根节点；找不到返回 None。"""

        if not grade or grade in {"未分年级", "大学"}:
            return None
        roots = [
            node
            for node in self._roots.get((stage_tag, subject), [])
            if "年级" in (node.name or "")
        ]
        if not roots:
            return None

        def _score(node: KnowledgeNodeRef) -> int:
            score = 0
            if grade and grade in node.name:
                score += 2
            if semester and semester in node.name:
                score += 1
            return score

        best = max(roots, key=_score)
        return best if _score(best) >= 2 else None


def split_labels(raw: Any) -> list[str]:
    """``source_ref.knowledge_points`` 的容错解析：str / list 都接受。"""

    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[;；,，、|]", raw)
        return [part.strip() for part in parts if part and part.strip()]
    if isinstance(raw, (list, tuple, set)):
        result: list[str] = []
        for item in raw:
            text = _clean(item)
            if text:
                result.append(text)
        return result
    return []