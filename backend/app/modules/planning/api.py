"""HTTP routes mounted at ``/api/v1/planning``.

Identity always comes from :class:`RequestContext` (``space_guard``); request
bodies never carry ``user_id``. The only exception is the read-only
``GET /due?user_id=`` debug parameter, which must match the caller.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.selector import (
    QuestionCandidate,
    SelectionLimits,
)
from app.kernel.contracts.scheduler import ReviewCandidate
from app.kernel.errors import Forbidden, ValidationFailed
from app.kernel.http.security import require_user, space_guard
from app.modules.planning import container
from app.modules.planning.capacity import candidate_category
from app.modules.planning.container import PlanningBundle
from app.modules.planning.domain import ALL_CATEGORIES, ensure_utc
from app.modules.planning.intervals import normalize_intervals, normalize_scale
from app.modules.planning.models import AccountabilityEvent, ExamDate, Goal, Plan
from app.modules.planning.ranking import normalize_weights
from app.modules.planning.schemas import (
    AccountabilityEventOut,
    AqseConfigOut,
    CapacityAllocateIn,
    CapacityAllocateOut,
    CapacityCandidateOut,
    CapacityOut,
    DueTaskOut,
    ExamCreate,
    ExamOut,
    GoalCreate,
    GoalOut,
    GoalPatch,
    LoadStatusOut,
    PlanCreate,
    PlanOut,
    PlanPatch,
    ReviewScheduleIn,
    ReviewScheduleOut,
    ScheduleFromStateIn,
    SchedulerConfigOut,
    SelectedQuestionOut,
    SelectionIn,
    SelectionOut,
    TaskCompleteIn,
    TaskCreate,
    TaskOut,
    TaskPatch,
    TaskPostponeOut,
    TaskRenegotiateIn,
    TaskRenegotiateOut,
)
from app.modules.planning.selector import (
    DEFAULT_FORMAL_QUALITY_GRADES,
    DEFAULT_FORMAL_TASK_TYPES,
)
from app.modules.planning.tasks import PlanningService

router = APIRouter()

DEFAULT_STUDY_WEEKDAYS: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7)


def _bundle(request: Request) -> PlanningBundle:
    module_ctx = request.app.state.ctx.with_module("planning")
    return container.build_bundle(module_ctx)


def _require_user(ctx: RequestContext) -> UUID:
    if ctx.user_id is None:
        raise ValidationFailed("identity_required", "该接口需要用户身份")
    return ctx.user_id


def _goal_out(goal: Goal) -> GoalOut:
    return GoalOut(
        id=goal.id,
        space_id=goal.space_id,
        user_id=goal.user_id,
        title=goal.title,
        description=goal.description,
        goal_type=goal.goal_type,
        usage=getattr(goal, "usage", None) or "study",
        priority=goal.priority,
        target_date=goal.target_date,
        status=goal.status,
        parent_goal_id=goal.parent_goal_id,
        metadata=dict(goal.meta or {}),
        schema_version=goal.schema_version,
        created_at=ensure_utc(goal.created_at),
        updated_at=ensure_utc(goal.updated_at),
    )


def _task_out(task: Any) -> TaskOut:
    return TaskOut(
        task_id=task.task_id,
        user_id=task.user_id,
        title=task.title,
        task_type=task.task_type,
        due_at=task.due_at,
        status=task.status,
        payload=dict(task.payload or {}),
    )


def _plan_out(plan: Plan) -> PlanOut:
    return PlanOut(
        id=plan.id,
        space_id=plan.space_id,
        user_id=plan.user_id,
        goal_id=plan.goal_id,
        title=plan.title,
        start_date=plan.start_date,
        end_date=plan.end_date,
        status=plan.status,
        config=dict(plan.config or {}),
        schema_version=plan.schema_version,
        created_at=ensure_utc(plan.created_at),
        updated_at=ensure_utc(plan.updated_at),
    )


@router.get("/ping")
async def ping(ctx: RequestContext = Depends(space_guard)) -> dict[str, str | None]:
    """Smoke route proving the module is mounted and the guard works."""

    return {
        "module": "planning",
        "status": "ok",
        "space_id": str(ctx.space_id) if ctx.space_id else None,
    }


# ---------------------------------------------------------------------- goals
@router.get("/goals", response_model=list[GoalOut])
async def list_goals(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    goal_status: str | None = Query(default=None, alias="status"),
    usage: str | None = Query(default=None),
) -> list[GoalOut]:
    service = _bundle(request).service
    return [
        _goal_out(item)
        for item in await service.list_goals(ctx, status=goal_status, usage=usage)
    ]


@router.post("/goals", response_model=GoalOut, status_code=status.HTTP_201_CREATED)
async def create_goal(
    body: GoalCreate,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> GoalOut:
    service = _bundle(request).service
    goal = await service.create_goal(ctx, body.model_dump())
    return _goal_out(goal)


@router.patch("/goals/{goal_id}", response_model=GoalOut)
async def update_goal(
    goal_id: UUID,
    body: GoalPatch,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> GoalOut:
    service = _bundle(request).service
    values = body.model_dump(exclude_unset=True)
    goal = await service.update_goal(ctx, goal_id, values)
    return _goal_out(goal)


@router.post("/goals/{goal_id}/archive", response_model=GoalOut)
async def archive_goal(
    goal_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> GoalOut:
    service = _bundle(request).service
    goal = await service.archive_goal(ctx, goal_id)
    return _goal_out(goal)


# ---------------------------------------------------------------------- plans
@router.get("/plans", response_model=list[PlanOut])
async def list_plans(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    plan_status: str | None = Query(default=None, alias="status"),
) -> list[PlanOut]:
    service = _bundle(request).service
    return [_plan_out(item) for item in await service.list_plans(ctx, status=plan_status)]


@router.post("/plans", response_model=PlanOut, status_code=status.HTTP_201_CREATED)
async def create_plan(
    body: PlanCreate,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> PlanOut:
    service = _bundle(request).service
    plan = await service.create_plan(ctx, body.model_dump())
    return _plan_out(plan)


@router.patch("/plans/{plan_id}", response_model=PlanOut)
async def update_plan(
    plan_id: UUID,
    body: PlanPatch,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> PlanOut:
    service = _bundle(request).service
    values = body.model_dump(exclude_unset=True)
    plan = await service.update_plan(ctx, plan_id, values)
    return _plan_out(plan)


@router.post("/plans/{plan_id}/archive", response_model=PlanOut)
async def archive_plan(
    plan_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> PlanOut:
    service = _bundle(request).service
    plan = await service.archive_plan(ctx, plan_id)
    return _plan_out(plan)


# ---------------------------------------------------------------------- tasks
@router.get("/tasks", response_model=list[TaskOut])
async def list_tasks(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    task_status: str | None = Query(default=None, alias="status"),
    due_before: datetime | None = Query(default=None),
) -> list[TaskOut]:
    service = _bundle(request).service
    tasks = await service.list_tasks(ctx, status=task_status, due_before=due_before)
    return [_task_out(task) for task in tasks]


@router.get("/tasks/today", response_model=list[TaskOut])
async def list_tasks_today(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> list[TaskOut]:
    service = _bundle(request).service
    tasks = await service.tasks_today(ctx)
    return [_task_out(task) for task in tasks]


@router.post("/tasks", response_model=TaskOut, status_code=status.HTTP_201_CREATED)
async def create_task(
    body: TaskCreate,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> TaskOut:
    user_id = _require_user(ctx)
    service = _bundle(request).service
    task = await service.create_task(
        ctx,
        user_id=user_id,
        title=body.title,
        task_type=body.task_type,
        due_at=body.due_at,
        payload=body.payload,
        plan_id=body.plan_id,
        goal_id=body.goal_id,
    )
    return _task_out(task)


@router.patch("/tasks/{task_id}", response_model=TaskOut)
async def update_task(
    task_id: UUID,
    body: TaskPatch,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> TaskOut:
    service = _bundle(request).service
    values = body.model_dump(exclude_unset=True)
    task = await service.update_task(ctx, task_id, values)
    return _task_out(task)


@router.post("/tasks/{task_id}/complete", response_model=TaskOut)
async def complete_task(
    task_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
    body: TaskCompleteIn | None = None,
) -> TaskOut:
    service = _bundle(request).service
    duration_sec = body.duration_sec if body is not None and body.duration_sec else None
    task = await service.complete_task(ctx, task_id, duration_sec=duration_sec)
    return _task_out(task)


@router.post("/tasks/{task_id}/postpone", response_model=TaskPostponeOut)
async def postpone_task(
    task_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
    reason: str = Query(default="user"),
) -> TaskPostponeOut:
    service = _bundle(request).service
    task, needs_renegotiation = await service.postpone_task(
        ctx, task_id, reason=reason
    )
    return TaskPostponeOut(
        task=_task_out(task),
        target_due_at=task.due_at,
        postponed_count=int((task.payload or {}).get("postponed_count", 0)),
        load_renegotiation_required=needs_renegotiation,
    )


@router.post("/tasks/{task_id}/renegotiate", response_model=TaskRenegotiateOut)
async def renegotiate_task(
    task_id: UUID,
    body: TaskRenegotiateIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> TaskRenegotiateOut:
    """任务再协商三选项（6.3）：顺延 / 减量 / 放弃；三种都写督促事件。"""

    service = _bundle(request).service
    outcome = await service.renegotiate_task(
        ctx, task_id, choice=body.choice, note=body.note
    )
    return TaskRenegotiateOut(
        task=_task_out(outcome.task),
        choice=outcome.choice,
        note=outcome.note,
        event_kind=outcome.event_kind,
        accountability_event_id=outcome.event_id,
        target_due_at=outcome.target_due_at,
        target_count=outcome.target_count,
        postponed_count=outcome.postponed_count,
        load_renegotiation_required=outcome.load_renegotiation_required,
    )


# --------------------------------------------------------------- load / 督促
@router.get("/load/status", response_model=LoadStatusOut)
async def load_status(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> LoadStatusOut:
    """负荷保护状态（6.6）：连续低完成/达标天数、是否降载、原因。

    读取是幂等的：只有在「连续 3 天低完成」且尚未按当前序列降载时才会写账本。
    """

    _require_user(ctx)
    service = _bundle(request).service
    status = await service.load_status(ctx)
    return LoadStatusOut(**status)


@router.get("/accountability", response_model=list[AccountabilityEventOut])
async def list_accountability(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    days: int | None = Query(default=None, ge=1, le=365),
    kind: str | None = Query(default=None),
) -> list[AccountabilityEventOut]:
    """督促事件列表（6.6）：顺延 / 放弃 / 低完成 / 提醒，可按天数与类型过滤。"""

    _require_user(ctx)
    service = _bundle(request).service
    events = await service.list_accountability(ctx, days=days, kind=kind)
    return [_accountability_out(event) for event in events]


def _accountability_out(event: AccountabilityEvent) -> AccountabilityEventOut:
    return AccountabilityEventOut(
        id=event.id,
        space_id=event.space_id,
        user_id=event.user_id,
        kind=event.kind,
        payload=dict(event.payload or {}),
        created_at=ensure_utc(event.created_at),
    )


# ------------------------------------------------------------------- capacity
@router.get("/capacity/today", response_model=CapacityOut)
async def capacity_today(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> CapacityOut:
    bundle = _bundle(request)
    snapshot = await bundle.service.capacity_today(ctx)
    user_id = _require_user(ctx)
    capacity = bundle.scheduler.capacity_config(ctx)
    ledger = snapshot.time_ledger
    return CapacityOut(
        day=snapshot.day,
        user_id=user_id,
        allocated_new=snapshot.entry.allocated_new,
        allocated_review=snapshot.entry.allocated_review,
        allocated_other=snapshot.entry.allocated_other,
        total=snapshot.entry.total,
        used_minutes=snapshot.used_minutes,
        quota=snapshot.quota,
        remaining=snapshot.remaining,
        caps={
            **{
                key: value
                for key, value in capacity.items()
                if key != "default_item_seconds"
            },
            "default_item_seconds": dict(capacity["default_item_seconds"]),
            "daily_quota": snapshot.quota,
        },
        daily_minutes=ledger.daily_minutes if ledger else 0,
        weighted_avg_sec=ledger.weighted_avg_sec if ledger else 0.0,
        completion_factor=ledger.completion_factor if ledger else 0.0,
        raw_capacity=ledger.raw_capacity if ledger else 0,
        cap_sum=ledger.cap_sum if ledger else 0,
        exam_date=snapshot.exam_date,
        days_to_exam=snapshot.days_to_exam,
    )


@router.post("/capacity/allocate", response_model=CapacityAllocateOut)
async def capacity_allocate(
    body: CapacityAllocateIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> CapacityAllocateOut:
    bundle = _bundle(request)
    user_id = _require_user(ctx)
    candidates = None
    if body.candidates is not None:
        candidates = [
            _review_candidate(item, user_id=user_id) for item in body.candidates
        ]
    report = await bundle.service.capacity_allocate(
        ctx,
        candidates=candidates,
        quota=body.quota,
        daily_minutes=body.daily_minutes,
        exam_date=body.exam_date,
    )
    now = datetime.now(UTC)
    ledger = report.time_ledger
    return CapacityAllocateOut(
        ledger=_capacity_out(report, bundle, ctx),
        allocated=[
            _candidate_out(item, now=now) for item in report.outcome.allocated
        ],
        deferred=[
            _candidate_out(item, now=now) for item in report.outcome.deferred
        ],
        counts=dict(report.outcome.counts),
        quota=report.outcome.quota,
        weekly_ability_count=report.weekly_ability_count,
        exam_prep_ratio=report.outcome.exam_prep_ratio,
        replayed=report.replayed,
        time_ledger=ledger.as_dict() if ledger is not None else {},
    )


def _review_candidate(item: Any, *, user_id: UUID) -> ReviewCandidate:
    metadata: dict[str, Any] = {}
    if item.category and item.category in ALL_CATEGORIES:
        metadata["category"] = item.category
    return ReviewCandidate(
        user_id=user_id,
        knowledge_point_id=item.knowledge_point_id,
        due_at=item.due_at,
        priority=float(item.priority),
        question_ids=tuple(item.question_ids),
        metadata=metadata,
    )


def _candidate_out(candidate: ReviewCandidate, *, now: datetime) -> CapacityCandidateOut:
    metadata = candidate.metadata if isinstance(candidate.metadata, dict) else {}
    return CapacityCandidateOut(
        knowledge_point_id=candidate.knowledge_point_id,
        due_at=candidate.due_at,
        priority=float(candidate.priority),
        category=candidate_category(candidate, now=now),
        task_id=str(metadata["task_id"]) if metadata.get("task_id") else None,
    )


def _capacity_out(report: Any, bundle: PlanningBundle, ctx: RequestContext) -> CapacityOut:
    ledger = report.time_ledger
    return CapacityOut(
        day=report.entry.day,
        user_id=report.entry.user_id,
        allocated_new=report.entry.allocated_new,
        allocated_review=report.entry.allocated_review,
        allocated_other=report.entry.allocated_other,
        total=report.entry.total,
        used_minutes=report.used_minutes,
        quota=report.outcome.quota,
        remaining=max(0, report.outcome.quota - report.entry.total),
        caps=bundle.scheduler.capacity_config(ctx),
        daily_minutes=ledger.daily_minutes if ledger else 0,
        weighted_avg_sec=ledger.weighted_avg_sec if ledger else 0.0,
        completion_factor=ledger.completion_factor if ledger else 0.0,
        raw_capacity=ledger.raw_capacity if ledger else 0,
        cap_sum=ledger.cap_sum if ledger else 0,
        exam_date=report.exam_date,
        days_to_exam=report.days_to_exam,
    )


# --------------------------------------------------------------------- exams
def _exam_out(exam: ExamDate) -> ExamOut:
    return ExamOut(
        id=exam.id,
        space_id=exam.space_id,
        user_id=exam.user_id,
        subject=exam.subject,
        exam_date=exam.exam_date,
        note=exam.note,
        created_at=ensure_utc(exam.created_at),
    )


@router.get("/exams", response_model=list[ExamOut])
async def list_exams(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    subject: str | None = Query(default=None),
) -> list[ExamOut]:
    service = _bundle(request).service
    return [
        _exam_out(item)
        for item in await service.list_exams(ctx, subject=subject)
    ]


@router.post(
    "/exams", response_model=ExamOut, status_code=status.HTTP_201_CREATED
)
async def create_exam(
    body: ExamCreate,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> ExamOut:
    service = _bundle(request).service
    exam = await service.create_exam(
        ctx,
        subject=body.subject,
        exam_date=body.exam_date,
        note=body.note,
    )
    return _exam_out(exam)


@router.delete("/exams/{exam_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_exam(
    exam_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> None:
    service = _bundle(request).service
    await service.delete_exam(ctx, exam_id)
    return None


# ----------------------------------------------------------------- scheduling
@router.post("/schedule/review", response_model=ReviewScheduleOut)
async def schedule_review(
    body: ReviewScheduleIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> ReviewScheduleOut:
    user_id = _require_user(ctx)
    schedule = await _bundle(request).review.schedule(
        ctx,
        user_id=user_id,
        knowledge_point_id=body.knowledge_point_id,
        now=body.base,
        step=body.step,
        reason=body.reason,
        event=body.event,
    )
    return ReviewScheduleOut(
        user_id=schedule.user_id,
        knowledge_point_id=schedule.knowledge_point_id,
        next_review_at=schedule.next_review_at,
        step=schedule.step,
        reason=schedule.reason,
        algorithm=schedule.algorithm,
        version=schedule.version,
    )


@router.get("/due", response_model=list[DueTaskOut])
async def due_tasks(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    user_id: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> list[DueTaskOut]:
    if user_id is not None and user_id != ctx.user_id:
        raise Forbidden("identity_mismatch", "只能查询自己的到期任务")
    tasks = await _bundle(request).service.due_tasks(ctx, user_id=user_id, limit=limit)
    return [
        DueTaskOut(
            task_id=task.task_id,
            knowledge_point_id=task.payload.get("knowledge_point_id"),
            due_at=task.due_at,
            task_type=task.task_type,
            status=task.status,
            source="state" if task.payload.get("scheduled_from") == "state" else "task",
        )
        for task in tasks
    ]


@router.post("/schedule/from-state")
async def schedule_from_state(
    body: ScheduleFromStateIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> dict[str, Any]:
    """把 ``user_knowledge_states.next_review_at`` 落成 review 任务（幂等）。

    给定时任务/管理端用的确定性入口；作答主链路只负责 24h 内的复习任务。
    """

    service = _bundle(request).service
    created = await service.schedule_from_state(ctx, days=body.days)
    return {
        "created": len(created),
        "tasks": [_task_out(task).model_dump(mode="json") for task in created],
    }


# ----------------------------------------------------------------- selection
@router.post("/selection/next", response_model=SelectionOut)
async def selection_next(
    body: SelectionIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> SelectionOut:
    bundle = _bundle(request)
    selector = bundle.selector
    stage = selector.active_stage(ctx)
    considered: list[QuestionCandidate] = []
    if bundle.question_bank is not None and stage:
        infos = await bundle.question_bank.list_candidates(
            ctx,
            stage_tag=stage,
            knowledge_point_ids=tuple(body.knowledge_point_ids),
            limit=200,
        )
        for info in infos:
            considered.append(
                QuestionCandidate(
                    question_id=info.question_id,
                    difficulty=float(getattr(info, "difficulty", 0.0) or 0.0),
                    knowledge_point_ids=tuple(
                        getattr(info, "knowledge_point_ids", ()) or ()
                    ),
                    stage_tag=getattr(info, "stage_tag", None),
                    quality_grade=getattr(info, "quality_grade", None),
                    statistical_difficulty=getattr(
                        info, "statistical_difficulty", None
                    ),
                    metadata={
                        "question_type": getattr(info, "question_type", None),
                        "version": getattr(info, "version", None),
                        "stem": getattr(info, "stem", None),
                    },
                )
            )
    low, high = (
        body.difficulty_range if body.difficulty_range is not None else (0.0, 1.0)
    )
    limits = SelectionLimits(
        count=body.count,
        difficulty_range=(float(low), float(high)),
        max_per_knowledge_point=body.max_per_knowledge_point,
        exclude_question_ids=frozenset(body.exclude_question_ids),
        extra={"task_type": body.task_type},
    )
    selected = await bundle.selector.select(ctx, considered, limits=limits)
    return SelectionOut(
        task_type=body.task_type,
        considered=len(considered),
        questions=[
            SelectedQuestionOut(
                question_id=item.question_id,
                score=item.score,
                reason=item.reason,
                metadata=dict(item.metadata or {}),
            )
            for item in selected
        ],
    )


# -------------------------------------------------------------------- config
@router.get("/aqse/config", response_model=AqseConfigOut)
async def aqse_config(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> AqseConfigOut:
    bundle = _bundle(request)
    cfg = bundle.selector.aqse_config(ctx)
    weights = normalize_weights(cfg.get("weights"))
    configured_range = cfg.get("difficulty_range") or [0.0, 1.0]
    try:
        low, high = float(configured_range[0]), float(configured_range[1])
    except (TypeError, ValueError, IndexError):
        low, high = 0.0, 1.0
    return AqseConfigOut(
        space_id=ctx.space_id,
        config=cfg,
        weights=weights,
        difficulty_range=[low, high],
        max_per_knowledge_point=int(cfg.get("max_per_knowledge_point", 3)),
        formal_task_types=[
            str(item)
            for item in (cfg.get("formal_task_types") or DEFAULT_FORMAL_TASK_TYPES)
        ],
        formal_quality_grades=[
            str(item)
            for item in (
                getattr(ctx, "allowed_quality_grades", None)
                or cfg.get("formal_quality_grades")
                or DEFAULT_FORMAL_QUALITY_GRADES
            )
        ],
        cooldown_rounds=int(cfg.get("cooldown_rounds", 0) or 0),
    )


@router.get("/scheduler/config", response_model=SchedulerConfigOut)
async def scheduler_config(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> SchedulerConfigOut:
    bundle = _bundle(request)
    section = bundle.scheduler.scheduler_config(ctx)
    intervals = normalize_intervals(section.get("intervals_days"))
    scale = normalize_scale(section.get("interval_scale", 1.0))
    weekdays = section.get("study_weekdays")
    if not isinstance(weekdays, (list, tuple)) or not weekdays:
        weekdays = list(DEFAULT_STUDY_WEEKDAYS)
    return SchedulerConfigOut(
        space_id=ctx.space_id,
        intervals_days=list(intervals),
        interval_scale=scale,
        prereq_floor=float(section.get("prereq_floor", 0.35)),
        study_weekdays=[int(item) for item in weekdays],
        scheduler_algorithm=str(
            section.get("scheduler_algorithm", bundle.scheduler.algorithm)
        ),
        scheduler_version=str(section.get("scheduler_version", bundle.scheduler.version)),
        scheduler_poc_enabled=bundle.scheduler.poc_enabled(ctx),
        capacity=bundle.scheduler.capacity_config(ctx),
    )