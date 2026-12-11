"""认知模块对 kernel ``InferenceReader`` 端口的适配器。

业务模块不直接引用认知符号；这里把 ``InferenceRecord`` 投影成中性
``InferenceView``，由认知模块在 startup 注册。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.inference import InferenceView
from app.modules.cognitive.contracts import InferenceReadService, InferenceRecord


def _text(value: Any) -> str:
    return str(getattr(value, "value", value))


def _value(value: Any) -> Mapping[str, Any] | None:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return dict(value)
    return {"value": value}


def _view(record: InferenceRecord) -> InferenceView:
    return InferenceView(
        inference_id=record.inference_id,
        task_type=_text(record.task_type),
        output_mode=_text(record.output_mode),
        status=_text(record.status),
        as_of=record.as_of,
        computed_at=record.computed_at,
        value=_value(record.value),
        caveats=tuple(str(item) for item in record.caveats),
    )


class KernelInferenceReader:
    """实现 kernel ``InferenceReader``，内部仍走认知只读服务（含影子闸门）。"""

    def __init__(self, reader: InferenceReadService) -> None:
        self._reader = reader

    async def list_inferences(
        self,
        ctx: RequestContext,
        *,
        subject_type: str | None = None,
        subject_id: str | None = None,
        limit: int = 20,
    ) -> tuple[InferenceView, ...]:
        page = await self._reader.list_inferences(
            ctx,
            subject_type=subject_type,
            subject_id=subject_id,
            limit=limit,
        )
        return tuple(_view(item) for item in page.items)


__all__ = ["KernelInferenceReader"]
