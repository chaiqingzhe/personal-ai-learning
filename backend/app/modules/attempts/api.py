"""`/api/v1/attempts` 路由。

写路径只有两条：``POST``（记录作答）与 ``POST /{id}/correct``（反向更正）；
其余是状态读接口与六档权重说明。所有写操作经 ``EvidenceEventStore``，
本路由**不直接**触碰 ``attempt_events`` 表。
"""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.evidence import (
    E6_SUBJECTIVE_WEIGHT,
    EVIDENCE_WEIGHTS_BY_CODE,
    INDEPENDENT_EVIDENCE_TYPES,
    AttemptEventOut,
    EvidenceEventStore,
    EvidenceType,
)
from app.kernel.errors import Forbidden, ServiceNotFound, Unauthorized, ValidationFailed
from app.kernel.http.security import space_guard
from app.modules.attempts.contracts import KnowledgeStateService
from app.modules.attempts.schemas import (
    AttemptAnswerResponse,
    AttemptCorrection,
    AttemptCreate,
    AttemptEventResponse,
    AttemptListResponse,
    CapabilityStateListResponse,
    KnowledgeStateChange,
    KnowledgeStateListResponse,
    KnowledgeStateResponse,
    attempt_response,
)
from app.modules.attempts.service import (
    SqlEvidenceEventStore,
    SqlKnowledgeStateService,
    StateRepository,
    is_admin_context,
)
from app.modules.attempts.timeutil import utcnow

router = APIRouter()


# ---------------------------------------------------------------------------
# 依赖解析 / 小工具
# ---------------------------------------------------------------------------


async def require_user(ctx: RequestContext = Depends(space_guard)) -> RequestContext:
    """``space_guard`` + 用户身份校验（写接口统一入口）。

    ``RequestContext.user_id`` 缺失时在进入 handler 之前返回 401
    ``user_required``：此前只有 ``X-Space-Id`` 的请求会一路走到
    ``AttemptCreate.to_event`` / ``AttemptCorrection.to_event``，由那里的
    ``ValueError`` 变成 uvicorn 下的 500。读接口仍保持原有逻辑（由 service
    层校验，缺失 user 时 403 ``user_required``）。
    """

    if ctx.user_id is None:
        raise Unauthorized("user_required", "该接口需要用户身份")
    return ctx


def _module_ctx(request: Request):
    return request.app.state.ctx.with_module("attempts")


def _event_store(request: Request) -> SqlEvidenceEventStore:
    service = _module_ctx(request).get_service(EvidenceEventStore)
    if not isinstance(service, SqlEvidenceEventStore):
        raise ServiceNotFound(
            "evidence_store_unavailable", "EvidenceEventStore 实现不可用"
        )
    return service


def _knowledge_service(request: Request) -> KnowledgeStateService:
    return _module_ctx(request).get_service(KnowledgeStateService)


def _knowledge_service_impl(request: Request) -> SqlKnowledgeStateService:
    service = _knowledge_service(request)
    if not isinstance(service, SqlKnowledgeStateService):
        raise ServiceNotFound(
            "knowledge_state_service_unavailable", "KnowledgeStateService 实现不可用"
        )
    return service


def _require_user(ctx: RequestContext) -> UUID:
    if ctx.user_id is None:
        raise Forbidden("user_required", "该接口需要登录用户")
    return ctx.user_id


def _target_user(ctx: RequestContext, requested: UUID | None) -> UUID:
    """默认查询本人；管理员可指定其他用户（状态是账号级数据）。"""

    current = _require_user(ctx)
    if requested is None or requested == current:
        return current
    if is_admin_context(ctx):
        return requested
    raise Forbidden(
        "user_out_of_scope",
        "只有管理员可以查看其他用户的认知状态",
        details={"requested_user_id": str(requested)},
    )


def _parse_uuid_list(raw: Sequence[str] | str | None) -> tuple[UUID, ...]:
    """支持 ``?kp=a,b`` 与 ``?kp=a&kp=b`` 两种写法。"""

    if not raw:
        return ()
    chunks = [raw] if isinstance(raw, str) else list(raw)
    values: list[UUID] = []
    for chunk in chunks:
        for item in chunk.split(","):
            item = item.strip()
            if not item:
                continue
            try:
                values.append(UUID(item))
            except (TypeError, ValueError) as exc:
                raise ValidationFailed(
                    "invalid_knowledge_point_id",
                    "knowledge_point_ids 必须是逗号分隔或重复的 UUID 列表",
                    details={"value": item},
                ) from exc
    return tuple(dict.fromkeys(values))


