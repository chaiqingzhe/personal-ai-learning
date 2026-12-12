"""Pydantic request/response models for ``/api/v1/questions``."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

QuestionScope = Literal["public", "space", "personal"]
QuestionStatus = Literal["draft", "pending", "published", "rejected"]
SetKind = Literal["wrong", "favorite", "note"]
ReviewAction = Literal["approve", "reject", "edit"]
VariantType = Literal["same_concept", "new_numbers", "transfer"]


class QuestionCreateIn(BaseModel):
    """Create one question. ``public`` scope requires the platform admin."""

    model_config = ConfigDict(extra="forbid")

    scope: QuestionScope = "personal"
    stage_tag: str | None = None
    subject: str = "general"
    question_type: str
    stem: str = Field(min_length=1)
    options: list[Any] | dict[str, Any] | None = None
    answer: dict[str, Any] = Field(default_factory=dict)
    solution_steps: list[dict[str, Any]] = Field(default_factory=list)
    error_taxonomy: list[Any] = Field(default_factory=list)
    knowledge_point_ids: list[UUID] = Field(default_factory=list)
    difficulty: float | None = Field(default=None, ge=0.0, le=1.0)
    status: Literal["draft", "pending"] = "draft"
    source: Literal["manual", "import", "ai"] = "manual"
    source_ref: dict[str, Any] | None = None
    quality_evidence: dict[str, Any] | None = None


class QuestionPatchIn(BaseModel):
    """Partial update; every provided field is copied, ``version`` grows by one."""

    model_config = ConfigDict(extra="forbid")

    stem: str | None = Field(default=None, min_length=1)
    subject: str | None = None
    question_type: str | None = None
    options: list[Any] | dict[str, Any] | None = None
    answer: dict[str, Any] | None = None
    solution_steps: list[dict[str, Any]] | None = None
    error_taxonomy: list[Any] | None = None
    knowledge_point_ids: list[UUID] | None = None
    difficulty: float | None = Field(default=None, ge=0.0, le=1.0)
    stage_tag: str | None = None
    status: QuestionStatus | None = None
    source_ref: dict[str, Any] | None = None
    quality_evidence: dict[str, Any] | None = None
    change_note: str | None = None


class QuestionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: UUID
    scope: str
    stage_tag: str
    subject: str
    #: 规范化标签（2026-12-12 起入库即写；旧题由回填脚本补齐后才有值）。
    grade: str | None = None
    semester: str | None = None
    edition: str | None = None
    domain: str | None = None
    chapter: str | None = None
    unit: str | None = None
    subject_family: str | None = None
    ability_level: str | None = None
    question_type: str
    stem: str
    options: Any = None
    answer: dict[str, Any]
    solution_steps: list[dict[str, Any]]
    error_taxonomy: list[Any]
    knowledge_point_ids: list[UUID]
    difficulty: float | None
    statistical_difficulty: float | None = None
    quality_grade: str
    status: str
    version: int
    source: str
    source_ref: dict[str, Any] | None
    parent_question_id: UUID | None
    space_id: UUID | None
    owner_user_id: UUID | None
    created_by: UUID | None
    created_at: datetime
    updated_at: datetime


class QuestionListOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[QuestionOut]
    total: int
    limit: int
    offset: int


class QuestionDeleteOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: UUID
    status: str
    version: int


class QuestionPublishIn(BaseModel):
    """Admin review payload for publishing an imported public candidate."""

    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=1000)


class QuestionVersionOut(BaseModel):
    """One immutable version row; the full snapshot is reduced to a summary."""

    model_config = ConfigDict(extra="forbid")

    version: int
    change_note: str | None
    created_by: UUID | None
    created_at: datetime
    snapshot_summary: dict[str, Any] | None


class QuestionReviewEventOut(BaseModel):
    """Admin review audit row; before/after payloads are reduced to summaries."""

    model_config = ConfigDict(extra="forbid")

    action: str
    reviewer_user_id: UUID
    reason: str | None
    created_at: datetime
    before_summary: dict[str, Any] | None
    after_summary: dict[str, Any] | None


class ContributionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contribution_id: UUID
    source_question_id: UUID
    contributor_user_id: UUID
    target_stage_tag: str | None
    status: str
    submit_note: str | None
    ai_preprocess: dict[str, Any]
    published_question_id: UUID | None
    created_at: datetime


class ContributionListOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ContributionOut]
    total: int


class ContributionSubmitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    submit_note: str | None = None
    target_stage_tag: str | None = None


class ContributionSubmitOut(ContributionOut):
    idempotent: bool = False


class ReviewIn(BaseModel):
    """Admin review payload. Only ``approve`` publishes a new public question."""

    model_config = ConfigDict(extra="forbid")

    action: ReviewAction
    edits: dict[str, Any] | None = None
    reason: str | None = None
    independent_evidence: bool = False
    quality_evidence: dict[str, Any] | None = None


class ReviewOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contribution: ContributionOut
    question: QuestionOut | None
    idempotent: bool = False


class ImportItemIn(QuestionCreateIn):
    """One import row; ``idempotency_key`` de-duplicates re-posts."""

    idempotency_key: str | None = None


class ImportRequest(BaseModel):
    """Batch envelope. Items are raw dicts so one bad row cannot fail the batch."""

    model_config = ConfigDict(extra="forbid")

    items: list[dict[str, Any]] = Field(min_length=1)
    idempotency_key: str | None = None


class ImportItemResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    status: Literal["created", "duplicate", "failed"]
    question_id: UUID | None = None
    error: str | None = None


class ImportResultOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    created: int
    duplicate: int
    failed: int
    items: list[ImportItemResult]


class SetItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: UUID
    kind: SetKind = "wrong"
    note: str | None = None


class SetItemOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: UUID
    question_id: UUID
    kind: str
    note: str | None
    created_at: datetime
    updated_at: datetime


class SetItemListOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[SetItemOut]
    total: int


class SetItemDeleteOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: UUID
    deleted: bool


# ------------------------------------------------------- validators / UQFP
class QuestionValidateIn(BaseModel):
    """Optional validator override for ``POST /questions/{id}/validate``.

    Without a body the validator is selected from ``question_type`` + answer
    shape (see ``validators.resolve_validator``).
    """

    model_config = ConfigDict(extra="forbid")

    validator: str | None = Field(default=None, min_length=1, max_length=64)


class QuestionValidateOut(BaseModel):
    """Deterministic validation verdict (project book 3.2)."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    validator: str
    details: dict[str, Any]
    evidence_grade_cap: str


