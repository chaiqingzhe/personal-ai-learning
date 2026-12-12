"""Tables of the ``questions`` module (project book 8.3 / DOMAIN_MAP §2.3).

One content table (``questions``) carries the three resource classes with
``scope`` + nullable ``space_id`` + nullable ``owner_user_id``:

* ``public``   —— 学段公共题库：``space_id IS NULL``，只有 admin 审核发布可写；
* ``space``    —— space 题库：``space_id NOT NULL``，本 space 成员可见；
* ``personal`` —— 个人私有题：``owner_user_id NOT NULL``，仅所有者可见。

用户学习记录（错题/收藏/笔记）永远归账号：``user_question_set_items`` 没有
``space_id`` 列，切换 space 不复制、不删除。

题目之间的关系单独建表：``question_variants`` 保存有向的「源题 → 变式题」链接
（P2-3 / C-11），相似题不落表（``variants.py`` 按知识点 + 难度 + 题型实时排序）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.kernel.db.base import Base, SchemaVersionMixin
from app.kernel.db.types import JSONB

QUESTION_SCOPES = ("public", "space", "personal")
QUESTION_GRADES = ("A", "B", "C")
QUESTION_STATUSES = ("draft", "pending", "published", "rejected", "archived")
QUESTION_TYPES = ("choice", "fill", "simple_calc", "proof", "essay", "complex_calc")
QUESTION_SOURCES = ("manual", "import", "ai", "contribution")
SET_KINDS = ("wrong", "favorite", "note")
CONTRIBUTION_STATUSES = ("pending", "approved", "rejected")
#: 变式关系类型（P2-3 / C-11）：同概念、换数字、迁移情境。
VARIANT_TYPES = ("same_concept", "new_numbers", "transfer")

#: 题目图片资源的种类（``question_assets``）：位图、表格截图、公式图片。
ASSET_KINDS = ("image", "table", "latex")
#: 绑定状态：已绑定（文件已落盘）／缺图（需配图）／待人工复核。
ASSET_STATUSES = ("bound", "missing", "pending_review")
#: 图片在题目中的角色：整页扫描图 / 题干图 / 选项图 / 解析图 / 需配图标记。
ASSET_ROLES = ("page_image", "stem", "option", "solution", "needs_asset")


def _utcnow() -> datetime:
    """Python-side UTC timestamp (keeps attributes loaded; DB default is a fallback)."""

    return datetime.now(UTC)


class UtcTimestamps:
    """``created_at`` / ``updated_at`` in UTC; Python defaults avoid lazy reloads."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
        onupdate=_utcnow,
    )


