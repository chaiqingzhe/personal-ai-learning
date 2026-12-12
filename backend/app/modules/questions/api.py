"""HTTP routes; mounted automatically at ``/api/v1/questions``.

Identity/space always come from :class:`RequestContext` (middleware), never from
request bodies. All routes are relative paths — the registry adds the prefix.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Union
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Forbidden, NotFound, ServiceNotFound
from app.kernel.http.security import space_guard
from app.modules.questions.assets import asset_file_path, asset_file_url, mime_for_path
from app.modules.questions.contracts import QuestionBankService
from app.modules.questions.models import (
    Question,
    QuestionAsset,
    QuestionContribution,
    QuestionReviewEvent,
    QuestionVersion,
)
from app.modules.questions.schemas import (
    ContributionListOut,
    ContributionOut,
    ContributionSubmitIn,
    ContributionSubmitOut,
    ImportItemIn,
    ImportItemResult,
    ImportRequest,
    ImportResultOut,
    QuestionAssetListOut,
    QuestionAssetOut,
    QuestionCreateIn,
    QuestionDeleteOut,
    QuestionListOut,
    QuestionOut,
    QuestionPatchIn,
    QuestionProfileOut,
    QuestionProfilePatchIn,
    QuestionPublishIn,
    QuestionReviewEventOut,
    QuestionValidateIn,
    QuestionValidateOut,
    QuestionVersionOut,
    ReviewIn,
    ReviewOut,
    SetItemDeleteOut,
    SetItemIn,
    SetItemListOut,
    SetItemOut,
    SimilarListOut,
    SimilarQuestionOut,
    VariantCreateIn,
    VariantForRetestOut,
    VariantLinkOut,
    VariantListOut,
)
from app.modules.questions.service import QuestionRecord, SqlQuestionBankService
from app.modules.questions.validators import validate_question
from app.modules.questions.variants import (
    DEFAULT_COOLDOWN_HOURS,
    DEFAULT_DIFFICULTY_TOLERANCE,
    QuestionVariantService,
    SimilarMatch,
    VariantLink,
)
from app.modules.questions.wrongbook import (
    DEFAULT_WINDOW_DAYS,
    MAX_WINDOW_DAYS,
    WrongBookService,
    WrongBookStatsOut,
)

router = APIRouter()


def get_question_service(request: Request) -> SqlQuestionBankService:
    """Resolve the module singleton registered during ``startup``."""

    module_ctx = request.app.state.ctx.with_module("questions")
    service = module_ctx.get_service(QuestionBankService)
    if not isinstance(service, SqlQuestionBankService):
        raise ServiceNotFound(message="questions 服务实现未注册")
    return service


def get_variant_service(
    request: Request,
    service: SqlQuestionBankService = Depends(get_question_service),
) -> QuestionVariantService:
    """Stateless variants/similar service cached on ``app.state``.

    It shares the very same :class:`SqlQuestionBankService` instance as CRUD, so
    visibility/stage rules have exactly one implementation.
    """

    cached = getattr(request.app.state, "question_variants", None)
    if isinstance(cached, QuestionVariantService):
        return cached
    variants = QuestionVariantService(get_database(request), service)
    request.app.state.question_variants = variants
    return variants


def _question_out(record: QuestionRecord, *, view: str = "default") -> QuestionOut:
    """题目投影；``view='student'`` 时剔除标准答案与解析，避免练习页泄题。"""

    payload = asdict(record)
    if view == "student":
        payload["answer"] = {}
        payload["solution_steps"] = []
    return QuestionOut(**payload)


# ------------------------------------------------------------- audit read-only
# 只读审计接口（版本历史 / 审核记录）直接查表：service 契约未暴露这两个读方法，
# 且本任务禁止改 service。会话从 ``app.state.db`` 取，与 knowledge 模块一致。
_SNAPSHOT_SUMMARY_FIELDS = (
    "subject",
    "question_type",
    "status",
    "quality_grade",
    "version",
    "difficulty",
)
_STEM_PREVIEW_CHARS = 80


def get_database(request: Request) -> Database:
    database = getattr(request.app.state, "db", None)
    if not isinstance(database, Database):  # pragma: no cover - startup guarantees it
        raise ServiceNotFound(message="数据库未初始化")
    return database


def get_wrongbook_service(request: Request) -> WrongBookService:
    """Resolve the wrongbook service（startup 注册；未启动时按 db 现场构造）。"""

    module_ctx = request.app.state.ctx.with_module("questions")
    if module_ctx.services.has(WrongBookService):
        return module_ctx.get_service(WrongBookService)
    return WrongBookService(get_database(request))


def _stem_preview(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) <= _STEM_PREVIEW_CHARS:
        return text
    return f"{text[:_STEM_PREVIEW_CHARS]}…"


def _variant_out(link: VariantLink) -> VariantLinkOut:
    record = link.question
    return VariantLinkOut(
        variant_id=link.variant_id,
        source_question_id=link.source_question_id,
        variant_question_id=link.variant_question_id,
        variant_type=link.variant_type,
        created_by=link.created_by,
        created_at=link.created_at,
        question_type=record.question_type,
        difficulty=record.difficulty,
        quality_grade=record.quality_grade,
        stem_preview=_stem_preview(record.stem),
    )


def _similar_out(match: SimilarMatch) -> SimilarQuestionOut:
    return SimilarQuestionOut(
        question_id=match.question_id,
        question_type=match.question_type,
        difficulty=match.difficulty,
        difficulty_delta=match.difficulty_delta,
        shared_knowledge_point_ids=list(match.shared_knowledge_point_ids),
        shared_knowledge_point_count=match.shared_count,
        quality_grade=match.quality_grade,
        scope=match.scope,
        stem_preview=match.stem_preview,
    )


def _snapshot_summary(snapshot: Any) -> dict[str, Any] | None:
    """Whitelist a few safe fields — never return the whole snapshot.

    ``snapshot`` also carries ``answer`` / ``solution_steps``; those are
    deliberately dropped so the audit trail cannot leak graded answers.
    """

    if not isinstance(snapshot, dict):
        return None
    summary: dict[str, Any] = {
        field: snapshot.get(field) for field in _SNAPSHOT_SUMMARY_FIELDS
    }
    summary["stem_preview"] = _stem_preview(snapshot.get("stem"))
    return summary


def _review_payload_summary(payload: Any, *, nested_key: str) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    summary: dict[str, Any] = {
        "contribution_status": payload.get("contribution_status")
    }
    if "published_question_id" in payload:
        published = payload.get("published_question_id")
        summary["published_question_id"] = (
            str(published) if published is not None else None
        )
    question = _snapshot_summary(payload.get(nested_key))
    if question is not None:
        summary["question"] = question
    return summary


def _version_out(row: QuestionVersion) -> QuestionVersionOut:
    return QuestionVersionOut(
        version=row.version,
        change_note=row.change_note,
        created_by=row.created_by,
        created_at=row.created_at,
        snapshot_summary=_snapshot_summary(row.snapshot),
    )


def _review_event_out(row: QuestionReviewEvent) -> QuestionReviewEventOut:
    return QuestionReviewEventOut(
        action=row.action,
        reviewer_user_id=row.reviewer_user_id,
        reason=row.reason,
        created_at=row.created_at,
        before_summary=_review_payload_summary(row.before, nested_key="source"),
        after_summary=_review_payload_summary(row.after, nested_key="published"),
    )


async def _load_active_question(
    session: AsyncSession, question_id: UUID
) -> Question:
    row = await session.get(Question, question_id)
    if row is None or row.status == "archived":
        raise NotFound(code="question_not_found", message="题目不存在")
    return row


def _is_question_author(row: Question, user_id: UUID | None) -> bool:
    if user_id is None:
        return False
    if row.created_by == user_id:
        return True
    return row.scope == "personal" and row.owner_user_id == user_id


async def _require_question_author(
    ctx: RequestContext,
    service: SqlQuestionBankService,
    row: Question,
) -> None:
    """版本历史只对题目作者或平台管理员开放（复用 identity 的 platform_role）。"""

    if await service.is_admin(ctx):
        return
    if _is_question_author(row, ctx.user_id):
        return
    raise Forbidden(
        code="not_question_author",
        message="只有题目作者或平台管理员可以查看该题的版本历史",
    )


# --------------------------------------------------------------------- listing
@router.get("/", response_model=QuestionListOut)
async def list_questions(
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    scope: str | None = Query(default=None),
    stage_tag: str | None = Query(default=None),
    subject: str | None = Query(default=None),
    subject_family: str | None = Query(default=None),
    grade: str | None = Query(default=None),
    ability_level: str | None = Query(default=None),
    chapter: str | None = Query(default=None),
    knowledge_point_id: UUID | None = Query(default=None),
    quality_grade: str | None = Query(default=None),
    status: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    view: str = Query(default="default", pattern="^(default|student)$"),
) -> QuestionListOut:
    """Default view = public(当前学段) + 本 space + 本人 personal；跨 space 不可见。

    ``view=student`` 只返回题干/选项等作答所需字段，``answer`` 与
    ``solution_steps`` 置空，供学生练习页取题。
    """

    records, total = await service.list_questions(
        ctx,
        scope=scope,
        stage_tag=stage_tag,
        subject=subject,
        subject_family=subject_family,
        grade=grade,
        ability_level=ability_level,
        chapter=chapter,
        knowledge_point_id=knowledge_point_id,
        quality_grade=quality_grade,
        status=status,
        q=q,
        limit=limit,
        offset=offset,
    )
    return QuestionListOut(
        items=[_question_out(record, view=view) for record in records],
        total=total,
        limit=limit,
        offset=offset,
    )


# ---------------------------------------------------------------------- import
@router.post("/import", response_model=ImportResultOut)
async def import_questions(
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    body: Union[ImportRequest, list[dict[str, Any]], ImportItemIn] = Body(...),
) -> ImportResultOut:
    """Batch import; one bad row does not abort the rest of the batch."""

    if isinstance(body, ImportRequest):
        raw_items: list[dict[str, Any]] = list(body.items)
        request_key = body.idempotency_key
    elif isinstance(body, ImportItemIn):
        raw_items = [body.model_dump(exclude={"idempotency_key"})]
        request_key = body.idempotency_key
    else:
        raw_items = list(body)
        request_key = None
    result = await service.import_questions(
        ctx, raw_items, idempotency_key=request_key
    )
    return ImportResultOut(
        created=result["created"],
        duplicate=result["duplicate"],
        failed=result["failed"],
        items=[ImportItemResult(**item) for item in result["items"]],
    )


# --------------------------------------------------------------- contributions
@router.get("/contributions", response_model=ContributionListOut)
async def list_contributions(
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> ContributionListOut:
    """Admin-only review list (same data as ``/admin/review-queue``)."""

    rows, total = await service.list_contributions(
        ctx, status=status, limit=limit, offset=offset
    )
    return ContributionListOut(
        items=[ContributionOut(**row) for row in rows],
        total=total,
    )


@router.post(
    "/contributions/{contribution_id}/review",
    response_model=ReviewOut,
)
async def review_contribution(
    contribution_id: UUID,
    payload: ReviewIn,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
) -> ReviewOut:
    """Platform-admin review; ``approve`` copies into a new public question."""

    result = await service.review_contribution(
        ctx,
        contribution_id,
        action=payload.action,
        edits=payload.edits,
        reason=payload.reason,
        independent_evidence=payload.independent_evidence,
        quality_evidence=payload.quality_evidence,
    )
    question = result.get("question")
    return ReviewOut(
        contribution=ContributionOut(**result["contribution"]),
        question=_question_out(question) if isinstance(question, QuestionRecord) else None,
        idempotent=bool(result.get("idempotent")),
    )


@router.get("/admin/review-queue", response_model=ContributionListOut)
async def review_queue(
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> ContributionListOut:
    """Admin queue = contributions with ``status='pending'``."""

    rows, total = await service.list_contributions(
        ctx, status="pending", limit=limit, offset=offset
    )
    return ContributionListOut(
        items=[ContributionOut(**row) for row in rows],
        total=total,
    )


# ----------------------------------------------------------------- personal set
@router.get("/my/set", response_model=SetItemListOut)
async def list_my_set(
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    kind: str | None = Query(default=None),
) -> SetItemListOut:
    """Account-level personal set (never filtered by space)."""

    rows = await service.list_set_items(ctx, kind=kind)
    return SetItemListOut(
        items=[SetItemOut(**row) for row in rows],
        total=len(rows),
    )


@router.post("/my/set", response_model=SetItemOut, status_code=201)
async def add_my_set_item(
    payload: SetItemIn,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
) -> SetItemOut:
    row, _created = await service.add_set_item(
        ctx,
        question_id=payload.question_id,
        kind=payload.kind,
        note=payload.note,
    )
    return SetItemOut(**row)


@router.delete("/my/set/{item_id}", response_model=SetItemDeleteOut)
async def delete_my_set_item(
    item_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
) -> SetItemDeleteOut:
    result = await service.remove_set_item(ctx, item_id)
    return SetItemDeleteOut(item_id=result["item_id"], deleted=True)


# ------------------------------------------------------------------ wrongbook
# 注意顺序：两段式字面量路径放在 ``/{question_id}`` 系列之前，避免未来新增
# 动态段路由时被前缀匹配吃掉（FastAPI 按注册顺序匹配）。
@router.get("/wrongbook/stats", response_model=WrongBookStatsOut)
async def wrongbook_stats(
    ctx: RequestContext = Depends(space_guard),
    service: WrongBookService = Depends(get_wrongbook_service),
    days: int = Query(default=DEFAULT_WINDOW_DAYS, ge=1, le=MAX_WINDOW_DAYS),
) -> WrongBookStatsOut:
    """错题本统计（账号级）：收录数 / 销号数 / 销号率 / 按天曲线。

    只看 ``ctx.user_id`` 自己的数据；``wrong`` 行由 ``attempt.recorded`` 自动
    收录，``E4`` / ``E5`` 通过自动销号，这里只做只读聚合。
    """

    stats = await service.stats(ctx, days=days)
    return WrongBookStatsOut(**stats)


# --------------------------------------------------------------------- create
@router.post("/", response_model=QuestionOut, status_code=201)
async def create_question(
    payload: QuestionCreateIn,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
) -> QuestionOut:
    """Create a personal / space question; ``public`` requires the admin."""

    record = await service.create_question(ctx, payload.model_dump())
    return _question_out(record)


# ----------------------------------------------------------------- audit read
# 注意顺序：这两个两段式路径必须写在 ``/{question_id}`` 之前，避免任何
# 前缀匹配歧义（FastAPI 按注册顺序匹配；单段路径本不会吃掉两段，但显式前置更稳）。
@router.get("/{question_id}/versions", response_model=list[QuestionVersionOut])
async def list_question_versions(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    database: Database = Depends(get_database),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[QuestionVersionOut]:
    """版本历史（作者或管理员）；仅返回该题的记录，快照降级为摘要。"""

    async with database.session() as session:
        row = await _load_active_question(session, question_id)
        await _require_question_author(ctx, service, row)
        stmt = (
            select(QuestionVersion)
            .where(QuestionVersion.question_id == question_id)
            .order_by(QuestionVersion.version.asc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await session.execute(stmt)).scalars().all()
        return [_version_out(item) for item in rows]


@router.get(
    "/{question_id}/review-events",
    response_model=list[QuestionReviewEventOut],
)
async def list_question_review_events(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    database: Database = Depends(get_database),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[QuestionReviewEventOut]:
    """审核记录（仅平台管理员）；按贡献来源/发布结果归属到该题，最新的在前。"""

    if not await service.is_admin(ctx):
        raise Forbidden(
            code="admin_required", message="只有平台管理员可以查看审核记录"
        )
    async with database.session() as session:
        await _load_active_question(session, question_id)
        stmt = (
            select(QuestionReviewEvent)
            .join(
                QuestionContribution,
                QuestionReviewEvent.contribution_id == QuestionContribution.id,
            )
            .where(
                or_(
                    QuestionContribution.source_question_id == question_id,
                    QuestionContribution.published_question_id == question_id,
                )
            )
            .order_by(
                QuestionReviewEvent.created_at.desc(),
                QuestionReviewEvent.id,
            )
            .limit(limit)
            .offset(offset)
        )
        rows = (await session.execute(stmt)).scalars().all()
        return [_review_event_out(item) for item in rows]


# ---------------------------------------------- 3.2 题型验证器（P1-10）
@router.post("/{question_id}/validate", response_model=QuestionValidateOut)
async def validate_question_endpoint(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    payload: QuestionValidateIn | None = Body(default=None),
) -> QuestionValidateOut:
    """按题型跑确定性验证器，返回通过情况与可支撑的质量等级上限（不写库）。

    权限：平台管理员或 space 的 owner/teacher（``can_curate_questions``）。
    """

    if not await service.can_curate_questions(ctx):
        raise Forbidden(
            code="validation_requires_curator",
            message="题目验证接口需要平台管理员或 space 的 owner / teacher",
        )
    record = await service.get_question_record(ctx, question_id)
    result = validate_question(
        {
            "question_id": str(record.question_id),
            "question_type": record.question_type,
            "stem": record.stem,
            "options": record.options,
            "answer": record.answer,
            "solution_steps": record.solution_steps,
            "difficulty": record.difficulty,
            "knowledge_point_ids": [
                str(item) for item in record.knowledge_point_ids
            ],
        },
        validator=payload.validator if payload is not None else None,
    )
    return QuestionValidateOut(**result.to_dict())


# ------------------------------------------------------- UQFP 档案（P1-8）
@router.get("/{question_id}/profile", response_model=QuestionProfileOut)
async def get_question_profile(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
) -> QuestionProfileOut:
    """读取 UQFP 档案（与题目可见性一致）。"""

    payload = await service.get_question_profile(ctx, question_id)
    return QuestionProfileOut(**payload)


@router.patch("/{question_id}/profile", response_model=QuestionProfileOut)
async def patch_question_profile(
    question_id: UUID,
    payload: QuestionProfilePatchIn,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
) -> QuestionProfileOut:
    """更新 UQFP 结构化字段（作者或平台管理员）；不产生题目内容版本。"""

    result = await service.update_question_profile(
        ctx, question_id, payload.model_dump(exclude_unset=True)
    )
    return QuestionProfileOut(**result)


# ----------------------------------------------------- variants / similar (P2-3)
@router.post(
    "/{question_id}/variants",
    response_model=VariantLinkOut,
    status_code=201,
)
async def create_question_variant(
    question_id: UUID,
    payload: VariantCreateIn,
    ctx: RequestContext = Depends(space_guard),
    variants: QuestionVariantService = Depends(get_variant_service),
) -> VariantLinkOut:
    """admin / teacher: link an existing visible question as a variant."""

    link = await variants.create_variant(
        ctx,
        question_id,
        variant_question_id=payload.variant_question_id,
        variant_type=payload.variant_type,
    )
    return _variant_out(link)


@router.get("/{question_id}/variants", response_model=VariantListOut)
async def list_question_variants(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    variants: QuestionVariantService = Depends(get_variant_service),
) -> VariantListOut:
    """Visible variants only; a cross-space link is filtered out, not leaked."""

    links = await variants.list_variants(ctx, question_id)
    return VariantListOut(
        items=[_variant_out(link) for link in links],
        total=len(links),
    )


@router.get("/{question_id}/similar", response_model=SimilarListOut)
async def list_similar_questions(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    variants: QuestionVariantService = Depends(get_variant_service),
    limit: int = Query(default=5, ge=1, le=50),
    difficulty_tolerance: float = Query(
        default=DEFAULT_DIFFICULTY_TOLERANCE, ge=0.0, le=1.0
    ),
    cooldown_hours: int = Query(
        default=DEFAULT_COOLDOWN_HOURS, ge=0, le=24 * 30
    ),
    exclude_question_ids: list[UUID] | None = Query(default=None),
) -> SimilarListOut:
    """同知识点 + 题型相同 + |Δdifficulty| ≤ tolerance，确定性排序。

    ``cooldown_hours`` 内的已作答题（只读 ``attempt_events``）与显式
    ``exclude_question_ids`` 都会从结果中剔除。
    """

    matches = await variants.find_similar(
        ctx,
        question_id,
        limit=limit,
        difficulty_tolerance=difficulty_tolerance,
        cooldown_hours=cooldown_hours,
        exclude_question_ids=tuple(exclude_question_ids or ()),
    )
    return SimilarListOut(
        items=[_similar_out(match) for match in matches],
        total=len(matches),
        source_question_id=question_id,
    )


@router.post("/{question_id}/variant-for-retest", response_model=VariantForRetestOut)
async def variant_for_retest(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    variants: QuestionVariantService = Depends(get_variant_service),
    cooldown_hours: int = Query(
        default=DEFAULT_COOLDOWN_HOURS, ge=0, le=24 * 30
    ),
) -> VariantForRetestOut:
    """E3 retest hook: one usable variant, or ``degraded=true`` + ``null``."""

    choice = await variants.variant_for_retest(
        ctx, question_id, cooldown_hours=cooldown_hours
    )
    link = choice.link
    return VariantForRetestOut(
        source_question_id=choice.source_question_id,
        variant_question=_question_out(link.question) if link is not None else None,
        variant_type=link.variant_type if link is not None else None,
        degraded=choice.degraded,
        reason=choice.reason,
    )


# ------------------------------------------------------- 审核发布（导入候选）
@router.post("/{question_id}/publish", response_model=QuestionOut)
async def publish_question(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    payload: QuestionPublishIn | None = Body(default=None),
) -> QuestionOut:
    """平台管理员审核发布导入的公共候选题（仅 pending → published）。"""

    record = await service.publish_question(
        ctx,
        question_id,
        note=payload.note if payload is not None else None,
    )
    return _question_out(record)


# ------------------------------------------------------- 图片资源（question_assets）
def _asset_out(row: QuestionAsset) -> QuestionAssetOut:
    """图片资源投影；只有 ``bound`` 且落盘路径非空的行才给下载 URL。"""

    has_file = row.status == "bound" and bool(row.storage_relpath)
    return QuestionAssetOut(
        id=row.id,
        asset_kind=row.asset_kind,
        role=row.role,
        status=row.status,
        url=asset_file_url(row.id) if has_file else None,
        width=row.width,
        height=row.height,
        page_index=row.page_index,
        sha256=row.sha256,
    )


@router.get(
    "/assets/{asset_id}/file",
    response_class=FileResponse,
    responses={404: {"description": "图片不存在或未落盘"}},
)
async def get_question_asset_file(
    asset_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    database: Database = Depends(get_database),
) -> FileResponse:
    """按绑定行返回图片文件；``missing`` / 文件缺失统一 404，不泄露存储布局。"""

    async with database.session() as session:
        row = await session.get(QuestionAsset, asset_id)
        if row is None:
            raise NotFound(code="asset_not_found", message="图片资源不存在")
        if row.status != "bound" or not row.storage_relpath:
            raise NotFound(
                code="asset_file_not_found", message="图片文件不存在"
            )
        path = asset_file_path(row.storage_relpath)
        mime = row.mime or mime_for_path(row.storage_relpath)
    if path is None or not path.is_file():
        raise NotFound(code="asset_file_not_found", message="图片文件不存在")
    return FileResponse(path, media_type=mime)


@router.get("/{question_id}/assets", response_model=QuestionAssetListOut)
async def list_question_assets(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    database: Database = Depends(get_database),
) -> QuestionAssetListOut:
    """一题的全部图片资源，按页序（无页码的排最后）返回；缺图行 url 为 null。"""

    async with database.session() as session:
        await _load_active_question(session, question_id)
        stmt = (
            select(QuestionAsset)
            .where(QuestionAsset.question_id == question_id)
            .order_by(
                QuestionAsset.page_index.is_(None),
                QuestionAsset.page_index.asc(),
                QuestionAsset.created_at.asc(),
                QuestionAsset.id.asc(),
            )
        )
        rows = (await session.execute(stmt)).scalars().all()
        return QuestionAssetListOut(items=[_asset_out(row) for row in rows])


# ------------------------------------------------------------------ single item
async def _owns_question(ctx: RequestContext, record: Any) -> bool:
    """作者本人可以看自己的题（含草稿），与他人无关。"""

    return ctx.user_id is not None and ctx.user_id in (
        record.created_by,
        record.owner_user_id,
    )


@router.get("/{question_id}", response_model=QuestionOut)
async def get_question(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    view: str = Query(default="default", pattern="^(default|student)$"),
) -> QuestionOut:
    """单题投影。

    B4-D1/D2：默认视图按调用者收口——非教师/管理员且非作者时返回 student 视图
    （``answer`` / ``solution_steps`` 置空）；未发布的题对这些人按「不存在」处理，
    与列表口径一致，避免「列表擦干净、单条漏答案」。
    """

    record = await service.get_question_record(ctx, question_id)
    owner = await _owns_question(ctx, record)
    if not owner and not await service.can_curate_questions(ctx):
        if record.status != "published":
            raise NotFound("question_not_found", "题目不存在")
        if view == "default":
            view = "student"
    return _question_out(record, view=view)


@router.patch("/{question_id}", response_model=QuestionOut)
async def patch_question(
    question_id: UUID,
    payload: QuestionPatchIn,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
) -> QuestionOut:
    """Author (or admin) edit; bumps ``version`` and writes ``question_versions``."""

    changes = payload.model_dump(exclude_unset=True)
    record = await service.update_question(ctx, question_id, changes)
    return _question_out(record)


@router.delete("/{question_id}", response_model=QuestionDeleteOut)
async def delete_question(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
) -> QuestionDeleteOut:
    """Soft delete: ``status='archived'``; personal set rows are untouched."""

    record = await service.archive_question(ctx, question_id)
    return QuestionDeleteOut(
        question_id=record.question_id,
        status=record.status,
        version=record.version,
    )


@router.post("/{question_id}/submit", response_model=ContributionSubmitOut)
async def submit_contribution(
    question_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: SqlQuestionBankService = Depends(get_question_service),
    payload: ContributionSubmitIn | None = None,
) -> ContributionSubmitOut:
    """Submit an owned personal question; creates a pending contribution."""

    payload = payload or ContributionSubmitIn()
    result = await service.submit_contribution(
        ctx,
        question_id,
        submit_note=payload.submit_note,
        target_stage_tag=payload.target_stage_tag,
    )
    return ContributionSubmitOut(**result)