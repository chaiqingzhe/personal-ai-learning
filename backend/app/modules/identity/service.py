"""``SqlIdentityService``：identity 模块的唯一实现。

* 实现 ``contracts.IdentityService`` 的 4 个跨模块方法；
* 另提供 auth / space / membership / admin 等 HTTP 用例所需的应用服务方法；
* 每个方法自己 ``async with db.session()``，不依赖 FastAPI request；
* 学段差异只读 ``ConfigRegistry.get(space_id, section)``，代码里没有学段分支；
* 创建/更新 space 后把 ``settings`` 逐 section 同步进 ``ConfigRegistry``。
"""

from __future__ import annotations

import copy
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.email_sender import (
    EmailSender,
    InvitationEmail,
    build_accept_url,
    build_email_sender,
)
from app.kernel.config.registry import ConfigRegistry
from app.kernel.config.settings import Settings
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import (
    Conflict,
    Forbidden,
    NotFound,
    Unauthorized,
    ValidationFailed,
)
from app.modules.identity.audit import AuditMeta, IdentityAuditSink
from app.modules.identity.contracts import (
    IdentityService,
    MembershipInfo,
    SpaceInfo,
    UserInfo,
)
from app.modules.identity.models import (
    MEMBERSHIP_ROLES,
    SPACE_KINDS,
    RefreshToken,
    Space,
    SpaceInvitation,
    SpaceMembership,
    User,
)
from app.modules.identity.privacy import delete_personal_data, export_personal_data
from app.modules.identity.security import (
    PasswordHasher,
    TokenManager,
    TokenPair,
    new_jti,
)
from app.modules.identity.throttle import login_throttle
from app.modules.identity.utils import (
    as_aware,
    deep_merge,
    ensure_mapping,
    normalize_email,
    sha256_hex,
    utcnow,
    validate_password_strength,
    validate_space_name,
    validate_stage_tag,
)

logger = logging.getLogger(__name__)

ROLE_OWNER = "owner"
ROLE_TEACHER = "teacher"
ROLE_STUDENT = "student"
ADMIN_ROLE = "admin"
NO_SPACE_ROLE = "member"

INVITE_TTL_DAYS = 7


@dataclass(frozen=True, slots=True)
class SpaceAccess:
    """space + 当前用户在该 space 的角色（GET /spaces 用）。"""

    space: SpaceInfo
    role: str


@dataclass(frozen=True, slots=True)
class MemberRecord:
    """成员列表行：membership + 账号基础资料（不含密码）。"""

    space_id: UUID
    user_id: UUID
    role: str
    status: str
    email: str
    display_name: str | None
    joined_at: datetime | None


@dataclass(frozen=True, slots=True)
class InvitationRecord:
    """邀请创建结果；``token`` 明文只在此处出现一次。

    ``email_sent`` 表示这封邀请邮件**是否真的发出去了**：未配置 SMTP、或 SMTP
    发送失败时都是 ``False``，此时前端照旧展示链接供人工转发（不改变邀请本身
    的有效性）。调用方只需要看这一个布尔值决定提示文案。
    """

    token: str
    space_id: UUID
    email: str
    role: str
    expires_at: datetime
    email_sent: bool = False


