"""HTTP 路由；自动挂载在 ``/api/v1/cognitive``。

**只读优先**：读接口默认只返回 ``active`` 且未软删；管理接口（撤销 / 重算
请求）受 ``space_guard`` 与身份校验保护。非本人一律 404（防枚举）。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import NotFound
from app.kernel.http.security import space_guard
from app.modules.cognitive.contracts import (
    InferenceReadService,
    InferenceStatusService,
)
from app.modules.cognitive.enums import InferenceStatus, InferenceTaskType
from app.modules.cognitive.schemas import (
    CapabilitiesOut,
    CapabilityItem,
    DailyLearningRequest,
    RecomputeJobRequest,
    InferenceDetailOut,
    InferenceListOut,
    RecomputeRequest,
    RevokeRequest,
)

router = APIRouter()

CONTRACT_VERSION = "cognitive-v1"


async def require_operator(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> RequestContext:
    """作业触发只对**平台管理员**开放。

    为什么不能只用 ``space_guard``：
      * 三个 ``/jobs/*`` 会**跨该 space 内所有用户**批量读事件并写推断；
      * 任务书红线 10 明确「不跨用户批量读（授权离线评估除外）」；
      * 只校验 space_id 会让任意 member 触发全量扫描 —— 实测可为他账号写推断。

    这里以数据库 ``users.platform_role`` 为准（与 ``evaluation`` 的
    ``require_admin`` 同一套语义），失败回退 JWT 的 ``role`` claim。
    """

    from app.kernel.errors import Forbidden
    from app.modules.identity.contracts import IdentityService

    if ctx.user_id is None:
        raise Forbidden("admin_required", "认知作业是平台管理员专属能力")

    platform_role: str | None = None
    try:
        identity = request.app.state.ctx.with_module("identity").get_service(
            IdentityService
        )
        platform_role = (await identity.get_user(ctx, ctx.user_id)).platform_role
    except Exception:  # noqa: BLE001 - identity 不可用 -> role claim 兜底
        platform_role = None

    effective = platform_role if platform_role is not None else ctx.role
    if (effective or "").strip().lower() != "admin":
        raise Forbidden(
            "admin_required",
            "认知作业会跨用户批量读事件，仅平台管理员可触发",
            details={"platform_role": platform_role, "role": ctx.role},
        )
    return ctx


def inference_exposed(request: Request) -> bool:
    """推断是否允许对上层可见（任务书 14.5 影子模式）。

    **fail-closed**：settings 缺失或字段缺失一律视为「未开放」。
    """

    settings = getattr(request.app.state, "settings", None)
    if settings is None:
        return False
    return bool(getattr(settings, "cognitive_inference_exposed", False))


async def require_exposed(request: Request) -> None:
    """影子模式下读接口一律 404——**不泄露推断存在性**。"""

    if not inference_exposed(request):
        raise NotFound("inference_not_found", "推断不存在")


def _module_ctx(request: Request):
    """按仓库惯例从应用状态取模块上下文（不依赖 RequestContext）。"""

    return request.app.state.ctx.with_module("cognitive")


def _read_service(request: Request) -> InferenceReadService:
    return _module_ctx(request).get_service(InferenceReadService)


def _status_service(request: Request) -> InferenceStatusService:
    return _module_ctx(request).get_service(InferenceStatusService)


def _to_out(record) -> InferenceDetailOut:
    uncertainty = record.uncertainty
    sufficiency = record.evidence_sufficiency
    model = record.model
    return InferenceDetailOut(
        inference_id=record.inference_id,
        task_type=record.task_type.value,
        subject_type=record.subject.type,
        subject_id=record.subject.id,
        output_mode=record.output_mode.value,
        evidence_stage=record.evidence_stage.value,
        abstain_reason=(
            record.abstain_reason.value if record.abstain_reason else None
        ),
        result_kind=(
            record.value.result_kind.value if record.value is not None else None
        ),
        value=(
            record.value.model_dump(mode="json")
            if record.value is not None
            else None
        ),
        uncertainty={
            "calibration": uncertainty.calibration.model_dump(mode="json"),
            "coverage_note": uncertainty.coverage_note,
            "method_note": uncertainty.method_note,
        },
        evidence_sufficiency=sufficiency.model_dump(mode="json"),
        caveats=list(record.caveats),
        model={
            "model_name": model.model_name,
            "model_version": model.model_version,
            "feature_version": model.feature_version,
            "algorithm_version": model.algorithm_version,
            "schema_version": model.schema_version,
        },
        as_of=record.as_of,
        computed_at=record.computed_at,
        status=record.status.value,
        status_reason=record.status_reason,
        recompute_state=record.recompute_state.value,
        deleted_at=record.deleted_at,
    )


@router.get("/ping")
async def ping(
    ctx: RequestContext = Depends(space_guard),
) -> dict[str, str | None]:
    """模块存活探针。"""

    return {
        "module": "cognitive",
        "status": "ok",
        "space_id": str(ctx.space_id) if ctx.space_id else None,
    }


@router.get("/capabilities", response_model=CapabilitiesOut)
async def capabilities(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> CapabilitiesOut:
    """能力协商：如实标注哪些数据源未就绪。"""

    return CapabilitiesOut(
        contract_version=CONTRACT_VERSION,
        task_types=[
            CapabilityItem(
                name=InferenceTaskType.TASK_COMPLETION_PROBABILITY.value,
                status="supported",
                note="已接入每日学习：经 planning 只读门面 temp-planning-facade-v1 "
                "读取开放任务，逐任务产出完成概率；due_at 缺失时显式 "
                "abstained(censoring_unavailable)。限制：①该门面是临时实现"
                "（PP-001 未落地）；②收缩强度 M 未经真实任务数据标定；"
                "③校准状态由 CalibrationMonitor 按实际表现判定："
                "ECE>0.05 或**欠覆盖**（coverage<0.82）即降级为 uncalibrated"
                "（只给区间或拒绝）；过覆盖属保守方向，只提示不降级",
            ),
            CapabilityItem(
                name=InferenceTaskType.BEHAVIOR_PATTERN.value,
                status="supported",
                note="已实现四维分层统计 + Wilson 区间，由每日学习作业产出；"
                "限制：无变更流（MR-5/MR-6）→ 证据被更正时不会自动失效；"
                "输出恒带 descriptive_not_causal",
            ),
            CapabilityItem(
                name=InferenceTaskType.CHANGE_SIGNAL.value,
                status="supported",
                note="已实现 CUSUM(k=0.15,h=15) + 双窗口 z 检测，"
                "由每日学习作业产出；只报「变了」，不报原因（cause_unknown）",
            ),
            CapabilityItem(
                name=InferenceTaskType.PREFERENCE.value,
                status="unsupported",
                note="V1 预留：需业务埋点提案后才能实现",
            ),
            CapabilityItem(
                name=InferenceTaskType.STRATEGY_EFFECT_READOUT.value,
                status="unsupported",
                note="V1 暂缓：观察性数据不能做因果，需随机化设计",
            ),
            CapabilityItem(
                name=InferenceTaskType.MEMORY_VALUE_HINT.value,
                status="unsupported",
                note="V1 仅预留字段位",
            ),
            CapabilityItem(
                name=InferenceTaskType.PRIORITY_HINT.value,
                status="unsupported",
                note="V1 仅预留字段位",
            ),
        ],
        sources=[
            CapabilityItem(
                name="attempt_events",
                status="degraded",
                note="认知侧只读镜像 temp-event-facade-v1 投影 14 列"
                "（含 hint_level_used/duration_ms/corrects_attempt_id/is_retest）；"
                "仍缺 occurred_at/payload_hash/event_schema_version，"
                "且该门面是临时实现，需 CP-001 换成记忆侧 MR-1",
            ),
            CapabilityItem(
                name="planning_public_contract",
                status="unsupported",
                note="planning/contracts.py 只有 create_task/create_retest_task，"
                "无任何读取接口",
            ),
            CapabilityItem(
                name="memory_change_feed",
                status="unsupported",
                note="MR-5/MR-6 未实现，capability_unsupported 语义尚未落地，"
                "证据悬空风险未闭环",
            ),
        ],
        notes=[
            "契约状态：proposed-baseline（无对方主 Agent 审核记录；"
            "CP-006 的 stale->active 迁移尚无对方审核）",
            "V1 不产出权威掌握度（DP-6 默认口径）",
            "调度现状：daily-learning 与 recompute 均为手动端点/脚本触发，"
            "**未接入 ARQ 或 DB 轮询**，闭环没有心跳",
            "校准现状：CalibrationMonitor 从台账回填 outcome、算分层 ECE/覆盖率；"
            "ECE 超限或欠覆盖则自动降级（uncalibrated→只给区间或拒绝）；"
            "过覆盖视为保守、仅提示。注意 insufficient_data 在作业层降级为 "
            "uncalibrated（否则校准样本永远长不出来）",
            "参数学习现状：learning/ 下的调参/校准/BKT 代码存在，"
            "但属 **AL2（拟合）且当前未授权**——闸门默认关闭"
            "（APP_COGNITIVE_LEARNING_ENABLED=0），learned_params.json "
            "不会被加载，全部使用内置常量",
            (
                "影子模式：开启（推断只写台账，读接口返回 404）"
                if not inference_exposed(request)
                else "影子模式：关闭（推断对上层可见）"
            ),
        ],
    )


@router.get("/metrics")
async def metrics_endpoint(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> dict[str, object]:
    """模块指标快照（运维可见）。

    **不受影子模式影响**：指标只有聚合计数（active 数、弃权占比、stale 积压、
    失败数、消费者死信与滞后），不含任何推断内容、主体 ID 或证据，因此不挂
    ``require_exposed``。影子期恰恰最需要它——「跑着但有问题」只能靠计数发现。

    ``healthy=false`` 表示已触发 ``metrics.py`` 里的告警规则；``alerts`` 里每
    条文案以规则名开头，便于 grep 与前端分组。空库（未迁移）返回全 0 快照且
    ``healthy=true``，不会把新环境打成红色。
    """

    from app.modules.cognitive.metrics import MetricsCollector

    snapshot = await MetricsCollector(request.app.state.db).snapshot()
    return snapshot.as_dict()


@router.get("/inferences", response_model=InferenceListOut)
async def list_inferences(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    _: None = Depends(require_exposed),
    task_type: str | None = Query(default=None),
    subject_type: str | None = Query(default=None),
    subject_id: str | None = Query(default=None),
    status: list[str] | None = Query(default=None, description="默认只返回 active"),
    computed_after: datetime | None = Query(default=None),
    computed_before: datetime | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> InferenceListOut:
    """列出推断（默认只返回 ``active`` 且未软删）。"""

    service = _read_service(request)
    parsed_task: InferenceTaskType | None = None
    if task_type:
        parsed_task = InferenceTaskType(task_type)
    statuses: Sequence[InferenceStatus] = (
        tuple(InferenceStatus(item) for item in status)
        if status
        else (InferenceStatus.ACTIVE,)
    )
    page = await service.list_inferences(
        ctx,
        task_type=parsed_task,
        subject_type=subject_type,
        subject_id=subject_id,
        status_in=statuses,
        computed_after=computed_after,
        computed_before=computed_before,
        cursor=cursor,
        limit=limit,
    )
    items = [_to_out(record) for record in page.items]
    return InferenceListOut(
        items=items, next_cursor=page.next_cursor, count=len(items)
    )


@router.get("/inferences/{inference_id}", response_model=InferenceDetailOut)
async def get_inference(
    inference_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
    _: None = Depends(require_exposed),
) -> InferenceDetailOut:
    """读取单条推断；非本人或已软删返回 404。"""

    service = _read_service(request)
    record = await service.get_inference(ctx, inference_id=inference_id)
    if record is None:
        raise NotFound("inference_not_found", "推断不存在")
    return _to_out(record)


@router.post("/inferences/{inference_id}/revoke", response_model=InferenceDetailOut)
async def revoke_inference(
    inference_id: UUID,
    payload: RevokeRequest,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> InferenceDetailOut:
    """撤销推断（终态，不可恢复为 active）。"""

    service = _status_service(request)
    record = await service.request_revoke(
        ctx, inference_id=inference_id, reason=payload.reason
    )
    return _to_out(record)


@router.post(
    "/inferences/{inference_id}/recompute", response_model=InferenceDetailOut
)
async def recompute_inference(
    inference_id: UUID,
    payload: RecomputeRequest,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> InferenceDetailOut:
    """登记重算请求（只置 ``recompute_state=requested``）。"""

    service = _status_service(request)
    record = await service.request_recompute(
        ctx, inference_id=inference_id, reason=payload.reason
    )
    return _to_out(record)


@router.post("/jobs/daily-learning")
async def run_daily_learning(
    request: Request,
    payload: DailyLearningRequest,
    ctx: RequestContext = Depends(require_operator),
) -> dict[str, object]:
    """手动触发一轮「每日学习」（运维 / 测试入口）。

    生产调度应复用现有 DB 轮询或 ARQ，**不新增队列**（任务书 16 章）。
    本端点只做「显式触发」，不改变任何业务状态，只写推断台账。
    """

    from app.kernel.db.database import Database  # noqa: F401
    from app.modules.cognitive.jobs import DailyLearningJob

    job = DailyLearningJob(request.app.state.db)
    report = await job.run(
        dry_run=payload.dry_run,
        limit_users=payload.limit_users,
        events_per_user=payload.events_per_user,
    )
    return report.as_dict()


@router.post("/jobs/recompute")
async def run_recompute(
    request: Request,
    payload: RecomputeJobRequest,
    ctx: RequestContext = Depends(require_operator),
) -> dict[str, object]:
    """手动触发一轮批量重算（收口 stale）。

    只处理状态，不学新数据。日常应通过 ``/jobs/daily-cycle`` 一次跑完。
    """

    from app.modules.cognitive.recompute import RecomputeJob

    job = RecomputeJob(request.app.state.db)
    report = await job.run(
        dry_run=payload.dry_run,
        limit_users=payload.limit_users,
        events_per_user=payload.events_per_user,
    )
    return report.as_dict()


@router.post("/jobs/daily-cycle")
async def run_daily_cycle_endpoint(
    request: Request,
    payload: RecomputeJobRequest,
    ctx: RequestContext = Depends(require_operator),
) -> dict[str, object]:
    """跑一个完整认知周期：学习 → 收口 stale。

    **这是「每天自动学习」的唯一推荐入口**。cron / systemd timer / 现有
    ARQ worker 都应该只调这一个；它内部保证「先学习、后重算」的顺序。

    返回 ``healthy=false`` 表示本轮有失败或残留 stale，需要人工介入。
    """

    from app.modules.cognitive.cycle import run_daily_cycle

    report = await run_daily_cycle(
        request.app.state.db,
        dry_run=payload.dry_run,
        limit_users=payload.limit_users,
        events_per_user=payload.events_per_user,
    )
    return report.as_dict()
