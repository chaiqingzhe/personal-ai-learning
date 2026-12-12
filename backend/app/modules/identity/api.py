"""identity HTTP 路由；自动挂载到 ``/api/v1/identity``。

约定：

* 身份只来自 ``RequestContext``（``Depends(current_identity)`` /
  ``Depends(require_space_role(...))``），不接收 query/body 里的 user_id；
  路径里的 ``space_id`` 只作为**资源定位**，权限一律再经成员资格校验；
* 登录/注册/refresh/me/建 space/admin 在「尚无 space」时也必须可用，因此
  `/api/v1/identity` 被内核 ``EXEMPT_PREFIXES`` 放行，模块内部自行校验；
* 其余业务模块路由仍由内核中间件强制要求 ``space_id``。
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.kernel.contracts.context import RequestContext
from app.modules.identity.audit import AuditMeta
from app.modules.identity.contracts import MembershipInfo
from app.modules.identity.dependencies import (
    current_identity,
    get_identity_service,
    require_platform_admin,
    require_space_role,
)
from app.modules.identity.schemas import (
    AcceptInvitationRequest,
    InvitationOut,
    InviteRequest,
    LoginRequest,
    LogoutRequest,
    MeOut,
    MemberOut,
    MembershipOut,
    PasswordChangeRequest,
    RefreshRequest,
    RegisterRequest,
    SpaceAccessOut,
    SpaceCreateRequest,
    SpaceOut,
    SpacePatchRequest,
    SwitchSpaceRequest,
    TokenOut,
    UserOut,
)
from app.modules.identity.security import TokenPair

router = APIRouter()


def _client_ip(request: Request) -> str | None:
    """取客户端 IP 用于登录限流。

    部署在 nginx 之后，``request.client.host`` 永远是 ``127.0.0.1``，因此优先
    信任反代写入的 ``X-Forwarded-For`` **最后一跳**（由 nginx 追加，客户端
    无法伪造最后一跳）。拿不到就退回直连地址。
    """

    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        parts = [item.strip() for item in forwarded.split(",") if item.strip()]
        if parts:
            return parts[-1]
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client else None


def _token_out(pair: TokenPair) -> TokenOut:
    return TokenOut(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        token_type=pair.token_type,
        expires_in=pair.expires_in,
    )


def _audit_meta(request: Request) -> AuditMeta:
    """收集审计需要的传输层信息（IP / UA / request_id）。"""

    return AuditMeta(
        ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        request_id=getattr(request.state, "request_id", None),
    )


# --------------------------------------------------------------------- auth


@router.post(
    "/auth/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    summary="注册（is_active=false，需管理员激活）",
)
async def register(payload: RegisterRequest, request: Request) -> UserOut:
    service = get_identity_service(request)
    info = await service.register(
        email=payload.email,
        password=payload.password,
        display_name=payload.display_name,
    )
    return UserOut.from_info(info)


@router.post(
    "/auth/login", response_model=TokenOut, summary="登录（发放 access+refresh）"
)
async def login(payload: LoginRequest, request: Request) -> TokenOut:
    service = get_identity_service(request)
    pair = await service.login(
        email=payload.email,
        password=payload.password,
        ip=_client_ip(request),
        meta=_audit_meta(request),
    )
    return _token_out(pair)


@router.post("/auth/refresh", response_model=TokenOut, summary="刷新令牌（轮换）")
async def refresh(payload: RefreshRequest, request: Request) -> TokenOut:
    service = get_identity_service(request)
    pair = await service.refresh(
        payload.refresh_token, meta=_audit_meta(request)
    )
    return _token_out(pair)


@router.post(
    "/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="登出（吊销 refresh；access 15 分钟内自然过期）",
)
async def logout(payload: LogoutRequest, request: Request) -> Response:
    """登出。幂等：非法/过期 refresh 同样返回 204，不泄漏 token 有效性。

    无 space 要求：``/api/v1/identity`` 在 ``EXEMPT_PREFIXES`` 里，
    与 login 同级，因此「还没选 space」或 token 已过期时也能调。
    """

    service = get_identity_service(request)
    await service.logout(refresh_token=payload.refresh_token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/auth/password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="修改本人密码（成功后吊销全部 refresh token）",
)
async def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> Response:
    service = get_identity_service(request)
    await service.change_password(
        ctx,
        current_password=payload.current_password,
        new_password=payload.new_password,
        meta=_audit_meta(request),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/auth/me", response_model=MeOut, summary="当前用户 + 所属空间")
async def me(
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> MeOut:
    service = get_identity_service(request)
    user, spaces = await service.me(ctx)
    return MeOut(
        user=UserOut.from_info(user),
        spaces=[SpaceAccessOut.from_record(item) for item in spaces],
        current_space_id=ctx.space_id,
    )


@router.get("/me/export", summary="导出本人全量个人数据（JSON 附件）")
async def export_me(
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> Response:
    service = get_identity_service(request)
    payload = await service.export_personal_data(ctx, meta=_audit_meta(request))
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    filename = f"personal-data-{ctx.user_id}.json"
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete("/me", summary="删除本人个人数据并停用账号")
async def delete_me(
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> dict[str, Any]:
    service = get_identity_service(request)
    return await service.delete_account(ctx, meta=_audit_meta(request))


@router.post(
    "/auth/switch-space",
    response_model=TokenOut,
    summary="切换 space 并重签 token",
)
async def switch_space(
    payload: SwitchSpaceRequest,
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> TokenOut:
    service = get_identity_service(request)
    pair = await service.switch_space(ctx, payload.space_id)
    return _token_out(pair)


# ------------------------------------------------------------------- spaces


@router.get("/spaces", response_model=list[SpaceAccessOut], summary="我参与的空间")
async def list_spaces(
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> list[SpaceAccessOut]:
    service = get_identity_service(request)
    records = await service.list_spaces_with_roles(ctx)
    return [SpaceAccessOut.from_record(item) for item in records]


@router.post(
    "/spaces",
    response_model=SpaceOut,
    status_code=status.HTTP_201_CREATED,
    summary="创建空间（创建者成为 owner 成员）",
)
async def create_space(
    payload: SpaceCreateRequest,
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> SpaceOut:
    service = get_identity_service(request)
    info = await service.create_space(
        ctx,
        name=payload.name,
        stage_tag=payload.stage_tag,
        kind=payload.kind,
        settings=payload.settings,
    )
    return SpaceOut.from_info(info)


@router.get("/spaces/{space_id}", response_model=SpaceOut, summary="空间详情")
async def get_space(
    space_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> SpaceOut:
    service = get_identity_service(request)
    return SpaceOut.from_info(await service.get_space(ctx, space_id))


@router.patch(
    "/spaces/{space_id}", response_model=SpaceOut, summary="修改空间（owner/admin）"
)
async def update_space(
    space_id: UUID,
    payload: SpacePatchRequest,
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> SpaceOut:
    service = get_identity_service(request)
    info = await service.update_space(
        ctx,
        space_id,
        name=payload.name,
        stage_tag=payload.stage_tag,
        kind=payload.kind,
        settings=payload.settings,
        status=payload.status,
    )
    return SpaceOut.from_info(info)


@router.get(
    "/spaces/{space_id}/members",
    response_model=list[MemberOut],
    summary="成员列表（owner/teacher/admin）",
)
async def list_members(
    space_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(current_identity),
    membership: MembershipInfo = Depends(require_space_role()),
    status_filter: str | None = Query(default="active", alias="status"),
) -> list[MemberOut]:
    service = get_identity_service(request)
    records = await service.list_members(ctx, space_id, status=status_filter)
    return [MemberOut.from_record(item) for item in records]


@router.post(
    "/spaces/{space_id}/invite",
    response_model=InvitationOut,
    status_code=status.HTTP_201_CREATED,
    summary="邀请成员（teacher/owner；邀请 owner 需 owner）",
)
async def invite_member(
    space_id: UUID,
    payload: InviteRequest,
    request: Request,
    ctx: RequestContext = Depends(current_identity),
    membership: MembershipInfo = Depends(require_space_role()),
) -> InvitationOut:
    service = get_identity_service(request)
    record = await service.invite(
        ctx,
        space_id,
        email=payload.email,
        role=payload.role,
        meta=_audit_meta(request),
    )
    return InvitationOut.from_record(record)


@router.post(
    "/invitations/accept",
    response_model=MembershipOut,
    summary="接受邀请（token）",
)
async def accept_invitation(
    payload: AcceptInvitationRequest,
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> MembershipOut:
    service = get_identity_service(request)
    info = await service.accept_invitation(
        ctx, payload.token, meta=_audit_meta(request)
    )
    return MembershipOut.from_info(info)


@router.delete(
    "/spaces/{space_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="移除成员（owner）或本人退出（只改 status，不删个人数据）",
)
async def remove_member(
    space_id: UUID,
    user_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(current_identity),
) -> Response:
    service = get_identity_service(request)
    await service.remove_member(ctx, space_id, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# -------------------------------------------------------------------- admin


@router.get(
    "/admin/users",
    response_model=list[UserOut],
    summary="用户列表（平台管理员）",
)
async def admin_list_users(
    request: Request,
    ctx: RequestContext = Depends(require_platform_admin),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[UserOut]:
    service = get_identity_service(request)
    users = await service.list_users(ctx, limit=limit, offset=offset)
    return [UserOut.from_info(item) for item in users]


@router.post(
    "/admin/users/{user_id}/activate",
    response_model=UserOut,
    summary="激活账号（平台管理员）",
)
async def admin_activate_user(
    user_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_platform_admin),
) -> UserOut:
    service = get_identity_service(request)
    info = await service.set_user_active(ctx, user_id, active=True)
    return UserOut.from_info(info)


@router.post(
    "/admin/users/{user_id}/deactivate",
    response_model=UserOut,
    summary="停用账号（平台管理员；同时吊销 refresh）",
)
async def admin_deactivate_user(
    user_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_platform_admin),
) -> UserOut:
    service = get_identity_service(request)
    info = await service.set_user_active(ctx, user_id, active=False)
    return UserOut.from_info(info)