class SqlIdentityService(IdentityService):
    """SQLAlchemy 实现；模块 startup 时注册到 ``ctx.services``。"""

    def __init__(
        self,
        database: Database,
        *,
        settings: Settings | None = None,
        config: ConfigRegistry | None = None,
        hasher: PasswordHasher | None = None,
        email_sender: EmailSender | None = None,
        audit: IdentityAuditSink | None = None,
    ) -> None:
        self._db = database
        self._settings = settings or Settings()
        self._config = config
        self._hasher = hasher or PasswordHasher()
        # 审计写入失败只会丢一行日志，绝不影响登录/刷新/删号等主流程。
        self._audit = audit or IdentityAuditSink()
        self._tokens = TokenManager(self._settings)
        self._throttle = login_throttle
        # 未注入时按 ``APP_SMTP_*`` 装配；三要素不齐会退化成 NullEmailSender，
        # 邀请接口因此永远可用，只是 ``email_sent`` 恒为 False。
        self._email_sender: EmailSender = email_sender or build_email_sender(
            self._settings
        )
        # space_id(str) -> 上次同步进 ConfigRegistry 的 section 集合
        self._synced_sections: dict[str, set[str]] = {}

    # ------------------------------------------------------------------ contract

    async def get_user(self, ctx: RequestContext, user_id: UUID) -> UserInfo:
        actor = self._require_user_id(ctx)
        async with self._db.session() as session:
            user = await session.get(User, user_id)
            if user is None:
                raise NotFound("user_not_found", "用户不存在")
            if actor != user_id and not await self._is_platform_admin(session, actor):
                await self._assert_same_space_reader(session, ctx, actor, user_id)
            return _user_info(user)

    async def get_space(self, ctx: RequestContext, space_id: UUID) -> SpaceInfo:
        actor = self._require_user_id(ctx)
        async with self._db.session() as session:
            space = await self._load_active_space(session, space_id)
            if not await self._is_platform_admin(session, actor):
                await self._assert_active_member(session, space_id, actor)
            return _space_info(space)

    async def get_membership(
        self, ctx: RequestContext, space_id: UUID, user_id: UUID
    ) -> MembershipInfo | None:
        actor = self._require_user_id(ctx)
        async with self._db.session() as session:
            if actor != user_id and not await self._is_platform_admin(session, actor):
                await self._assert_active_member(session, space_id, actor)
            membership = await session.get(SpaceMembership, (space_id, user_id))
            return _membership_info(membership) if membership is not None else None

    async def ensure_member(
        self,
        ctx: RequestContext,
        space_id: UUID | None = None,
        *,
        roles: tuple[str, ...] = (),
    ) -> MembershipInfo:
        actor = self._require_user_id(ctx)
        target_space = space_id if space_id is not None else ctx.space_id
        if target_space is None:
            raise Forbidden(
                "space_required", "当前令牌不含 space_id，请先 POST /auth/switch-space"
            )
        async with self._db.session() as session:
            membership = await self._assert_active_member(session, target_space, actor)
            if roles and membership.role not in roles:
                raise Forbidden(
                    "role_forbidden",
                    "当前角色无权执行该操作",
                    details={
                        "required_roles": list(roles),
                        "actual_role": membership.role,
                    },
                )
            return _membership_info(membership)

    # ---------------------------------------------------------------------- auth

    async def register(
        self, *, email: str, password: str, display_name: str | None = None
    ) -> UserInfo:
        if not self._auth_flag("registration_enabled", True):
            raise Forbidden("registration_disabled", "当前未开放注册，请联系管理员")
        normalized = normalize_email(email)
        validate_password_strength(password)
        label = (display_name or "").strip() or None
        if label is not None and len(label) > 120:
            raise ValidationFailed("invalid_display_name", "昵称最长 120 个字符")
        async with self._db.session() as session:
            exists = await session.scalar(
                select(User.id).where(User.email == normalized)
            )
            if exists is not None:
                raise Conflict("email_taken", "该邮箱已注册")
            user = User(
                email=normalized,
                password_hash=self._hasher.hash(password),
                display_name=label,
                # 内部小团队可把 ``auth.require_admin_activation`` 设为 false，
                # 注册即激活，省去管理员逐个点「激活」。默认仍为 true。
                is_active=not self._auth_flag("require_admin_activation", True),
                platform_role=ROLE_STUDENT,
            )
            session.add(user)
            try:
                await session.flush()
            except IntegrityError as exc:  # 并发注册撞唯一索引
                raise Conflict("email_taken", "该邮箱已注册") from exc
            return _user_info(user)

    async def login(
        self,
        *,
        email: str,
        password: str,
        ip: str | None = None,
        meta: AuditMeta | None = None,
    ) -> TokenPair:
        """登录。失败会计入限流窗口，成功则清空该邮箱计数。

        限流在**校验密码之前**做，避免锁定期间仍然消耗 bcrypt CPU；
        账号不存在与密码错误走同一条失败计数路径，防止邮箱枚举。
        成功/失败都会写一条 ``auth.login`` 审计（失败原因只记错误码）。
        """

        audit_meta = meta or AuditMeta(ip=ip)
        normalized = (email or "").strip().lower()
        self._throttle.check(
            email=normalized, ip=ip, config=self._config, space_id=None
        )
        user_id: UUID | None = None
        try:
            async with self._db.session() as session:
                user = await session.scalar(
                    select(User).where(User.email == normalized)
                )
                if user is None:
                    # 账号不存在也跑一次 bcrypt，响应时间与「密码错误」一致。
                    self._hasher.verify_dummy(password)
                    self._record_login_failure(normalized, ip)
                    raise Unauthorized("invalid_credentials", "邮箱或密码错误")
                if not self._hasher.verify(password, user.password_hash):
                    self._record_login_failure(normalized, ip)
                    raise Unauthorized("invalid_credentials", "邮箱或密码错误")
                if not user.is_active:
                    # 密码正确但未激活：不算密码失败，避免管理员忘记激活时
                    # 把用户锁死；但仍计入 IP 维度以防暴力探测。
                    self._throttle.record_failure(
                        email=f"__inactive__:{normalized}",
                        ip=ip,
                        config=self._config,
                        space_id=None,
                    )
                    raise Forbidden("account_inactive", "账号尚未激活，请联系管理员")
                user.last_login_at = utcnow()
                await session.flush()
                user_id = user.id
                pair, _ = self._issue_tokens(
                    session, user_id=user.id, space_id=None, role=NO_SPACE_ROLE
                )
        except (Unauthorized, Forbidden) as exc:
            await self._audit.record(
                action="auth.login",
                target_type="user",
                result="failure",
                meta=audit_meta,
                detail={
                    "email": normalized,
                    "reason": getattr(exc, "code", type(exc).__name__),
                },
            )
            raise
        self._throttle.record_success(email=normalized)
        await self._audit.record(
            action="auth.login",
            target_type="user",
            target_id=str(user_id) if user_id else None,
            user_id=user_id,
            result="success",
            meta=audit_meta,
            detail={"email": normalized},
        )
        return pair

    def _record_login_failure(self, email: str, ip: str | None) -> None:
        """记一次登录失败（邮箱 + IP 双维度）。"""

        self._throttle.record_failure(
            email=email, ip=ip, config=self._config, space_id=None
        )

    def _auth_flag(self, key: str, default: bool) -> bool:
        """读 ``auth`` 段里的布尔开关；读不到或类型不对就用默认值。

        注册相关开关是**平台级**的，因此 ``space_id`` 传 ``None`` 走默认段；
        与限流阈值一样，全部可在 ``defaults.json`` / space 覆盖里调整。
        """

        if self._config is None:
            return default
        try:
            section = self._config.get(None, "auth", {}) or {}
        except Exception:  # pragma: no cover - 自定义适配器
            return default
        if not isinstance(section, dict):
            return default
        value = section.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return default

    async def refresh(
        self, refresh_token: str, *, meta: AuditMeta | None = None
    ) -> TokenPair:
        """用 refresh token 轮换一对新令牌；成功/失败都写审计。"""

        user_id: UUID | None = None
        try:
            payload = self._tokens.decode_refresh(refresh_token)
            jti = payload.get("jti")
            if not isinstance(jti, str) or not jti:
                raise Unauthorized("invalid_refresh_token", "刷新令牌无效")
            claimed_user = payload.get("sub") or payload.get("user_id")
            if isinstance(claimed_user, str):
                try:
                    user_id = UUID(claimed_user)
                except ValueError:
                    user_id = None
            now = utcnow()
            async with self._db.session() as session:
                row = await session.scalar(
                    select(RefreshToken).where(RefreshToken.jti == jti)
                )
                if (
                    row is None
                    or row.revoked_at is not None
                    or (as_aware(row.expires_at) or now) <= now
                ):
                    raise Unauthorized("invalid_refresh_token", "刷新令牌无效或已使用")
                user = await session.get(User, row.user_id)
                if user is None:
                    raise Unauthorized("invalid_refresh_token", "刷新令牌无效")
                if not user.is_active:
                    raise Forbidden("account_inactive", "账号尚未激活，请联系管理员")
                user_id = user.id

                space_id = row.space_id
                role = row.role
                if space_id is not None:
                    membership = await self._get_active_membership(
                        session, space_id, user.id
                    )
                    if membership is None:
                        # 成员资格已撤销：降级为「无 space」令牌，不阻断续期。
                        space_id, role = None, NO_SPACE_ROLE
                    else:
                        role = membership.role

                pair, new_jti_value = self._issue_tokens(
                    session, user_id=user.id, space_id=space_id, role=role
                )
                row.revoked_at = now
                row.replaced_by_jti = new_jti_value
                issued_space_id = space_id
                issued_role = role
        except (Unauthorized, Forbidden) as exc:
            await self._audit.record(
                action="auth.refresh",
                target_type="refresh_token",
                target_id=None,
                user_id=user_id,
                result="failure",
                meta=meta,
                detail={"reason": getattr(exc, "code", type(exc).__name__)},
            )
            raise
        await self._audit.record(
            action="auth.refresh",
            target_type="refresh_token",
            target_id=None,
            user_id=user_id,
            space_id=issued_space_id,
            role=issued_role,
            result="success",
            meta=meta,
        )
        return pair

    async def logout(self, *, refresh_token: str) -> None:
        """登出：把这一枚 refresh token 对应的行置为已撤销。

        幂等且**永不报错**：非法 JWT、过期、已撤销、库里没有该 ``jti``
        一律静默返回。登出如果会失败，前端在 token 过期时就清不掉本地状态，
        用户会被卡在「登出失败、还退不出去」的死角；同时统一 204 也不泄漏
        某个 refresh token 是否真实有效。

        取舍（刻意为之）：

        * **不撤销 access token**：access 是无状态 JWT，服务端没有吊销表；
          为登出逐个请求查库会把无状态鉴权改成有状态。代价是登出后旧 access
          在剩余有效期（15 分钟）内仍然可用——前端已丢弃它，攻击者得先拿到
          该 token 才能利用；
        * 只吊销这一枚 refresh，不动其它设备/会话的行，也不删 user。
        """

        try:
            payload = self._tokens.decode_refresh(refresh_token)
        except Unauthorized:
            # 登出永远成功：过期/伪造的 token 当作「已经登出」处理。
            return
        jti = payload.get("jti")
        if not isinstance(jti, str) or not jti:
            return
        now = utcnow()
        async with self._db.session() as session:
            row = await session.scalar(
                select(RefreshToken).where(RefreshToken.jti == jti)
            )
            if row is None or row.revoked_at is not None:
                return
            row.revoked_at = now

    async def switch_space(
        self, ctx: RequestContext, space_id: UUID
    ) -> TokenPair:
        actor = self._require_user_id(ctx)
        async with self._db.session() as session:
            # 先判成员资格：不存在与非成员统一 403，避免按 UUID 探测空间是否存在。
            membership = await self._get_active_membership(session, space_id, actor)
            if membership is None:
                raise Forbidden("not_a_member", "当前用户不是该空间的 active 成员")
            space = await self._load_active_space(session, space_id)
            return self._issue_tokens(
                session, user_id=actor, space_id=space.id, role=membership.role
            )[0]

    async def me(self, ctx: RequestContext) -> tuple[UserInfo, list[SpaceAccess]]:
        actor = self._require_user_id(ctx)
        user = await self.get_user(ctx, actor)
        return user, await self.list_spaces_with_roles(ctx)

    # -------------------------------------------------------------------- spaces

    async def list_spaces_with_roles(self, ctx: RequestContext) -> list[SpaceAccess]:
        actor = self._require_user_id(ctx)
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(Space, SpaceMembership.role)
                    .join(
                        SpaceMembership,
                        (SpaceMembership.space_id == Space.id)
                        & (SpaceMembership.user_id == actor),
                    )
                    .where(
                        SpaceMembership.status == "active",
                        Space.status == "active",
                    )
                    .order_by(Space.created_at)
                )
            ).all()
            return [
                SpaceAccess(space=_space_info(space), role=role)
                for space, role in rows
            ]

    async def create_space(
        self,
        ctx: RequestContext,
        *,
        name: str,
        stage_tag: str,
        kind: str = "individual",
        settings: dict[str, Any] | None = None,
    ) -> SpaceInfo:
        actor = self._require_user_id(ctx)
        cleaned_name = validate_space_name(name)
        tag = validate_stage_tag(stage_tag)
        self._assert_known_stage(tag)
        if kind not in SPACE_KINDS:
            raise ValidationFailed("invalid_kind", "kind 只能是 individual/class/mixed")
        merged = deep_merge(
            self._stage_defaults(tag), ensure_mapping(settings, field="settings")
        )
        # CONTRACTS §12 的 spaces.settings 形状始终带 stage_tag；显式传入的值优先，
        # 没传时与 spaces.stage_tag 对齐（config.get(space_id,"stage_tag") 才能拿到）。
        merged.setdefault("stage_tag", tag)

        async with self._db.session() as session:
            space = Space(
                name=cleaned_name,
                stage_tag=tag,
                kind=kind,
                owner_user_id=actor,
                settings=merged,
                status="active",
            )
            session.add(space)
            await session.flush()
            session.add(
                SpaceMembership(
                    space_id=space.id,
                    user_id=actor,
                    role=ROLE_OWNER,
                    status="active",
                    joined_at=utcnow(),
                )
            )
            await session.flush()
            info = _space_info(space)

        self._sync_space_settings(info.space_id, merged)
        logger.info("space 已创建: space_id=%s owner=%s", info.space_id, actor)
        return info

    async def update_space(
        self,
        ctx: RequestContext,
        space_id: UUID,
        *,
        name: str | None = None,
        stage_tag: str | None = None,
        kind: str | None = None,
        settings: dict[str, Any] | None = None,
        status: str | None = None,
    ) -> SpaceInfo:
        actor = self._require_user_id(ctx)
        async with self._db.session() as session:
            space = await self._load_active_space(session, space_id)
            await self._assert_owner_or_admin(session, space, actor)

            if name is not None:
                space.name = validate_space_name(name)
            if kind is not None:
                if kind not in SPACE_KINDS:
                    raise ValidationFailed(
                        "invalid_kind", "kind 只能是 individual/class/mixed"
                    )
                space.kind = kind
            if status is not None:
                if status not in ("active", "archived"):
                    raise ValidationFailed(
                        "invalid_status", "status 只能是 active/archived"
                    )
                space.status = status

            stage_changed = False
            if stage_tag is not None:
                tag = validate_stage_tag(stage_tag)
                self._assert_known_stage(tag)
                if tag != space.stage_tag:
                    stage_changed = True
                    space.stage_tag = tag

            if settings is not None:
                space.settings = deep_merge(
                    space.settings or {},
                    ensure_mapping(settings, field="settings"),
                )
            elif stage_changed:
                # 换学段且未显式给 settings：按新学段配置重算默认值。
                space.settings = self._stage_defaults(space.stage_tag)

            # 历史行/换学段后可能缺 stage_tag，补齐后再同步进 ConfigRegistry。
            normalized_settings = copy.deepcopy(space.settings or {})
            normalized_settings.setdefault("stage_tag", space.stage_tag)
            space.settings = normalized_settings

            await session.flush()
            info = _space_info(space)
            merged_settings = copy.deepcopy(normalized_settings)

        self._sync_space_settings(info.space_id, merged_settings)
        return info

    async def list_members(
        self, ctx: RequestContext, space_id: UUID, *, status: str | None = "active"
    ) -> list[MemberRecord]:
        actor = self._require_user_id(ctx)
        async with self._db.session() as session:
            await self._load_active_space(session, space_id)
            if not await self._is_platform_admin(session, actor):
                membership = await self._assert_active_member(session, space_id, actor)
                if membership.role not in (ROLE_OWNER, ROLE_TEACHER):
                    raise Forbidden(
                        "role_forbidden",
                        "只有 owner/teacher 可以查看成员列表",
                        details={"required_roles": [ROLE_OWNER, ROLE_TEACHER]},
                    )
            stmt = (
                select(SpaceMembership, User)
                .join(User, User.id == SpaceMembership.user_id)
                .where(SpaceMembership.space_id == space_id)
                .order_by(SpaceMembership.joined_at)
            )
            if status:
                stmt = stmt.where(SpaceMembership.status == status)
            rows = (await session.execute(stmt)).all()
            return [
                MemberRecord(
                    space_id=membership.space_id,
                    user_id=membership.user_id,
                    role=membership.role,
                    status=membership.status,
                    email=user.email,
                    display_name=user.display_name,
                    joined_at=as_aware(membership.joined_at),
                )
                for membership, user in rows
            ]

    # ------------------------------------------------------------------ invites

    async def invite(
        self,
        ctx: RequestContext,
        space_id: UUID,
        *,
        email: str,
        role: str = ROLE_STUDENT,
        meta: AuditMeta | None = None,
    ) -> InvitationRecord:
        """邀请成员（成功/失败都写 ``invite.create`` 审计）。"""

        try:
            record = await self._invite_impl(
                ctx, space_id, email=email, role=role
            )
        except Exception as exc:  # noqa: BLE001 - 记录失败原因后原样抛出
            await self._audit.record(
                action="invite.create",
                target_type="invitation",
                target_id=None,
                user_id=ctx.user_id,
                space_id=space_id,
                result="failure",
                meta=meta,
                detail={
                    "email": (email or "").strip().lower(),
                    "role": role,
                    "reason": getattr(exc, "code", type(exc).__name__),
                },
            )
            raise
        await self._audit.record(
            action="invite.create",
            target_type="invitation",
            target_id=record.email,
            user_id=ctx.user_id,
            space_id=space_id,
            result="success",
            meta=meta,
            detail={"email": record.email, "role": record.role},
        )
        return record

    async def _invite_impl(
        self,
        ctx: RequestContext,
        space_id: UUID,
        *,
        email: str,
        role: str = ROLE_STUDENT,
    ) -> InvitationRecord:
        actor = self._require_user_id(ctx)
        target_email = normalize_email(email)
        if role not in MEMBERSHIP_ROLES:
            raise ValidationFailed(
                "invalid_role", "role 只能是 owner/teacher/student"
            )
        now = utcnow()
        async with self._db.session() as session:
            space = await self._load_active_space(session, space_id)
            is_admin = await self._is_platform_admin(session, actor)
            membership = None
            if not is_admin:
                membership = await self._assert_active_member(
                    session, space_id, actor
                )
                if membership.role not in (ROLE_OWNER, ROLE_TEACHER):
                    raise Forbidden(
                        "role_forbidden",
                        "只有 owner/teacher 可以邀请成员",
                        details={"required_roles": [ROLE_OWNER, ROLE_TEACHER]},
                    )
                if role == ROLE_OWNER and membership.role != ROLE_OWNER:
                    raise Forbidden(
                        "role_forbidden", "只有 space owner 可以邀请 owner"
                    )

            existing_user = await session.scalar(
                select(User).where(User.email == target_email)
            )
            if existing_user is not None:
                existing_membership = await session.get(
                    SpaceMembership, (space_id, existing_user.id)
                )
                if (
                    existing_membership is not None
                    and existing_membership.status == "active"
                ):
                    raise Conflict("already_member", "该用户已是空间成员")

            # 同一 (space,email) 只保留一个 pending 邀请。
            await session.execute(
                update(SpaceInvitation)
                .where(
                    SpaceInvitation.space_id == space_id,
                    SpaceInvitation.email == target_email,
                    SpaceInvitation.status == "pending",
                )
                .values(status="revoked")
            )

            # 邀请有效期：项目书未定义，按 refresh 同量级取 7 天。
            valid_until = now + timedelta(days=INVITE_TTL_DAYS)
            raw_token = secrets.token_urlsafe(32)
            session.add(
                SpaceInvitation(
                    space_id=space_id,
                    email=target_email,
                    role=role,
                    token_hash=sha256_hex(raw_token),
                    status="pending",
                    invited_by_user_id=actor,
                    expires_at=valid_until,
                )
            )
            await session.flush()
            logger.info(
                "邀请已创建: space_id=%s email=%s role=%s", space_id, target_email, role
            )
            record = InvitationRecord(
                token=raw_token,
                space_id=space.id,
                email=target_email,
                role=role,
                expires_at=valid_until,
            )
            space_name = space.name
        # 发信放在会话之外：邀请先落库，邮件失败只让 email_sent=False，
        # 不会回滚邀请，也不会让「邮箱配置坏了」变成邀请功能不可用。
        email_sent = await self._send_invitation_email(
            record,
            space_name=space_name,
            inviter_id=actor,
        )
        if not email_sent:
            return record
        return InvitationRecord(
            token=record.token,
            space_id=record.space_id,
            email=record.email,
            role=record.role,
            expires_at=record.expires_at,
            email_sent=True,
        )

    async def _send_invitation_email(
        self,
        record: InvitationRecord,
        *,
        space_name: str,
        inviter_id: UUID,
    ) -> bool:
        """把邀请链接发到对方邮箱；未配置 SMTP 时直接返回 False（不报错）。"""

        if not self._email_sender.configured:
            return False
        inviter: str | None = None
        try:
            async with self._db.session() as session:
                user = await session.get(User, inviter_id)
                if user is not None:
                    inviter = user.display_name or user.email
        except SQLAlchemyError:  # 仅影响邮件里的称呼，读不到就算了
            logger.debug("邀请邮件：读取邀请人信息失败", exc_info=True)
        mail = InvitationEmail(
            to=record.email,
            space_name=space_name,
            role=record.role,
            accept_url=build_accept_url(self._settings, record.token),
            token=record.token,
            expires_on=_format_expiry(record.expires_at),
            inviter=inviter,
        )
        return await self._email_sender.send_invitation(mail)

    async def accept_invitation(
        self,
        ctx: RequestContext,
        token: str,
        *,
        meta: AuditMeta | None = None,
    ) -> MembershipInfo:
        """接受邀请（成功/失败都写 ``invite.accept`` 审计）。"""

        try:
            membership = await self._accept_invitation_impl(ctx, token)
        except Exception as exc:  # noqa: BLE001 - 记录失败原因后原样抛出
            await self._audit.record(
                action="invite.accept",
                target_type="invitation",
                target_id=None,
                user_id=ctx.user_id,
                space_id=ctx.space_id,
                result="failure",
                meta=meta,
                detail={"reason": getattr(exc, "code", type(exc).__name__)},
            )
            raise
        await self._audit.record(
            action="invite.accept",
            target_type="membership",
            target_id=str(membership.space_id),
            user_id=membership.user_id,
            space_id=membership.space_id,
            role=membership.role,
            result="success",
            meta=meta,
            detail={"role": membership.role},
        )
        return membership

    async def _accept_invitation_impl(
        self, ctx: RequestContext, token: str
    ) -> MembershipInfo:
        actor = self._require_user_id(ctx)
        if not token or not token.strip():
            raise ValidationFailed("invalid_token", "邀请 token 不能为空")
        token_hash = sha256_hex(token.strip())
        now = utcnow()
        async with self._db.session() as session:
            invitation = await session.scalar(
                select(SpaceInvitation).where(
                    SpaceInvitation.token_hash == token_hash
                )
            )
            if invitation is None or invitation.status != "pending":
                raise NotFound("invitation_not_found", "邀请不存在或已失效")
            if (as_aware(invitation.expires_at) or now) <= now:
                invitation.status = "revoked"
                raise NotFound("invitation_expired", "邀请已过期")

            user = await session.get(User, actor)
            if user is None:
                raise NotFound("user_not_found", "用户不存在")
            if not user.is_active:
                raise Forbidden("account_inactive", "账号尚未激活，请联系管理员")
            if user.email != invitation.email:
                raise Forbidden(
                    "invite_email_mismatch", "邀请邮箱与当前账号不一致"
                )

            space = await self._load_active_space(session, invitation.space_id)
            membership = await session.get(
                SpaceMembership, (space.id, actor)
            )
            if membership is None:
                membership = SpaceMembership(
                    space_id=space.id,
                    user_id=actor,
                    role=invitation.role,
                    status="active",
                    joined_at=now,
                )
                session.add(membership)
            else:
                membership.role = invitation.role
                membership.status = "active"
                membership.joined_at = now

            invitation.status = "accepted"
            invitation.accepted_by_user_id = actor
            invitation.accepted_at = now
            await session.flush()
            return _membership_info(membership)

    async def remove_member(
        self, ctx: RequestContext, space_id: UUID, user_id: UUID
    ) -> MembershipInfo:
        actor = self._require_user_id(ctx)
        async with self._db.session() as session:
            space = await self._load_active_space(session, space_id)
            membership = await session.get(SpaceMembership, (space_id, user_id))
            if membership is None or membership.status != "active":
                raise NotFound("membership_not_found", "该用户不是该空间的 active 成员")

            is_self = actor == user_id
            is_admin = await self._is_platform_admin(session, actor)
            if is_self:
                if space.owner_user_id == actor:
                    raise Forbidden(
                        "owner_cannot_leave", "空间所有者不能退出自己的空间"
                    )
                membership.status = "left"
            else:
                if not is_admin:
                    actor_membership = await self._assert_active_member(
                        session, space_id, actor
                    )
                    if actor_membership.role != ROLE_OWNER:
                        raise Forbidden(
                            "role_forbidden", "只有 owner 可以移除其他成员"
                        )
                if membership.role == ROLE_OWNER:
                    raise Forbidden("role_forbidden", "不能移除空间所有者")
                membership.status = "removed"

            await session.flush()
            # 退出/移除只改 status：个人画像、错题、作答历史仍归本人（8.2）。
            return _membership_info(membership)

    # ------------------------------------------------------------- 数据主权

    async def change_password(
        self,
        ctx: RequestContext,
        *,
        current_password: str,
        new_password: str,
        meta: AuditMeta | None = None,
    ) -> None:
        """修改本人密码；成功后吊销该账号所有 refresh token。"""

        actor = self._require_user_id(ctx)
        validate_password_strength(new_password)
        try:
            async with self._db.session() as session:
                user = await session.get(User, actor)
                if user is None:
                    raise NotFound("user_not_found", "用户不存在")
                if not self._hasher.verify(current_password, user.password_hash):
                    raise Unauthorized("invalid_password", "当前密码不正确")
                user.password_hash = self._hasher.hash(new_password)
                await session.execute(
                    update(RefreshToken)
                    .where(
                        RefreshToken.user_id == actor,
                        RefreshToken.revoked_at.is_(None),
                    )
                    .values(revoked_at=utcnow())
                )
                await session.flush()
        except (Unauthorized, NotFound) as exc:
            await self._audit.record(
                action="auth.password_change",
                target_type="user",
                target_id=str(actor),
                user_id=actor,
                result="failure",
                meta=meta,
                detail={"reason": getattr(exc, "code", type(exc).__name__)},
            )
            raise
        await self._audit.record(
            action="auth.password_change",
            target_type="user",
            target_id=str(actor),
            user_id=actor,
            result="success",
            meta=meta,
        )

    async def export_personal_data(
        self, ctx: RequestContext, *, meta: AuditMeta | None = None
    ) -> dict[str, Any]:
        """导出本人全量个人数据（JSON 结构见 ``privacy.py``）。"""

        actor = self._require_user_id(ctx)
        payload = await export_personal_data(self._db, user_id=actor)
        await self._audit.record(
            action="data.export",
            target_type="user",
            target_id=str(actor),
            user_id=actor,
            result="success",
            meta=meta,
        )
        return payload

    async def delete_account(
        self, ctx: RequestContext, *, meta: AuditMeta | None = None
    ) -> dict[str, Any]:
        """删除本人个人数据并停用账号，保留一条 ``account.delete`` 审计。"""

        actor = self._require_user_id(ctx)
        counts = await delete_personal_data(self._db, user_id=actor)
        await self._audit.record(
            action="account.delete",
            target_type="user",
            target_id=str(actor),
            user_id=actor,
            result="success",
            meta=meta,
            detail={"counts": counts},
        )
        return {"status": "deleted", "user_id": str(actor), "tables": counts}

    # -------------------------------------------------------------------- admin

    async def is_platform_admin(self, ctx: RequestContext) -> bool:
        actor = ctx.user_id
        if actor is None:
            return False
        async with self._db.session() as session:
            return await self._is_platform_admin(session, actor)

    async def list_users(
        self, ctx: RequestContext, *, limit: int = 50, offset: int = 0
    ) -> list[UserInfo]:
        actor = self._require_user_id(ctx)
        async with self._db.session() as session:
            if not await self._is_platform_admin(session, actor):
                raise Forbidden("admin_required", "仅平台管理员可访问")
            rows = (
                await session.scalars(
                    select(User)
                    .order_by(User.created_at)
                    .limit(max(1, min(limit, 200)))
                    .offset(max(0, offset))
                )
            ).all()
            return [_user_info(user) for user in rows]

    async def set_user_active(
        self, ctx: RequestContext, user_id: UUID, *, active: bool
    ) -> UserInfo:
        actor = self._require_user_id(ctx)
        now = utcnow()
        async with self._db.session() as session:
            if not await self._is_platform_admin(session, actor):
                raise Forbidden("admin_required", "仅平台管理员可访问")
            user = await session.get(User, user_id)
            if user is None:
                raise NotFound("user_not_found", "用户不存在")
            if not active and user.id == actor:
                raise Forbidden("cannot_deactivate_self", "管理员不能停用自己")
            user.is_active = active
            if not active:
                await session.execute(
                    update(RefreshToken)
                    .where(
                        RefreshToken.user_id == user_id,
                        RefreshToken.revoked_at.is_(None),
                    )
                    .values(revoked_at=now)
                )
            await session.flush()
            return _user_info(user)

    # --------------------------------------------------------- config sync

    async def sync_all_space_settings(self) -> int:
        """启动时把已有 spaces 的 settings 逐 section 灌进 ConfigRegistry。

        所有 JSON 段都会同步（dict 深合并、标量/列表整体替换）；``_`` 前缀的
        内部占位键跳过。历史行缺 ``stage_tag`` 时用列值补齐，保证
        ``config.get(space_id, "stage_tag")`` 与 ``spaces.stage_tag`` 一致。
        """

        if self._config is None:
            return 0
        try:
            async with self._db.session() as session:
                rows = (
                    await session.execute(
                        select(Space.id, Space.stage_tag, Space.settings)
                    )
                ).all()
        except SQLAlchemyError:  # 迁移尚未执行时不能让整个应用起不来
            logger.warning(
                "读取 spaces 失败，跳过启动期配置同步（是否还没跑迁移？）",
                exc_info=True,
            )
            return 0
        count = 0
        for space_id, stage_tag, settings in rows:
            payload = copy.deepcopy(settings) if isinstance(settings, dict) else {}
            payload.setdefault("stage_tag", stage_tag)
            self._sync_space_settings(space_id, payload)
            count += 1
        logger.info("启动期配置同步完成: %s 个 space", count)
        return count

    # --------------------------------------------------------------- internals

    def _issue_tokens(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        space_id: UUID | None,
        role: str,
    ) -> tuple[TokenPair, str]:
        """签发一对 token 并落 refresh 记录；返回 (pair, refresh jti)。"""

        jti = new_jti()
        pair = self._tokens.issue_pair(
            user_id=user_id, space_id=space_id, role=role, refresh_jti=jti
        )
        session.add(
            RefreshToken(
                jti=jti,
                user_id=user_id,
                space_id=space_id,
                role=role,
                expires_at=self._tokens.refresh_expires_at(),
            )
        )
        return pair, jti

    def _stage_profiles(self) -> dict[str, Any]:
        if self._config is None:
            return {}
        raw = self._config.get(None, "stage_profiles")
        return raw if isinstance(raw, dict) else {}

    def _assert_known_stage(self, tag: str) -> str:
        """校验学段是否在 ``stage_profiles`` 里，未知学段直接 422。

        为什么不用 ``validate_stage_tag`` 一起做：那里是纯格式校验，拿不到配置。
        不校验的后果是 ``stage_tag=middel`` 静默回落 middle，而题库按
        ``stage_tag`` 精确过滤，用户会得到「空间建好了但一道题都没有」。
        配置读取失败时放行（宁可不拦，也不能因为读不到配置就拒绝建空间）。
        """

        try:
            profiles = self._stage_profiles()
        except Exception:  # noqa: BLE001 - 配置不可用时不做业务拦截
            logger.warning("读取 stage_profiles 失败，跳过学段白名单校验", exc_info=True)
            return tag
        if not profiles or tag in profiles:
            return tag
        # ``mixed`` 这类「跨学段空间」不是真实学段，但必须允许：由配置声明，
        # 不写死在代码里。
        try:
            aliases = self._config.get(None, "stage_aliases", []) if self._config else []
        except Exception:  # noqa: BLE001
            aliases = []
        if isinstance(aliases, list) and tag in aliases:
            return tag
        allowed = "、".join(sorted(profiles))
        raise ValidationFailed(
            "unknown_stage_tag",
            f"未知学段 {tag!r}，可选：{allowed}",
            details={"allowed": sorted(profiles)},
        )

    def _stage_defaults(self, stage_tag: str) -> dict[str, Any]:
        profiles = self._stage_profiles()
        profile = profiles.get(stage_tag)
        if isinstance(profile, dict) and profile:
            return copy.deepcopy(profile)
        # 配置里没有该学段（如 ``mixed`` 或未来新增标签）：回落到配置的默认学段。
        # 不写任何学段字面量分支，新增 stage profile 会自动生效。
        fallback_key = self._default_stage_key(profiles)
        fallback = profiles.get(fallback_key) if fallback_key else None
        if isinstance(fallback, dict):
            logger.info(
                "stage_tag=%s 无 stage_profiles 配置，回落到 %s 的默认配置",
                stage_tag,
                fallback_key,
            )
            return copy.deepcopy(fallback)
        return {}

    def _default_stage_key(self, profiles: dict[str, Any]) -> str | None:
        if self._config is not None:
            raw = self._config.get(None, "stage_tag")
            if isinstance(raw, str) and raw in profiles:
                return raw
            if isinstance(raw, dict):
                candidate = raw.get("stage_tag")
                if isinstance(candidate, str) and candidate in profiles:
                    return candidate
        for key, value in profiles.items():
            if isinstance(value, dict):
                return key
        return None

    # 只跳过 ``_`` 前缀的内部占位键（如 stage_profiles 里的 ``_note``），
    # 不按值类型丢用户配置。
    _CONFIG_SKIP_PREFIX = "_"

    def _sync_space_settings(
        self, space_id: UUID, settings: dict[str, Any]
    ) -> None:
        """把 ``spaces.settings`` 的每个 JSON 段同步进 ``ConfigRegistry``。

        内核 ``set_override`` 已支持任意 JSON 值：dict 深合并、标量/列表整体
        替换，因此 ``stage_tag`` / ``question_types`` / ``parse_profile`` 也会
        同步，下游 ``config.get(space_id, "question_types")`` 能拿到空间值。
        """

        if self._config is None:
            return
        setter = getattr(self._config, "set_override", None)
        if setter is None:
            logger.warning(
                "config 适配器不支持 set_override，跳过 space=%s 的配置同步", space_id
            )
            return
        key = str(space_id)
        incoming: set[str] = set()
        for section, value in settings.items():
            if not isinstance(section, str) or section.startswith(
                self._CONFIG_SKIP_PREFIX
            ):
                continue
            incoming.add(section)
            try:
                setter(space_id, section, copy.deepcopy(value))
            except (TypeError, ValueError):
                logger.warning(
                    "配置同步失败: space=%s section=%s", space_id, section, exc_info=True
                )

        # 换学段时 ``spaces.settings`` 被整体替换，但 ConfigRegistry 里的旧 section
        # 不会自动消失——不清掉就会出现「scheduler 是新学段、capacity 还是旧学段」
        # 的半新半旧配置（2026-12-05 审计实测）。这里按「上次同步过、这次没有」
        # 求差集逐个清除。
        stale = self._synced_sections.get(key, set()) - incoming
        clear = getattr(self._config, "clear_override", None)
        if stale and clear is not None:
            for section in sorted(stale):
                try:
                    clear(space_id, section)
                except Exception:  # noqa: BLE001 - 清理失败不应阻塞写入
                    logger.warning(
                        "配置清理失败: space=%s section=%s", space_id, section, exc_info=True
                    )
        self._synced_sections[key] = incoming

    @staticmethod
    def _require_user_id(ctx: RequestContext) -> UUID:
        if ctx.user_id is None:
            raise Unauthorized("missing_token", "缺少用户身份，请先登录")
        return ctx.user_id

    @staticmethod
    async def _is_platform_admin(
        session: AsyncSession, user_id: UUID | None
    ) -> bool:
        if user_id is None:
            return False
        role = await session.scalar(
            select(User.platform_role).where(User.id == user_id)
        )
        return role == ADMIN_ROLE

    @staticmethod
    async def _get_active_membership(
        session: AsyncSession, space_id: UUID | None, user_id: UUID
    ) -> SpaceMembership | None:
        if space_id is None:
            return None
        membership = await session.get(SpaceMembership, (space_id, user_id))
        if membership is None or membership.status != "active":
            return None
        return membership

    async def _assert_active_member(
        self, session: AsyncSession, space_id: UUID, user_id: UUID
    ) -> SpaceMembership:
        membership = await self._get_active_membership(session, space_id, user_id)
        if membership is None:
            raise Forbidden(
                "not_a_member",
                "当前用户不是该空间的 active 成员",
                details={"space_id": str(space_id)},
            )
        return membership

    async def _assert_same_space_reader(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        actor: UUID,
        target: UUID,
    ) -> None:
        if ctx.space_id is None:
            raise Forbidden("user_forbidden", "无权读取其他用户资料")
        await self._assert_active_member(session, ctx.space_id, actor)
        target_membership = await self._get_active_membership(
            session, ctx.space_id, target
        )
        if target_membership is None:
            raise Forbidden("user_forbidden", "该用户不在当前 space 内")

    async def _assert_owner_or_admin(
        self, session: AsyncSession, space: Space, actor: UUID
    ) -> None:
        if await self._is_platform_admin(session, actor):
            return
        membership = await self._get_active_membership(session, space.id, actor)
        if membership is None:
            raise Forbidden(
                "not_a_member",
                "当前用户不是该空间的 active 成员",
                details={"space_id": str(space.id)},
            )
        if membership.role != ROLE_OWNER:
            raise Forbidden(
                "role_forbidden",
                "只有 space owner 或平台管理员可以修改空间",
                details={"required_roles": [ROLE_OWNER]},
            )

    @staticmethod
    async def _load_active_space(
        session: AsyncSession, space_id: UUID
    ) -> Space:
        space = await session.get(Space, space_id)
        if space is None or space.status != "active":
            raise NotFound("space_not_found", "空间不存在或已归档")
        return space


def _format_expiry(expires_at: datetime) -> str:
    """把 UTC 过期时间写成人话（北京时间）；naive 时间按 UTC 处理。"""

    moment = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=timezone.utc)
    try:
        moment = moment.astimezone(ZoneInfo("Asia/Shanghai"))
    except Exception:  # noqa: BLE001 - 容器里缺 tzdata 时退化为 UTC 标注
        return f"{moment:%Y-%m-%d %H:%M} UTC"
    return f"{moment:%Y-%m-%d %H:%M}（北京时间）"


def _user_info(user: User) -> UserInfo:
    return UserInfo(
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        is_active=user.is_active,
        platform_role=user.platform_role,
    )


def _space_info(space: Space) -> SpaceInfo:
    return SpaceInfo(
        space_id=space.id,
        name=space.name,
        stage_tag=space.stage_tag,
        kind=space.kind,
        owner_user_id=space.owner_user_id,
    )


def _membership_info(membership: SpaceMembership) -> MembershipInfo:
    return MembershipInfo(
        space_id=membership.space_id,
        user_id=membership.user_id,
        role=membership.role,
        status=membership.status,
    )


__all__ = [
    "InvitationRecord",
    "MemberRecord",
    "SpaceAccess",
    "SqlIdentityService",
]