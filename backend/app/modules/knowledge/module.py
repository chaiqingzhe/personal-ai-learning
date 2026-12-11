"""Module descriptor. Must export an object named ``module``."""

from __future__ import annotations

from fastapi import APIRouter

from app.kernel.context import ModuleContext
from app.modules.knowledge import models as _models  # noqa: F401 - register tables
from app.modules.knowledge.api import router as api_router
from app.modules.knowledge.contracts import (
    KnowledgeGraphService,
    KnowledgeGraphWriter,
)
from app.modules.knowledge.mapping import KnowledgeNodeQuestionStore
from app.modules.knowledge.service import (
    SqlKnowledgeGraphService,
    SqlKnowledgeStore,
)
from app.modules.knowledge.writer import SqlKnowledgeGraphWriter


class KnowledgeModule:
    name = "knowledge"
    version = "0.1.0"
    depends_on: tuple[str, ...] = ()
    router: APIRouter | None = api_router

    def __init__(self) -> None:
        self._services: tuple[object, ...] = ()

    async def startup(self, ctx: ModuleContext) -> None:
        """Register the graph facade and the CRUD store."""

        graph = SqlKnowledgeGraphService(ctx.db)
        store = SqlKnowledgeStore(ctx.db)
        ctx.register_service(KnowledgeGraphService, graph)
        ctx.register_service(SqlKnowledgeGraphService, graph)
        ctx.register_service(SqlKnowledgeStore, store)
        mapping = KnowledgeNodeQuestionStore(ctx.db)
        ctx.register_service(KnowledgeNodeQuestionStore, mapping)
        writer = SqlKnowledgeGraphWriter(ctx.db)
        ctx.register_service(KnowledgeGraphWriter, writer)
        self._services = (graph, store, mapping, writer)

    async def shutdown(self) -> None:
        """Release resources here (called in reverse dependency order)."""

        self._services = ()


module = KnowledgeModule()