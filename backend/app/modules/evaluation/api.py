"""HTTP 路由；自动挂载在 ``/api/v1/evaluation``。

只有两个业务接口 + 一个探活：

* ``GET  /baselines`` —— 列出本地基线、三档口径与可选后端可用性（不带
  任何训练/推理动作，不会 import 可选库）；
* ``POST /run``       —— admin 专属，跑一次离线评估并返回报告；
* ``GET  /ping``      —— 冒烟，确认模块已挂载。

**没有**上传、下载、文件浏览类接口：评估数据要么来自库（按 space 隔离），
要么由调用方以 inline 记录提供；本地文件只走 CLI。这条边界是刻意设计的。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, status

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import Forbidden, ServiceNotFound
from app.kernel.http.security import space_guard
from app.modules.evaluation.adapters import describe_backends
from app.modules.evaluation.contracts import (
    METRICS_VERSION,
    RUNNER_VERSION,
    EvaluationRunner,
)
from app.modules.evaluation.runner import OfflineEvaluationRunner
from app.modules.evaluation.schemas import (
    BaselinesOut,
    EvaluationReportOut,
    EvaluationRequestIn,
)

router = APIRouter()

RequireContext = Annotated[RequestContext, Depends(space_guard)]


async def require_admin(request: Request, ctx: RequireContext) -> RequestContext:
    """离线评估只对**平台管理员**开放（项目书 7.6：离线影子评估，非生产链路）。

    JWT 的 ``role`` claim 只携带 space 成员角色，正常签发永远不会是 ``admin``，
    只看它会让真实管理员进不去。这里以数据库 ``users.platform_role`` 为准（S2），
    并保留 ``ctx`` 的 space_id 供评估数据按 space 隔离。
    """

    from app.modules.identity.contracts import IdentityService

    if ctx.user_id is None:
        raise Forbidden("admin_required", "离线评估是平台管理员专属能力")

    # 以数据库 platform_role 为准（S2）；查库失败（如 dev-header 用户不在
    # 库中、identity 未注册）时回退到 JWT 的 role claim，与 platform 模块
    # 的 _ensure_admin 保持同一套语义。只经 contracts 跨模块取服务。
    platform_role: str | None = None
    try:
        identity = request.app.state.ctx.with_module("identity").get_service(
            IdentityService
        )
        platform_role = (await identity.get_user(ctx, ctx.user_id)).platform_role
    except Exception:  # noqa: BLE001 - identity 不可用 → role claim 兜底
        platform_role = None

    effective_role = platform_role if platform_role is not None else ctx.role
    if (effective_role or "").strip().lower() != "admin":
        raise Forbidden(
            "admin_required",
            "离线评估是平台管理员专属能力；请在管理员会话里执行",
            details={"platform_role": platform_role, "role": ctx.role},
        )
    return ctx


AdminContext = Annotated[RequestContext, Depends(require_admin)]


def _runner(request: Request) -> EvaluationRunner:
    """优先用 startup 注册的单例，退回按 app 数据库临时构造。"""

    try:
        return request.app.state.ctx.with_module("evaluation").get_service(
            EvaluationRunner
        )
    except ServiceNotFound:  # pragma: no cover - startup 一定会注册
        return OfflineEvaluationRunner(request.app.state.db)


@router.get("/ping")
async def ping(ctx: RequireContext) -> dict[str, str | None]:
    """冒烟路由：证明模块已挂载且 space guard 生效。"""

    return {
        "module": "evaluation",
        "status": "ok",
        "mode": "offline",
        "metrics_version": METRICS_VERSION,
        "runner_version": RUNNER_VERSION,
        "space_id": str(ctx.space_id) if ctx.space_id else None,
    }


@router.get("/baselines", response_model=BaselinesOut)
async def list_baselines(ctx: RequireContext) -> BaselinesOut:
    """列出本地基线 + 可选后端可用性（纯探测，不 import 可选库）。"""

    return BaselinesOut(backends=describe_backends())


@router.post(
    "/run",
    response_model=EvaluationReportOut,
    status_code=status.HTTP_200_OK,
)
async def run_evaluation(
    payload: EvaluationRequestIn,
    request: Request,
    ctx: AdminContext,
) -> dict[str, object]:
    """执行一次离线评估（同步返回，不落库、不发外部请求）。"""

    evaluation_request = payload.to_domain(ctx)
    report = await _runner(request).run(evaluation_request)
    return report.to_dict()


__all__ = ["router"]