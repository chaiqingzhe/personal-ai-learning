"""identity 模块描述符（必须导出名为 ``module`` 的对象）。"""

from __future__ import annotations

import logging

from fastapi import APIRouter

from app.kernel.config.registry import ConfigRegistry
from app.kernel.context import ModuleContext
from app.modules.identity import models as _models  # noqa: F401 - 注册 4+2 张表
from app.modules.identity.api import router as api_router
from app.modules.identity.audit import IdentityAuditSink
from app.modules.identity.contracts import IdentityService
from app.modules.identity.service import SqlIdentityService
from app.modules.platform.contracts import AuditService

logger = logging.getLogger(__name__)


class IdentityModule:
    name = "identity"
    version = "0.1.0"
    depends_on: tuple[str, ...] = ()
    router: APIRouter | None = api_router

    def __init__(self) -> None:
        self._service: SqlIdentityService | None = None

    async def startup(self, ctx: ModuleContext) -> None:
        """注册服务，并把已有 spaces 的 settings 灌进 ConfigRegistry。"""

        try:
            config: ConfigRegistry | None = ctx.config_registry
        except TypeError:  # 自定义 config 适配器不提供 set_override
            logger.warning("当前 config 适配器不是 ConfigRegistry，跳过空间配置同步")
            config = None

        # identity 先于 platform 启动，所以审计服务只能惰性解析：
        # 真正写审计时（请求阶段）platform 一定已 startup；测试里未注册则静默跳过。
        identity_ctx = ctx.with_module("identity")
        audit_sink = IdentityAuditSink(
            lambda: identity_ctx.get_service(AuditService)
        )

        service = SqlIdentityService(
            ctx.db,
            settings=ctx.settings,
            config=config,
            audit=audit_sink,
        )
        ctx.register_service(IdentityService, service)
        self._service = service
        # 迁移未执行时同步会记 warning 而不是让整个应用起不来。
        await service.sync_all_space_settings()

    async def shutdown(self) -> None:
        self._service = None


module = IdentityModule()