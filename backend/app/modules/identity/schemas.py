"""identity 的 HTTP 请求/响应模型。

响应模型**只列允许外出的字段**（绝无 ``password_hash``），从服务层 dataclass
显式转换，避免 ORM 对象直接序列化。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.modules.identity.contracts import MembershipInfo, SpaceInfo, UserInfo
from app.modules.identity.service import InvitationRecord, MemberRecord, SpaceAccess


class UserOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    email: str
    display_name: str | None
    is_active: bool
    platform_role: str

    @classmethod
    def from_info(cls, info: UserInfo) -> "UserOut":
        return cls(
            user_id=info.user_id,
            email=info.email,
            display_name=info.display_name,
            is_active=info.is_active,
            platform_role=info.platform_role,
        )


class SpaceOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space_id: UUID
    name: str
    stage_tag: str
    kind: str
    owner_user_id: UUID

    @classmethod
    def from_info(cls, info: SpaceInfo) -> "SpaceOut":
        return cls(
            space_id=info.space_id,
            name=info.name,
            stage_tag=info.stage_tag,
            kind=info.kind,
            owner_user_id=info.owner_user_id,
        )


class SpaceAccessOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space: SpaceOut
    role: str

    @classmethod
    def from_record(cls, record: SpaceAccess) -> "SpaceAccessOut":
        return cls(space=SpaceOut.from_info(record.space), role=record.role)


class MembershipOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space_id: UUID
    user_id: UUID
    role: str
    status: str

    @classmethod
    def from_info(cls, info: MembershipInfo) -> "MembershipOut":
        return cls(
            space_id=info.space_id,
            user_id=info.user_id,
            role=info.role,
            status=info.status,
        )


class MemberOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space_id: UUID
    user_id: UUID
    role: str
    status: str
    email: str
    display_name: str | None
    joined_at: datetime | None

    @classmethod
    def from_record(cls, record: MemberRecord) -> "MemberOut":
        return cls(
            space_id=record.space_id,
            user_id=record.user_id,
            role=record.role,
            status=record.status,
            email=record.email,
            display_name=record.display_name,
            joined_at=record.joined_at,
        )


class TokenOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int


class MeOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user: UserOut
    spaces: list[SpaceAccessOut]
    current_space_id: UUID | None


class InvitationOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str
    space_id: UUID
    email: str
    role: str
    expires_at: datetime
    #: 邮件是否真的发出去了。False = 未配置 SMTP 或发送失败，前端应提示
    #: 「请手动复制链接转发」；token 字段在两种情况下都返回。
    email_sent: bool = False

    @classmethod
    def from_record(cls, record: InvitationRecord) -> "InvitationOut":
        return cls(
            token=record.token,
            space_id=record.space_id,
            email=record.email,
            role=record.role,
            expires_at=record.expires_at,
            email_sent=record.email_sent,
        )


# ------------------------------------------------------------------ requests


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=128)
    display_name: str | None = Field(default=None, max_length=120)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=128)


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str = Field(min_length=1)


class LogoutRequest(BaseModel):
    """登出：只带 refresh token，服务端据此吊销对应的 ``refresh_tokens`` 行。"""

    model_config = ConfigDict(extra="forbid")

    refresh_token: str = Field(min_length=1)


class SwitchSpaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space_id: UUID


class SpaceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    stage_tag: str = Field(min_length=1, max_length=32)
    kind: str = "individual"
    settings: dict[str, Any] | None = None


class SpacePatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    stage_tag: str | None = Field(default=None, min_length=1, max_length=32)
    kind: str | None = None
    settings: dict[str, Any] | None = None
    status: str | None = None


class InviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    role: str = "student"


class AcceptInvitationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1)


class PasswordChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=72)


__all__ = [
    "AcceptInvitationRequest",
    "InvitationOut",
    "InviteRequest",
    "LoginRequest",
    "LogoutRequest",
    "MeOut",
    "MemberOut",
    "MembershipOut",
    "PasswordChangeRequest",
    "RefreshRequest",
    "RegisterRequest",
    "SpaceAccessOut",
    "SpaceCreateRequest",
    "SpaceOut",
    "SpacePatchRequest",
    "SwitchSpaceRequest",
    "TokenOut",
    "UserOut",
]