def _state_response(view) -> KnowledgeStateResponse:
    return KnowledgeStateResponse(
        user_id=view.user_id,
        knowledge_point_id=view.knowledge_point_id,
        mastery_prob=view.mastery_prob,
        uncertainty=view.uncertainty,
        independent_sample_count=view.independent_sample_count,
        mastery_level=view.mastery_level,
        as_of=view.as_of,
        provisional=view.provisional,
    )


async def _knowledge_state_changes(
    request: Request,
    ctx: RequestContext,
    out: AttemptEventOut,
) -> list[KnowledgeStateChange]:
    """把本次写入后的知识点状态快照投影到响应。

    ``AttemptEventOut`` 只透出 ``metadata.knowledge_point_ids``；快照本身由
    service 的 ``_event_payload`` 交给事件总线。这里按考点读回**已提交**的
    状态行（与写事务内的快照同源），使 ``POST /`` 与 ``POST /{id}/correct``
    无需前端二次请求即可拿到 ``knowledge_state_changes``；幂等命中时返回
    当前状态。
    """

    raw_points = out.metadata.get("knowledge_point_ids") or ()
    if not raw_points:
        return []
    service = _knowledge_service(request)
    changes: list[KnowledgeStateChange] = []
    for raw in raw_points:
        try:
            knowledge_point_id = UUID(str(raw))
        except (TypeError, ValueError):
            continue
        view = await service.get_state(ctx, out.user_id, knowledge_point_id)
        if view is None:
            continue
        changes.append(
            KnowledgeStateChange(
                knowledge_point_id=view.knowledge_point_id,
                mastery_level=view.mastery_level,
                mastery_prob=round(view.mastery_prob, 6),
                uncertainty=round(view.uncertainty, 6),
                independent_sample_count=view.independent_sample_count,
                provisional=view.provisional,
            )
        )
    return changes


# ---------------------------------------------------------------------------
# 作答事件
# ---------------------------------------------------------------------------


