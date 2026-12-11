"""Tests for the ``platform`` governance module (independent of other modules)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.config import (
    KillSwitchLevel,
    ToolCallRequest,
    ToolExecutor,
    ToolPolicy,
)
from app.kernel.contracts.context import RequestContext
from app.kernel.errors import Conflict
from app.modules.platform.audit import SqlAuditService
from app.modules.platform.config_service import ConfigService
from app.modules.platform.confirmations import SqlPendingConfirmationService
from app.modules.platform.contracts import (
    AuditService,
    ConfigAdminService,
    PendingConfirmationService,
    PiiScrubber,
    ToolCatalog,
)
from app.modules.platform.models import (
    AgentTask,
    AuditLog,
    PendingConfirmation,
    PiiMapping,
)
from app.modules.platform.pii import RegexPiiScrubber
from app.modules.platform.tool_executor import DefaultToolExecutor

BASE = "/api/v1/platform"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def make_ctx(
    *,
    space_id: UUID | None = None,
    user_id: UUID | None = None,
    role: str = "owner",
) -> RequestContext:
    return RequestContext(
        user_id=user_id or uuid4(),
        space_id=space_id or uuid4(),
        role=role,
        request_id="req-platform-test",
        trace_id="trace-platform-test",
    )


def make_call(
    *,
    tool_name: str = "record_note",
    target: str = "question-1",
    agent_name: str = "auditor",
    args: dict | None = None,
) -> ToolCallRequest:
    return ToolCallRequest(
        tool_name=tool_name,
        intent="测试写入",
        args=args if args is not None else {"target_id": target},
        agent_name=agent_name,
        workflow_id=uuid4(),
        node_id="node-1",
        deterministic_target_id=target,
    )


def policy(
    tool_name: str = "record_note",
    *,
    space_id: UUID | None = None,
    allowed_roles: tuple[str, ...] = ("owner",),
    requires_approval: bool = False,
    enabled: bool = True,
    budget_max_calls: int | None = None,
    external_api: bool = False,
    max_cost_per_call: float | None = None,
) -> ToolPolicy:
    return ToolPolicy(
        tool_name=tool_name,
        space_id=space_id,
        allowed_roles=allowed_roles,
        idempotency_key_template=(
            "{workflow_id}:{node_id}:{tool_name}:{deterministic_target_id}"
        ),
        requires_approval=requires_approval,
        enabled=enabled,
        budget_max_calls=budget_max_calls,
        external_api=external_api,
        max_cost_per_call=max_cost_per_call,
    )


def headers(
    *,
    role: str = "admin",
    space_id: UUID,
    user_id: UUID | None = None,
) -> dict[str, str]:
    return {
        "X-Role": role,
        "X-Space-Id": str(space_id),
        "X-User-Id": str(user_id or uuid4()),
    }


@pytest_asyncio.fixture
async def stack(db):
    """Executor wired to an isolated SQLite DB and an in-memory registry."""

    config = ConfigRegistry()
    audit = SqlAuditService(db)
    scrubber = RegexPiiScrubber(db)
    confirmations = SqlPendingConfirmationService(db)
    executor = DefaultToolExecutor(
        db=db,
        config=config,
        scrubber=scrubber,
        audit=audit,
        confirmations=confirmations,
    )
    calls: list[dict] = []

    async def _record(ctx: RequestContext, args: dict):
        calls.append(dict(args))
        return {"ok": True, "target_id": args.get("target_id")}

    executor.register_tool("record_note", _record)
    executor.register_tool("send_email", _record)
    return SimpleNamespace(
        config=config,
        audit=audit,
        scrubber=scrubber,
        confirmations=confirmations,
        executor=executor,
        calls=calls,
        db=db,
    )


async def _count(db, model) -> int:
    async with db.session() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


# ---------------------------------------------------------------------------
# ToolExecutor — policy gate
# ---------------------------------------------------------------------------
async def test_invoke_without_policy_is_rejected(stack) -> None:
    ctx = make_ctx()
    result = await stack.executor.invoke(ctx, make_call())
    assert result.allowed is False
    assert result.error_code == "policy_not_found"
    assert stack.calls == []


async def test_disabled_tool_is_rejected(stack) -> None:
    stack.executor.register_policy(policy(enabled=False))
    ctx = make_ctx()
    result = await stack.executor.invoke(ctx, make_call())
    assert result.allowed is False
    assert result.error_code == "tool_disabled"
    assert stack.calls == []


async def test_role_not_allowed_is_rejected(stack) -> None:
    stack.executor.register_policy(policy(allowed_roles=("owner",)))
    ctx = make_ctx(role="member")
    result = await stack.executor.invoke(ctx, make_call())
    assert result.allowed is False
    assert result.error_code == "role_not_allowed"
    assert stack.calls == []


def test_external_api_without_max_cost_raises_at_policy_construction() -> None:
    with pytest.raises(ValueError):
        ToolPolicy(
            tool_name="send_email",
            allowed_roles=("owner",),
            idempotency_key_template="{tool_name}:{deterministic_target_id}",
            external_api=True,
        )
    with pytest.raises(ValueError):
        ToolPolicy(
            tool_name="send_email",
            allowed_roles=("owner",),
            idempotency_key_template="{tool_name}:{deterministic_target_id}",
            external_api=True,
            max_cost_per_call=0,
        )
    ok = ToolPolicy(
        tool_name="send_email",
        allowed_roles=("owner",),
        idempotency_key_template="{tool_name}:{deterministic_target_id}",
        external_api=True,
        max_cost_per_call=0.01,
    )
    assert ok.external_api is True


@pytest.mark.parametrize(
    "level",
    [
        KillSwitchLevel.TOOL,
        KillSwitchLevel.AGENT,
        KillSwitchLevel.SPACE,
        KillSwitchLevel.GLOBAL,
    ],
)
async def test_killswitch_levels_block_and_release(stack, level) -> None:
    stack.executor.register_policy(policy())
    ctx = make_ctx()
    call = make_call()
    target = {
        KillSwitchLevel.TOOL: call.tool_name,
        KillSwitchLevel.AGENT: call.agent_name,
        KillSwitchLevel.SPACE: str(ctx.space_id),
        KillSwitchLevel.GLOBAL: None,
    }[level]
    await stack.executor.set_killswitch(ctx, level, target, True)

    blocked = await stack.executor.invoke(ctx, make_call())
    assert blocked.allowed is False
    assert blocked.error_code == "killswitch"
    assert stack.calls == []

    await stack.executor.set_killswitch(ctx, level, target, False)
    allowed = await stack.executor.invoke(ctx, make_call())
    assert allowed.allowed is True
    assert allowed.error_code is None


async def test_killswitch_is_read_directly_not_cached(stack) -> None:
    stack.executor.register_policy(policy())
    ctx = make_ctx()
    first = await stack.executor.invoke(ctx, make_call())
    assert first.allowed is True

    # Flip the switch through the registry (no memory mirror, no executor API).
    stack.config.set_override(ctx.space_id, "killswitch", {"tool.record_note": True})
    blocked = await stack.executor.invoke(ctx, make_call(target="question-2"))
    assert blocked.allowed is False
    assert blocked.error_code == "killswitch"

    stack.config.set_override(ctx.space_id, "killswitch", {"tool.record_note": False})
    allowed = await stack.executor.invoke(ctx, make_call(target="question-3"))
    assert allowed.allowed is True


async def test_requires_approval_does_not_execute_and_returns_ticket(stack, db) -> None:
    stack.executor.register_policy(policy(requires_approval=True))
    ctx = make_ctx()
    call = make_call()
    result = await stack.executor.invoke(ctx, call)
    assert result.allowed is True
    assert result.requires_approval is True
    assert isinstance(result.approval_ticket_id, UUID)
    assert stack.calls == []

    async with db.session() as session:
        task = await session.scalar(
            select(AgentTask).where(AgentTask.idempotency_key == result.idempotency_key)
        )
        ticket = await session.scalar(
            select(PendingConfirmation).where(
                PendingConfirmation.id == result.approval_ticket_id
            )
        )
    assert task is not None and task.status == "awaiting_approval"
    assert task.approval_ticket_id == result.approval_ticket_id
    assert ticket is not None and ticket.status == "pending"
    assert ticket.kind == "other"

    # Re-invoking the same deterministic call reuses the same ticket.
    again = await stack.executor.invoke(ctx, call)
    assert again.approval_ticket_id == result.approval_ticket_id


async def test_idempotency_duplicate_returns_from_cache(stack, db) -> None:
    stack.executor.register_policy(policy())
    ctx = make_ctx()
    call = make_call()
    first = await stack.executor.invoke(ctx, call)
    second = await stack.executor.invoke(ctx, call)
    assert first.from_cache is False and second.from_cache is True
    assert first.idempotency_key == second.idempotency_key
    assert len(stack.calls) == 1
    assert second.result == first.result
    assert await _count(db, AgentTask) == 1


async def test_budget_exceeded_is_rejected(stack) -> None:
    stack.executor.register_policy(policy(budget_max_calls=1))
    ctx = make_ctx()
    first = await stack.executor.invoke(ctx, make_call(target="question-1"))
    assert first.allowed is True
    second = await stack.executor.invoke(ctx, make_call(target="question-2"))
    assert second.allowed is False
    assert second.error_code == "budget_exceeded"
    assert len(stack.calls) == 1


async def test_success_writes_agent_task_and_audit_log(stack, db) -> None:
    stack.executor.register_policy(policy())
    ctx = make_ctx()
    result = await stack.executor.invoke(
        ctx,
        make_call(args={"target_id": "question-1", "phone": "13800138000"}),
    )
    assert result.allowed is True
    assert result.result == {"ok": True, "target_id": "question-1"}

    async with db.session() as session:
        task = await session.scalar(
            select(AgentTask).where(AgentTask.idempotency_key == result.idempotency_key)
        )
        audit_rows = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "tool.executed")
            )
        ).all()
    assert task is not None
    assert task.status == "completed"
    assert task.finished_at is not None
    assert task.space_id == ctx.space_id
    assert task.tool_name == "record_note"
    assert task.agent_name == "auditor"
    assert task.config_version_snapshot is not None
    assert task.state_snapshot_before is not None
    assert task.state_snapshot_after is not None
    # Redaction happened before persistence: the phone number is gone.
    assert "13800138000" not in json.dumps(task.input_redacted)
    assert "[[PHONE_1]]" in json.dumps(task.input_redacted)
    assert audit_rows and audit_rows[0].space_id == ctx.space_id


async def test_space_policy_overrides_global_policy(stack) -> None:
    global_policy = policy(requires_approval=False, enabled=True)
    ctx = make_ctx()
    stack.executor.register_policy(global_policy)
    stack.executor.register_policy(
        policy(space_id=ctx.space_id, requires_approval=True)
    )
    result = await stack.executor.invoke(ctx, make_call())
    assert result.requires_approval is True
    assert stack.calls == []


# ---------------------------------------------------------------------------
# ConfigRegistry DB adapter / API
# ---------------------------------------------------------------------------
def test_config_publish_hot_applies_and_records_version(client, app) -> None:
    space_id = uuid4()
    head = headers(space_id=space_id)
    response = client.put(
        f"{BASE}/config/tutor",
        json={"value": {"max_hint_level": 4}, "note": "hot fix"},
        headers=head,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["value"]["max_hint_level"] == 4
    assert body["registry_version"] >= 2

    applied = client.get(f"{BASE}/config/tutor", headers=head)
    assert applied.status_code == 200
    assert applied.json()["value"]["max_hint_level"] == 4
    assert app.state.config.get(space_id, "tutor")["max_hint_level"] == 4

    versions = client.get(f"{BASE}/config/versions", headers=head)
    assert versions.status_code == 200, versions.text
    rows = versions.json()
    assert rows and rows[0]["section"] == "tutor"
    assert rows[0]["after"]["max_hint_level"] == 4
    assert rows[0]["change_note"] == "hot fix"


def test_config_version_number_collision_is_retried(client, app, monkeypatch) -> None:
    """``MAX(version)+1`` 撞号时重算重试，既不丢变更行也不把请求带崩。

    触发场景是真的：publish 在请求事务里算号、后台外部快照
    （``_write_external_snapshot``）在同一张表上并发算号，两者可能拿到同一个
    值，而 ``uq_config_versions_version`` 是全表唯一约束。
    """

    space_id = uuid4()
    head = headers(space_id=space_id)
    first = client.put(
        f"{BASE}/config/tutor",
        json={"value": {"max_hint_level": 2}},
        headers=head,
    )
    assert first.status_code == 200, first.text

    service = app.state.ctx.with_module("platform").get_service(ConfigAdminService)
    real_next = service._next_version_number
    calls = {"n": 0}

    async def colliding_next(session):  # noqa: ANN001, ANN202
        calls["n"] += 1
        if calls["n"] == 1:
            # 第一次返回已被占用的号，模拟并发写入者抢先插入
            return 1
        return await real_next(session)

    monkeypatch.setattr(service, "_next_version_number", colliding_next)

    second = client.put(
        f"{BASE}/config/tutor",
        json={"value": {"max_hint_level": 3}},
        headers=head,
    )
    assert second.status_code == 200, second.text
    assert calls["n"] >= 2, "撞号之后必须重算版本号再试"

    rows = client.get(f"{BASE}/config/versions", headers=head).json()
    numbers = [row["version"] for row in rows]
    assert len(numbers) == len(set(numbers)), f"版本号出现重复：{numbers}"
    assert rows[0]["after"]["max_hint_level"] == 3


def test_config_rollback_restores_previous_value(client, app) -> None:
    space_id = uuid4()
    head = headers(space_id=space_id)
    first = client.put(
        f"{BASE}/config/tutor",
        json={"value": {"max_hint_level": 2}},
        headers=head,
    )
    assert first.status_code == 200
    second = client.put(
        f"{BASE}/config/tutor",
        json={"value": {"max_hint_level": 3}},
        headers=head,
    )
    assert second.status_code == 200

    versions = client.get(f"{BASE}/config/versions", headers=head).json()
    target = next(
        row
        for row in versions
        if row["section"] == "tutor" and row["after"].get("max_hint_level") == 2
    )
    rollback = client.post(
        f"{BASE}/config/rollback/{target['version']}",
        headers=head,
    )
    assert rollback.status_code == 200, rollback.text
    assert app.state.config.get(space_id, "tutor")["max_hint_level"] == 2
    assert client.get(f"{BASE}/config/tutor", headers=head).json()["value"][
        "max_hint_level"
    ] == 2

    versions_after = client.get(f"{BASE}/config/versions", headers=head).json()
    assert any("rollback" in (row["change_note"] or "") for row in versions_after)


def test_config_publish_requires_admin(client) -> None:
    space_id = uuid4()
    response = client.put(
        f"{BASE}/config/tutor",
        json={"value": {"max_hint_level": 4}},
        headers=headers(role="member", space_id=space_id),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "admin_required"


def test_config_versions_and_rollback_require_admin(client) -> None:
    space_id = uuid4()
    member = headers(role="member", space_id=space_id)
    assert client.get(f"{BASE}/config/versions", headers=member).status_code == 403
    assert client.post(f"{BASE}/config/rollback/1", headers=member).status_code == 403
    assert client.get(f"{BASE}/audit", headers=member).status_code == 403


def test_startup_registers_governance_services(client, app) -> None:
    services = app.state.services
    for contract in (
        ToolExecutor,
        ToolCatalog,
        PiiScrubber,
        PendingConfirmationService,
        AuditService,
        ConfigAdminService,
    ):
        assert services.has(contract), contract
    executor = app.state.ctx.with_module("test").get_service(ToolExecutor)
    # 7.8/14.1: startup now registers the three real tool functions.
    assert {"task.create", "retest.create", "knowledge.node.read"} <= set(
        executor.registered_tools()
    )


# ---------------------------------------------------------------------------
# PII scrubber
# ---------------------------------------------------------------------------
def test_pii_scrubs_phone_and_email_and_restores() -> None:
    scrubber = RegexPiiScrubber()
    ctx = make_ctx()
    text = "联系人 13800138000，邮箱 student@example.com，请回电。"
    result = scrubber.scrub(ctx, text)
    assert result.pii_found is True
    assert result.mapping_count == 2
    assert "13800138000" not in result.text
    assert "student@example.com" not in result.text
    assert "[[PHONE_1]]" in result.text
    assert "[[EMAIL_1]]" in result.text
    assert scrubber.restore(ctx, result.text) == text

    # Stable placeholder across calls within the same space.
    second = scrubber.scrub(ctx, "再打 13800138000")
    assert "[[PHONE_1]]" in second.text


def test_pii_scrubs_chinese_name_after_marker() -> None:
    scrubber = RegexPiiScrubber()
    ctx = make_ctx()
    result = scrubber.scrub(ctx, "学生姓名：王小明 已完成作业")
    assert result.pii_found is True
    assert "王小明" not in result.text
    assert "[[NAME_1]]" in result.text
    assert "学生姓名" in result.text
    assert scrubber.restore(ctx, result.text) == "学生姓名：王小明 已完成作业"


def test_pii_leaves_ordinary_text_untouched() -> None:
    scrubber = RegexPiiScrubber()
    ctx = make_ctx()
    text = "二次函数 y = x^2 的顶点在第 3 象限"
    result = scrubber.scrub(ctx, text)
    assert result.pii_found is False
    assert result.text == text


async def test_pii_mapping_rows_never_store_plaintext(db) -> None:
    scrubber = RegexPiiScrubber(db)
    ctx = make_ctx()
    scrubber.scrub(ctx, "电话 13912345678，邮箱 a.b@example.com")
    assert await scrubber.flush(ctx) == 2
    async with db.session() as session:
        rows = (await session.scalars(select(PiiMapping))).all()
    assert len(rows) == 2
    serialized = json.dumps(
        [
            {
                "entity_hash": row.entity_hash,
                "entity_type": row.entity_type,
                "placeholder": row.placeholder,
            }
            for row in rows
        ]
    )
    assert "13912345678" not in serialized
    assert "a.b@example.com" not in serialized
    assert all(len(row.entity_hash) == 64 for row in rows)
    assert {row.entity_type for row in rows} == {"PHONE", "EMAIL"}


# ---------------------------------------------------------------------------
# PendingConfirmations
# ---------------------------------------------------------------------------
async def test_same_dedupe_key_creates_one_confirmation(db) -> None:
    service = SqlPendingConfirmationService(db)
    ctx = make_ctx()
    first = await service.create(
        ctx,
        kind="question_fix",
        payload={"question_id": "q-1"},
        dedupe_key="q-1:typo",
    )
    second = await service.create(
        ctx,
        kind="question_fix",
        payload={"question_id": "q-1"},
        dedupe_key="q-1:typo",
    )
    assert first == second
    assert await _count(db, PendingConfirmation) == 1
    rows = await service.list(ctx)
    assert rows[0]["status"] == "pending"


async def test_accept_changes_status_and_blocks_second_resolution(db) -> None:
    service = SqlPendingConfirmationService(db)
    ctx = make_ctx()
    confirmation_id = await service.create(
        ctx,
        kind="plan_change",
        payload={"change": "add review"},
        dedupe_key="plan-1",
    )
    await service.resolve(ctx, confirmation_id, accepted=True, note="同意")
    rows = await service.list(ctx, status="accepted")
    assert len(rows) == 1
    assert rows[0]["status"] == "accepted"
    assert rows[0]["resolved_by"] == str(ctx.user_id)
    assert rows[0]["resolution_note"] == "同意"

    with pytest.raises(Conflict):
        await service.resolve(ctx, confirmation_id, accepted=False)


def test_confirmation_http_flow(client) -> None:
    space_id = uuid4()
    head = headers(space_id=space_id)
    created = client.post(
        f"{BASE}/confirmations",
        json={
            "kind": "other",
            "payload": {"tool": "record_note"},
            "dedupe_key": "tool:1",
        },
        headers=head,
    )
    assert created.status_code == 200, created.text
    confirmation_id = created.json()["id"]

    duplicated = client.post(
        f"{BASE}/confirmations",
        json={
            "kind": "other",
            "payload": {"tool": "record_note"},
            "dedupe_key": "tool:1",
        },
        headers=head,
    )
    assert duplicated.json()["id"] == confirmation_id

    listed = client.get(f"{BASE}/confirmations?status=pending", headers=head)
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()] == [confirmation_id]

    accepted = client.post(
        f"{BASE}/confirmations/{confirmation_id}/accept",
        json={"note": "ok"},
        headers=head,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "accepted"


# ---------------------------------------------------------------------------
# REST smoke: kill switch, tools, audit, growth, pii debug
# ---------------------------------------------------------------------------
def test_killswitch_http_round_trip(client) -> None:
    space_id = uuid4()
    head = headers(space_id=space_id)
    initial = client.get(f"{BASE}/killswitch", headers=head)
    assert initial.status_code == 200
    assert initial.json()["global_all_writes"] is False

    flipped = client.post(
        f"{BASE}/killswitch",
        json={"level": "global", "enabled": True},
        headers=head,
    )
    assert flipped.status_code == 200, flipped.text
    assert flipped.json()["enabled"] is True

    after = client.get(f"{BASE}/killswitch", headers=head)
    assert after.json()["global_all_writes"] is True

    reset = client.post(
        f"{BASE}/killswitch",
        json={"level": "global", "enabled": False},
        headers=head,
    )
    assert reset.json()["enabled"] is False

    member = client.post(
        f"{BASE}/killswitch",
        json={"level": "global", "enabled": True},
        headers=headers(role="member", space_id=space_id),
    )
    assert member.status_code == 403


def test_tools_invoke_endpoint_reports_policy_denial(client) -> None:
    space_id = uuid4()
    head = headers(space_id=space_id)
    response = client.post(
        f"{BASE}/tools/invoke",
        json={
            "tool_name": "record_note",
            "intent": "demo",
            "args": {"target_id": "question-1"},
            "deterministic_target_id": "question-1",
        },
        headers=head,
    )
    assert response.status_code == 200, response.text
    assert response.json()["allowed"] is False
    assert response.json()["error_code"] == "policy_not_found"

    tools = client.get(f"{BASE}/tools", headers=head)
    assert tools.status_code == 200
    # Since 7.8/14.1 the platform startup registers three real tools.
    assert tools.json()["count"] >= 3
    assert {"task.create", "retest.create", "knowledge.node.read"} <= set(
        tools.json()["tools"]
    )


def test_audit_and_agent_tasks_endpoints(client) -> None:
    space_id = uuid4()
    head = headers(space_id=space_id)
    audit = client.get(f"{BASE}/audit?limit=10", headers=head)
    assert audit.status_code == 200
    assert isinstance(audit.json(), list)
    tasks = client.get(f"{BASE}/agent-tasks?status=completed", headers=head)
    assert tasks.status_code == 200
    assert isinstance(tasks.json(), list)


def test_pii_scrub_endpoint_returns_placeholders_only(client) -> None:
    space_id = uuid4()
    head = headers(space_id=space_id)
    response = client.post(
        f"{BASE}/pii/scrub",
        json={"text": "手机 13700001111 邮箱 x@y.com"},
        headers=head,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pii_found"] is True
    assert body["mapping_count"] == 2
    assert "13700001111" not in body["text"]
    assert "x@y.com" not in body["text"]
    assert "[[PHONE_1]]" in body["text"]
    assert "mapping" not in body or "hash" not in json.dumps(body)


def test_growth_snapshot_endpoints_return_real_rows(client) -> None:
    """12.3 真实契约：rebuild 写行、list 读回、非 admin 403（不再有空壳响应）。

    历史：本用例原先断言 ``status == "not_implemented"`` / ``created == 0`` /
    ``todo.attempts``，那是 rebuild 尚未接真实聚合时的占位契约。真实实现落地后
    该断言必红，故改为对真实行为的断言。
    """

    space_id = uuid4()
    user_id = uuid4()
    head = headers(space_id=space_id, user_id=user_id)

    # 空列表是数据（该账号从未 rebuild），不是错误。
    listed = client.get(f"{BASE}/growth/snapshots?period_type=week", headers=head)
    assert listed.status_code == 200
    assert listed.json() == []

    rebuilt = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=week",
        headers=head,
    )
    assert rebuilt.status_code == 200, rebuilt.text
    body = rebuilt.json()
    assert body["status"] == "ok"
    assert body["period_type"] == "week"
    assert body["user_id"] == str(user_id)
    # 首次写入：新增 1 行、更新 0 行；total 是本次写入行数。
    assert (body["created"], body["updated"], body["total"]) == (1, 0, 1)
    assert body["snapshot_id"]
    assert body["period_start"]
    assert body["schema_version"] >= 1

    # GET 返回刚刚写入的那一行（snapshot_id / period_start 对齐）。
    rows = client.get(
        f"{BASE}/growth/snapshots?period_type=week", headers=head
    ).json()
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == body["snapshot_id"]
    assert row["user_id"] == str(user_id)
    assert row["period_type"] == "week"
    assert row["period_start"] == body["period_start"]
    assert isinstance(row["payload"], dict)

    # 幂等 upsert：同一周期再次 rebuild 只更新 payload，不产生第二行。
    again = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=week",
        headers=head,
    )
    assert again.status_code == 200, again.text
    second = again.json()
    assert (second["created"], second["updated"], second["total"]) == (0, 1, 1)
    assert second["snapshot_id"] == body["snapshot_id"]
    assert (
        len(
            client.get(
                f"{BASE}/growth/snapshots?period_type=week", headers=head
            ).json()
        )
        == 1
    )

    # 快照是账号级的：别的 user 看不到这些行。
    other = headers(space_id=space_id, user_id=uuid4())
    assert (
        client.get(f"{BASE}/growth/snapshots?period_type=week", headers=other).json()
        == []
    )

    # 非 admin 不能触发 rebuild（写操作受 AdminWriteContext 管控）。
    member = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=week",
        headers=headers(role="member", space_id=space_id),
    )
    assert member.status_code == 403


async def test_config_service_backfill_replays_active_rows(db) -> None:
    """A row written directly to the table is replayed into the in-memory registry."""

    from app.modules.platform.models import ConfigEntry

    config = ConfigRegistry()
    service = ConfigService(db, config)
    space_id = uuid4()
    async with db.session() as session:
        session.add(
            ConfigEntry(
                key=f"space:{space_id}:tutor",
                scope="space",
                space_id=space_id,
                section="tutor",
                value={"max_hint_level": 4},
                version=1,
                is_active=True,
            )
        )
    loaded = await service.backfill()
    assert loaded == 1
    assert config.get(space_id, "tutor")["max_hint_level"] == 4