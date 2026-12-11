"""跨模块推断读取端口（kernel 级）。

业务模块（如 memory）不得直接引用认知模块的符号或表；需要读取推断时只
依赖本契约。认知模块在 ``startup`` 注册实现；缺席时调用方
``get_service(InferenceReader)`` 会得到 ``ServiceNotFound``，自行降级为空。

本契约刻意只暴露中性 DTO，不包含认知模块的实现类型。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from app.kernel.contracts.context import RequestContext


@dataclass(frozen=True, slots=True)
class InferenceView:
    """推断的跨模块只读投影。"""

    inference_id: UUID
    task_type: str
    output_mode: str
    status: str
    as_of: datetime
    computed_at: datetime
    value: Mapping[str, Any] | None = None
    caveats: tuple[str, ...] = ()


@runtime_checkable
class InferenceReader(Protocol):
    """按主体读取推断；实现方负责影子模式/可见性闸门。"""

    async def list_inferences(
        self,
        ctx: RequestContext,
        *,
        subject_type: str | None = None,
        subject_id: str | None = None,
        limit: int = 20,
    ) -> tuple[InferenceView, ...]:
        ...


__all__ = ["InferenceReader", "InferenceView"]
