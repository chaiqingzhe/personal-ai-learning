"""Tests for the curriculum module (LLM stubbed, no network)."""

from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import LLMResponse
from app.kernel.db.database import Database
from app.kernel.errors import Conflict, NotFound, ValidationFailed
from app.modules.curriculum.schemas import Outline, TopicCreateRequest
from app.modules.curriculum.service import CurriculumService
from app.modules.curriculum.validation import OutlineInvalid, validate_outline
from app.modules.identity.contracts import IdentityService, SpaceInfo
from app.modules.knowledge.contracts import KnowledgeGraphWriter


def ctx(space_id=None) -> RequestContext:
    return RequestContext(
        user_id=uuid4(),
        space_id=space_id or uuid4(),
        role="teacher",
        request_id="test",
        trace_id="trace",
    )


def outline_payload() -> str:
    nodes = [
        {"code": "a", "name": "甲", "summary": "起点", "difficulty": 1, "prereqs": []},
        {"code": "b", "name": "乙", "summary": "进阶", "difficulty": 2, "prereqs": ["a"]},
    ]
    return json.dumps({"title": "测试主题", "nodes": nodes}, ensure_ascii=False)


class StubLLM:
    def __init__(self, contents):
        self.contents = contents
        self.calls = 0

    async def chat(self, ctx, messages, **kwargs):
        index = min(self.calls, len(self.contents) - 1)
        self.calls += 1
        return LLMResponse(
            content=self.contents[index],
            model="stub-model",
            provider="stub",
            input_tokens=1,
            output_tokens=1,
            latency_ms=1,
            finish_reason="stop",
        )


class StubWriter:
    def __init__(self):
        self.nodes = []
        self.edges = []
        self.deleted = []

    async def upsert_nodes(self, ctx, nodes):
        self.nodes.extend(nodes)
        return [uuid4() for _ in nodes]

    async def upsert_prerequisite_edges(self, ctx, edges):
        self.edges.extend(edges)
        return len(edges)

    async def validate_acyclic(self, ctx, node_ids):
        return None

    async def delete_by_source(self, ctx, source_ref):
        self.deleted.append(source_ref)
        return 1


class Services:
    def __init__(self, llm, writer):
        self._llm = llm
        self._writer = writer

    def get(self, contract, requester=None):
        if contract is KnowledgeGraphWriter:
            return self._writer
        return self._llm


def service(db, llm, writer):
    return CurriculumService(db, services=Services(llm, writer))


async def make_topic(svc, context):
    topic = await svc.create_topic(
        context,
        TopicCreateRequest(
            title="傅里叶变换", stage_tag="college", subject="math", goal=None
        ),
    )
    return topic.id


async def test_create_topic_starts_as_draft(db):
    svc = service(db, StubLLM([outline_payload()]), StubWriter())
    topic = await svc.create_topic(
        ctx(), TopicCreateRequest(title="T", stage_tag="middle", subject="math")
    )
    assert topic.status == "draft"
    assert topic.graph_version == 0


