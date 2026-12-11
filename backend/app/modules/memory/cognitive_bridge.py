"""记忆 → 认知推断的只读桥（依赖 kernel 端口，不引用认知符号）。

边界：

* 只 import ``app.kernel.contracts.inference``；不得触碰 cognitive 的
  repository/models/contracts 或表。认知模块在 startup 注册 ``InferenceReader``，
  缺席时 ``get_service`` 抛 ``ServiceNotFound``，本桥降级为空。
* 影子模式闸门放在记忆侧：``cognitive_inference_exposed`` 为假（或只有
  ``cognitive_shadow_mode=True``）时一律返回空；认知服务自身也会再守一次。
* 只读：不创建推断、不把推断写成记忆事实、不改断言状态。
"""

from __future__ import annotations

from typing import Any

from app.kernel.context import ModuleContext
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.inference import InferenceReader, InferenceView
from app.kernel.errors import ServiceNotFound

#: 认知侧约定了“关于某条记忆事实的推断”使用的 subject_type。
MEMORY_FACT_SUBJECT_TYPE = "memory_fact"


class CognitiveBridge:
    """进程内单例；由 ``module.startup`` 注册，按请求惰性解析 reader。"""

    def __init__(self, module_ctx: ModuleContext) -> None:
        self._ctx = module_ctx

    def exposed(self) -> bool:
        """推断是否对业务可见：兼容 ``cognitive_inference_exposed`` 与影子模式。"""

        settings = getattr(self._ctx, "settings", None)
        flag = getattr(settings, "cognitive_inference_exposed", None)
        if flag is None:
            flag = not bool(getattr(settings, "cognitive_shadow_mode", True))
        return bool(flag)

    def _reader(self) -> InferenceReader | None:
        if not self.exposed():
            return None
        try:
            return self._ctx.get_service(InferenceReader)
        except ServiceNotFound:
            return None

    async def inferences_for_fact(
        self,
        ctx: RequestContext,
        fact_id: Any,
        *,
        limit: int = 20,
    ) -> tuple[InferenceView, ...]:
        """反查“关于这条记忆事实”的推断；不可见/缺席时返回空元组。"""

        reader = self._reader()
        if reader is None:
            return ()
        return tuple(
            await reader.list_inferences(
                ctx,
                subject_type=MEMORY_FACT_SUBJECT_TYPE,
                subject_id=str(fact_id),
                limit=max(1, min(int(limit), 50)),
            )
        )


__all__ = ["CognitiveBridge", "MEMORY_FACT_SUBJECT_TYPE"]
