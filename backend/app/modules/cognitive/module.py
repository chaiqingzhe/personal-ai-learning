"""``cognitive`` 模块描述符（注册器自动发现 ``app.modules.cognitive.module``）。

启动时注册两个跨模块服务：

* ``InferenceReadService`` —— 上层只读（列表/详情/反查）
* ``InferenceStatusService`` —— 管理（撤销 / 重算请求）

``depends_on=()``：认知模块**不依赖任何业务模块的启动顺序**。它缺席时
所有业务功能照常工作（零侵入，任务书红线 9）。对 ``attempts`` /
``planning`` / ``memory`` 的读取一律经各自公开契约，缺失时显式降级。
"""

from __future__ import annotations

from fastapi import APIRouter

from app.kernel.context import ModuleContext
from app.kernel.contracts.inference import InferenceReader
from app.modules.cognitive import models as _models  # noqa: F401 - 注册四张表
from app.modules.cognitive.api import router as api_router
from app.modules.cognitive.contracts import (
    InferenceReadService,
    InferenceStatusService,
)
from app.modules.cognitive.kernel_adapter import KernelInferenceReader
from app.modules.cognitive.repository import InferenceLedgerRepository
from app.modules.cognitive.service import (
    SqlInferenceReadService,
    SqlInferenceStatusService,
)


class CognitiveModule:
    name = "cognitive"
    version = "0.1.0"
    #: 刻意不依赖任何模块：模块内部只用 kernel 契约与公开契约。
    depends_on: tuple[str, ...] = ()
    router: APIRouter | None = api_router

    def __init__(self) -> None:
        self._read: SqlInferenceReadService | None = None
        self._status: SqlInferenceStatusService | None = None

    async def startup(self, ctx: ModuleContext) -> None:
        repo = InferenceLedgerRepository(ctx.db)
        # 影子模式闸门下沉到服务层：任何模块经 get_service 读取都受同一约束。
        exposed = bool(getattr(ctx.settings, "cognitive_inference_exposed", False))
        read = SqlInferenceReadService(repo, exposed=exposed)
        status = SqlInferenceStatusService(repo, exposed=exposed)
        ctx.register_service(InferenceReadService, read)
        ctx.register_service(InferenceStatusService, status)
        # kernel 端口：业务模块只依赖中性契约，不引用认知符号。
        ctx.register_service(InferenceReader, KernelInferenceReader(read))
        self._read = read
        self._status = status

    async def shutdown(self) -> None:
        self._read = None
        self._status = None


module = CognitiveModule()
