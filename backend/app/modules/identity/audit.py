"""identity 审计事件写入。

审计归属 platform 模块（``AuditService`` 契约），但 identity 在模块启动顺序上
早于 platform，因此这里不直接 import platform 内部实现，而是接收一个
**惰性 provider**：请求真正需要写审计时才解析 ``AuditService``。

约定：

* 审计失败绝不影响主流程（登录、刷新、邀请、删号照常完成）；
* ``detail`` 里固定带 ``result``（success/failure）与可用的 ``ip`` /
  ``user_agent``，与 ``audit_logs`` 的 actor/action/target 字段互补；
* 事件名使用 ``auth.login`` / ``invite.create`` 这类点分小写动作名。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from app.kernel.contracts.context import RequestContext
from app.modules.platform.contracts import AuditService

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AuditMeta:
    """一次请求里可审计的传输层信息（服务方法不依赖 FastAPI）。"""

    ip: str | None = None
    user_agent: str | None = None
    request_id: str | None = None


AuditProvider = Callable[[], AuditService | None]


class IdentityAuditSink:
    """把 identity 领域事件写进 ``audit_logs`` 的薄适配器。"""

    def __init__(self, provider: AuditProvider | None = None) -> None:
        self._provider = provider

    @property
    def enabled(self) -> bool:
        return self._provider is not None

    def _resolve(self) -> AuditService | None:
        if self._provider is None:
            return None
        try:
            return self._provider()
        except Exception:  # pragma: no cover - 启动顺序/测试替身导致不可用
            logger.debug("identity 审计服务暂不可用，跳过本次审计", exc_info=True)
            return None

    async def record(
        self,
        *,
        action: str,
        target_type: str,
        target_id: str | None = None,
        user_id: UUID | None = None,
        space_id: UUID | None = None,
        role: str = "",
        result: str = "success",
        meta: AuditMeta | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """写入一条审计；任何异常都在这里吞掉并记日志。"""

        service = self._resolve()
        if service is None:
            return

        request_id = (meta.request_id if meta else None) or str(uuid4())
        payload: dict[str, Any] = {"result": result}
        if meta is not None:
            if meta.ip:
                payload["ip"] = meta.ip
            if meta.user_agent:
                payload["user_agent"] = meta.user_agent
            if meta.request_id:
                payload["request_id"] = meta.request_id
        if detail:
            payload.update(detail)

        ctx = RequestContext(
            user_id=user_id,
            space_id=space_id,
            role=role or "",
            request_id=request_id,
            trace_id=request_id,
        )
        # 同时写一行 journal（RELEASE_CHECKLIST 1.1「journalctl 可见审计行」）：
        # 只记审计元数据，不记密码/token/邮箱等载荷。
        logger.info(
            "identity audit: action=%s result=%s target_type=%s target_id=%s "
            "user_id=%s request_id=%s",
            action,
            result,
            target_type,
            target_id or "-",
            user_id or "-",
            request_id,
        )
        try:
            await service.log(
                ctx,
                action=action,
                target_type=target_type,
                target_id=target_id,
                detail=payload,
            )
        except Exception:  # noqa: BLE001 - 审计失败不能破坏主流程
            logger.warning("identity 审计写入失败: action=%s", action, exc_info=True)


__all__ = ["AuditMeta", "IdentityAuditSink"]