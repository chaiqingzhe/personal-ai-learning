"""``memory`` 模块描述符（注册器自动发现 ``app.modules.memory.module``）。

启动时注册只读契约 ``MemoryService``（实现
:class:`~app.modules.memory.service.SqlMemoryService`）。``depends_on=()``：
``attempt_events`` 只用独立 MetaData 的 Core 镜像只读查询，不 import
``attempts`` 内部实现，也不参与它的启动顺序。
"""

from __future__ import annotations

from fastapi import APIRouter

from app.kernel.context import ModuleContext
from app.modules.memory import models as _models  # noqa: F401 - 注册 user_memory_facts
from app.modules.memory.api import router as api_router
from app.modules.memory.assertions_api import router as assertions_router
from app.modules.memory.cognitive_contracts import (
    ContractCapabilities,
    EvidenceEventReader,
    MemoryReadService,
    SourceChangeFeed,
)
from app.modules.memory.contracts import MemoryService
from app.modules.memory.events import SqlEvidenceEventReader
from app.modules.memory.cognitive_bridge import CognitiveBridge
from app.modules.memory.facade import SqlMemoryFacade
from app.modules.memory.insights_api import router as insights_router
from app.modules.memory.lifecycle.api import router as lifecycle_router
from app.modules.memory.ops_api import router as ops_router
from app.modules.memory.search_api import router as search_router
from app.modules.memory.service import SqlMemoryService
from app.modules.memory.summary.generator import MemorySummaryService

# 运维只读门面（capabilities / changes / references）：最小加法，挂在 /api/v1/memory/contract
api_router.include_router(ops_router)
# 阶段 4 生命周期写入口（迁移/软删/恢复/源删除传播/清理 dry-run）
api_router.include_router(lifecycle_router)
# 阶段 5A 学科/知识点写读与检索
api_router.include_router(assertions_router)
api_router.include_router(search_router)
# 阶段 5B 总记忆/摘要
api_router.include_router(insights_router)


class MemoryModule:
    name = "memory"
    version = "0.1.0"
    depends_on: tuple[str, ...] = ()
    router: APIRouter | None = api_router

    def __init__(self) -> None:
        self._service: SqlMemoryService | None = None

    async def startup(self, ctx: ModuleContext) -> None:
        service = SqlMemoryService(ctx.db)
        ctx.register_service(MemoryService, service)
        # 跨模块只读契约（附录 A MR-0…MR-6）：无状态实现，按调用取短会话。
        facade = SqlMemoryFacade(ctx.db)
        ctx.register_service(ContractCapabilities, facade)
        ctx.register_service(MemoryReadService, facade)
        ctx.register_service(SourceChangeFeed, facade)
        ctx.register_service(EvidenceEventReader, SqlEvidenceEventReader(ctx.db))
        # 阶段 5B：摘要服务延迟解析 LLMClient（tutor 未就绪时自动规则降级）。
        ctx.register_service(
            MemorySummaryService, MemorySummaryService(ctx.db, ctx.services)
        )
        # 认知推断只读桥：cognitive 缺席/影子模式时自动返回空，不阻塞记忆读写。
        ctx.register_service(CognitiveBridge, CognitiveBridge(ctx))
        self._service = service

    async def shutdown(self) -> None:
        self._service = None


module = MemoryModule()