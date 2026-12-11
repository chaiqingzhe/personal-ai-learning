"""Module descriptor auto-discovered as ``app.modules.curriculum.module``."""

from __future__ import annotations

from fastapi import APIRouter

from app.kernel.context import ModuleContext
from app.modules.curriculum import models as _models  # noqa: F401 - register tables
from app.modules.curriculum.api import router as api_router
from app.modules.curriculum.service import CurriculumService


class CurriculumModule:
    """Turns an arbitrary topic into a knowledge graph the engine can teach."""

    name = "curriculum"
    version = "0.1.0"
    depends_on: tuple[str, ...] = ("identity", "knowledge", "attempts")
    #: ``attempts`` 只用于读掌握度（``list_states``）；启动顺序上先于本模块，
    #: 但运行时仍走 ``has()`` 探测——未装配时路径降级成 ``unavailable``。
    router: APIRouter | None = api_router

    def __init__(self) -> None:
        self._services: tuple[object, ...] = ()

    async def startup(self, ctx: ModuleContext) -> None:
        service = CurriculumService(ctx.db, services=ctx.services)
        ctx.register_service(CurriculumService, service)
        self._services = (service,)

    async def shutdown(self) -> None:
        self._services = ()


module = CurriculumModule()
