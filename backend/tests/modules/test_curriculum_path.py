"""「同一门课程、两个账号从不同位置开始」的服务级验收测试（B3 验收 1）。

这里刻意**自带**假件（不 import ``test_curriculum``）：大纲 LLM、图谱写入器、
掌握度服务、服务注册表都是本文件私有的，避免两个测试文件互相耦合。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Sequence
from uuid import UUID, uuid4

import pytest

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import LLMClient, LLMResponse
from app.kernel.errors import NotFound
from app.kernel.db.database import Database
from app.modules.attempts.contracts import KnowledgeStateService, KnowledgeStateView
from app.modules.curriculum.models import CurriculumTopic
from app.modules.curriculum.schemas import TopicCreateRequest
from app.modules.curriculum.service import OUTLINE_MAX_TOKENS, CurriculumService
from app.modules.knowledge.contracts import KnowledgeGraphWriter


def ctx(user_id: UUID | None = None, space_id: UUID | None = None) -> RequestContext:
    return RequestContext(
        user_id=user_id or uuid4(),
        space_id=space_id or uuid4(),
        role="teacher",
        request_id="test",
        trace_id="trace",
    )


def outline_payload(codes: Sequence[str] = ("a", "b")) -> str:
    nodes = [
        {
            "code": code,
            "name": f"节点{code}",
            "summary": "摘要",
            "difficulty": 1 + index,
            # 第一个节点无先修，其余串成链
            "prereqs": [] if index == 0 else [codes[index - 1]],
        }
        for index, code in enumerate(codes)
    ]
    return json.dumps({"title": "测试主题", "nodes": nodes}, ensure_ascii=False)


class StubLLM:
    def __init__(self, contents: list[str]) -> None:
        self._contents = contents
        self.calls = 0
        self.kwargs: list[dict[str, Any]] = []

    async def chat(self, ctx: RequestContext, messages: Any, **kwargs: Any) -> LLMResponse:
        self.kwargs.append(dict(kwargs))
        content = self._contents[min(self.calls, len(self._contents) - 1)]
        self.calls += 1
        return LLMResponse(
            content=content,
            model="stub",
            provider="stub",
            input_tokens=1,
            output_tokens=1,
            latency_ms=1,
            finish_reason="stop",
        )


class StableWriter:
    """同一 code 永远拿回同一个 id——和真实 ``upsert_nodes`` 的幂等语义一致。"""

    def __init__(self) -> None:
        self.ids: dict[str, UUID] = {}
        self.nodes: list[Any] = []
        self.edges: list[Any] = []
        self.deleted_sources: list[str] = []

    async def upsert_nodes(self, ctx: RequestContext, nodes: Sequence[Any]) -> list[UUID]:
        self.nodes.extend(nodes)
        out = []
        for spec in nodes:
            self.ids.setdefault(spec.code, uuid4())
            out.append(self.ids[spec.code])
        return out

    async def upsert_prerequisite_edges(self, ctx: RequestContext, edges: Sequence[Any]) -> int:
        self.edges.extend(edges)
        return len(edges)

    async def validate_acyclic(self, ctx: RequestContext, node_ids: Sequence[UUID]) -> None:
        return None

    async def delete_by_source(self, ctx: RequestContext, source_ref: str) -> int:
        self.deleted_sources.append(source_ref)
        return 0


class FakeStates(KnowledgeStateService):
    """按 ``(user_id, knowledge_point_id)`` 回放状态的假体，记录每次调用。"""

    def __init__(self, states: dict[tuple[UUID, UUID], KnowledgeStateView]) -> None:
        self.states = states
        self.calls: list[dict[str, Any]] = []
        self.fail = False

    async def get_state(
        self, ctx: RequestContext, user_id: UUID, knowledge_point_id: UUID
    ) -> KnowledgeStateView | None:
        return self.states.get((user_id, knowledge_point_id))

    async def list_states(
        self,
        ctx: RequestContext,
        user_id: UUID,
        knowledge_point_ids: Sequence[UUID] = (),
    ) -> list[KnowledgeStateView]:
        if self.fail:
            raise RuntimeError("attempts 读取失败")
        self.calls.append(
            {"user_id": user_id, "knowledge_point_ids": tuple(knowledge_point_ids)}
        )
        wanted = set(knowledge_point_ids)
        return [
            view
            for (owner, point), view in self.states.items()
            if owner == user_id and (not wanted or point in wanted)
        ]


class Registry:
    def __init__(self, writer: Any, states: Any = None, llm: Any = None) -> None:
        self._items: dict[type[object], Any] = {KnowledgeGraphWriter: writer}
        if states is not None:
            self._items[KnowledgeStateService] = states
        if llm is not None:
            self._items[LLMClient] = llm

    def has(self, proto: type[object]) -> bool:
        return proto in self._items

    def get(self, proto: Any, requester: str = "curriculum") -> Any:
        item = self._items.get(proto)
        if item is None:
            raise NotFound("service_not_found", "服务未装配")
        return item

    def swap(self, proto: type[object], impl: Any) -> None:
        self._items[proto] = impl


def build(
    db: Database,
    *,
    states: Any = None,
    contents: Sequence[str] = (),
) -> tuple[CurriculumService, StableWriter]:
    writer = StableWriter()
    llm = StubLLM(list(contents) or [outline_payload()])
    services = Registry(writer, states=states, llm=llm)
    return CurriculumService(db, services=services), writer


async def ready_topic(
    svc: CurriculumService,
    writer: StableWriter,
    context: RequestContext,
    *,
    codes: Sequence[str] = ("a", "b"),
    materialize: bool = True,
) -> UUID:
    topic = await svc.create_topic(
        context,
        TopicCreateRequest(title="测试主题", stage_tag="middle", subject="math"),
    )
    assert svc._services is not None  # noqa: SLF001 - 测试用注册表
    svc._services.swap(LLMClient, StubLLM([outline_payload(codes)]))  # noqa: SLF001
    await svc.generate_outline(context, topic.id)
    if materialize:
        await svc.materialize(context, topic.id)
    return topic.id


def state(
    user_id: UUID,
    point_id: UUID,
    *,
    prob: float = 0.9,
    independent: int = 3,
    level: str = "basic",
) -> KnowledgeStateView:
    return KnowledgeStateView(
        user_id=user_id,
        knowledge_point_id=point_id,
        mastery_prob=prob,
        uncertainty=0.2,
        independent_sample_count=independent,
        mastery_level=level,
        as_of=datetime.now(timezone.utc),
        provisional=False,
    )


async def test_materialize_persists_node_map(db: Database) -> None:
    svc, writer = build(db)
    context = ctx()
    topic_id = await ready_topic(svc, writer, context)
    async with db.session() as session:
        row = await session.get(CurriculumTopic, topic_id)
        assert row is not None
        assert row.node_map == {code: str(writer.ids[code]) for code in ("a", "b")}


async def test_generate_outline_asks_for_long_output_budget(db: Database) -> None:
    """初中空间默认 800 tokens 会把大纲 JSON 截断成 ``outline_unparseable``。"""

    svc, _writer = build(db)
    context = ctx()
    topic = await svc.create_topic(
        context,
        TopicCreateRequest(title="测试主题", stage_tag="middle", subject="math"),
    )
    capture = StubLLM([outline_payload()])
    assert svc._services is not None  # noqa: SLF001 - 测试用注册表
    svc._services.swap(LLMClient, capture)  # noqa: SLF001
    await svc.generate_outline(context, topic.id)
    assert capture.kwargs
    assert capture.kwargs[0]["max_tokens"] == OUTLINE_MAX_TOKENS


async def test_rematerialize_replaces_map_with_stable_ids(db: Database) -> None:
    svc, writer = build(db)
    context = ctx()
    topic_id = await ready_topic(svc, writer, context)
    first = dict(writer.ids)
    await svc.materialize(context, topic_id)
    async with db.session() as session:
        row = await session.get(CurriculumTopic, topic_id)
        assert row is not None
        assert row.node_map == {code: str(first[code]) for code in ("a", "b")}
        assert row.graph_version == 2


async def test_path_two_users_start_at_different_nodes(db: Database) -> None:
    """B3 验收 1 本体：同一门课，两个账号从不同节点开始。"""

    alice, bob = uuid4(), uuid4()
    svc, writer = build(db)
    space = uuid4()
    context = ctx(user_id=alice, space_id=space)
    topic_id = await ready_topic(svc, writer, context)
    node_a, node_b = writer.ids["a"], writer.ids["b"]

    assert svc._services is not None  # noqa: SLF001
    svc._services.swap(  # noqa: SLF001
        KnowledgeStateService,
        FakeStates(
            {
                (alice, node_a): state(alice, node_a, prob=0.82, independent=4),
                (bob, node_a): state(bob, node_a, prob=0.10, independent=4),
            }
        ),
    )

    path_a = await svc.learning_path(context, topic_id)
    path_b = await svc.learning_path(ctx(user_id=bob, space_id=space), topic_id)

    assert path_a.mastery_source == "states"
    assert path_a.start_code == "b"
    assert path_b.mastery_source == "states"
    assert path_b.start_code == "a"
    assert path_a.start_code != path_b.start_code


async def test_path_marks_each_node_and_passes_display_level(db: Database) -> None:
    user_id = uuid4()
    svc, writer = build(db)
    context = ctx(user_id=user_id)
    topic_id = await ready_topic(svc, writer, context)
    node_a, node_b = writer.ids["a"], writer.ids["b"]
    svc._services.swap(  # noqa: SLF001
        KnowledgeStateService,
        FakeStates(
            {(user_id, node_a): state(user_id, node_a, prob=0.9, level="proficient")}
        ),
    )

    path = await svc.learning_path(context, topic_id)
    by_code = {node.code: node for node in path.nodes}
    assert by_code["a"].mastered is True
    assert by_code["b"].mastered is False
    assert by_code["a"].mastery_level == "proficient"
    assert by_code["a"].knowledge_point_id == node_a
    assert by_code["a"].mastery_prob == pytest.approx(0.9)
    assert by_code["b"].mastery_prob is None


async def test_path_all_mastered_has_no_start(db: Database) -> None:
    user_id = uuid4()
    svc, writer = build(db)
    context = ctx(user_id=user_id)
    topic_id = await ready_topic(svc, writer, context)
    svc._services.swap(  # noqa: SLF001
        KnowledgeStateService,
        FakeStates(
            {
                (user_id, writer.ids["a"]): state(user_id, writer.ids["a"], prob=0.9),
                (user_id, writer.ids["b"]): state(user_id, writer.ids["b"], prob=0.9),
            }
        ),
    )
    path = await svc.learning_path(context, topic_id)
    assert path.start_code is None
    assert all(node.mastered for node in path.nodes)


async def test_path_before_materialize_is_unmapped_not_all_unmastered(db: Database) -> None:
    svc, writer = build(db)
    context = ctx()
    topic_id = await ready_topic(svc, writer, context, materialize=False)
    path = await svc.learning_path(context, topic_id)
    assert path.mastery_source == "unmapped"
    assert path.start_code == "a"
    assert all(node.knowledge_point_id is None for node in path.nodes)


async def test_path_without_state_service_is_unavailable(db: Database) -> None:
    svc, writer = build(db)
    context = ctx()
    topic_id = await ready_topic(svc, writer, context)
    path = await svc.learning_path(context, topic_id)
    assert path.mastery_source == "unavailable"
    assert path.start_code == "a"


async def test_path_survives_state_service_error(db: Database) -> None:
    svc, writer = build(db)
    context = ctx()
    topic_id = await ready_topic(svc, writer, context)
    broken = FakeStates({})
    broken.fail = True
    svc._services.swap(KnowledgeStateService, broken)  # noqa: SLF001
    path = await svc.learning_path(context, topic_id)
    assert path.mastery_source == "unavailable"
    assert path.start_code == "a"
    assert all(node.mastered is False for node in path.nodes)


async def test_path_reads_only_the_caller_and_only_mapped_points(db: Database) -> None:
    user_id = uuid4()
    svc, writer = build(db)
    context = ctx(user_id=user_id)
    topic_id = await ready_topic(svc, writer, context)
    states = FakeStates({})
    svc._services.swap(KnowledgeStateService, states)  # noqa: SLF001

    await svc.learning_path(context, topic_id)

    assert len(states.calls) == 1
    assert states.calls[0]["user_id"] == user_id
    assert set(states.calls[0]["knowledge_point_ids"]) == {
        writer.ids["a"],
        writer.ids["b"],
    }


async def test_path_tolerates_corrupt_node_map(db: Database) -> None:
    svc, writer = build(db)
    context = ctx()
    topic_id = await ready_topic(svc, writer, context)
    async with db.session() as session:
        row = await session.get(CurriculumTopic, topic_id)
        assert row is not None
        row.node_map = {"a": "not-a-uuid", "b": str(writer.ids["b"])}
        await session.commit()

    path = await svc.learning_path(context, topic_id)
    by_code = {node.code: node for node in path.nodes}
    assert by_code["a"].knowledge_point_id is None
    assert by_code["a"].mastered is False
    assert by_code["b"].knowledge_point_id == writer.ids["b"]


async def test_regenerate_without_materialize_does_not_use_stale_map(db: Database) -> None:
    """新大纲换了 code、还没重写图谱时，旧映射必须失效（不能报 states 假关联）。"""

    user_id = uuid4()
    svc, writer = build(db)
    context = ctx(user_id=user_id)
    topic_id = await ready_topic(svc, writer, context)
    svc._services.swap(  # noqa: SLF001
        KnowledgeStateService,
        FakeStates({(user_id, writer.ids["a"]): state(user_id, writer.ids["a"], prob=0.9)}),
    )
    assert (await svc.learning_path(context, topic_id)).mastery_source == "states"

    # 只生成、不 materialize：code 变成 a/c，图谱里还是 a/b。
    svc._services.swap(  # noqa: SLF001
        LLMClient, StubLLM([outline_payload(("a", "c"))])
    )
    await svc.generate_outline(context, topic_id)

    path = await svc.learning_path(context, topic_id)
    assert path.mastery_source == "unmapped"
    assert path.start_code == "a"
    assert all(node.knowledge_point_id is None for node in path.nodes)


async def test_path_survives_non_object_node_map(db: Database) -> None:
    svc, writer = build(db)
    context = ctx()
    topic_id = await ready_topic(svc, writer, context)
    async with db.session() as session:
        row = await session.get(CurriculumTopic, topic_id)
        assert row is not None
        row.node_map = ["not", "a", "map"]  # type: ignore[assignment]
        await session.commit()

    path = await svc.learning_path(context, topic_id)
    assert path.mastery_source == "unmapped"
    assert path.start_code == "a"


async def test_delete_topic_keeps_nodes_shared_with_another_course(db: Database) -> None:
    """两门课同 stage/subject 且 LLM 给出同 code 时共享节点，删一门不能带走它。"""

    svc, writer = build(db)
    context = ctx()
    first = await ready_topic(svc, writer, context)
    second = await ready_topic(svc, writer, context, codes=("a", "c"))
    async with db.session() as session:
        a = await session.get(CurriculumTopic, first)
        b = await session.get(CurriculumTopic, second)
        assert a is not None and b is not None
        assert a.node_map is not None and b.node_map is not None
        assert a.node_map["a"] == b.node_map["a"]

    await svc.delete_topic(context, first)
    assert writer.deleted_sources == []


async def test_delete_topic_drops_unshared_nodes(db: Database) -> None:
    svc, writer = build(db)
    context = ctx()
    topic_id = await ready_topic(svc, writer, context)
    await svc.delete_topic(context, topic_id)
    assert writer.deleted_sources == [f"curriculum:{topic_id}"]


async def test_new_code_after_regenerate_is_unmastered(db: Database) -> None:
    user_id = uuid4()
    svc, writer = build(db)
    context = ctx(user_id=user_id)
    topic_id = await ready_topic(svc, writer, context)
    svc._services.swap(  # noqa: SLF001
        KnowledgeStateService,
        FakeStates(
            {
                (user_id, writer.ids["a"]): state(user_id, writer.ids["a"], prob=0.9),
                (user_id, writer.ids["b"]): state(user_id, writer.ids["b"], prob=0.9),
            }
        ),
    )
    assert (await svc.learning_path(context, topic_id)).start_code is None

    svc._services.swap(  # noqa: SLF001 - 换一份带新 code 的大纲
        LLMClient, StubLLM([outline_payload(("a", "b", "c"))])
    )
    await svc.generate_outline(context, topic_id)
    await svc.materialize(context, topic_id)

    path = await svc.learning_path(context, topic_id)
    assert path.start_code == "c"
    assert {node.code for node in path.nodes} == {"a", "b", "c"}