"""邀请邮件发送（可选 SMTP，默认「不配置就不发」）。

为什么单独放一个适配器
----------------------
邀请流程的**产品语义**是「邀请人把链接发给被邀请人」。链接怎么送达可以有两种：

* 人工转发（现状，零依赖）：邀请接口返回 token，前端把它拼成
  ``/accept-invitation?token=…`` 展示给邀请人复制；
* 自动发信（本模块）：``APP_SMTP_*`` 配齐后，邀请接口顺手把同一链接发到对方邮箱。

两条路径产出的 token 完全一样，所以「配了 SMTP」只是省一次复制粘贴，**不改变**
邀请/接受/过期的任何约束。

设计约束
--------
* **只依赖标准库**（``smtplib`` + ``email.message``）：不引入新的第三方包，
  少一个需要审计的依赖；QQ 邮箱/企业邮箱/Gmail 都支持。
* **未配置 = 静默降级**，不是错误：``NullEmailSender`` 永远返回 ``False``，
  接口照常返回 token。这样「没配邮箱」和「发了但失败」在业务层是同一个结果
  （``email_sent=False``），调用方只需要看这个布尔值决定是否提示「请手动转发」。
* **发信失败不连坐邀请**：SMTP 挂掉、授权码过期、对方邮箱拒收都只记 warning，
  邀请本身仍然有效——否则一次邮件服务故障会让邀请功能整体不可用。
* **异步不阻塞事件循环**：``smtplib`` 是同步阻塞的，这里用
  ``asyncio.to_thread`` 丢到线程池，避免发一封信卡住整个 worker。

QQ 邮箱配置（``backend/.env``）::

    APP_SMTP_HOST=smtp.qq.com
    APP_SMTP_PORT=465
    APP_SMTP_SSL=true
    APP_SMTP_USER=1916715291@qq.com
    # 不是 QQ 登录密码：QQ 邮箱「设置 → 账户 → 开启 SMTP 服务」生成的授权码
    APP_SMTP_PASSWORD=<授权码>

其他服务商改 host/port 即可：587 端口把 ``APP_SMTP_SSL`` 置 false（走 STARTTLS）。
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Protocol, runtime_checkable

from app.kernel.config.settings import Settings

logger = logging.getLogger(__name__)

#: 角色中文名：邮件正文写给「人」看，不暴露 owner/teacher/student 这些枚举字面量。
_ROLE_LABELS = {"owner": "所有者", "teacher": "老师", "student": "学生"}

#: RFC 2606 / RFC 6761 保留域名：**永远不会有人收到**，发出去只会触发退信。
#: 2026-12-12 曾因测试夹具用 ``*@example.com`` 建邀请、而 pytest 又读到了真实
#: ``.env`` 里的 QQ SMTP 凭据，导致约 60 封退信打进真实邮箱。这里做最后一道闸：
#: 保留域名一律不发信（返回 False，业务上等同「未配置/发送失败」）。
_RESERVED_EMAIL_DOMAINS = frozenset(
    {"example.com", "example.org", "example.net", "invalid", "localhost", "test"}
)


def is_deliverable_recipient(address: str) -> bool:
    """收件地址是否值得真的发信（拒绝占位域名与空地址）。"""

    candidate = (address or "").strip().lower()
    if "@" not in candidate:
        return False
    domain = candidate.rsplit("@", 1)[-1]
    if not domain or domain in _RESERVED_EMAIL_DOMAINS:
        return False
    # 允许 ``*.example.com`` / ``*.invalid`` 之类的子域（仍然是保留域）。
    return not any(
        domain == reserved or domain.endswith("." + reserved)
        for reserved in _RESERVED_EMAIL_DOMAINS
    )



@dataclass(frozen=True, slots=True)
class InvitationEmail:
    """一封建组邀请邮件所需的全部信息（不含任何服务端状态）。"""

    to: str
    space_name: str
    role: str
    accept_url: str
    token: str
    expires_on: str
    inviter: str | None = None


@runtime_checkable
class EmailSender(Protocol):
    """邮件发送端口：业务层只依赖这个协议，测试里可以注入口袋实现。"""

    @property
    def configured(self) -> bool:
        """是否具备真正发信的能力（用于启动日志/健康检查）。"""

    async def send_invitation(self, mail: InvitationEmail) -> bool:
        """发送一封邀请邮件；成功 ``True``，未配置或失败 ``False``（不抛异常）。"""


class NullEmailSender:
    """未配置 SMTP 时的空实现：永远不发送，永远返回 ``False``。"""

    @property
    def configured(self) -> bool:
        return False

    async def send_invitation(self, mail: InvitationEmail) -> bool:  # noqa: ARG002
        return False


class SmtpEmailSender:
    """标准库 ``smtplib`` 实现；SSL（465）与 STARTTLS（587）都支持。"""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        user: str,
        password: str,
        sender: str = "",
        use_ssl: bool = True,
        timeout: float = 10.0,
    ) -> None:
        self._host = host.strip()
        self._port = int(port)
        self._user = user.strip()
        self._password = password
        self._sender = (sender or user).strip()
        self._use_ssl = use_ssl
        self._timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self._host and self._user and self._password)

    async def send_invitation(self, mail: InvitationEmail) -> bool:
        if not self.configured:
            return False
        if not is_deliverable_recipient(mail.to):
            logger.info(
                "跳过保留域名收件人，不发信（不会产生退信）: to=%s space=%s",
                mail.to,
                mail.space_name,
            )
            return False
        message = self._build_message(mail)
        try:
            await asyncio.to_thread(self._send_sync, message)
        except Exception as exc:  # noqa: BLE001 - 失败只记日志，绝不连坐邀请
            logger.warning(
                "邀请邮件发送失败: to=%s space=%s error=%s",
                mail.to,
                mail.space_name,
                exc,
            )
            return False
        logger.info("邀请邮件已发送: to=%s space=%s", mail.to, mail.space_name)
        return True

    # ------------------------------------------------------------------ internals

    def _build_message(self, mail: InvitationEmail) -> EmailMessage:
        role_label = _ROLE_LABELS.get(mail.role, mail.role)
        inviter = mail.inviter or "学习空间的管理员"
        message = EmailMessage()
        message["Subject"] = f"邀请你加入学习空间「{mail.space_name}」"
        # formataddr 负责把中文显示名编码成 RFC 2047（QQ/163 才不会显示乱码）。
        message["From"] = formataddr(("个人 AI 学习系统", self._sender))
        message["To"] = mail.to
        # Date / Message-ID 不是「可选项」：缺 Date 时收件端按时间排序会把这封排到最后，
        # QQ 网页收件箱的时间列也是空的（看起来像异常邮件）；缺 Message-ID 还会拉低
        # 反垃圾评分。两条都由标准库生成，无额外依赖。
        message["Date"] = formatdate(localtime=True)
        domain = self._sender.split("@", 1)[1] if "@" in self._sender else None
        message["Message-ID"] = make_msgid(domain=domain)
        message.set_content(
            f"{inviter} 邀请你以「{role_label}」身份加入学习空间「{mail.space_name}」。\n"
            f"\n"
            f"点开下面的链接接受邀请（{mail.expires_on} 前有效）：\n"
            f"{mail.accept_url}\n"
            f"\n"
            f"链接打不开时，也可以在「接受邀请」页面手动粘贴这串邀请码：\n"
            f"{mail.token}\n"
            f"\n"
            f"这封邮件由系统自动发送，请勿直接回复。\n"
        )
        return message

    def _send_sync(self, message: EmailMessage) -> None:
        if self._use_ssl:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(
                self._host, self._port, timeout=self._timeout, context=context
            ) as smtp:
                smtp.login(self._user, self._password)
                smtp.send_message(message)
            return
        with smtplib.SMTP(self._host, self._port, timeout=self._timeout) as smtp:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
            smtp.login(self._user, self._password)
            smtp.send_message(message)


def build_email_sender(settings: Settings) -> EmailSender:
    """按配置装配发送器；三要素不齐时退化为 ``NullEmailSender``。"""

    # 测试环境永不真发信：pytest 的 ``Settings`` 能读到仓库里的 ``.env``，
    # 一旦运维填了真实 SMTP 授权码，测试夹具里的 example.com 收件人就会触发
    # 真实退信（2026-12-12 事故）。显式按 env 关闭，测试无法「意外联网」。
    if settings.env == "test":
        logger.debug("test 环境不发送邮件，邀请只返回链接")
        return NullEmailSender()
    if not (settings.smtp_host and settings.smtp_user and settings.smtp_password):
        logger.debug("未配置 SMTP，邀请邮件只返回链接（人工转发）")
        return NullEmailSender()
    return SmtpEmailSender(
        host=settings.smtp_host,
        port=settings.smtp_port,
        user=settings.smtp_user,
        password=settings.smtp_password,
        sender=settings.smtp_from,
        use_ssl=settings.smtp_ssl,
    )


def build_accept_url(settings: Settings, token: str) -> str:
    """邀请落地页完整地址；前端路由固定为 ``/accept-invitation``。"""

    base = (settings.frontend_base_url or "").rstrip("/")
    return f"{base}/accept-invitation?token={token}"


__all__ = [
    "EmailSender",
    "InvitationEmail",
    "NullEmailSender",
    "SmtpEmailSender",
    "build_accept_url",
    "build_email_sender",
    "is_deliverable_recipient",
]
