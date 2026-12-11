"""记忆 → 认知推断只读桥的单元测试（父项目，kernel 端口）。

覆盖“暴露/影子模式/端口缺失/读取映射”；API 侧直接调用路由函数，验证
``sources.inference_refs`` 的可选注入不阻塞原响应。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from app.kernel.contracts.inference import InferenceReader, InferenceView
from app.kernel.errors import ServiceNotFound
from app.modules.memory import api as memory_api
from app.modules.memory.cognitive_bridge import CognitiveBridge


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


def _view(**overrides: Any) -> InferenceView:
    data: dict[str, Any] = {
        "inference_id": uuid4(),
        "task_type": "task_completion_probability",
        "output_mode": "estimate",
        "status": "active",
        "as_of": datetime(2026, 12, 10, tzinfo=UTC),
        "computed_at": datetime(2026, 12, 10, tzinfo=UTC),
        "value": {"probability": 0.7},
        "caveats": (),
    }
    data.update(overrides)
    return InferenceView(**data)


class _Reader:
    def __init__(self, items: tuple[InferenceView, ...] = ()) -> None:
        self.items = items
        self.calls: list[dict[str, Any]] = []

    async def list_inferences(self, ctx, **kwargs):  # noqa: ANN001
        self.calls.append(kwargs)
        return self.items


class _Settings:
    def __init__(self, exposed: bool = True) -> None:
        self.cognitive_inference_exposed = exposed


class _ModuleCtx:
    def __init__(self, reader: _Reader | None, *, exposed: bool = True) -> None:
        self._reader = reader
        self.settings = _Settings(exposed)

    def get_service(self, _proto):  # noqa: ANN001
        if self._reader is None:
            raise ServiceNotFound("service_not_found", "未注册")
        return self._reader


def test_bridge_reads_fact_inferences() -> None:
    fact_id = uuid4()
    record = _view()
    reader = _Reader((record,))
    bridge = CognitiveBridge(_ModuleCtx(reader))

    records = _run(bridge.inferences_for_fact(object(), fact_id, limit=5))

    assert records == (record,)
    assert reader.calls == [
        {"subject_type": "memory_fact", "subject_id": str(fact_id), "limit": 5}
    ]


def test_bridge_hides_inferences_in_shadow_mode() -> None:
    reader = _Reader((_view(),))
    bridge = CognitiveBridge(_ModuleCtx(reader, exposed=False))

    assert bridge.exposed() is False
    assert _run(bridge.inferences_for_fact(object(), uuid4())) == ()
    assert reader.calls == []


def test_bridge_degrades_when_port_missing() -> None:
    bridge = CognitiveBridge(_ModuleCtx(None))

    assert _run(bridge.inferences_for_fact(object(), uuid4())) == ()


def test_kernel_inference_reader_registered(app, client) -> None:  # noqa: ANN001
    reader = app.state.ctx.with_module("memory").get_service(InferenceReader)

    assert reader is not None


def test_bridge_registered_in_real_app(app, client) -> None:  # noqa: ANN001
    bridge = app.state.ctx.with_module("memory").get_service(CognitiveBridge)

    assert isinstance(bridge, CognitiveBridge)
    # 默认影子模式开启：推断对业务不可见。
    assert bridge.exposed() is False


class _FakeMemoryService:
    def __init__(self, fact_id: UUID) -> None:
        self.fact_id = fact_id

    async def get_sources(self, ctx, fact_id):  # noqa: ANN001
        fact = SimpleNamespace(id=self.fact_id, source_event_ids=[str(uuid4())])
        return fact, ()


class _FakeBridge:
    def __init__(self, records: tuple[Any, ...], *, boom: bool = False) -> None:
        self.records = records
        self.boom = boom

    async def inferences_for_fact(self, ctx, fact_id, **kwargs):  # noqa: ANN001
        if self.boom:
            raise RuntimeError("cognitive down")
        return self.records


def _stub_request() -> SimpleNamespace:
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace()))
    )


def test_sources_includes_inference_refs(monkeypatch) -> None:  # noqa: ANN001
    fact_id = uuid4()
    record = _view(value={"probability": 0.8})
    monkeypatch.setattr(
        memory_api, "_service", lambda _request: _FakeMemoryService(fact_id)
    )
    monkeypatch.setattr(memory_api, "_bridge", lambda _request: _FakeBridge((record,)))

    out = _run(memory_api.fact_sources(fact_id, _stub_request(), object()))

    assert out.fact_id == fact_id
    assert len(out.inference_refs) == 1
    ref = out.inference_refs[0]
    assert ref.inference_id == record.inference_id
    assert ref.is_inference is True
    assert ref.value == {"probability": 0.8}


def test_sources_survives_cognitive_failure(monkeypatch) -> None:  # noqa: ANN001
    fact_id = uuid4()
    monkeypatch.setattr(
        memory_api, "_service", lambda _request: _FakeMemoryService(fact_id)
    )
    monkeypatch.setattr(
        memory_api, "_bridge", lambda _request: _FakeBridge((), boom=True)
    )

    out = _run(memory_api.fact_sources(fact_id, _stub_request(), object()))

    assert out.inference_refs == []