@router.post(
    "", response_model=AttemptEventResponse | AttemptAnswerResponse
)
async def record_attempt(
    payload: AttemptCreate,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> AttemptEventResponse | AttemptAnswerResponse:
    """记录一次作答（``client_attempt_id`` 幂等；重复请求返回原事件）。

    * 旧路径：客户端自报 ``is_correct``（兼容既有调用方）；
    * 新路径：传 ``submitted_answer`` / ``self_report``，服务端按共享判分
      契约输出三态。主观题 ``pending_review`` 不写证据（``attempt=None``）。
    """

    store = _event_store(request)
    if payload.uses_server_grading:
        out, verdict = await store.record_graded(ctx, payload)
        task_ref = (
            str(payload.task_id) if payload.task_id is not None else None
        )
        tutor_ref = (
            str(payload.tutor_session_id)
            if payload.tutor_session_id is not None
            else None
        )
        if out is None:
            return AttemptAnswerResponse(
                status="pending_review",
                grading_source=verdict.source.value,
                question_id=payload.question_id,
                question_version=payload.question_version,
                is_correct=None,
                task_id=task_ref,
                tutor_session_id=tutor_ref,
                metadata={
                    "pending_review": True,
                    "from_cache": False,
                    "knowledge_point_ids": [],
                },
            )
        changes = await _knowledge_state_changes(request, ctx, out)
        records = out.step_records or {}
        return AttemptAnswerResponse(
            status="recorded",
            grading_source=verdict.source.value,
            question_id=out.question_id,
            question_version=out.question_version,
            is_correct=out.is_correct,
            evidence_type=out.evidence_type.value,
            evidence_weight=out.evidence_weight,
            independent=bool(verdict.independent),
            task_id=records.get("task_id") or task_ref,
            tutor_session_id=records.get("tutor_session_id") or tutor_ref,
            attempt=attempt_response(out, knowledge_state_changes=changes),
            knowledge_state_changes=changes,
            metadata={
                "from_cache": bool(out.metadata.get("from_cache")),
                "knowledge_point_ids": list(
                    out.metadata.get("knowledge_point_ids") or ()
                ),
            },
        )
    out = await store.record(ctx, payload.to_event(ctx))
    return attempt_response(
        out,
        knowledge_state_changes=await _knowledge_state_changes(request, ctx, out),
    )


@router.post("/{attempt_id}/correct", response_model=AttemptEventResponse)
async def correct_attempt(
    attempt_id: UUID,
    payload: AttemptCorrection,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> AttemptEventResponse:
    """写一条反向事件更正原作答；状态由事件历史重算得到（不改历史行）。"""

    store = _event_store(request)
    original = await store.get_attempt(ctx, attempt_id)
    inverted = not bool(original.is_correct)
    event = payload.to_event(ctx, inverted_is_correct=inverted)
    out = await store.correct(ctx, attempt_id, event)
    return attempt_response(
        out,
        knowledge_state_changes=await _knowledge_state_changes(request, ctx, out),
    )


@router.get("", response_model=AttemptListResponse)
async def list_attempts(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    question_id: UUID | None = Query(None),
    knowledge_point_id: UUID | None = Query(None),
    is_retest: bool | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> AttemptListResponse:
    """本人作答事件列表；管理员可看本 space 全部。"""

    store = _event_store(request)
    items, total = await store.list_events(
        ctx,
        question_id=question_id,
        knowledge_point_id=knowledge_point_id,
        is_retest=is_retest,
        limit=limit,
        offset=offset,
    )
    return AttemptListResponse(
        items=[attempt_response(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


# ---------------------------------------------------------------------------
# 认知状态
# ---------------------------------------------------------------------------


@router.get("/states/knowledge", response_model=KnowledgeStateListResponse)
async def list_knowledge_states(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    user_id: UUID | None = Query(None, description="管理员可指定；默认本人"),
    knowledge_point_ids: list[str] | None = Query(
        None,
        description="知识点 UUID：可逗号分隔，也可重复该参数；显式查询但无证据的知识点返回空态",
    ),
) -> KnowledgeStateListResponse:
    """账号级知识点状态列表（读时懒衰减，``mastery_prob`` 不落库）。"""

    service = _knowledge_service(request)
    target = _target_user(ctx, user_id)
    requested = _parse_uuid_list(knowledge_point_ids)
    views = await service.list_states(
        ctx, target, knowledge_point_ids=requested
    )
    now = utcnow()
    found = {view.knowledge_point_id for view in views}
    empty = [
        StateRepository.empty_view(target, knowledge_point_id, now)
        for knowledge_point_id in requested
        if knowledge_point_id not in found
    ]
    return KnowledgeStateListResponse(
        items=[_state_response(view) for view in views],
        empty=[_state_response(view) for view in empty],
    )


@router.get("/states/knowledge/{knowledge_point_id}", response_model=KnowledgeStateResponse)
async def get_knowledge_state(
    knowledge_point_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    user_id: UUID | None = Query(None, description="管理员可指定；默认本人"),
) -> KnowledgeStateResponse:
    """单个知识点状态；从未产生证据时返回 ``provisional=true`` 的空状态。"""

    service = _knowledge_service(request)
    target = _target_user(ctx, user_id)
    view = await service.get_state(ctx, target, knowledge_point_id)
    if view is None:
        view = StateRepository.empty_view(target, knowledge_point_id, utcnow())
    return _state_response(view)


@router.post(
    "/states/knowledge/{knowledge_point_id}/recompute",
    response_model=KnowledgeStateResponse,
)
async def recompute_knowledge_state(
    knowledge_point_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
    user_id: UUID | None = Query(None, description="管理员可指定；默认本人"),
) -> KnowledgeStateResponse:
    """管理端重算：从该用户的全部事件重放 A/B（不改历史行）。"""

    target = _target_user(ctx, user_id)
    if not is_admin_context(ctx):
        raise Forbidden("admin_required", "重算知识点状态需要管理员权限")
    service = _knowledge_service_impl(request)
    view = await service.recompute(ctx, target, knowledge_point_id)
    return _state_response(view)


@router.get("/states/capability", response_model=CapabilityStateListResponse)
async def list_capability_states(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    user_id: UUID | None = Query(None, description="管理员可指定；默认本人"),
) -> CapabilityStateListResponse:
    """账号级能力状态（V1 仅建表占位，通常为空）。"""

    target = _target_user(ctx, user_id)
    service = _knowledge_service_impl(request)
    rows = await service.list_capability_states(ctx, target)
    return CapabilityStateListResponse(items=rows)


# ---------------------------------------------------------------------------
# 权重依据
# ---------------------------------------------------------------------------

_WEIGHT_ROWS: tuple[dict[str, object], ...] = (
    {
        "code": EvidenceType.E1.value,
        "name": "独立作答",
        "weight": EVIDENCE_WEIGHTS_BY_CODE[EvidenceType.E1.value],
        "rationale": "锚点，独立掌握的金标准",
    },
    {
        "code": EvidenceType.E5.value,
        "name": "变式/迁移作答",
        "weight": EVIDENCE_WEIGHTS_BY_CODE[EvidenceType.E5.value],
        "rationale": "比 E1 更难、证据更稀缺，轻微折扣只因样本通常少",
    },
    {
        "code": EvidenceType.E4.value,
        "name": "延迟复测",
        "weight": EVIDENCE_WEIGHTS_BY_CODE[EvidenceType.E4.value],
        "rationale": "折扣来自记忆残留，不完全等价于首次独立",
    },
    {
        "code": EvidenceType.E6.value,
        "name": "项目/实践成果",
        "weight": EVIDENCE_WEIGHTS_BY_CODE[EvidenceType.E6.value],
        "rationale": (
            "沙箱/测试客观判分；主观成果自评按 "
            f"{E6_SUBJECTIVE_WEIGHT:.2f} 记账（step_records.objective=true 视为客观判分）"
        ),
    },
    {
        "code": EvidenceType.E2.value,
        "name": "轻提示后作答",
        "weight": EVIDENCE_WEIGHTS_BY_CODE[EvidenceType.E2.value],
        "rationale": "属「辅助下完成」，不得计入独立掌握，只进辅助统计",
    },
    {
        "code": EvidenceType.E3.value,
        "name": "引导/讲解后作答",
        "weight": EVIDENCE_WEIGHTS_BY_CODE[EvidenceType.E3.value],
        "rationale": "看过解析，仅证明已接触；永远不计入独立掌握，强制触发变式/延迟复测",
    },
)


class WeightsResponse(BaseModel):
    weights: list[dict[str, object]]
    e6_subjective_weight: float
    independent_evidence_types: list[str]
    weight_source: dict[str, str]
    notes: list[str]


@router.get("/weights", response_model=WeightsResponse)
async def get_weights(
    ctx: RequestContext = Depends(space_guard),
) -> WeightsResponse:
    """六档经验权重 + ``weight_source`` 说明，供前端展示「依据」。"""

    return WeightsResponse(
        weights=[dict(row) for row in _WEIGHT_ROWS],
        e6_subjective_weight=E6_SUBJECTIVE_WEIGHT,
        independent_evidence_types=sorted(
            item.value for item in INDEPENDENT_EVIDENCE_TYPES
        ),
        weight_source={
            "v1_prior": "V1 经验权重（非统计校准）；写入即按六档表填充",
            "degraded": "找不到合规变式题、延迟 24h 用原题复测：基础权重 − 0.10",
            "calibrated": (
                "V2 校准值：某(学科,证据类型)累计 ≥2000 条且覆盖 ≥3 个 space 后反推；"
                "V1 永不写入"
            ),
        },
        notes=[
            "hint_level_used ∈ {L2,L3,L4} 时 evidence_type 必须为 E3（含 L4）",
            "viewed_solution_before_answer=true 时不得记 E1/E4/E5",
            "E3 永远不计入独立掌握；E2 只进辅助统计（soft_evidence_weight）",
            "只有 E1/E4/E5 进入 Beta 后验；n_ind 按事件条数统计、不按权重折算",
        ],
    )


__all__ = ["router"]