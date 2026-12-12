"""HTTP routes, mounted automatically at ``/api/v1/tutor``.

Every write goes through :class:`TutorService` (a plain service, not an agent).
V1 has no tool-calling tutor, so ``ToolExecutor`` is intentionally not involved;
if the tutor ever gains tool calls they must go through ``ToolExecutor``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select

from app.adapters.llm_gateway import GatewayConfig, LLMGatewayAdapter, ModelCatalog
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import LLMClient
from app.kernel.errors import Forbidden, ServiceNotFound, ValidationFailed
from app.kernel.http.security import require_user, space_guard
from app.modules.tutor.contracts import (
    LLMConfigInput,
    ProgressVerdict,
    TutorService,
    TutorSessionView,
    TutorTurnResult,
    TurnInput,
)
from app.modules.tutor.llm_client import SpaceLLMConfigState
from app.modules.tutor.models import LLMCallLog
from app.modules.tutor.schemas import (
    CostLineResponse,
    CostResponse,
    HintAcceptRequest,
    LLMCallLogEntry,
    LLMCallsResponse,
    LLMConfigOverviewResponse,
    LLMConfigRequest,
    LLMConfigResponse,
    LLMHealthResponse,
    LLMModelEntry,
    LLMModelsResponse,
    PauseRequest,
    ProgressResponse,
    ProgressSchema,
    RubricRequest,
    RubricResponse,
    SessionCreateRequest,
    SessionMaterial,
    SessionResponse,
    SolutionResponse,
    TurnRecord,
    TurnsResponse,
    TurnRequest,
    TurnResponse,
)
from app.modules.tutor.service import DefaultTutorService

logger = logging.getLogger(__name__)

router = APIRouter()

#: Roles allowed to read/save the space-level model preset.
AI_CONFIG_ADMIN_ROLES: frozenset[str] = frozenset({"owner", "admin"})

#: Warning returned when the gateway cannot validate the alias before saving.
WARNING_VALIDATION_SKIPPED = "gateway_unreachable_validation_skipped"
WARNING_NO_MODELS_SKIPPED = "gateway_no_models_validation_skipped"


def get_tutor_service(request: Request) -> TutorService:
    """Resolve the registered service; degrade to a bare instance without lifespan."""

    module_ctx = request.app.state.ctx.with_module("tutor")
    try:
        return module_ctx.get_service(TutorService)
    except ServiceNotFound:
        logger.warning("TutorService 未注册（无 lifespan？），使用临时实例")
        state = request.app.state
        return DefaultTutorService(
            db=state.db,
            config=state.config,
            events=state.events,
            settings=state.settings,
            services=state.services,
        )


def get_llm_client(request: Request) -> LLMClient | None:
    try:
        return request.app.state.ctx.with_module("tutor").get_service(LLMClient)
    except ServiceNotFound:
        return None


# --------------------------------------------------------- AI config helpers
async def _db_roles(
    request: Request, ctx: RequestContext
) -> tuple[str | None, str | None]:
    """从数据库读 ``(platform_role, space_role)``；查不到用户返回 ``(None, None)``。"""

    from app.modules.identity.contracts import IdentityService

    if ctx.user_id is None:
        return None, None
    try:
        identity = request.app.state.ctx.with_module("tutor").get_service(
            IdentityService
        )
        user = await identity.get_user(ctx, ctx.user_id)
    except Exception:  # noqa: BLE001 - identity 不可用/dev 身份 → claim 兜底
        return None, None

    space_role: str | None = None
    if ctx.space_id is not None:
        try:
            membership = await identity.get_membership(
                ctx, ctx.space_id, ctx.user_id
            )
        except Exception:  # noqa: BLE001
            membership = None
        if membership is not None and membership.status == "active":
            space_role = membership.role
    return (user.platform_role or "").strip().lower(), space_role


async def require_ai_admin(request: Request, ctx: RequestContext) -> bool:
    """Owner/admin-only guard with the stable ``admin_required`` error code。

    返回 True 表示本次请求确实具备管理员能力（供服务层二次校验用）。
    """

    return await require_admin_role(
        request,
        ctx,
        message="只有 space 管理员（owner/admin）可以查看或修改 AI 接入配置",
    )


async def require_admin_role(
    request: Request, ctx: RequestContext, *, message: str
) -> bool:
    """共享的 owner/admin 校验：DB ``platform_role`` 或空间 owner 为准（S2）。"""

    platform_role, space_role = await _db_roles(request, ctx)
    if platform_role is None:
        # DB 查不到该用户：保留 dev header / 测试夹具的 role claim 语义。
        allowed = (ctx.role or "").strip().lower() in AI_CONFIG_ADMIN_ROLES
    else:
        allowed = platform_role == "admin" or space_role in AI_CONFIG_ADMIN_ROLES
    if not allowed:
        raise Forbidden(
            "admin_required",
            message,
            details={
                "role": ctx.role,
                "platform_role": platform_role,
                "space_role": space_role,
            },
        )
    return True


def month_window(month: str) -> tuple[datetime, datetime]:
    """Return ``[start, end)`` of one ``YYYY-MM`` month in UTC.

    A syntactically valid but nonexistent month (``2026-13``) is a typed 422,
    never a 500.
    """

    try:
        year = int(month[:4])
        index = int(month[5:7])
        start = datetime(year, index, 1, tzinfo=UTC)
    except (TypeError, ValueError) as exc:
        raise ValidationFailed("invalid_month", "month 必须是合法的 YYYY-MM") from exc
    end = (
        datetime(year + 1, 1, 1, tzinfo=UTC)
        if index == 12
        else datetime(year, index + 1, 1, tzinfo=UTC)
    )
    return start, end


def _settings_of(request: Request):
    return getattr(request.app.state, "settings", None)


def _base_url(request: Request) -> str:
    settings = _settings_of(request)
    raw = getattr(settings, "gateway_base_url", "") if settings is not None else ""
    return str(raw or "").strip()


def _api_key_configured(request: Request) -> bool:
    settings = _settings_of(request)
    return bool(getattr(settings, "gateway_api_key", "") if settings is not None else "")


def _configured_default_model(request: Request) -> str:
    settings = _settings_of(request)
    raw = getattr(settings, "gateway_default_model", "") if settings is not None else ""
    return str(raw or "").strip()


def _model_entries(catalog: Any) -> list[LLMModelEntry]:
    entries: list[LLMModelEntry] = []
    for model in getattr(catalog, "models", ()) or ():
        model_id = getattr(model, "id", None)
        if not model_id and isinstance(model, Mapping):
            model_id = model.get("id")
        if not model_id:
            continue
        owned_by = getattr(model, "owned_by", None)
        if owned_by is None and isinstance(model, Mapping):
            owned_by = model.get("owned_by")
        entries.append(
            LLMModelEntry(
                id=str(model_id),
                owned_by=str(owned_by) if owned_by else None,
            )
        )
    return entries


def _default_model(request: Request, catalog: Any) -> str:
    configured = _configured_default_model(request)
    if configured:
        return configured
    entries = _model_entries(catalog)
    return entries[0].id if entries else ""


async def _models_catalog(request: Request, *, force: bool) -> Any:
    """Resolve discovery; every failure path becomes ``available=False``."""

    client = get_llm_client(request)
    lister = getattr(client, "list_models", None) if client is not None else None
    if lister is not None:
        try:
            return await lister(force=force)
        except Exception:  # noqa: BLE001 - the settings page must never 500
            logger.warning("模型发现调用失败（不记录 Key）", exc_info=True)
            return ModelCatalog(
                available=False,
                reason="gateway_unreachable",
                hint="读取网关模型列表失败：请查看后端日志。",
            )

    # No registered LLMClient (no lifespan): one-shot adapter from settings.
    settings = _settings_of(request)
    try:
        ttl = float(getattr(settings, "gateway_models_ttl_s", 60) or 0)
    except (TypeError, ValueError):
        ttl = 60.0
    adapter = LLMGatewayAdapter(
        GatewayConfig(
            base_url=_base_url(request),
            api_key=getattr(settings, "gateway_api_key", "") if settings is not None else "",
            models_ttl_s=ttl,
        )
    )
    try:
        return await adapter.list_models(force=True)
    except Exception:  # noqa: BLE001
        logger.warning("模型发现失败（无 LLMClient 服务）", exc_info=True)
        return ModelCatalog(
            available=False,
            reason="gateway_unreachable",
            hint="读取网关模型列表失败。",
        )
    finally:
        await adapter.aclose()


def _fallback_space_state(request: Request, space_id: UUID) -> SpaceLLMConfigState:
    """Shape the kernel config-registry view like ``space_llm_config``."""

    config = getattr(request.app.state, "config", None)
    section: dict[str, Any] = {}
    if config is not None:
        try:
            value = config.get(space_id, "llm")
            if isinstance(value, Mapping):
                section = dict(value)
        except Exception:  # noqa: BLE001 - read model must not break
            logger.warning("读取 space llm 配置失败", exc_info=True)
    fallback = section.get("fallback_alias")
    return SpaceLLMConfigState(
        model_alias=str(section.get("model_alias") or ""),
        fallback_alias=str(fallback) if fallback else None,
        max_tokens=_as_int(section.get("max_tokens")),
        temperature=_as_float(section.get("temperature")),
        enabled=True,
        present=False,
    )


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _content_kind(question_id: UUID | None, node_id: UUID | None) -> str:
    """微课 vs 题目提示：有题=按题提示；无题但有节点=节点微课；都没有=自由提问。

    不新造存储字段：``question_id`` / ``node_id`` 已经是会话的事实来源，派生
    只在读路径做，历史会话也自动带上正确口径。
    """

    if question_id is not None:
        return "question_hint"
    if node_id is not None:
        return "micro_lesson"
    return "free"


def _session_response(view: TutorSessionView) -> SessionResponse:
    return SessionResponse(
        session_id=view.session_id,
        space_id=view.space_id,
        user_id=view.user_id,
        question_id=view.question_id,
        policy=view.policy,
        solution_view=view.solution_view,
        max_hint_level=view.max_hint_level,
        current_hint_level=view.current_hint_level,
        paused=view.paused,
        status=view.status,
        no_progress_streak=view.no_progress_streak,
        hint_offered=view.hint_offered,
        hint_declined=view.hint_declined,
        auto_hint=view.auto_hint,
        viewed_solution_before_answer=view.viewed_solution_before_answer,
        force_e3=view.force_e3,
        max_hint_level_used=view.max_hint_level_used,
        retest_pending=view.retest_pending,
        selection_reason=view.selection_reason,
        material=SessionMaterial.model_validate(view.material) if view.material else None,
        node_id=view.node_id,
        content_kind=_content_kind(view.question_id, view.node_id),
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


def _progress_schema(verdict: ProgressVerdict) -> ProgressSchema:
    return ProgressSchema(
        no_progress=verdict.no_progress,
        reasons=list(verdict.reason_values()),
        streak=verdict.streak,
        escalated=verdict.escalated,
    )


def _turn_response(result: TutorTurnResult) -> TurnResponse:
    return TurnResponse(
        session_id=result.session_id,
        turn_id=result.turn_id,
        reply=result.reply,
        reply_source=result.reply_source,
        hint_level=result.hint_level,
        previous_hint_level=result.previous_hint_level,
        progress=_progress_schema(result.progress),
        upgrade_offered=result.upgrade_offered,
        offered_level=result.offered_level,
        evidence_type=result.evidence_type,
        e3_required=result.e3_required,
        degraded=result.degraded,
        paused=result.paused,
        force_e3=result.force_e3,
    )


# ------------------------------------------------------------------- sessions
@router.post("/sessions", response_model=SessionResponse)
async def create_session(
    request: Request,
    payload: SessionCreateRequest | None = None,
    ctx: RequestContext = Depends(require_user),
) -> SessionResponse:
    service = get_tutor_service(request)
    view = await service.create_session(
        ctx,
        question_id=payload.question_id if payload else None,
        selection_reason=payload.selection_reason if payload else None,
        material=(
            payload.material.model_dump(mode="json")
            if payload is not None and payload.material is not None
            else None
        ),
        node_id=payload.node_id if payload else None,
    )
    return _session_response(view)


@router.get("/sessions/{session_id}/turns", response_model=TurnsResponse)
async def list_turns(
    session_id: UUID,
    request: Request,
    after: int | None = Query(default=None, ge=0),
    ctx: RequestContext = Depends(space_guard),
) -> TurnsResponse:
    """Persisted turns, oldest first — lets a refreshed page restore the chat."""
    service = get_tutor_service(request)
    records = await service.list_turns(ctx, session_id, after_index=after)
    items = [
        TurnRecord(
            turn_id=record.turn_id,
            turn_index=record.turn_index,
            role=record.role,
            content=record.content,
            hint_level=record.hint_level,
            degraded=record.degraded,
            created_at=record.created_at,
        )
        for record in records
    ]
    return TurnsResponse(session_id=session_id, items=items, total=len(items))


@router.get("/sessions/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> SessionResponse:
    service = get_tutor_service(request)
    view = await service.get_session(ctx, session_id)
    return _session_response(view)


@router.post("/sessions/{session_id}/turn", response_model=TurnResponse)
async def post_turn(
    session_id: UUID,
    payload: TurnRequest,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> TurnResponse:
    service = get_tutor_service(request)
    result = await service.respond(
        ctx,
        session_id,
        TurnInput(
            message=payload.message,
            step_records=payload.step_records,
            error_type=payload.error_type,
            duration_ms=payload.duration_ms,
            expected_duration_ms=payload.expected_duration_ms,
            submitted=payload.submitted,
        ),
    )
    return _turn_response(result)


@router.post("/sessions/{session_id}/hint/accept", response_model=TurnResponse)
async def accept_hint(
    session_id: UUID,
    request: Request,
    payload: HintAcceptRequest | None = None,
    ctx: RequestContext = Depends(require_user),
) -> TurnResponse:
    service = get_tutor_service(request)
    result = await service.accept_hint(
        ctx,
        session_id,
        target_level=payload.target_level if payload else None,
    )
    return _turn_response(result)


@router.post("/sessions/{session_id}/hint/decline", response_model=SessionResponse)
async def decline_hint(
    session_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> SessionResponse:
    service = get_tutor_service(request)
    view = await service.decline_hint(ctx, session_id)
    return _session_response(view)


@router.post("/sessions/{session_id}/pause", response_model=SessionResponse)
async def pause_session(
    session_id: UUID,
    request: Request,
    payload: PauseRequest | None = None,
    ctx: RequestContext = Depends(require_user),
) -> SessionResponse:
    service = get_tutor_service(request)
    view = await service.pause(ctx, session_id, paused=payload.paused if payload else True)
    return _session_response(view)


@router.post("/sessions/{session_id}/solution", response_model=SolutionResponse)
async def view_solution(
    session_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> SolutionResponse:
    """Return the question bank's solution and mark the E3 obligation.

    409 ``session_closed`` if the session is no longer active; 409
    ``solution_unavailable`` when there is nothing to show (free-form session, or
    the question has no solution on file). The latter deliberately writes nothing:
    a solution the learner never saw must not count as "viewed before answering".
    """

    service = get_tutor_service(request)
    result = await service.view_solution(ctx, session_id)
    return SolutionResponse(
        session_id=result.session_id,
        question_id=result.question_id,
        available=result.available,
        solution=result.solution,
        solution_view=result.solution_view,
        evidence_type=result.evidence_type,
        e3_required=result.e3_required,
        retest_triggered=result.retest_triggered,
        retest_reason=result.retest_reason,
    )


@router.get("/sessions/{session_id}/progress", response_model=ProgressResponse)
async def get_progress(
    session_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> ProgressResponse:
    service = get_tutor_service(request)
    report = await service.progress(ctx, session_id)
    return ProgressResponse(
        session_id=report.session_id,
        current_hint_level=report.current_hint_level,
        no_progress_streak=report.no_progress_streak,
        total_no_progress_events=report.total_no_progress_events,
        last_reason=report.last_reason,
        paused=report.paused,
        status=report.status,
    )


@router.post("/sessions/{session_id}/rubric", response_model=RubricResponse)
async def submit_rubric(
    session_id: UUID,
    payload: RubricRequest,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> RubricResponse:
    service = get_tutor_service(request)
    result = await service.evaluate_self_explanation(
        ctx,
        session_id,
        payload.self_explanation,
    )
    verdict = result.verdict
    return RubricResponse(
        session_id=result.session_id,
        root_cause_match=verdict.root_cause_match,
        path_coherent=verdict.path_coherent,
        confidence=verdict.confidence,
        satisfied=verdict.satisfied,
        degraded=verdict.degraded,
        hint_level=result.hint_level,
        previous_hint_level=result.previous_hint_level,
        downgraded=result.downgraded,
    )


# ------------------------------------------------------------ cost & config
@router.get("/llm/cost", response_model=CostResponse)
async def get_llm_cost(
    request: Request,
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    ctx: RequestContext = Depends(space_guard),
) -> CostResponse:
    service = get_tutor_service(request)
    report = await service.list_monthly_cost(ctx, month=month)
    return CostResponse(
        space_id=report.space_id,
        month=report.month,
        lines=[
            CostLineResponse(
                month=line.month,
                cost_class=line.cost_class,
                used_credits=line.used_credits,
                limit_credits=line.limit_credits,
                unpriced_calls=line.unpriced_calls,
            )
            for line in report.lines
        ],
        total_credits=report.total_credits,
    )


@router.get("/llm/calls", response_model=LLMCallsResponse)
async def list_llm_calls(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    ctx: RequestContext = Depends(space_guard),
) -> LLMCallsResponse:
    """Owner/admin: newest-first LLM call流水 of the current space.

    Read-only by design: the projection is an explicit attribution whitelist, so
    no prompt/response body can leak (the table never stores one), and the tenant
    filter is always ``ctx.space_id``. ``total`` counts the same filters as
    ``items``, which keeps pagination honest without a second query shape.
    """

    await require_admin_role(
        request,
        ctx,
        message="只有 space 管理员（owner/admin）可以查看 LLM 调用流水",
    )
    space_id = ctx.space_id
    if space_id is None:  # space_guard already guarantees this; keep mypy honest.
        raise Forbidden("admin_required", "缺少 space 上下文")

    filters = [LLMCallLog.space_id == space_id]
    if month is not None:
        start, end = month_window(month)
        filters.append(LLMCallLog.created_at >= start)
        filters.append(LLMCallLog.created_at < end)

    async with request.app.state.db.session() as session:
        total = await session.scalar(select(func.count(LLMCallLog.id)).where(*filters))
        rows = (
            (
                await session.execute(
                    select(LLMCallLog)
                    .where(*filters)
                    .order_by(LLMCallLog.created_at.desc(), LLMCallLog.id.desc())
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )

    return LLMCallsResponse(
        space_id=space_id,
        month=month,
        limit=limit,
        offset=offset,
        total=int(total or 0),
        items=[
            LLMCallLogEntry(
                created_at=row.created_at,
                model=row.model,
                provider=row.provider,
                task_type=row.task_type,
                input_tokens=int(row.input_tokens or 0),
                output_tokens=int(row.output_tokens or 0),
                cost_credits=None if row.cost_credits is None else float(row.cost_credits),
                cached=bool(row.cached),
                fallback_from=row.fallback_from,
                status=row.status,
            )
            for row in rows
        ],
    )


@router.get("/llm/models", response_model=LLMModelsResponse)
async def list_llm_models(
    request: Request,
    force: bool = Query(default=False, description="true 时绕过进程内模型缓存"),
    ctx: RequestContext = Depends(space_guard),
) -> LLMModelsResponse:
    """Model discovery from the gateway's ``GET /v1/models``.

    Readable by every authenticated space member; a dead gateway is *data*
    (``available=false`` + stable ``reason``), never a 5xx. The API key is
    represented by ``api_key_configured`` only.
    """

    catalog = await _models_catalog(request, force=force)
    return LLMModelsResponse(
        available=bool(getattr(catalog, "available", False)),
        models=_model_entries(catalog),
        default_model=_default_model(request, catalog),
        cached=bool(getattr(catalog, "cached", False)),
        base_url_configured=bool(_base_url(request)),
        api_key_configured=_api_key_configured(request),
        reason=getattr(catalog, "reason", None),
        hint=getattr(catalog, "hint", None),
    )


@router.get("/llm/config", response_model=LLMConfigOverviewResponse)
async def get_llm_config(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> LLMConfigOverviewResponse:
    """Current space preset + gateway status; owner/admin only, never the key."""

    await require_ai_admin(request, ctx)
    space_id = ctx.space_id
    if space_id is None:  # space_guard already guarantees this; keep mypy honest.
        raise Forbidden("admin_required", "缺少 space 上下文")

    state: SpaceLLMConfigState | None = None
    client = get_llm_client(request)
    reader = getattr(client, "read_space_config", None) if client is not None else None
    if reader is not None:
        try:
            state = await reader(space_id)
        except Exception:  # noqa: BLE001 - read model must not 500
            logger.warning("读取 space LLM 配置失败", exc_info=True)
    if state is None:
        state = _fallback_space_state(request, space_id)

    catalog = await _models_catalog(request, force=False)
    return LLMConfigOverviewResponse(
        space_id=space_id,
        model_alias=str(getattr(state, "model_alias", "") or ""),
        fallback_alias=getattr(state, "fallback_alias", None),
        max_tokens=getattr(state, "max_tokens", None),
        temperature=getattr(state, "temperature", None),
        enabled=bool(getattr(state, "enabled", True)),
        updated_at=getattr(state, "updated_at", None),
        config_present=bool(getattr(state, "present", False)),
        base_url=_base_url(request),
        has_api_key=_api_key_configured(request),
        default_model=_default_model(request, catalog),
        models_available=bool(getattr(catalog, "available", False)),
        available_models=_model_entries(catalog),
        models_reason=getattr(catalog, "reason", None),
        models_hint=getattr(catalog, "hint", None),
    )


@router.put("/llm/config", response_model=LLMConfigResponse)
async def put_llm_config(
    payload: LLMConfigRequest,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> LLMConfigResponse:
    """Persist the space preset; validate ``model_alias`` against ``/v1/models``.

    If the gateway cannot be reached the save still succeeds and the response
    carries ``warning=gateway_unreachable_validation_skipped`` — an operator must
    never be locked out of the settings page by a flaky gateway.
    """

    admin_allowed = await require_ai_admin(request, ctx)
    catalog = await _models_catalog(request, force=False)
    entries = _model_entries(catalog)
    warning: str | None = None
    if bool(getattr(catalog, "available", False)) and entries:
        available_models = [entry.id for entry in entries]
        if payload.model_alias not in available_models:
            raise ValidationFailed(
                "unknown_model",
                "模型不在网关 /v1/models 列表中，请先刷新模型列表再选择",
                details={
                    "model_alias": payload.model_alias,
                    "available_models": available_models,
                },
            )
    elif bool(getattr(catalog, "available", False)):
        warning = WARNING_NO_MODELS_SKIPPED
    else:
        warning = WARNING_VALIDATION_SKIPPED

    service = get_tutor_service(request)
    view = await service.update_llm_config(
        ctx,
        LLMConfigInput(
            model_alias=payload.model_alias,
            fallback_alias=payload.fallback_alias,
            max_tokens=payload.max_tokens,
            temperature=payload.temperature,
            enabled=payload.enabled,
        ),
        is_admin=admin_allowed,
    )
    return LLMConfigResponse(
        space_id=view.space_id,
        model_alias=view.model_alias,
        fallback_alias=view.fallback_alias,
        max_tokens=view.max_tokens,
        temperature=view.temperature,
        enabled=view.enabled,
        updated_at=view.updated_at,
        warning=warning,
        base_url=_base_url(request),
        has_api_key=_api_key_configured(request),
        default_model=_configured_default_model(request),
    )


@router.get("/llm/health", response_model=LLMHealthResponse)
async def get_llm_health(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> LLMHealthResponse:
    """Gateway probe + per-provider circuit states. Never 500s."""

    reachable = False
    models: list[str] = []
    circuits: dict[str, dict[str, object]] = {}
    checked_at = None
    degraded = True
    try:
        client = get_llm_client(request)
        health_method = getattr(client, "health", None) if client is not None else None
        if health_method is not None:
            health = await health_method()
            reachable = bool(getattr(health, "gateway_reachable", False))
            models = [str(item) for item in (getattr(health, "gateway_models", ()) or ())]
            circuits = dict(getattr(health, "circuits", {}) or {})
            checked_at = getattr(health, "checked_at", None)
            degraded = bool(getattr(health, "degraded", not reachable))
    except Exception:  # noqa: BLE001 - health must always answer
        logger.warning("LLM 健康检查失败", exc_info=True)
        degraded = True
    return LLMHealthResponse(
        ok=True,
        gateway_reachable=reachable,
        gateway_models=models,
        circuits=circuits,
        checked_at=checked_at,
        degraded=degraded,
    )