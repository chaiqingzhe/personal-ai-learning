"""邀请邮件：可配置 SMTP 的「发信 / 不发信 / 发失败」三条路径。

覆盖的重点不是 SMTP 协议细节（那是标准库的事），而是项目自己的三条契约：

1. **未配置 SMTP 不等于功能坏**：邀请接口照常 201 + 返回 token，
   ``email_sent=False``，前端据此提示「手动转发」；
2. **配置好就该真发**：邮件正文里有可点的链接**和**可手抄的 token，两者必须一致；
3. **发信失败只降级、不连坐**：SMTP 抛异常时邀请仍然有效，只是 ``email_sent``
   保持 False——否则一次邮件故障会让整个邀请功能不可用。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.adapters.email_sender import (
    InvitationEmail,
    NullEmailSender,
    SmtpEmailSender,
    build_accept_url,
    build_email_sender,
    is_deliverable_recipient,
)
from app.kernel.config.settings import Settings
from app.modules.identity.contracts import IdentityService
from app.modules.identity.models import User
from app.modules.identity.service import InvitationRecord

BASE = "/api/v1/identity"
PASSWORD = "CorrectHorse!42"


# --------------------------------------------------------------------- helpers


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


def _register(client: TestClient, email: str):  # noqa: ANN202
    return client.post(
        f"{BASE}/auth/register",
        json={"email": email, "password": PASSWORD, "display_name": None},
    )


def _activate(app, email: str) -> None:  # noqa: ANN001
    async def _do() -> None:
        async with app.state.db.session() as session:
            user = await session.scalar(select(User).where(User.email == email))
            assert user is not None
            user.is_active = True

    _run(_do())


def _login(client: TestClient, email: str) -> str:
    response = client.post(
        f"{BASE}/auth/login", json={"email": email, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def _owner_token(client: TestClient, app) -> str:  # noqa: ANN001
    email = "owner@example.com"
    assert _register(client, email).status_code == 201
    _activate(app, email)
    return _login(client, email)


def _create_space(client: TestClient, app, token: str) -> str:  # noqa: ANN001
    profiles = app.state.config.get(None, "stage_profiles")
    stage_tag = next(iter(profiles))
    response = client.post(
        f"{BASE}/spaces",
        json={"name": "邮件测试空间", "stage_tag": stage_tag, "kind": "individual"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    return response.json()["space_id"]


def _identity_service(app):  # noqa: ANN001
    return app.state.ctx.with_module("test").get_service(IdentityService)


class _RecordingSender:
    """口袋发送器：记下收到的邮件，不发网络请求。"""

    def __init__(self, *, succeed: bool = True) -> None:
        self.configured = True
        self.succeed = succeed
        self.sent: list[InvitationEmail] = []

    async def send_invitation(self, mail: InvitationEmail) -> bool:
        self.sent.append(mail)
        return self.succeed


class _BrokenSender(_RecordingSender):
    """模拟「SMTP 挂了」：业务层必须当作 email_sent=False 处理。"""

    def __init__(self) -> None:
        super().__init__(succeed=False)


# ---------------------------------------------------------------- 适配器单测


def test_build_email_sender_degrades_to_null_without_credentials() -> None:
    """SMTP 三要素缺任意一项都不发信（尤其防止「只配了 host 就以为能发」）。"""

    # 显式清空三要素，并跳过 .env：开发机可能真的填了授权码（本地 .env 被 gitignore），
    # 这条用例检验的是「缺项降级」分支，不能依赖「环境里恰好没有 .env」。
    assert isinstance(
        build_email_sender(
            Settings(_env_file=None, smtp_host="", smtp_user="", smtp_password="")
        ),
        NullEmailSender,
    )
    assert isinstance(
        build_email_sender(
            Settings(
                _env_file=None,
                smtp_host="smtp.qq.com",
                smtp_user="",
                smtp_password="",
            )
        ),
        NullEmailSender,
    )
    assert isinstance(
        build_email_sender(
            Settings(
                _env_file=None,
                smtp_host="smtp.qq.com",
                smtp_user="a@qq.com",
                smtp_password="",
            )
        ),
        NullEmailSender,
    )


def test_build_email_sender_uses_qq_defaults() -> None:
    sender = build_email_sender(
        Settings(
            smtp_host="smtp.qq.com",
            smtp_user="1916715291@qq.com",
            smtp_password="auth-code",
            smtp_from="",
        )
    )
    assert isinstance(sender, SmtpEmailSender)
    assert sender.configured is True


def test_build_email_sender_never_sends_in_test_env() -> None:
    """测试环境即使配了真实 SMTP 也必须降级，避免夹具收件人触发真实退信。

    2026-12-12 事故：pytest 的 ``Settings`` 读到了仓库 ``.env`` 里的 QQ 授权码，
    测试夹具用 ``*@example.com`` 建邀请 → 真的发信 → 真实邮箱收到约 60 封退信。
    """

    assert isinstance(
        build_email_sender(
            Settings(
                _env_file=None,
                env="test",
                smtp_host="smtp.qq.com",
                smtp_user="1916715291@qq.com",
                smtp_password="auth-code",
            )
        ),
        NullEmailSender,
    )


def test_reserved_recipient_domains_are_never_delivered() -> None:
    for address in (
        "student1@example.com",
        "patch_teacher@example.com",
        "a@sub.example.org",
        "b@example.net",
        "c@invalid",
        "d@localhost",
        "not-an-address",
        "",
    ):
        assert is_deliverable_recipient(address) is False, address
    for address in ("real.user@qq.com", "teacher@gmail.com", "a@163.com"):
        assert is_deliverable_recipient(address) is True, address


def test_smtp_sender_skips_reserved_domain_without_connecting(monkeypatch) -> None:  # noqa: ANN001
    """保留域名必须在建立 SMTP 连接之前就被拦下（否则就会产生退信）。"""

    def _explode(*args: Any, **kwargs: Any):  # noqa: ANN202
        raise AssertionError("保留域名不应尝试连接 SMTP")

    monkeypatch.setattr("app.adapters.email_sender.smtplib.SMTP_SSL", _explode)
    sender = SmtpEmailSender(
        host="smtp.qq.com",
        port=465,
        user="1916715291@qq.com",
        password="auth-code",
    )
    assert _run(sender.send_invitation(_invitation_mail())) is False


def test_accept_url_joins_frontend_base_without_double_slash() -> None:
    settings = Settings(frontend_base_url="https://learn.example.com/")
    assert (
        build_accept_url(settings, "abc123")
        == "https://learn.example.com/accept-invitation?token=abc123"
    )


def _invitation_mail() -> InvitationEmail:
    return InvitationEmail(
        # 非保留域名：适配器会先过「保留域名不发信」的闸，用 example.com 会被直接拦下。
        to="student@school.edu.cn",
        space_name="高二物理",
        role="teacher",
        accept_url="http://127.0.0.1:5173/accept-invitation?token=tok-123",
        token="tok-123",
        expires_on="2026-12-18 23:00（北京时间）",
        inviter="张老师",
    )


class _FakeSmtp:
    """替身 SMTP_SSL：只验证「发了谁、从哪发、正文含什么」。"""

    instances: list["_FakeSmtp"] = []

    def __init__(self, host: str, port: int, *, timeout: float, context: Any) -> None:
        self.host = host
        self.port = port
        self.logged_in: tuple[str, str] | None = None
        self.messages: list[Any] = []
        _FakeSmtp.instances.append(self)

    def __enter__(self) -> "_FakeSmtp":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        self.logged_in = (user, password)

    def send_message(self, message: Any) -> None:
        self.messages.append(message)


def test_smtp_sender_builds_and_sends_chinese_invitation(monkeypatch) -> None:  # noqa: ANN001
    _FakeSmtp.instances = []
    monkeypatch.setattr("app.adapters.email_sender.smtplib.SMTP_SSL", _FakeSmtp)

    sender = SmtpEmailSender(
        host="smtp.qq.com",
        port=465,
        user="1916715291@qq.com",
        password="auth-code",
        sender="",
    )
    ok = _run(sender.send_invitation(_invitation_mail()))

    assert ok is True
    smtp = _FakeSmtp.instances[-1]
    assert (smtp.host, smtp.port) == ("smtp.qq.com", 465)
    assert smtp.logged_in == ("1916715291@qq.com", "auth-code")
    message = smtp.messages[-1]
    assert message["To"] == "student@school.edu.cn"
    # 中文标题必须被编码成 RFC 2047，否则 QQ 邮箱显示乱码。
    subject = str(make_header(decode_header(str(message["Subject"]))))
    assert "邀请你加入学习空间" in subject
    assert "高二物理" in subject
    # Date / Message-ID 缺一不可：没有 Date，QQ 收件箱时间列为空且排序落到最后。
    assert message["Date"], "邮件缺少 Date 头"
    assert parsedate_to_datetime(str(message["Date"])) is not None
    assert "@" in str(message["Message-ID"])
    body = message.get_content()
    assert "http://127.0.0.1:5173/accept-invitation?token=tok-123" in body
    assert "tok-123" in body
    assert "老师" in body


def test_smtp_sender_returns_false_instead_of_raising(monkeypatch) -> None:  # noqa: ANN001
    class _ExplodingSmtp(_FakeSmtp):
        def login(self, user: str, password: str) -> None:
            raise OSError("smtp 连接被拒")

    monkeypatch.setattr("app.adapters.email_sender.smtplib.SMTP_SSL", _ExplodingSmtp)
    sender = SmtpEmailSender(
        host="smtp.qq.com", port=465, user="a@qq.com", password="x"
    )
    assert _run(sender.send_invitation(_invitation_mail())) is False


# ------------------------------------------------------------ 接口级集成测试


def test_invite_without_smtp_still_returns_token(client: TestClient, app) -> None:  # noqa: ANN001
    """未配 SMTP（默认）：201 + token，email_sent=False。"""

    # 显式注入 Null 实现：本地 .env 可能配了真 SMTP（开发机填了授权码），
    # 否则这条用例会真的往外发信、还断言不到 False。
    _identity_service(app)._email_sender = NullEmailSender()
    token = _owner_token(client, app)
    space_id = _create_space(client, app, token)
    response = client.post(
        f"{BASE}/spaces/{space_id}/invite",
        json={"email": "invitee@example.com", "role": "teacher"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["token"]
    assert body["email_sent"] is False
    assert body["email"] == "invitee@example.com"


def test_invite_sends_mail_when_sender_injected(client: TestClient, app) -> None:  # noqa: ANN001
    """配了发信器：201 + email_sent=True，正文链接里带着同一个 token。"""

    sender = _RecordingSender()
    _identity_service(app)._email_sender = sender

    token = _owner_token(client, app)
    space_id = _create_space(client, app, token)
    response = client.post(
        f"{BASE}/spaces/{space_id}/invite",
        json={"email": "invitee2@example.com", "role": "student"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["email_sent"] is True

    assert len(sender.sent) == 1
    mail = sender.sent[0]
    assert mail.to == "invitee2@example.com"
    assert mail.space_name == "邮件测试空间"
    assert mail.role == "student"
    assert body["token"] in mail.accept_url
    assert mail.inviter == "owner@example.com"


def test_invite_survives_mail_failure(client: TestClient, app) -> None:  # noqa: ANN001
    """发信失败只降级：邀请照样 201 可用，email_sent=False。"""

    _identity_service(app)._email_sender = _BrokenSender()

    token = _owner_token(client, app)
    space_id = _create_space(client, app, token)
    response = client.post(
        f"{BASE}/spaces/{space_id}/invite",
        json={"email": "invitee3@example.com", "role": "teacher"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["email_sent"] is False
    # 邀请本身仍然有效：token 照常返回（接受流程由 e2e/07 覆盖）。
    assert isinstance(body["token"], str) and len(body["token"]) > 20


def test_invitation_record_defaults_to_not_sent() -> None:
    """记录对象默认 email_sent=False，避免旧调用方误以为已发信。"""

    record = InvitationRecord(
        token="t",
        space_id=uuid4(),
        email="a@example.com",
        role="teacher",
        expires_at=datetime.now(timezone.utc),
    )
    assert record.email_sent is False