async def test_generate_outline_stores_and_marks_ready(db):
    svc = service(db, StubLLM([outline_payload()]), StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    outline = await svc.generate_outline(context, topic_id)
    assert outline.version == 1
    assert [node.code for node in outline.nodes] == ["a", "b"]
    topic = await svc.get_topic(context, topic_id)
    assert topic.status == "ready"


async def test_regenerate_bumps_version(db):
    svc = service(db, StubLLM([outline_payload()]), StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    await svc.generate_outline(context, topic_id)
    second = await svc.generate_outline(context, topic_id)
    assert second.version == 2


async def test_dangling_prereq_is_rejected(db):
    bad = json.dumps(
        {"title": "坏主题", "nodes": [
            {"code": "a", "name": "甲", "summary": "", "difficulty": 1, "prereqs": ["ghost"]}
        ]},
        ensure_ascii=False,
    )
    svc = service(db, StubLLM([bad]), StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    with pytest.raises(ValidationFailed) as excinfo:
        await svc.generate_outline(context, topic_id)
    assert excinfo.value.code == "invalid_outline"
    topic = await svc.get_topic(context, topic_id)
    assert topic.status == "failed"


async def test_cycle_is_rejected(db):
    cyclic = json.dumps(
        {"title": "环", "nodes": [
            {"code": "a", "name": "甲", "summary": "", "difficulty": 1, "prereqs": ["b"]},
            {"code": "b", "name": "乙", "summary": "", "difficulty": 1, "prereqs": ["a"]},
        ]},
        ensure_ascii=False,
    )
    svc = service(db, StubLLM([cyclic]), StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    with pytest.raises(ValidationFailed) as excinfo:
        await svc.generate_outline(context, topic_id)
    assert excinfo.value.code == "invalid_outline"


async def test_invalid_json_retries_then_fails(db):
    llm = StubLLM(["not json at all", "still not json"])
    svc = service(db, llm, StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    with pytest.raises(ValidationFailed):
        await svc.generate_outline(context, topic_id)
    assert llm.calls == 2


async def test_difficulty_out_of_range_is_rejected(db):
    bad = json.dumps(
        {"title": "难度", "nodes": [
            {"code": "a", "name": "甲", "summary": "", "difficulty": 9, "prereqs": []}
        ]},
        ensure_ascii=False,
    )
    svc = service(db, StubLLM([bad, bad]), StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    with pytest.raises(ValidationFailed):
        await svc.generate_outline(context, topic_id)


async def test_materialize_writes_nodes_and_edges(db):
    writer = StubWriter()
    svc = service(db, StubLLM([outline_payload()]), writer)
    context = ctx()
    topic_id = await make_topic(svc, context)
    await svc.generate_outline(context, topic_id)
    result = await svc.materialize(context, topic_id)
    assert result.nodes_written == 2
    assert result.edges_written == 1
    assert len(writer.nodes) == 2
    assert len(writer.edges) == 1


async def test_materialize_requires_outline(db):
    svc = service(db, StubLLM([outline_payload()]), StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    with pytest.raises(Conflict):
        await svc.materialize(context, topic_id)


async def test_learning_path_orders_prerequisites_first(db):
    svc = service(db, StubLLM([outline_payload()]), StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    await svc.generate_outline(context, topic_id)
    path = await svc.learning_path(context, topic_id)
    assert path.ordered_codes == ["a", "b"]
    assert path.nodes[0].depth == 0
    assert path.nodes[1].depth == 1


async def test_cross_space_isolation(db):
    svc = service(db, StubLLM([outline_payload()]), StubWriter())
    owner = ctx()
    topic_id = await make_topic(svc, owner)
    with pytest.raises(NotFound):
        await svc.get_topic(ctx(), topic_id)


async def test_delete_removes_topic(db):
    svc = service(db, StubLLM([outline_payload()]), StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    await svc.generate_outline(context, topic_id)
    await svc.delete_topic(context, topic_id)
    with pytest.raises(NotFound):
        await svc.get_topic(context, topic_id)


def test_validate_outline_accepts_valid_dag():
    validate_outline(Outline.model_validate(json.loads(outline_payload())))


def test_validate_outline_rejects_duplicate_codes():
    outline = Outline.model_validate(
        {"title": "dup", "nodes": [
            {"code": "a", "name": "甲", "summary": "", "difficulty": 1, "prereqs": []},
            {"code": "a", "name": "甲2", "summary": "", "difficulty": 1, "prereqs": []},
        ]}
    )
    with pytest.raises(OutlineInvalid):
        validate_outline(outline)


async def test_unparseable_outline_marks_topic_failed(db):
    """Regression: an unparseable answer must not leave the topic in draft.

    ``_ask_model`` raises ``ValidationFailed`` (not ``OutlineInvalid``), so the
    handler has to record the failure before re-raising.
    """

    svc = service(db, StubLLM(["nope", "still nope"]), StubWriter())
    context = ctx()
    topic_id = await make_topic(svc, context)
    with pytest.raises(ValidationFailed):
        await svc.generate_outline(context, topic_id)
    topic = await svc.get_topic(context, topic_id)
    assert topic.status == "failed"
    assert topic.error


async def test_delete_topic_cleans_materialised_nodes(db):
    """Deleting a topic must also drop the graph nodes it created."""

    writer = StubWriter()
    svc = service(db, StubLLM([outline_payload()]), writer)
    context = ctx()
    topic_id = await make_topic(svc, context)
    await svc.generate_outline(context, topic_id)
    await svc.materialize(context, topic_id)
    await svc.delete_topic(context, topic_id)
    assert writer.deleted == [f"curriculum:{topic_id}"]


async def test_delete_topic_before_materialize_skips_cleanup(db):
    """Nothing was written to the graph, so nothing should be deleted."""

    writer = StubWriter()
    svc = service(db, StubLLM([outline_payload()]), writer)
    context = ctx()
    topic_id = await make_topic(svc, context)
    await svc.delete_topic(context, topic_id)
    assert writer.deleted == []

# ------------------------------------------------- B3 验收 1：学段必须来自空间
class StubIdentity:
    """只实现 ``get_space`` 的 identity 契约替身。"""

    def __init__(self, stage_tag: str):
        self.stage_tag = stage_tag
        self.calls = 0

    async def get_space(self, ctx, space_id):
        self.calls += 1
        return SpaceInfo(
            space_id=space_id,
            name="测试空间",
            stage_tag=self.stage_tag,
            kind="learning",
            owner_user_id=ctx.user_id,
        )


def registry_with_identity(identity):
    from app.kernel.context import ServiceRegistry

    registry = ServiceRegistry()
    registry.register(IdentityService, _as_identity(identity))
    return registry


def _as_identity(stub):
    """``register`` 会做 ``isinstance`` 校验，所以用真实 ABC 子类包一层。"""

    class _Adapter(IdentityService):
        @property
        def calls(self):
            return stub.calls

        async def get_space(self, ctx, space_id):
            return await stub.get_space(ctx, space_id)

        async def get_user(self, ctx, user_id):
            raise AssertionError("未预期的 get_user")

        async def get_membership(self, ctx, space_id, user_id):
            raise AssertionError("未预期的 get_membership")

        async def ensure_member(self, ctx, space_id=None, *, roles=()):
            raise AssertionError("未预期的 ensure_member")

        def __getattr__(self, name):
            raise AssertionError(f"未预期的 IdentityService 调用：{name}")

    return _Adapter()


async def test_create_topic_rejects_stage_that_differs_from_space(db):
    """空间是初中，就不能创建「大学」课程——前端写死 college 的老问题。"""
    identity = StubIdentity("middle")
    svc = CurriculumService(db, services=registry_with_identity(identity))
    with pytest.raises(ValidationFailed) as error:
        await svc.create_topic(
            ctx(),
            TopicCreateRequest(title="傅里叶变换", stage_tag="college", subject="math"),
        )
    assert error.value.code == "stage_mismatch"
    assert error.value.details == {
        "space_stage_tag": "middle",
        "requested_stage_tag": "college",
    }


async def test_create_topic_accepts_the_space_stage(db):
    identity = StubIdentity("middle")
    svc = CurriculumService(db, services=registry_with_identity(identity))
    topic = await svc.create_topic(
        ctx(),
        TopicCreateRequest(title="一元一次方程", stage_tag="middle", subject="math"),
    )
    assert topic.stage_tag == "middle"
    assert topic.subject == "math"
    assert identity.calls == 1