class QuestionProfilePatchIn(BaseModel):
    """UQFP structured fields that may be patched without touching content."""

    model_config = ConfigDict(extra="forbid")

    knowledge_links: list[UUID] | None = None
    prereq_codes: list[str] | None = None
    difficulty_source: str | None = Field(default=None, max_length=32)
    validated_by: str | None = Field(default=None, max_length=64)


class QuestionProfileOut(BaseModel):
    """One UQFP row: structured columns + the versioned JSONB profile."""

    model_config = ConfigDict(extra="forbid")

    question_id: UUID
    knowledge_links: list[UUID] = Field(default_factory=list)
    prereq_codes: list[str] = Field(default_factory=list)
    difficulty_source: str | None = None
    validated_by: str | None = None
    profile: dict[str, Any] = Field(default_factory=dict)
    schema_version: int = 1
    updated_at: datetime | None = None


# ------------------------------------------------------------------- variants
class VariantCreateIn(BaseModel):
    """Link an existing question as a variant of the path question."""

    model_config = ConfigDict(extra="forbid")

    variant_question_id: UUID
    variant_type: VariantType = "same_concept"


class VariantLinkOut(BaseModel):
    """One (source, variant) link; never exposes the variant's answer."""

    model_config = ConfigDict(extra="forbid")

    variant_id: UUID
    source_question_id: UUID
    variant_question_id: UUID
    variant_type: str
    created_by: UUID | None
    created_at: datetime
    question_type: str | None = None
    difficulty: float | None = None
    quality_grade: str | None = None
    stem_preview: str | None = None


class VariantListOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[VariantLinkOut]
    total: int


class SimilarQuestionOut(BaseModel):
    """Deterministically ranked similar question (no answer payload)."""

    model_config = ConfigDict(extra="forbid")

    question_id: UUID
    question_type: str
    difficulty: float | None
    difficulty_delta: float | None
    shared_knowledge_point_ids: list[UUID]
    shared_knowledge_point_count: int
    quality_grade: str
    scope: str
    stem_preview: str


class SimilarListOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[SimilarQuestionOut]
    total: int
    source_question_id: UUID
    algorithm: str = "knowledge_overlap+difficulty+tiebreak"


class VariantForRetestOut(BaseModel):
    """E3 retest payload: a usable variant or an explicit ``degraded`` null."""

    model_config = ConfigDict(extra="forbid")

    source_question_id: UUID
    variant_question: QuestionOut | None
    variant_type: str | None
    degraded: bool
    reason: str


# --------------------------------------------------------------- 图片资源绑定
class QuestionAssetOut(BaseModel):
    """一题的一张图片资源；``missing`` 行没有可下载文件，``url`` 为 null。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    asset_kind: str
    role: str | None
    status: str
    url: str | None
    width: int | None
    height: int | None
    page_index: int | None
    sha256: str | None


class QuestionAssetListOut(BaseModel):
    """``GET /api/v1/questions/{question_id}/assets`` 的响应体。"""

    model_config = ConfigDict(extra="forbid")

    items: list[QuestionAssetOut]