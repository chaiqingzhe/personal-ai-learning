"""``/api/v1/diagnosis`` 路由（4.4 第 0/1 层）。

* 第 0 层：``POST /prior-signals`` 写入一档先验信号；``attempts`` 在首次为该
  知识点建状态行时通过注入的 ``PriorProvider`` 自动消费降级链。
* 第 1 层：会话六条路由（创建 / 读取 / 下一题 / 作答 / 停诊 / 结论）。

写路径只有 ``POST /sessions/{id}/answer`` 会落证据，且**只经 kernel
``EvidenceEventStore``**（``E1`` / ``L0``），本路由不触碰 ``attempt_events``。
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Request

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import ServiceNotFound, Unauthorized
from app.kernel.http.security import space_guard
from app.modules.diagnosis.contracts import (
    AnswerResult,
    DiagnosisService,
    DiagnosisSessionView,
    DiagnosisVerdictView,
    NextQuestionView,
    PriorSignalService,
)
from app.modules.diagnosis.schemas import (
    AnswerIn,
    AnswerOut,
    PriorSignalIn,
    PriorSignalOut,
    QuestionOut,
    SessionCreateIn,
    SessionOut,
    VerdictEntryOut,
    VerdictOut,
)

router = APIRouter()


async def require_user(ctx: RequestContext = Depends(space_guard)) -> RequestContext:
    """``space_guard`` + 用户身份（所有诊断接口都需要登录用户）。"""

    if ctx.user_id is None:
        raise Unauthorized("user_required", "该接口需要用户身份")
    return ctx


def _module_ctx(request: Request):
    return request.app.state.ctx.with_module("diagnosis")


def _service(request: Request) -> DiagnosisService:
    service = _module_ctx(request).get_service(DiagnosisService)
    if not isinstance(service, DiagnosisService):
        raise ServiceNotFound(
            "diagnosis_service_unavailable", "DiagnosisService 实现不可用"
        )
    return service


def _prior_service(request: Request) -> PriorSignalService:
    service = _module_ctx(request).get_service(PriorSignalService)
    if not isinstance(service, PriorSignalService):
        raise ServiceNotFound(
            "prior_signal_service_unavailable", "PriorSignalService 实现不可用"
        )
    return service


def _session_out(view: DiagnosisSessionView) -> SessionOut:
    return SessionOut(
        session_id=view.session_id,
        space_id=view.space_id,
        user_id=view.user_id,
        stage_tag=view.stage_tag,
        status=view.status,
        question_budget=view.question_budget,
        asked_count=view.asked_count,
        max_sessions=view.max_sessions,
        started_at=view.started_at,
        ended_at=view.ended_at,
        provisional=view.provisional,
        stopped_reason=view.stopped_reason,
        verdict=dict(view.verdict) if view.verdict is not None else None,
    )


def _question_out(view: NextQuestionView) -> QuestionOut:
    return QuestionOut(
        question_id=view.question_id,
        version=view.version,
        stem=view.stem,
        question_type=view.question_type,
        difficulty=view.difficulty,
        knowledge_point_ids=list(view.knowledge_point_ids),
        predicted_probability=view.predicted_probability,
    )


def _answer_out(result: AnswerResult) -> AnswerOut:
    return AnswerOut(
        session=_session_out(result.session),
        stopped=result.stopped,
        stop_reason=result.stop_reason,
        question_id=result.question_id,
        is_correct=result.is_correct,
        grading_source=result.grading_source,
    )


def _verdict_entry_out(view: DiagnosisVerdictView) -> VerdictEntryOut:
    return VerdictEntryOut(
        knowledge_point_id=view.knowledge_point_id,
        level=view.level,
        mastery_estimate=view.mastery_estimate,
        uncertainty=view.uncertainty,
        is_provisional=view.is_provisional,
        unstable=view.unstable,
    )


# ---------------------------------------------------------------------------
# 第 0 层
# ---------------------------------------------------------------------------


@router.post("/prior-signals", status_code=201, response_model=PriorSignalOut)
async def record_prior_signal(
    payload: PriorSignalIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> PriorSignalOut:
    assert ctx.user_id is not None  # require_user 已保证
    await _prior_service(request).record_signal(
        ctx.user_id,
        payload.knowledge_point_id,
        source=payload.source,
        payload=payload.payload,
        confidence=payload.confidence,
        version=payload.version,
    )
    return PriorSignalOut(ok=True, source=payload.source)


# ---------------------------------------------------------------------------
# 第 1 层
# ---------------------------------------------------------------------------


@router.post("/sessions", status_code=201, response_model=SessionOut)
async def create_session(
    payload: SessionCreateIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> SessionOut:
    view = await _service(request).create_session(
        ctx, stage_tag=payload.stage_tag
    )
    return _session_out(view)


@router.get("/sessions/{session_id}", response_model=SessionOut)
async def get_session(
    session_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> SessionOut:
    return _session_out(await _service(request).get_session(ctx, session_id))


@router.get("/sessions/{session_id}/next-question", response_model=QuestionOut | None)
async def next_question(
    session_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> QuestionOut | None:
    view = await _service(request).next_question(ctx, session_id)
    return _question_out(view) if view is not None else None


@router.post("/sessions/{session_id}/answer", response_model=AnswerOut)
async def answer(
    session_id: UUID,
    payload: AnswerIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> AnswerOut:
    result = await _service(request).answer(
        ctx,
        session_id,
        question_id=payload.question_id,
        is_correct=payload.is_correct,
        submitted_answer=payload.submitted_answer,
        duration_ms=payload.duration_ms,
        task_id=payload.task_id,
        tutor_session_id=payload.tutor_session_id,
    )
    return _answer_out(result)


@router.post("/sessions/{session_id}/stop", response_model=SessionOut)
async def stop_session(
    session_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> SessionOut:
    return _session_out(await _service(request).stop(ctx, session_id))


@router.get("/sessions/{session_id}/verdict", response_model=VerdictOut)
async def get_verdict(
    session_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> VerdictOut:
    session_view, entries = await _service(request).verdict(ctx, session_id)
    return VerdictOut(
        session_id=session_view.session_id,
        status=session_view.status,
        provisional=session_view.provisional,
        stopped_reason=session_view.stopped_reason,
        end_reason=session_view.stopped_reason,
        entries=[_verdict_entry_out(item) for item in entries],
    )