class CreatedAtOnly:
    """``created_at`` only (immutable audit rows)."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


class Question(Base, UtcTimestamps, SchemaVersionMixin):
    """Question content; the only content table of this module."""

    __tablename__ = "questions"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    scope: Mapped[str] = mapped_column(String(16), nullable=False, default="personal")
    space_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    owner_user_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    stage_tag: Mapped[str] = mapped_column(String(32), nullable=False)
    subject: Mapped[str] = mapped_column(String(64), nullable=False, default="general")
    question_type: Mapped[str] = mapped_column(String(32), nullable=False)
    stem: Mapped[str] = mapped_column(Text, nullable=False)
    options: Mapped[list[Any] | dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )
    answer: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    solution_steps: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    error_taxonomy: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    knowledge_point_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    # ---------------------------------------------------------------- 规范化标签
    # 由 ``app.modules.questions.tagging`` 在导入/回填时写入（019 迁移）。这些列
    # 让「按年级+学科+知识点+能力配卷」走索引，而不是每次解析 ``source_ref`` JSON。
    #: 规范化年级：一年级…九年级 / 高一…高三 / 大学 / 未分年级。
    grade: Mapped[str | None] = mapped_column(String(24), nullable=True)
    #: 教材学期：上册 / 下册 / 全一册（部分题库没有这个信息）。
    semester: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: 教材版本：人教版 / 部编版 / 外研版…（部分题库没有这个信息）。
    edition: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 课标领域（数与代数 / 图形与几何 / …），大学题按学科大类给。
    domain: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 章名，如「第三章 一元一次方程」。
    chapter: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: 单元名，如英语 Unit 3 / 教材单元。
    unit: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: 学科大类（math / medicine / law …），把细碎科目归并后的大类。
    subject_family: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: Bloom 能力层级：识记 / 理解 / 应用 / 分析 / 评价 / 创造。
    ability_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: 人工/导入的预设难度；与外部标定回写的 ``statistical_difficulty`` 分离。
    difficulty: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: 外部标定（IRT 等）回写的统计难度；契约默认 NULL，人工 ``difficulty`` 不受影响。
    statistical_difficulty: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )
    quality_grade: Mapped[str] = mapped_column(
        String(1), nullable=False, default="C"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="draft"
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="manual"
    )
    source_ref: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    parent_question_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    created_by: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            f"scope IN ({_quoted(QUESTION_SCOPES)})",
            name="scope_values",
        ),
        CheckConstraint(
            f"quality_grade IN ({_quoted(QUESTION_GRADES)})",
            name="quality_grade_values",
        ),
        CheckConstraint(
            f"status IN ({_quoted(QUESTION_STATUSES)})",
            name="status_values",
        ),
        CheckConstraint(
            f"source IN ({_quoted(QUESTION_SOURCES)})",
            name="source_values",
        ),
        # 三条归属约束（DOMAIN_MAP §2.3）：public 无 space；space 必有 space；
        # personal 必有 owner。用蕴含式表达，personal 允许携带来源 space_id。
        CheckConstraint(
            "(scope <> 'public' OR space_id IS NULL) "
            "AND (scope <> 'space' OR space_id IS NOT NULL) "
            "AND (scope <> 'personal' OR owner_user_id IS NOT NULL)",
            name="scope_ownership",
        ),
        UniqueConstraint("id", "stage_tag", name="uq_questions_id_stage_tag"),
        Index("ix_questions_stage_quality", "stage_tag", "quality_grade"),
        Index("ix_questions_scope_space", "scope", "space_id", "stage_tag"),
        Index("ix_questions_owner", "owner_user_id"),
        Index("ix_questions_status", "status"),
        Index("ix_questions_parent", "parent_question_id"),
        # 配卷过滤主路径：先按年级+学科缩表，再按知识点/能力精排（019）。
        Index("ix_questions_grade_subject", "grade", "subject"),
        Index("ix_questions_ability", "ability_level"),
    )


class QuestionVersion(Base, CreatedAtOnly):
    """Immutable snapshot per content change; ``(question_id, version)`` unique."""

    __tablename__ = "question_versions"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    question_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("questions.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    change_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "question_id", "version", name="uq_question_versions_question_version"
        ),
    )


class QuestionVariant(Base, CreatedAtOnly):
    """Directed "变式题" link: ``source`` can be re-tested with ``variant``.

    The pair (source, variant) is unique, so a link is created at most once;
    the variant itself is a normal row in ``questions`` (same visibility rules
    apply — a link never widens what a caller can see). ``variant_type`` is one
    of :data:`VARIANT_TYPES` and is stored as a string so new kinds do not need
    a migration.
    """

    __tablename__ = "question_variants"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    source_question_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("questions.id", ondelete="CASCADE"),
        nullable=False,
    )
    variant_question_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("questions.id", ondelete="CASCADE"),
        nullable=False,
    )
    variant_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="same_concept"
    )
    created_by: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "source_question_id",
            "variant_question_id",
            name="uq_question_variants_source_variant",
        ),
        CheckConstraint(
            f"variant_type IN ({_quoted(VARIANT_TYPES)})",
            name="variant_type_values",
        ),
        Index(
            "ix_question_variants_source_created",
            "source_question_id",
            "created_at",
        ),
        Index("ix_question_variants_variant", "variant_question_id"),
    )


class QuestionAsset(Base, UtcTimestamps):
    """题目 ↔ 图片资源绑定（一行 = 一张图在题目中的一次使用）。

    与 ``questions`` 的关系是「附加资源」，不改变题目内容行：

    * ``asset_kind`` —— 资源种类 :data:`ASSET_KINDS`（当前均为 ``image``）；
    * ``status`` —— :data:`ASSET_STATUSES`：``bound`` 表示文件已落盘可下载，
      ``missing`` 表示来源标注「该题需要配图但当前没有图」，``pending_review``
      预留给人工复核；
    * ``role`` —— :data:`ASSET_ROLES`，``page_image`` 为整页扫描图，
      ``needs_asset`` 为缺图占位标记；
    * ``storage_relpath`` —— 相对 ``backend/data/question_assets/`` 的路径
      （``<sha[:2]>/<sha[:12]><ext>``），``missing`` 行为 NULL；
    * ``source_ref`` —— 溯源 JSON（来源题库 asset/question/document id，或
      缺图原因），只做记录、不参与查询。

    ``sha256`` / ``status`` / ``question_id`` 建索引：按题取图、按哈希去重、
    按状态统计缺图都走索引。
    """

    __tablename__ = "question_assets"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    question_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("questions.id", ondelete="CASCADE"),
        nullable=False,
    )
    asset_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    role: Mapped[str | None] = mapped_column(String(16), nullable=True)
    storage_relpath: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mime: Mapped[str | None] = mapped_column(String(64), nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bbox: Mapped[list[float] | None] = mapped_column(JSONB, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    source_ref: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_question_assets_question", "question_id"),
        Index("ix_question_assets_sha256", "sha256"),
        Index("ix_question_assets_status", "status"),
    )


class QuestionProfile(Base):
    """UQFP profile (profile JSONB + the V1 structured knowledge/quality fields).

    The JSONB ``profile`` keeps the six UQFP groups of project book 3.3. The
    dedicated columns below are the ones other code must query/update without
    parsing JSON:

    * ``knowledge_links`` —— UQFP 知识结构：关联知识点 id 列表（组合关系）；
    * ``prereq_codes`` —— 先修知识（知识点 ``code``，跨版本稳定，不随导入换 id）；
    * ``difficulty_source`` —— 预设难度的来源（manual / imported / statistical …）；
    * ``validated_by`` —— 最近一次确定性验证器或人工审核者标识。
    """

    __tablename__ = "question_profiles_uqfp"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    question_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("questions.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    profile: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    knowledge_links: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    prereq_codes: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    difficulty_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    validated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
        onupdate=_utcnow,
    )


class CalibrationParam(Base, CreatedAtOnly):
    """外部标定结果台账（Wave 1 契约）：模型参数 + 质量指标快照。

    本表只追加、不改既有内容：每条记录对应一次独立标定产出，按
    ``object_type`` / ``object_id`` 定位标定对象（当前为 ``question``，
    预留其它题型/知识点对象），``is_valid`` 表示该次标定结果可用，
    ``is_active`` 表示是否为当前生效版本（历史行保留，便于回滚与审计）。

    与 :attr:`Question.difficulty` 明确区分：后者是人工/导入的预设难度，
    本表及 :attr:`Question.statistical_difficulty` 只承载统计标定结果，
    回写不覆盖人工难度。本表刻意不加外键：``object_id`` 可指向不同
    ``object_type``，且公共题库对象不保证在本模块可写范围内。
    """

    __tablename__ = "calibration_params"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    object_type: Mapped[str] = mapped_column(String(32), nullable=False)
    object_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    model_name: Mapped[str] = mapped_column(String(32), nullable=False)
    model_version: Mapped[str] = mapped_column(String(96), nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    sample_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metrics: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    is_valid: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )

    __table_args__ = (
        Index("ix_calibration_params_object", "object_type", "object_id"),
        Index("ix_calibration_params_model", "model_name", "model_version"),
    )


class UserQuestionSetItem(Base, UtcTimestamps):
    """Account-level personal set item (wrong / favorite / note).

    Intentionally **no** ``space_id``: switching space must not duplicate or
    delete personal records (project book 8.3 / CONTRACTS §14).
    """

    __tablename__ = "user_question_set_items"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    question_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("questions.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_attempt_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "question_id",
            "kind",
            name="uq_user_question_set_items_user_question_kind",
        ),
        CheckConstraint(
            f"kind IN ({_quoted(SET_KINDS)})",
            name="kind_values",
        ),
        Index("ix_user_question_set_items_user_kind", "user_id", "kind"),
    )


class QuestionContribution(Base, CreatedAtOnly):
    """A user's explicit request to publish one personal question publicly."""

    __tablename__ = "question_contributions"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    contributor_user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False
    )
    source_question_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("questions.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_stage_tag: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending"
    )
    submit_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_preprocess: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    published_question_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "contributor_user_id",
            "source_question_id",
            name="uq_question_contributions_contributor_source",
        ),
        CheckConstraint(
            f"status IN ({_quoted(CONTRIBUTION_STATUSES)})",
            name="status_values",
        ),
        Index("ix_question_contributions_status", "status", "created_at"),
    )


class QuestionReviewEvent(Base, CreatedAtOnly):
    """Admin review audit trail; every admin edit/approve/reject writes one row."""

    __tablename__ = "question_review_events"

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    contribution_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("question_contributions.id", ondelete="CASCADE"),
        nullable=False,
    )
    reviewer_user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False
    )
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "action IN ('approve', 'reject', 'edit')",
            name="action_values",
        ),
        Index("ix_question_review_events_contribution", "contribution_id"),
    )


__all__ = [
    "ASSET_KINDS",
    "ASSET_ROLES",
    "ASSET_STATUSES",
    "CONTRIBUTION_STATUSES",
    "QUESTION_GRADES",
    "QUESTION_SCOPES",
    "QUESTION_SOURCES",
    "QUESTION_STATUSES",
    "QUESTION_TYPES",
    "CalibrationParam",
    "Question",
    "QuestionAsset",
    "QuestionContribution",
    "QuestionProfile",
    "QuestionReviewEvent",
    "QuestionVariant",
    "QuestionVersion",
    "SET_KINDS",
    "UserQuestionSetItem",
    "VARIANT_TYPES",
]