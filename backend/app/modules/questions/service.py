"""Private implementation of :class:`QuestionBankService` (+ review/import flows).

Boundaries (DOMAIN_MAP §2.1):

* no retrieval work here — ``RetrievalService`` owns search over ``questions``;
* no grading / attempts — ``attempts`` owns ``attempt_events``;
* no LLM calls — contribution pre-processing is a deterministic rules pass
  (``ai_preprocess.source == "rules"``).

Identity always comes from :class:`RequestContext`. Stage isolation is a data
column (``stage_tag``) plus the current space stage taken from the identity
contract (fallback: ``ConfigRegistry`` section ``stage_tag``); there is no
``if stage == 'middle'`` branch anywhere in this module.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Collection, Sequence
from uuid import UUID, uuid4

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.context import ServiceRegistry
from app.kernel.contracts.config import ConfigRegistryProtocol
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import (
    Conflict,
    Forbidden,
    NotFound,
    ServiceNotFound,
    Unauthorized,
    ValidationFailed,
)
from app.modules.questions.contracts import QuestionBankService, QuestionInfo
from app.modules.questions.models import (
    QUESTION_SCOPES,
    Question,
    QuestionContribution,
    QuestionProfile,
    QuestionReviewEvent,
    QuestionVersion,
    UserQuestionSetItem,
)
from app.modules.questions.quality import derive_quality_grade, lower_grade
from app.modules.questions.schemas import ImportItemIn
from app.modules.questions.tagging import build_question_tags
from app.modules.questions.validators import (
    merge_quality_evidence,
    validate_question,
)

logger = logging.getLogger(__name__)

_SCAN_CAP = 1000
_PROFILE_PATCHABLE = (
    "knowledge_links",
    "prereq_codes",
    "difficulty_source",
    "validated_by",
)
_PATCHABLE = (
    "stem",
    "subject",
    "question_type",
    "options",
    "answer",
    "solution_steps",
    "error_taxonomy",
    "knowledge_point_ids",
    "difficulty",
    "stage_tag",
    "status",
    "source_ref",
)
_PUBLISHABLE = (
    "stem",
    "subject",
    "question_type",
    "options",
    "answer",
    "solution_steps",
    "error_taxonomy",
    "knowledge_point_ids",
    "difficulty",
    "stage_tag",
    "source_ref",
)
_ACTIVE_STATUSES = {"draft", "pending", "published", "rejected"}
# 可显式置空的列（PATCH 传 null 表示清空）；其余列 null 视为"未提供"。
_NULLABLE_PATCH_FIELDS = {"options", "difficulty", "source_ref"}
# PATCH /profile 用：区分"字段未提供"与"显式置空"。
_MISSING = object()

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")


def _jsonable(value: Any) -> Any:
    """Recursively convert UUID/datetime into JSONB-safe primitives."""

    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return value


def _uuid_tuple(values: Any) -> tuple[UUID, ...]:
    result: list[UUID] = []
    for value in values or ():
        try:
            result.append(value if isinstance(value, UUID) else UUID(str(value)))
        except (ValueError, TypeError, AttributeError):
            continue
    return tuple(result)


def _identity_contract() -> type[Any] | None:
    """Lazily import the identity contract (parallel module may land later)."""

    try:
        from app.modules.identity.contracts import IdentityService
    except ImportError:  # pragma: no cover - identity module not installed yet
        return None
    return IdentityService


def _knowledge_contract() -> type[Any] | None:
    try:
        from app.modules.knowledge.contracts import KnowledgeGraphService
    except ImportError:  # pragma: no cover - knowledge module not installed yet
        return None
    return KnowledgeGraphService


@dataclass(frozen=True, slots=True)
class QuestionRecord:
    """Full internal projection used by the HTTP layer."""

    question_id: UUID
    version: int
    scope: str
    stage_tag: str
    subject: str
    #: 规范化标签（2026-12-12 起入库即写；老题由回填脚本补齐）。
    grade: str | None
    semester: str | None
    edition: str | None
    domain: str | None
    chapter: str | None
    unit: str | None
    subject_family: str
    ability_level: str
    question_type: str
    stem: str
    options: Any
    answer: dict[str, Any]
    solution_steps: list[dict[str, Any]]
    error_taxonomy: list[Any]
    knowledge_point_ids: tuple[UUID, ...]
    difficulty: float | None
    statistical_difficulty: float | None
    quality_grade: str
    status: str
    source: str
    source_ref: dict[str, Any] | None
    parent_question_id: UUID | None
    space_id: UUID | None
    owner_user_id: UUID | None
    created_by: UUID | None
    created_at: datetime
    updated_at: datetime

    def to_info(self) -> QuestionInfo:
        return QuestionInfo(
            question_id=self.question_id,
            version=self.version,
            stage_tag=self.stage_tag,
            scope=self.scope,
            space_id=self.space_id,
            owner_user_id=self.owner_user_id,
            quality_grade=self.quality_grade,
            question_type=self.question_type,
            difficulty=self.difficulty,
            knowledge_point_ids=tuple(self.knowledge_point_ids),
            stem=self.stem,
            answer=dict(self.answer),
            solution_steps=[dict(step) for step in self.solution_steps],
            status=self.status,
            statistical_difficulty=self.statistical_difficulty,
        )


class SqlQuestionBankService(QuestionBankService):
    """SQLAlchemy implementation; one instance per process (registered in startup)."""

    def __init__(
        self,
        db: Database,
        config: ConfigRegistryProtocol | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._services: ServiceRegistry | None = None

    # ------------------------------------------------------------------ wiring
    def bind(
        self,
        *,
        config: ConfigRegistryProtocol | None = None,
        services: ServiceRegistry | None = None,
    ) -> None:
        """Attach kernel capabilities; called once from ``module.startup``."""

        if config is not None:
            self._config = config
        if services is not None:
            self._services = services

    def _identity(self) -> Any | None:
        contract = _identity_contract()
        if contract is None or self._services is None:
            return None
        try:
            return self._services.get(contract, requester="questions")
        except ServiceNotFound:  # pragma: no cover - startup order guarantees it
            return None

    def _knowledge(self) -> Any | None:
        contract = _knowledge_contract()
        if contract is None or self._services is None:
            return None
        try:
            return self._services.get(contract, requester="questions")
        except ServiceNotFound:  # pragma: no cover - startup order guarantees it
            return None

    # ------------------------------------------------------------------ stage
    async def current_stage(self, ctx: RequestContext) -> str:
        """Resolve the active stage tag for the request's space.

        Identity is authoritative; ``ConfigRegistry`` (section ``stage_tag``) is
        the fallback so the module also works before identity is wired.
        """

        if ctx.space_id is not None:
            identity = self._identity()
            if identity is not None:
                try:
                    space = await identity.get_space(ctx, ctx.space_id)
                except (NotFound, Forbidden, Unauthorized, NotImplementedError):
                    space = None
                if space is not None:
                    tag = getattr(space, "stage_tag", None)
                    if isinstance(tag, str) and tag and tag != "mixed":
                        return tag
            if self._config is not None:
                section = self._config.get(ctx.space_id, "stage_tag", None)
                tag = (
                    section.get("stage_tag")
                    if isinstance(section, dict)
                    else section
                )
                if isinstance(tag, str) and tag and tag != "mixed":
                    return tag
        raise ValidationFailed(
            code="stage_context_required",
            message="当前请求缺少可用的学段上下文（space 的 stage_tag）",
        )

    # ------------------------------------------------------------------ admin
    async def is_admin(self, ctx: RequestContext) -> bool:
        """Platform admin check (identity ``platform_role``; dev-role fallback)."""

        if ctx.user_id is None:
            return False
        identity = self._identity()
        if identity is not None:
            try:
                user = await identity.get_user(ctx, ctx.user_id)
            except NotFound:
                return False
            except NotImplementedError:
                return ctx.role == "admin"
            return getattr(user, "platform_role", "") == "admin"
        return ctx.role == "admin"

    async def can_curate_questions(self, ctx: RequestContext) -> bool:
        """True for a platform admin or a space ``owner`` / ``teacher``.

        identity is authoritative when available; ``ctx.role`` is only the
        fallback used when the identity contract is not installed (the same
        pattern as :meth:`is_admin`). A caller outside every space can only be
        a curator through the platform ``admin`` role.
        """

        if await self.is_admin(ctx):
            return True
        identity = self._identity()
        if identity is not None:
            if ctx.space_id is None or ctx.user_id is None:
                return False
            try:
                membership = await identity.get_membership(
                    ctx, ctx.space_id, ctx.user_id
                )
            except (NotFound, Forbidden, Unauthorized):
                return False
            except NotImplementedError:  # pragma: no cover - identity stub
                membership = None
            if membership is not None:
                return getattr(membership, "role", "") in ("owner", "teacher")
            return False
        return (ctx.role or "").strip().lower() in ("admin", "owner", "teacher")

    async def _ensure_space_member(self, ctx: RequestContext) -> None:
        identity = self._identity()
        if identity is None or ctx.space_id is None:
            return
        try:
            await identity.ensure_member(ctx, ctx.space_id)
        except NotImplementedError:  # pragma: no cover - identity stub
            return

    async def _validate_knowledge_points(
        self,
        ctx: RequestContext,
        node_ids: Sequence[UUID],
    ) -> None:
        knowledge = self._knowledge()
        if knowledge is None or not node_ids:
            return
        for node_id in node_ids:
            try:
                await knowledge.get_node(ctx, node_id)
            except NotFound as exc:
                raise ValidationFailed(
                    code="knowledge_point_not_found",
                    message=f"知识点不存在：{node_id}",
                    details={"knowledge_point_id": str(node_id)},
                ) from exc
            except NotImplementedError:  # pragma: no cover - knowledge stub
                return

    # ------------------------------------------------------- contract methods
    async def get_question(
        self,
        ctx: RequestContext,
        question_id: UUID,
    ) -> QuestionInfo:
        record = await self.get_question_record(ctx, question_id)
        return record.to_info()

    async def get_question_record(
        self,
        ctx: RequestContext,
        question_id: UUID,
    ) -> QuestionRecord:
        """Same visibility rule as :meth:`get_question`, full internal record."""

        return await self._resolve_visible(ctx, question_id, for_attempt=False)

    async def get_question_for_attempt(
        self,
        ctx: RequestContext,
        question_id: UUID,
    ) -> QuestionInfo:
        record = await self._resolve_visible(ctx, question_id, for_attempt=True)
        return record.to_info()

    async def list_candidates(
        self,
        ctx: RequestContext,
        *,
        stage_tag: str,
        knowledge_point_ids: tuple[UUID, ...] = (),
        limit: int = 200,
    ) -> list[QuestionInfo]:
        bounded = max(1, min(int(limit), 500))
        clause = self._visible_clause(ctx, stage_tag)
        async with self._db.session() as session:
            stmt = (
                select(Question)
                .where(clause)
                .order_by(
                    Question.quality_grade.asc(),
                    Question.created_at.desc(),
                    Question.id,
                )
                .limit(min(_SCAN_CAP, bounded * 5))
            )
            rows = (await session.execute(stmt)).scalars().all()
        wanted = {str(node_id) for node_id in knowledge_point_ids}
        if wanted:
            rows = [
                row
                for row in rows
                if wanted & {str(item) for item in (row.knowledge_point_ids or [])}
            ]
        return [self._record(row).to_info() for row in rows[:bounded]]

    # ----------------------------------------------------------- list / CRUD
    async def list_questions(
        self,
        ctx: RequestContext,
        *,
        scope: str | None = None,
        stage_tag: str | None = None,
        subject: str | None = None,
        subject_family: str | None = None,
        grade: str | None = None,
        ability_level: str | None = None,
        chapter: str | None = None,
        knowledge_point_id: UUID | None = None,
        quality_grade: str | None = None,
        status: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[QuestionRecord], int]:
        """One page of visible questions plus the exact total matching row count.

        Both ``total`` and the page come from SQL (``COUNT(*)`` + ``OFFSET/LIMIT``
        over the same predicate). The previous implementation fetched at most
        ``_SCAN_CAP`` rows, so ``total`` was truncated and every ``offset >= cap``
        came back empty; pagination therefore lives in the database now.
        """

        bounded = max(1, min(int(limit), 200))
        skipped = max(0, int(offset))
        stage = await self.current_stage(ctx)
        clauses: list[Any] = [self._visible_clause(ctx, stage)]
        if scope:
            clauses.append(Question.scope == scope)
        if stage_tag:
            # Public rows are already pinned to the current space stage by the
            # visibility clause; this only narrows space/personal rows.
            clauses.append(Question.stage_tag == stage_tag)
        if subject:
            clauses.append(Question.subject == subject)
        if subject_family:
            clauses.append(Question.subject_family == subject_family)
        if grade:
            clauses.append(Question.grade == grade)
        if ability_level:
            clauses.append(Question.ability_level == ability_level)
        if chapter:
            clauses.append(Question.chapter == chapter)
        if quality_grade:
            clauses.append(Question.quality_grade == quality_grade)
        if status:
            clauses.append(Question.status == status)
        if q:
            clauses.append(Question.stem.ilike(f"%{q}%"))
        if knowledge_point_id is not None:
            # JSON-array membership, pushed into SQL so count/paging stay correct
            # (post-filtering a page cannot fix OFFSET).
            clauses.append(self._knowledge_point_clause(knowledge_point_id))
        async with self._db.session() as session:
            total = int(
                (
                    await session.execute(
                        select(func.count()).select_from(Question).where(*clauses)
                    )
                ).scalar_one()
            )
            stmt = (
                select(Question)
                .where(*clauses)
                # Created_at alone is not unique; id breaks ties deterministically.
                .order_by(Question.created_at.desc(), Question.id)
                .offset(skipped)
                .limit(bounded)
            )
            rows = (await session.execute(stmt)).scalars().all()
        records = [self._record(row) for row in rows]
        if knowledge_point_id is not None:
            # Defense-in-depth: the SQL prefilter casts the JSON array to text, so
            # re-verify exact membership on the returned page.
            wanted = str(knowledge_point_id)
            records = [
                record
                for record in records
                if wanted
                in {str(node_id) for node_id in record.knowledge_point_ids}
            ]
        return records, total

    @staticmethod
    def _knowledge_point_clause(node_id: UUID) -> Any:
        """Portable JSON-array membership predicate (SQLite + PostgreSQL).

        ``knowledge_point_ids`` is a JSON array of canonical UUID strings on both
        dialects. Casting the column to text and matching the quoted UUID keeps
        the filter in SQL; element values are validated UUIDs, so no other value
        can contain the quoted token.
        """

        return cast(Question.knowledge_point_ids, String).like(f'%"{node_id}"%')

    async def create_question(
        self,
        ctx: RequestContext,
        data: dict[str, Any],
    ) -> QuestionRecord:
        async with self._db.session() as session:
            return await self._create_in_session(session, ctx, data)

    async def update_question(
        self,
        ctx: RequestContext,
        question_id: UUID,
        changes: dict[str, Any],
    ) -> QuestionRecord:
        change_note = changes.pop("change_note", None)
        quality_evidence = changes.pop("quality_evidence", None)
        async with self._db.session() as session:
            row = await session.get(Question, question_id)
            if row is None or row.status == "archived":
                raise NotFound(code="question_not_found", message="题目不存在")
            await self._assert_can_edit(ctx, row)
            applied = False
            for field in _PATCHABLE:
                if field not in changes:
                    continue
                value = changes[field]
                if value is None:
                    if field in _NULLABLE_PATCH_FIELDS:
                        setattr(row, field, None)
                        applied = True
                    continue
                setattr(row, field, self._coerce_field(field, value))
                applied = True
            if quality_evidence is not None:
                if not await self.is_admin(ctx):
                    raise Forbidden(
                        code="grade_change_requires_admin",
                        message="只有平台管理员可以补充质量证据并调整质量等级",
                    )
                row.quality_grade = derive_quality_grade(dict(quality_evidence))
                applied = True
            if not applied:
                raise ValidationFailed(
                    code="empty_patch", message="没有可更新的字段"
                )
            # 题目内容/来源一改，派生标签必须同步重算，避免标签与题干对不上。
            for column, value in build_question_tags(
                stage_tag=row.stage_tag,
                subject=row.subject,
                question_type=row.question_type,
                source_ref=row.source_ref,
                stem=row.stem,
            ).as_columns().items():
                setattr(row, column, value)
            row.version += 1
            await session.flush()
            await self._write_version(
                session, row, change_note or "update", created_by=ctx.user_id
            )
            await self._upsert_profile(session, row)
            await session.flush()
            await session.refresh(row)
            return self._record(row)

    async def get_question_profile(
        self,
        ctx: RequestContext,
        question_id: UUID,
    ) -> dict[str, Any]:
        """Read the UQFP row of a visible question (same visibility as the question)."""

        record = await self._resolve_visible(ctx, question_id, for_attempt=False)
        async with self._db.session() as session:
            profile = await self._profile_row(session, record.question_id)
            return self._profile_payload(record.question_id, profile)

    async def update_question_profile(
        self,
        ctx: RequestContext,
        question_id: UUID,
        changes: dict[str, Any],
    ) -> dict[str, Any]:
        """Patch the structured UQFP fields (author or platform admin only)."""

        recognised = {
            key: value
            for key, value in (changes or {}).items()
            if key in _PROFILE_PATCHABLE
        }
        if not recognised:
            raise ValidationFailed(
                code="empty_profile_patch",
                message="没有可更新的 UQFP 字段",
                details={"fields": list(_PROFILE_PATCHABLE)},
            )
        knowledge_links: list[str] | None = None
        if "knowledge_links" in recognised:
            knowledge_links = self._uuid_string_list(
                "knowledge_links", recognised["knowledge_links"]
            )
            # 与题目 knowledge_point_ids 一致：链接的知识点必须真实存在。
            await self._validate_knowledge_points(
                ctx, [UUID(item) for item in knowledge_links]
            )
        prereq_codes: list[str] | None = None
        if "prereq_codes" in recognised:
            prereq_codes = self._string_list(
                "prereq_codes", recognised["prereq_codes"]
            )
        difficulty_source = recognised.get("difficulty_source", _MISSING)
        validated_by = recognised.get("validated_by", _MISSING)
        async with self._db.session() as session:
            row = await session.get(Question, question_id)
            if row is None or row.status == "archived":
                raise NotFound(code="question_not_found", message="题目不存在")
            await self._assert_can_edit(ctx, row)
            profile = await self._profile_row(session, question_id, create=True)
            assert profile is not None  # create=True guarantees a row
            if knowledge_links is not None:
                profile.knowledge_links = knowledge_links
            if prereq_codes is not None:
                profile.prereq_codes = prereq_codes
            if difficulty_source is not _MISSING:
                profile.difficulty_source = self._optional_str(
                    "difficulty_source", difficulty_source, 32
                )
            if validated_by is not _MISSING:
                profile.validated_by = self._optional_str(
                    "validated_by", validated_by, 64
                )
            profile.profile = self._profile_json(row, profile)
            await session.flush()
            await session.refresh(profile)
            return self._profile_payload(question_id, profile)

    async def archive_question(
        self,
        ctx: RequestContext,
        question_id: UUID,
    ) -> QuestionRecord:
        async with self._db.session() as session:
            row = await session.get(Question, question_id)
            if row is None or row.status == "archived":
                raise NotFound(code="question_not_found", message="题目不存在")
            await self._assert_can_edit(ctx, row)
            row.status = "archived"
            await session.flush()
            await session.refresh(row)
            return self._record(row)

    async def publish_question(
        self,
        ctx: RequestContext,
        question_id: UUID,
        *,
        note: str | None = None,
    ) -> QuestionRecord:
        """审核发布：仅平台管理员、仅公共题、仅 pending → published。

        导入的公共题是候选（pending），本方法是唯一的发布入口：version+1
        并写版本审计（change_note 记录审核备注），审核信息同时写入
        source_ref（review_status / reviewed_by / reviewed_at / review_note），
        不新增迁移。已发布的题幂等返回（不再升版本）；rejected / archived 拒绝。
        """

        if not await self.is_admin(ctx):
            raise Forbidden(
                code="admin_required", message="只有平台管理员可以审核发布公共题"
            )
        reviewer = self._require_user(ctx)
        async with self._db.session() as session:
            row = await session.get(Question, question_id)
            if row is None or row.status == "archived":
                raise NotFound(code="question_not_found", message="题目不存在")
            if row.scope != "public":
                raise ValidationFailed(
                    code="publish_requires_public_scope",
                    message="只有公共题可以走审核发布",
                )
            if row.status == "published":
                return self._record(row)
            if row.status == "rejected":
                raise Conflict(
                    code="question_rejected", message="已拒绝的题目不能被发布"
                )
            if row.status != "pending":
                raise Conflict(
                    code="invalid_publish_status",
                    message=f"只有 pending 公共题可以发布，当前状态：{row.status}",
                )
            review_ref = dict(row.source_ref or {})
            review_ref.update(
                {
                    "review_status": "approved",
                    "reviewed_by": str(reviewer),
                    "reviewed_at": datetime.now(UTC).isoformat(),
                    "review_note": note,
                }
            )
            row.source_ref = review_ref
            row.status = "published"
            row.version += 1
            change_note = "publish" + (f": {note}" if note else "")
            await session.flush()
            await self._write_version(
                session, row, change_note, created_by=reviewer
            )
            await self._upsert_profile(session, row)
            await session.flush()
            await session.refresh(row)
            return self._record(row)

    # ------------------------------------------------------- contributions
    async def submit_contribution(
        self,
        ctx: RequestContext,
        question_id: UUID,
        *,
        submit_note: str | None = None,
        target_stage_tag: str | None = None,
    ) -> dict[str, Any]:
        user_id = self._require_user(ctx)
        async with self._db.session() as session:
            row = await session.get(Question, question_id)
            if row is None or row.status == "archived":
                raise NotFound(code="question_not_found", message="题目不存在")
            if row.scope != "personal" or row.owner_user_id != user_id:
                raise Forbidden(
                    code="contribution_requires_owned_personal_question",
                    message="只有本人创建的个人题可以提交贡献",
                )
            target = (target_stage_tag or row.stage_tag).strip()
            preprocess = self._preprocess_contribution(row)
            existing = (
                await session.execute(
                    select(QuestionContribution).where(
                        QuestionContribution.contributor_user_id == user_id,
                        QuestionContribution.source_question_id == row.id,
                    )
                )
            ).scalar_one_or_none()
            idempotent = False
            if existing is not None:
                if existing.status == "approved":
                    raise Conflict(
                        code="contribution_already_published",
                        message="该题已经审核通过并发布为公共题",
                        details={
                            "published_question_id": str(
                                existing.published_question_id
                            )
                        },
                    )
                if existing.status == "pending":
                    idempotent = True
                else:
                    # rejected → 允许贡献者修改后重新提交，历史写在 review_events。
                    existing.status = "pending"
                    existing.ai_preprocess = preprocess
                    existing.submit_note = submit_note
                    existing.target_stage_tag = target
                contribution = existing
            else:
                contribution = QuestionContribution(
                    id=uuid4(),
                    contributor_user_id=user_id,
                    source_question_id=row.id,
                    target_stage_tag=target,
                    status="pending",
                    submit_note=submit_note,
                    ai_preprocess=preprocess,
                )
                session.add(contribution)
            await session.flush()
            await session.refresh(contribution)
            payload = self._contribution_payload(contribution)
        payload["idempotent"] = idempotent
        return payload

    async def list_contributions(
        self,
        ctx: RequestContext,
        *,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        if not await self.is_admin(ctx):
            raise Forbidden(
                code="admin_required", message="只有平台管理员可以查看贡献队列"
            )
        bounded = max(1, min(int(limit), 200))
        clauses: list[Any] = []
        if status:
            clauses.append(QuestionContribution.status == status)
        async with self._db.session() as session:
            stmt = (
                select(QuestionContribution)
                .where(*clauses)
                .order_by(
                    QuestionContribution.created_at.desc(),
                    QuestionContribution.id,
                )
                .limit(_SCAN_CAP)
            )
            rows = (await session.execute(stmt)).scalars().all()
        total = len(rows)
        page = rows[offset : offset + bounded]
        return [self._contribution_payload(row, jsonable=False) for row in page], total

    async def review_contribution(
        self,
        ctx: RequestContext,
        contribution_id: UUID,
        *,
        action: str,
        edits: dict[str, Any] | None = None,
        reason: str | None = None,
        independent_evidence: bool = False,
        quality_evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not await self.is_admin(ctx):
            raise Forbidden(
                code="admin_required", message="只有平台管理员可以审核贡献"
            )
        reviewer = self._require_user(ctx)
        async with self._db.session() as session:
            contribution = await session.get(QuestionContribution, contribution_id)
            if contribution is None:
                raise NotFound(
                    code="contribution_not_found", message="贡献记录不存在"
                )
            source = await session.get(Question, contribution.source_question_id)
            if source is None:
                raise Conflict(
                    code="source_question_missing",
                    message="贡献对应的原题已不存在",
                )
            if action == "edit":
                return await self._review_edit(
                    session, contribution, edits or {}, reason, reviewer
                )
            if action == "approve":
                return await self._review_approve(
                    session,
                    ctx,
                    contribution,
                    source,
                    edits=edits or {},
                    reason=reason,
                    independent_evidence=independent_evidence,
                    quality_evidence=quality_evidence,
                    reviewer=reviewer,
                )
            if action == "reject":
                return await self._review_reject(
                    session, contribution, reason, reviewer
                )
            raise ValidationFailed(
                code="invalid_review_action",
                message=f"不支持的审核动作：{action}",
            )

    # ------------------------------------------------------------- personal set
    async def add_set_item(
        self,
        ctx: RequestContext,
        *,
        question_id: UUID,
        kind: str,
        note: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        user_id = self._require_user(ctx)
        # 题集引用必须先通过可见性校验；之后它完全归账号，不再带 space。
        await self.get_question(ctx, question_id)
        async with self._db.session() as session:
            existing = (
                await session.execute(
                    select(UserQuestionSetItem).where(
                        UserQuestionSetItem.user_id == user_id,
                        UserQuestionSetItem.question_id == question_id,
                        UserQuestionSetItem.kind == kind,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                if note is not None:
                    existing.note = note
                    await session.flush()
                    await session.refresh(existing)
                return self._set_item_payload(existing), False
            item = UserQuestionSetItem(
                id=uuid4(),
                user_id=user_id,
                question_id=question_id,
                kind=kind,
                note=note,
            )
            session.add(item)
            await session.flush()
            await session.refresh(item)
            return self._set_item_payload(item), True

    async def list_set_items(
        self,
        ctx: RequestContext,
        *,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        user_id = self._require_user(ctx)
        clauses: list[Any] = [UserQuestionSetItem.user_id == user_id]
        if kind:
            clauses.append(UserQuestionSetItem.kind == kind)
        async with self._db.session() as session:
            stmt = (
                select(UserQuestionSetItem)
                .where(*clauses)
                .order_by(
                    UserQuestionSetItem.created_at.desc(),
                    UserQuestionSetItem.id,
                )
            )
            rows = (await session.execute(stmt)).scalars().all()
        return [self._set_item_payload(row) for row in rows]

    async def remove_set_item(
        self,
        ctx: RequestContext,
        item_id: UUID,
    ) -> dict[str, Any]:
        user_id = self._require_user(ctx)
        async with self._db.session() as session:
            item = await session.get(UserQuestionSetItem, item_id)
            if item is None or item.user_id != user_id:
                raise NotFound(
                    code="set_item_not_found", message="个人题集条目不存在"
                )
            await session.delete(item)
            payload = {"item_id": item_id, "deleted": True}
        return payload

    # ----------------------------------------------------------------- import
    async def import_questions(
        self,
        ctx: RequestContext,
        raw_items: Sequence[dict[str, Any]],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        user_id = self._require_user(ctx)
        results: list[dict[str, Any]] = []
        created = duplicates = failed = 0
        async with self._db.session() as session:
            # 只把本批可能命中的 dedupe_key 交给 SQL 过滤：全量 19 万题、
            # 3000+ 批时按“用户全部 + 全部公共”扫描会退化成 O(n²)。
            candidate_keys: set[str] = set()
            for index, raw in enumerate(raw_items):
                raw_key = (
                    raw.get("idempotency_key")
                    if isinstance(raw, dict)
                    else None
                )
                key = (
                    raw_key
                    if isinstance(raw_key, str) and raw_key
                    else (
                        f"{idempotency_key}:{index}"
                        if idempotency_key
                        else None
                    )
                )
                if key:
                    candidate_keys.add(key)
            owner_keys, public_keys = await self._existing_import_keys(
                session, user_id, candidate_keys
            )
            for index, raw in enumerate(raw_items):
                try:
                    item = ImportItemIn.model_validate(raw)
                    dedupe_key = item.idempotency_key or (
                        f"{idempotency_key}:{index}" if idempotency_key else None
                    )
                    # 公共题全局去重（跨管理员）；个人/空间题按 created_by 隔离。
                    seen = public_keys if item.scope == "public" else owner_keys
                    if dedupe_key and dedupe_key in seen:
                        duplicates += 1
                        results.append(
                            {
                                "index": index,
                                "status": "duplicate",
                                "question_id": seen[dedupe_key],
                                "error": None,
                            }
                        )
                        continue
                    payload = item.model_dump(exclude={"idempotency_key"})
                    # P1-10：导入时按题型自动跑验证器；规则通过可升 B，未通过封 C
                    # （验证器证据覆盖调用方自报的 rule_validated，并写 grade_cap）。
                    validation = validate_question(payload)
                    payload["quality_evidence"] = merge_quality_evidence(
                        payload.get("quality_evidence"), validation
                    )
                    async with session.begin_nested():
                        record = await self._create_in_session(
                            session,
                            ctx,
                            payload,
                            default_source="import",
                            import_key=dedupe_key,
                            validation=validation.to_dict(),
                        )
                    created += 1
                    if dedupe_key:
                        seen[dedupe_key] = record.question_id
                    results.append(
                        {
                            "index": index,
                            "status": "created",
                            "question_id": record.question_id,
                            "error": None,
                        }
                    )
                except Exception as exc:  # noqa: BLE001 - per-item isolation
                    failed += 1
                    results.append(
                        {
                            "index": index,
                            "status": "failed",
                            "question_id": None,
                            "error": getattr(exc, "message", None) or str(exc),
                        }
                    )
        return {
            "created": created,
            "duplicate": duplicates,
            "failed": failed,
            "items": results,
        }

    # ------------------------------------------------------------- internals
    def _require_user(self, ctx: RequestContext) -> UUID:
        if ctx.user_id is None:
            raise Unauthorized(
                code="user_required", message="该操作需要登录用户上下文"
            )
        return ctx.user_id

    async def _resolve_visible(
        self,
        ctx: RequestContext,
        question_id: UUID,
        *,
        for_attempt: bool,
    ) -> QuestionRecord:
        async with self._db.session() as session:
            row = await session.get(Question, question_id)
        if row is None or row.status == "archived":
            raise NotFound(code="question_not_found", message="题目不存在")
        stage = await self.current_stage(ctx)
        visible, reason = self._visibility(row, ctx, stage)
        if visible:
            return self._record(row)
        details = {"question_id": str(question_id), "reason": reason}
        if for_attempt or reason == "foreign_space":
            raise Forbidden(
                code="question_out_of_scope",
                message="题目不在当前作答作用域内",
                details=details,
            )
        raise NotFound(code="question_not_found", message="题目不存在")

    def _visibility(
        self,
        row: Question,
        ctx: RequestContext,
        stage: str,
    ) -> tuple[bool, str]:
        if row.scope == "public":
            if row.status != "published":
                return False, "not_published"
            if row.stage_tag != stage:
                return False, "stage_mismatch"
            return True, "public"
        if row.scope == "space":
            if ctx.space_id is None or row.space_id != ctx.space_id:
                return False, "foreign_space"
            if row.stage_tag != stage:
                return False, "stage_mismatch"
            return True, "space"
        if row.scope == "personal":
            if ctx.user_id is None or row.owner_user_id != ctx.user_id:
                return False, "not_owner"
            return True, "personal"
        return False, "unknown_scope"

    def _visible_clause(self, ctx: RequestContext, stage: str) -> Any:
        clauses: list[Any] = [
            and_(
                Question.scope == "public",
                Question.stage_tag == stage,
                Question.status == "published",
            )
        ]
        if ctx.space_id is not None:
            clauses.append(
                and_(
                    Question.scope == "space",
                    Question.space_id == ctx.space_id,
                    Question.stage_tag == stage,
                )
            )
        if ctx.user_id is not None:
            clauses.append(
                and_(
                    Question.scope == "personal",
                    Question.owner_user_id == ctx.user_id,
                )
            )
        return and_(Question.status != "archived", or_(*clauses))

    # ------------------------------------------------- public visibility hooks
    # The similarity / variant service lives in ``variants.py`` but must reuse
    # exactly one visibility implementation; these three thin wrappers keep that
    # rule here instead of duplicating SQL in a second module.
    async def visible_clause(self, ctx: RequestContext) -> Any:
        """SQL visibility predicate for the caller's current stage/space/user."""

        return self._visible_clause(ctx, await self.current_stage(ctx))

    def is_visible(
        self,
        row: Question,
        ctx: RequestContext,
        stage: str,
    ) -> tuple[bool, str]:
        """Row-level counterpart of :meth:`visible_clause` (with a reason)."""

        return self._visibility(row, ctx, stage)

    def to_record(self, row: Question) -> QuestionRecord:
        """Public projection helper for callers that already hold an ORM row."""

        return self._record(row)

    async def _assert_can_edit(self, ctx: RequestContext, row: Question) -> None:
        user_id = self._require_user(ctx)
        if row.scope == "public":
            if not await self.is_admin(ctx):
                raise Forbidden(
                    code="not_question_author",
                    message="公共题只能由平台管理员维护",
                )
            return
        if row.created_by == user_id:
            return
        if row.scope == "personal" and row.owner_user_id == user_id:
            return
        if await self.is_admin(ctx):
            return
        raise Forbidden(
            code="not_question_author", message="只有作者或平台管理员可以修改该题"
        )

    def _coerce_field(self, field: str, value: Any) -> Any:
        if field == "knowledge_point_ids":
            try:
                return [str(UUID(str(item))) for item in value]
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValidationFailed(
                    code="invalid_knowledge_point_id",
                    message="knowledge_point_ids 必须是 UUID 列表",
                ) from exc
        if field == "difficulty":
            try:
                number = float(value)
            except (TypeError, ValueError) as exc:
                raise ValidationFailed(
                    code="invalid_difficulty", message="difficulty 必须是 0..1 的数字"
                ) from exc
            if not 0.0 <= number <= 1.0:
                raise ValidationFailed(
                    code="invalid_difficulty", message="difficulty 必须在 0..1 之间"
                )
            return number
        if field == "status" and value not in _ACTIVE_STATUSES:
            raise ValidationFailed(
                code="invalid_status", message=f"不支持的状态：{value}"
            )
        if field in ("answer",) and not isinstance(value, dict):
            raise ValidationFailed(
                code="invalid_answer", message="answer 必须是 JSON object"
            )
        if field == "options" and not isinstance(value, (list, dict)):
            raise ValidationFailed(
                code="invalid_options", message="options 必须是数组或 JSON object"
            )
        if field in ("solution_steps", "error_taxonomy") and not isinstance(
            value, list
        ):
            raise ValidationFailed(
                code="invalid_list_field", message=f"{field} 必须是数组"
            )
        if field == "source_ref" and not isinstance(value, dict):
            raise ValidationFailed(
                code="invalid_source_ref", message="source_ref 必须是 JSON object"
            )
        return value

    @staticmethod
    def _uuid_string_list(field: str, values: Any) -> list[str]:
        if not isinstance(values, (list, tuple)):
            raise ValidationFailed(
                code=f"invalid_{field}",
                message=f"{field} 必须是 UUID 字符串数组",
            )
        result: list[str] = []
        for item in values:
            try:
                result.append(str(UUID(str(item))))
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValidationFailed(
                    code=f"invalid_{field}",
                    message=f"{field} 含非法 UUID：{item!r}",
                ) from exc
        return list(dict.fromkeys(result))

    @staticmethod
    def _string_list(field: str, values: Any) -> list[str]:
        if not isinstance(values, (list, tuple)):
            raise ValidationFailed(
                code=f"invalid_{field}", message=f"{field} 必须是字符串数组"
            )
        result: list[str] = []
        for item in values:
            if not isinstance(item, str) or not item.strip():
                raise ValidationFailed(
                    code=f"invalid_{field}",
                    message=f"{field} 只能包含非空字符串",
                )
            result.append(item.strip())
        return list(dict.fromkeys(result))

    @staticmethod
    def _optional_str(field: str, value: Any, max_length: int) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValidationFailed(
                code=f"invalid_{field}", message=f"{field} 必须是字符串"
            )
        text = value.strip()
        if not text:
            return None
        if len(text) > max_length:
            raise ValidationFailed(
                code=f"invalid_{field}",
                message=f"{field} 长度不能超过 {max_length}",
            )
        return text

    async def _creation_evidence(
        self,
        ctx: RequestContext,
        raw: Any,
    ) -> dict[str, Any]:
        """Only a platform admin may pin grade-A evidence at creation time.

        ``quality_evidence`` is client supplied.  ``rule_validated`` /
        ``solver_verified`` / ``authority_ref`` can at most lift a row to B;
        the A-only markers (``independent_evidence`` / ``admin_verified``) are
        dropped for non-admins so a user cannot self-award A.  Admin edits and
        contribution review already enforce the same rule.
        """

        evidence = dict(raw or {})
        if not (
            evidence.get("independent_evidence") or evidence.get("admin_verified")
        ):
            return evidence
        if await self.is_admin(ctx):
            return evidence
        evidence.pop("independent_evidence", None)
        evidence.pop("admin_verified", None)
        logger.info("非管理员创建题目时忽略了 A 级证据标记: user_id=%s", ctx.user_id)
        return evidence

    async def _create_in_session(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        data: dict[str, Any],
        *,
        default_source: str | None = None,
        import_key: str | None = None,
        validation: dict[str, Any] | None = None,
    ) -> QuestionRecord:
        user_id = self._require_user(ctx)
        scope = str(data.get("scope") or "personal")
        if scope not in QUESTION_SCOPES:
            raise ValidationFailed(
                code="invalid_scope", message=f"不支持的题目归属：{scope}"
            )
        question_type = str(data.get("question_type") or "").strip()
        if not question_type:
            raise ValidationFailed(
                code="question_type_required", message="question_type 不能为空"
            )
        stem = str(data.get("stem") or "").strip()
        if not stem:
            raise ValidationFailed(code="stem_required", message="题干不能为空")
        stage = str(data.get("stage_tag") or "").strip() or await self.current_stage(
            ctx
        )
        source_ref = dict(data.get("source_ref") or {})
        if import_key:
            source_ref["import_key"] = import_key
        if validation is not None:
            # 验证结论随题目持久化（QuestionOut.source_ref 可见），供审核追溯。
            source_ref["quality_evidence"] = validation
        if scope == "public":
            if not await self.is_admin(ctx):
                raise Forbidden(
                    code="admin_required", message="公共题只能由平台管理员创建"
                )
            space_id: UUID | None = None
            owner_user_id: UUID | None = None
            # 边界：导入 = 候选，发布需审核。经 import_questions 进入的公共题
            # 一律落 pending，即使调用方传 published 也不得直接发布；必须由
            # 平台管理员走 POST /questions/{id}/publish 审核后才能被取题/作答。
            # 直接 POST /questions（default_source=None）保持原有 published。
            status = "pending" if default_source == "import" else "published"
        elif scope == "space":
            if ctx.space_id is None:
                raise ValidationFailed(
                    code="space_context_required", message="space 题需要 space 上下文"
                )
            await self._ensure_space_member(ctx)
            space_id = ctx.space_id
            owner_user_id = None
            status = str(data.get("status") or "draft")
        else:
            space_id = None
            owner_user_id = user_id
            status = str(data.get("status") or "draft")
        if status not in _ACTIVE_STATUSES:
            raise ValidationFailed(
                code="invalid_status", message=f"不支持的状态：{status}"
            )
        knowledge_ids = [
            str(UUID(str(item)))
            for item in (data.get("knowledge_point_ids") or [])
        ]
        await self._validate_knowledge_points(
            ctx, [UUID(item) for item in knowledge_ids]
        )
        source = default_source or str(data.get("source") or "manual")
        subject = str(data.get("subject") or "general")
        grade = derive_quality_grade(
            await self._creation_evidence(ctx, data.get("quality_evidence"))
        )
        # 标签规范（2026-12-12）：入库即打年级/学期/版本/领域/章节/单元/学科大类/
        # 能力层级，规则与存量回填脚本 scripts/backfill_question_tags.py 共用。
        # 后续扩容导入（题库/教材/试卷）必须走这里，不允许绕过标签落库。
        tag_columns = build_question_tags(
            stage_tag=stage,
            subject=subject,
            question_type=question_type,
            source_ref=source_ref,
            stem=stem,
        ).as_columns()
        row = Question(
            id=uuid4(),
            scope=scope,
            space_id=space_id,
            owner_user_id=owner_user_id,
            stage_tag=stage,
            subject=subject,
            question_type=question_type,
            stem=stem,
            options=data.get("options"),
            answer=dict(data.get("answer") or {}),
            solution_steps=list(data.get("solution_steps") or []),
            error_taxonomy=list(data.get("error_taxonomy") or []),
            knowledge_point_ids=knowledge_ids,
            **tag_columns,
            difficulty=(
                float(data["difficulty"])
                if data.get("difficulty") is not None
                else None
            ),
            quality_grade=grade,
            status=status,
            version=1,
            source=source,
            source_ref=source_ref or None,
            parent_question_id=None,
            created_by=user_id,
        )
        session.add(row)
        await session.flush()
        await self._write_version(session, row, "create", created_by=user_id)
        await self._upsert_profile(session, row, validation=validation)
        await session.flush()
        await session.refresh(row)
        return self._record(row)

    def _record(self, row: Question) -> QuestionRecord:
        return QuestionRecord(
            question_id=row.id,
            version=row.version,
            scope=row.scope,
            stage_tag=row.stage_tag,
            subject=row.subject,
            grade=row.grade,
            semester=row.semester,
            edition=row.edition,
            domain=row.domain,
            chapter=row.chapter,
            unit=row.unit,
            subject_family=row.subject_family or "general",
            ability_level=row.ability_level or "理解",
            question_type=row.question_type,
            stem=row.stem,
            options=row.options,
            answer=dict(row.answer or {}),
            solution_steps=[dict(step) for step in (row.solution_steps or [])],
            error_taxonomy=list(row.error_taxonomy or []),
            knowledge_point_ids=_uuid_tuple(row.knowledge_point_ids),
            difficulty=row.difficulty,
            statistical_difficulty=row.statistical_difficulty,
            quality_grade=row.quality_grade,
            status=row.status,
            source=row.source,
            source_ref=dict(row.source_ref) if row.source_ref else None,
            parent_question_id=row.parent_question_id,
            space_id=row.space_id,
            owner_user_id=row.owner_user_id,
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    def _snapshot(self, row: Question) -> dict[str, Any]:
        return _jsonable(
            {
                "question_id": row.id,
                "scope": row.scope,
                "space_id": row.space_id,
                "owner_user_id": row.owner_user_id,
                "stage_tag": row.stage_tag,
                "subject": row.subject,
                "grade": row.grade,
                "semester": row.semester,
                "edition": row.edition,
                "domain": row.domain,
                "chapter": row.chapter,
                "unit": row.unit,
                "subject_family": row.subject_family,
                "ability_level": row.ability_level,
                "question_type": row.question_type,
                "stem": row.stem,
                "options": row.options,
                "answer": row.answer,
                "solution_steps": row.solution_steps,
                "error_taxonomy": row.error_taxonomy,
                "knowledge_point_ids": row.knowledge_point_ids,
                "difficulty": row.difficulty,
                "quality_grade": row.quality_grade,
                "status": row.status,
                "version": row.version,
                "source": row.source,
                "source_ref": row.source_ref,
                "parent_question_id": row.parent_question_id,
                "created_by": row.created_by,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
        )

    async def _write_version(
        self,
        session: AsyncSession,
        row: Question,
        change_note: str,
        *,
        created_by: UUID | None,
    ) -> None:
        session.add(
            QuestionVersion(
                id=uuid4(),
                question_id=row.id,
                version=row.version,
                snapshot=self._snapshot(row),
                change_note=change_note,
                created_by=created_by,
            )
        )

    def _profile_json(
        self,
        row: Question,
        profile: QuestionProfile | None,
        *,
        validation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the six-group UQFP JSON from the row + structured columns."""

        links = list((profile.knowledge_links if profile else None) or [])
        prereq = list((profile.prereq_codes if profile else None) or [])
        difficulty_source = profile.difficulty_source if profile else None
        validated_by = profile.validated_by if profile else None
        if validation is not None and validation.get("validator"):
            validated_by = str(validation["validator"])
        quality: dict[str, Any] = {
            "quality_grade": row.quality_grade,
            "status": row.status,
            "grade_source": "rules",
            "validated_by": validated_by,
        }
        if validation is not None:
            quality["validation"] = validation
        elif profile is not None:
            previous = (profile.profile or {}).get("quality")
            if isinstance(previous, dict) and previous.get("validation"):
                quality["validation"] = previous["validation"]
        return {
            "basic": {
                "source": row.source,
                "stage_tag": row.stage_tag,
                "subject": row.subject,
                "question_type": row.question_type,
                "version": row.version,
                "scope": row.scope,
            },
            "knowledge": {
                "knowledge_point_ids": list(row.knowledge_point_ids or []),
                "knowledge_links": links,
                "prereq_codes": prereq,
            },
            "measurement": {
                "difficulty": row.difficulty,
                "difficulty_source": difficulty_source,
            },
            "quality": quality,
        }

    async def _profile_row(
        self,
        session: AsyncSession,
        question_id: UUID,
        *,
        create: bool = False,
    ) -> QuestionProfile | None:
        row = (
            await session.execute(
                select(QuestionProfile).where(
                    QuestionProfile.question_id == question_id
                )
            )
        ).scalar_one_or_none()
        if row is None and create:
            row = QuestionProfile(
                id=uuid4(),
                question_id=question_id,
                profile={},
                knowledge_links=[],
                prereq_codes=[],
                schema_version=1,
            )
            session.add(row)
            await session.flush()
        return row

    async def _upsert_profile(
        self,
        session: AsyncSession,
        row: Question,
        *,
        validation: dict[str, Any] | None = None,
    ) -> QuestionProfile:
        profile = await self._profile_row(session, row.id, create=True)
        assert profile is not None  # create=True guarantees a row
        if validation is not None and validation.get("validator"):
            profile.validated_by = str(validation["validator"])
        profile.profile = self._profile_json(row, profile, validation=validation)
        await session.flush()
        return profile

    @staticmethod
    def _profile_payload(
        question_id: UUID,
        profile: QuestionProfile | None,
    ) -> dict[str, Any]:
        if profile is None:
            return {
                "question_id": question_id,
                "knowledge_links": [],
                "prereq_codes": [],
                "difficulty_source": None,
                "validated_by": None,
                "profile": {},
                "schema_version": 1,
                "updated_at": None,
            }
        return {
            "question_id": profile.question_id,
            "knowledge_links": list(_uuid_tuple(profile.knowledge_links)),
            "prereq_codes": list(profile.prereq_codes or []),
            "difficulty_source": profile.difficulty_source,
            "validated_by": profile.validated_by,
            "profile": dict(profile.profile or {}),
            "schema_version": profile.schema_version,
            "updated_at": profile.updated_at,
        }

    async def _existing_import_keys(
        self,
        session: AsyncSession,
        user_id: UUID,
        keys: Collection[str],
    ) -> tuple[dict[str, UUID], dict[str, UUID]]:
        """(owner_keys, public_keys)：只查本批候选键。

        公共题跨管理员全局去重，个人/空间题按 created_by 隔离。查询用
        ``key_expr.in_(keys)`` 把扫描范围限定在本批候选键上（空集直接跳过
        查库）；否则每批都要扫“该用户全部 + 全部公共”的 import 题，19 万题、
        3000+ 批时会退化为 O(n²)。仅投影 id / import_key / scope，保留原有
        性能优化（不回拉整份 source_ref JSONB）。
        """

        if not keys:
            return {}, {}
        key_expr = Question.source_ref["import_key"].as_string()
        rows = (
            await session.execute(
                select(Question.id, key_expr, Question.scope).where(
                    Question.source == "import",
                    key_expr.in_(sorted(keys)),
                    or_(
                        Question.created_by == user_id,
                        Question.scope == "public",
                    ),
                )
            )
        ).all()
        owner_keys: dict[str, UUID] = {}
        public_keys: dict[str, UUID] = {}
        for question_id, key, scope in rows:
            if not isinstance(key, str) or not key:
                continue
            if scope == "public":
                public_keys.setdefault(key, question_id)
            else:
                owner_keys.setdefault(key, question_id)
        return owner_keys, public_keys

    def _preprocess_contribution(self, row: Question) -> dict[str, Any]:
        """Deterministic (rules-only) pre-processing; never calls an LLM."""

        raw = " ".join(
            [
                row.stem or "",
                _stringify(row.options),
                _stringify(row.answer),
            ]
        )
        findings: list[str] = []
        if _EMAIL_RE.search(raw):
            findings.append("email")
        if _PHONE_RE.search(raw):
            findings.append("phone")
        if _ID_CARD_RE.search(raw):
            findings.append("id_card")
        checks = {
            "stem_present": bool((row.stem or "").strip()),
            "answer_present": bool(row.answer),
            "options_present": row.options is not None,
            "solution_present": bool(row.solution_steps),
            "pii_scrubbed": not findings,
        }
        source_ref = row.source_ref if isinstance(row.source_ref, dict) else {}
        # 结构完整不等于"答案经独立验证"：rule_validated 只有在真正的确定性
        # 校验器跑过时才为 True，否则用户自评会被误升 B（项目书 3.2）。
        quality_evidence = {
            "rule_validated": False,
            "authority_ref": source_ref.get("authority_ref"),
            "unreviewed_ai": row.source == "ai",
            "structure_ok": checks["stem_present"] and checks["answer_present"],
        }
        return {
            "source": "rules",
            "pii_scrubbed": not findings,
            "pii_findings": findings,
            "checks": checks,
            "quality_evidence": quality_evidence,
            "duplicate_candidates": [],
            "generated_at": datetime.now(UTC).isoformat(),
        }

    def _contribution_payload(
        self,
        row: QuestionContribution,
        *,
        jsonable: bool = True,
    ) -> dict[str, Any]:
        payload = {
            "contribution_id": row.id,
            "source_question_id": row.source_question_id,
            "contributor_user_id": row.contributor_user_id,
            "target_stage_tag": row.target_stage_tag,
            "status": row.status,
            "submit_note": row.submit_note,
            "ai_preprocess": dict(row.ai_preprocess or {}),
            "published_question_id": row.published_question_id,
            "created_at": row.created_at,
        }
        if jsonable:
            return _jsonable(payload)
        return payload

    @staticmethod
    def _set_item_payload(row: UserQuestionSetItem) -> dict[str, Any]:
        return {
            "item_id": row.id,
            "question_id": row.question_id,
            "kind": row.kind,
            "note": row.note,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    def _coerce_publish_edits(self, edits: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for field, value in (edits or {}).items():
            if field not in _PUBLISHABLE:
                continue
            result[field] = self._coerce_field(field, value)
        return result

    # --------------------------------------------------------- review helpers
    async def _review_approve(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        contribution: QuestionContribution,
        source: Question,
        *,
        edits: dict[str, Any],
        reason: str | None,
        independent_evidence: bool,
        quality_evidence: dict[str, Any] | None,
        reviewer: UUID,
    ) -> dict[str, Any]:
        if contribution.status == "approved":
            public = (
                await session.get(Question, contribution.published_question_id)
                if contribution.published_question_id
                else None
            )
            if public is None:
                raise Conflict(
                    code="published_question_missing",
                    message="贡献已标记通过但找不到已发布题目",
                )
            return {
                "contribution": self._contribution_payload(
                    contribution, jsonable=False
                ),
                "question": self._record(public),
                "idempotent": True,
            }
        if contribution.status != "pending":
            raise Conflict(
                code="contribution_already_rejected",
                message="该贡献已被拒绝，不能直接通过审核",
            )
        preprocess = contribution.ai_preprocess or {}
        if not preprocess.get("pii_scrubbed"):
            raise ValidationFailed(
                code="pii_not_scrubbed",
                message="PII 未清理，不能发布到公共题库",
                details={"pii_findings": preprocess.get("pii_findings", [])},
            )
        merged = self._coerce_publish_edits(edits)
        stage = str(
            merged.get("stage_tag")
            or contribution.target_stage_tag
            or source.stage_tag
        ).strip()
        if not stage:
            raise ValidationFailed(
                code="stage_context_required",
                message="发布公共题必须指定学段",
            )
        evidence: dict[str, Any] = {}
        preprocess_evidence = preprocess.get("quality_evidence")
        if isinstance(preprocess_evidence, dict):
            evidence.update(preprocess_evidence)
        if quality_evidence:
            evidence.update(quality_evidence)
        evidence["independent_evidence"] = bool(independent_evidence)
        grade = derive_quality_grade(evidence)
        requested_grade = edits.get("quality_grade")
        if isinstance(requested_grade, str) and requested_grade:
            grade = lower_grade(grade, requested_grade)

        def pick(field: str, default: Any) -> Any:
            return merged[field] if field in merged else default

        public = Question(
            id=uuid4(),
            scope="public",
            space_id=None,
            owner_user_id=None,
            stage_tag=stage,
            subject=str(pick("subject", source.subject)),
            question_type=str(pick("question_type", source.question_type)),
            stem=str(pick("stem", source.stem)),
            options=pick("options", source.options),
            answer=dict(pick("answer", source.answer) or {}),
            solution_steps=list(pick("solution_steps", source.solution_steps) or []),
            error_taxonomy=list(
                pick("error_taxonomy", source.error_taxonomy) or []
            ),
            knowledge_point_ids=list(
                pick("knowledge_point_ids", source.knowledge_point_ids) or []
            ),
            difficulty=pick("difficulty", source.difficulty),
            quality_grade=grade,
            status="published",
            version=1,
            source="contribution",
            source_ref=_jsonable(
                {
                    "contribution_id": contribution.id,
                    "source_question_id": source.id,
                    "reviewed_by": reviewer,
                    "quality_evidence": evidence,
                }
            ),
            parent_question_id=source.id,
            created_by=reviewer,
        )
        session.add(public)
        await session.flush()
        await self._write_version(session, public, "publish", created_by=reviewer)
        await self._upsert_profile(session, public)
        contribution.status = "approved"
        contribution.published_question_id = public.id
        session.add(
            QuestionReviewEvent(
                id=uuid4(),
                contribution_id=contribution.id,
                reviewer_user_id=reviewer,
                action="approve",
                before=_jsonable(
                    {
                        "contribution_status": "pending",
                        "source": self._snapshot(source),
                    }
                ),
                after=_jsonable(
                    {
                        "contribution_status": "approved",
                        "published_question_id": public.id,
                        "published": self._snapshot(public),
                    }
                ),
                reason=reason,
            )
        )
        await session.flush()
        await session.refresh(contribution)
        await session.refresh(public)
        return {
            "contribution": self._contribution_payload(
                contribution, jsonable=False
            ),
            "question": self._record(public),
            "idempotent": False,
        }

    async def _review_reject(
        self,
        session: AsyncSession,
        contribution: QuestionContribution,
        reason: str | None,
        reviewer: UUID,
    ) -> dict[str, Any]:
        if contribution.status == "rejected":
            return {
                "contribution": self._contribution_payload(
                    contribution, jsonable=False
                ),
                "question": None,
                "idempotent": True,
            }
        if contribution.status == "approved":
            raise Conflict(
                code="contribution_already_approved",
                message="该贡献已通过审核并发布，不能拒绝",
            )
        before_status = contribution.status
        contribution.status = "rejected"
        session.add(
            QuestionReviewEvent(
                id=uuid4(),
                contribution_id=contribution.id,
                reviewer_user_id=reviewer,
                action="reject",
                before=_jsonable({"contribution_status": before_status}),
                after=_jsonable({"contribution_status": "rejected"}),
                reason=reason,
            )
        )
        await session.flush()
        await session.refresh(contribution)
        return {
            "contribution": self._contribution_payload(
                contribution, jsonable=False
            ),
            "question": None,
            "idempotent": False,
        }

    async def _review_edit(
        self,
        session: AsyncSession,
        contribution: QuestionContribution,
        edits: dict[str, Any],
        reason: str | None,
        reviewer: UUID,
    ) -> dict[str, Any]:
        if contribution.status == "approved":
            raise Conflict(
                code="contribution_already_approved",
                message="已发布的贡献不能再编辑待审核内容",
            )
        before = _jsonable(dict(contribution.ai_preprocess or {}))
        preprocess = dict(contribution.ai_preprocess or {})
        admin_edits = dict(preprocess.get("admin_edits") or {})
        admin_edits.update(_jsonable(dict(edits)))
        preprocess["admin_edits"] = admin_edits
        contribution.ai_preprocess = preprocess
        session.add(
            QuestionReviewEvent(
                id=uuid4(),
                contribution_id=contribution.id,
                reviewer_user_id=reviewer,
                action="edit",
                before=before,
                after=_jsonable(preprocess),
                reason=reason,
            )
        )
        await session.flush()
        await session.refresh(contribution)
        return {
            "contribution": self._contribution_payload(
                contribution, jsonable=False
            ),
            "question": None,
            "idempotent": False,
        }


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(f"{key} {_stringify(item)}" for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return " ".join(_stringify(item) for item in value)
    return str(value)


__all__ = ["QuestionRecord", "SqlQuestionBankService"]