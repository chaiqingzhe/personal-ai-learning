"""Tests for the platform ops surface: resume / auditor / budgets / metrics /
cost reconciliation / backup (P0-10, P1-19, P1-23, P0-14).

Coverage map
------------
* **Workflow resume (P0-10)** — pause → accept → resume over the real
  ``ToolExecutor`` + SQLite: completed steps replayed, the parked step unlocked
  by an *accepted* ticket, a second resume answers ``409 nothing_to_resume``;
  refusals for pending approval / missing plan / mismatched plan; HTTP layer
  enforces the admin role and supports both manual and automatic resume.
* **Auditor (P1-19 / 14.2)** — built-in rules (non-empty / type / required key /
  numeric range / handler-supplied reference) and a workflow that terminates on
  ``audit_failed`` while the verdict is persisted on ``agent_tasks``.
* **Token budget (14.3 预算③)** — daily usage aggregated from ``agent_tasks``,
  over-limit calls refused with ``budget_tokens_exceeded``.
* **Metrics (P0-14)** — ``GET /api/v1/platform/metrics`` returns parseable
  Prometheus text; the route hook records counters/histogram.
* **Cost reconciliation (P1-23)** — ledger vs log delta, unpriced calls, empty
  month = 0, invalid month = 422.
* **Backup (P0-14)** — snapshot created + verified + rotated, state file written,
  restore dry-run changes nothing.

Everything runs on SQLite; the PostgreSQL negative cases live in
``tests/modules/test_pg_negative.py`` (skipped without ``PG_TEST_URL``).
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.config import ToolCallRequest, ToolPolicy
from app.kernel.contracts.context import RequestContext
from app.kernel.errors import Conflict, ValidationFailed
from app.modules.identity.models import User
from app.modules.platform.audit import SqlAuditService
from app.modules.platform.auditor import (
    AUDIT_EMPTY,
    AUDIT_ERROR,
    AUDIT_NOT_NONE,
    AUDIT_RANGE,
    AUDIT_REFERENCE,
    AUDIT_REQUIRED_KEY,
    AUDIT_TYPE,
    AuditVerdict,
    Auditor,
    ReferenceRule,
    ToolAuditSpec,
    build_default_auditor,
)
from app.modules.platform.confirmations import SqlPendingConfirmationService
from app.modules.platform.cost import (
    LLM_CALL_LOGS,
    SPACE_COST_MONTHLY,
    lookup_price,
    month_bounds,
    parse_month,
    reconcile_month,
)
from app.modules.platform.metrics import (
    CONTENT_TYPE,
    REQUEST_METRICS,
    RequestMetrics,
    collect_all,
    render_exposition,
    Family,
    Sample,
)
from app.modules.platform.models import AgentTask
from app.modules.platform.pii import RegexPiiScrubber
from app.modules.platform.tokens import extract_tokens, sum_today_tokens
from app.modules.platform.tool_executor import DefaultToolExecutor
from app.modules.platform.workflow import (
    ERROR_APPROVAL_PENDING,
    ERROR_AUDIT_FAILED,
    ERROR_NOTHING_TO_RESUME,
    ERROR_RESUME_PLAN_MISMATCH,
    ERROR_RESUME_PLAN_MISSING,
    RUN_STATUS_AWAITING_APPROVAL,
    RUN_STATUS_COMPLETED,
    RUN_STATUS_FAILED,
    STEP_STATUS_AUDIT_FAILED,
    STEP_STATUS_AWAITING_APPROVAL,
    STEP_STATUS_SUCCEEDED,
    WorkflowRunner,
    WorkflowStep,
    build_plan,
)
from scripts.backup import (
    BackupError,
    create_backup,
    list_snapshots,
    restore_backup,
    rotate,
    verify_backup,
)

BASE = "/api/v1/platform"
IDEMPOTENCY_TEMPLATE = "{workflow_id}:{node_id}:{tool_name}:{deterministic_target_id}"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def make_ctx(*, role: str = "owner", space_id: UUID | None = None) -> RequestContext:
    return RequestContext(
        user_id=uuid4(),
        space_id=space_id or uuid4(),
        role=role,
        request_id="req-platform-ops",
        trace_id="trace-platform-ops",
    )


def headers(
    *,
    role: str = "admin",
    space_id: UUID | None = None,
) -> dict[str, str]:
    return {
        "X-Role": role,
        "X-Space-Id": str(space_id or uuid4()),
        "X-User-Id": str(uuid4()),
    }


def tool_policy(
    tool_name: str,
    *,
    requires_approval: bool = False,
    allowed_roles: tuple[str, ...] = ("owner", "admin"),
    budget_max_tokens: int | None = None,
    budget_max_calls: int | None = None,
) -> ToolPolicy:
    return ToolPolicy(
        tool_name=tool_name,
        allowed_roles=allowed_roles,
        idempotency_key_template=IDEMPOTENCY_TEMPLATE,
        requires_approval=requires_approval,
        budget_max_tokens=budget_max_tokens,
        budget_max_calls=budget_max_calls,
        external_api=False,
        max_cost_per_call=0.0,
        enabled=True,
    )


@dataclass
class Stack:
    db: Any
    executor: DefaultToolExecutor
    confirmations: SqlPendingConfirmationService
    auditor: Auditor
    runner: WorkflowRunner
    read_calls: list[dict]
    write_calls: list[dict]


async def build_stack(db: Any) -> Stack:
    """Executor + runner wired to one SQLite database with fake tools."""

    config = ConfigRegistry()
    audit = SqlAuditService(db)
    scrubber = RegexPiiScrubber(db)
    confirmations = SqlPendingConfirmationService(db)
    auditor = Auditor(
        {
            "read.note": ToolAuditSpec(
                expected_type="dict",
                required_keys=("ok", "value"),
                numeric_ranges={"value": (0, 100)},
            ),
            "write.note": ToolAuditSpec(
                expected_type="dict",
                required_keys=("ok", "note_id"),
            ),
        }
    )
    executor = DefaultToolExecutor(
        db=db,
        config=config,
        scrubber=scrubber,
        audit=audit,
        confirmations=confirmations,
        auditor=auditor,
    )
    read_calls: list[dict] = []
    write_calls: list[dict] = []
    state = {"read_count": 0}

    async def read_note(ctx: RequestContext, args: dict[str, Any]) -> dict[str, Any]:
        state["read_count"] += 1
        read_calls.append(dict(args))
        return {"ok": True, "value": state["read_count"]}

    async def write_note(ctx: RequestContext, args: dict[str, Any]) -> dict[str, Any]:
        write_calls.append(dict(args))
        return {"ok": True, "note_id": str(uuid4())}

    executor.register_tool("read.note", read_note)
    executor.register_tool("write.note", write_note)
    executor.register_policy(tool_policy("read.note"))
    executor.register_policy(tool_policy("write.note", requires_approval=True))

    runner = WorkflowRunner(executor, db=db, auditor=auditor)
    return Stack(
        db=db,
        executor=executor,
        confirmations=confirmations,
        auditor=auditor,
        runner=runner,
        read_calls=read_calls,
        write_calls=write_calls,
    )


async def pending_tickets(db: Any, workflow_id: UUID) -> list[Any]:
    async with db.session() as session:
        return list(
            (
                await session.scalars(
                    select(AgentTask).where(
                        AgentTask.workflow_id == workflow_id,
                        AgentTask.status == "awaiting_approval",
                    )
                )
            ).all()
        )


async def accept_ticket(confirmations: SqlPendingConfirmationService, ctx: RequestContext, ticket: Any) -> None:
    await confirmations.resolve(ctx, ticket.approval_ticket_id, accepted=True, note="ok")


def notes_plan(workflow_id: UUID, steps: int = 3):
    tool_names = ["read.note", "write.note", "read.note"]
    return build_plan(
        [
            WorkflowStep(
                tool_name=tool_names[index % len(tool_names)]
                if index < len(tool_names)
                else "read.note",
                intent=f"step {index}",
                args={"n": index},
                deterministic_target_id=f"target-{index}",
            )
            for index in range(steps)
        ],
        workflow_id=workflow_id,
    )


# ---------------------------------------------------------------------------
# Auditor
# ---------------------------------------------------------------------------
def test_auditor_accepts_shipped_tool_shapes() -> None:
    auditor = build_default_auditor()
    task_result = {
        "task_id": str(uuid4()),
        "user_id": str(uuid4()),
        "title": "错题复习",
        "task_type": "review",
        "status": "pending",
    }
    assert auditor.check("task.create", task_result).ok is True
    assert auditor.check(
        "knowledge.node.read",
        {"node_id": str(uuid4()), "name": "一次函数", "stage_tag": "middle"},
    ).ok is True


def test_auditor_rejects_empty_and_missing_results() -> None:
    auditor = build_default_auditor()
    missing = auditor.check("task.create", None)
    assert missing.ok is False
    assert missing.code == AUDIT_NOT_NONE
    empty_spec = Auditor({"x.tool": ToolAuditSpec(expected_type="dict")})
    empty = empty_spec.check("x.tool", {})
    assert empty.code == AUDIT_EMPTY


def test_auditor_rejects_type_and_missing_keys() -> None:
    auditor = build_default_auditor()
    wrong_type = auditor.check("task.create", [1, 2, 3])
    assert wrong_type.code == AUDIT_TYPE
    # bool is not a number for a numeric contract
    assert auditor.check("knowledge.node.read", {"node_id": "a"}).code == (
        AUDIT_REQUIRED_KEY
    )


def test_auditor_numeric_range_and_reference_rules() -> None:
    seen: set[str] = {"note-1"}
    auditor = Auditor(
        {
            "note.write": ToolAuditSpec(
                expected_type="dict",
                required_keys=("note_id", "score"),
                numeric_ranges={"score": (0.0, 1.0)},
                references=(
                    ReferenceRule(field="note_id", resolver=lambda value: value in seen),
                ),
            )
        }
    )
    assert auditor.check("note.write", {"note_id": "note-1", "score": 0.5}).ok is True

    too_big = auditor.check("note.write", {"note_id": "note-1", "score": 1.5})
    assert too_big.code == AUDIT_RANGE
    assert too_big.field_name == "score"

    unknown = auditor.check("note.write", {"note_id": "ghost", "score": 0.5})
    assert unknown.code == AUDIT_REFERENCE
    assert unknown.field_name == "note_id"

    broken = Auditor(
        {
            "boom.write": ToolAuditSpec(
                expected_type="dict",
                required_keys=("note_id",),
                references=(
                    ReferenceRule(
                        field="note_id",
                        resolver=lambda _value: (_ for _ in ()).throw(RuntimeError("db down")),
                    ),
                ),
            )
        }
    )
    verdict = broken.check("boom.write", {"note_id": "note-1"})
    assert verdict.code == AUDIT_ERROR
    assert verdict.to_dict()["field"] == "note_id"


def test_auditor_unknown_tool_uses_permissive_default() -> None:
    auditor = Auditor()
    assert auditor.check("whatever.tool", {"any": 1}).ok is True
    assert auditor.check("whatever.tool", None).ok is False
    assert AuditVerdict(ok=True, tool_name="x").summary.endswith("审计通过")


def test_auditor_rejects_unknown_expected_type() -> None:
    with pytest.raises(ValueError):
        ToolAuditSpec(expected_type="uuid")


# ---------------------------------------------------------------------------
# Token budget
# ---------------------------------------------------------------------------
async def _seed_tokens(db: Any, space_id: UUID, tokens: int) -> None:
    async with db.session() as session:
        session.add(
            AgentTask(
                space_id=space_id,
                user_id=uuid4(),
                agent_name="tutor",
                node_id="",
                status="completed",
                tool_name="llm.chat",
                idempotency_key=f"seed-{uuid4()}",
                input_redacted={},
                output_redacted={"usage": {"total_tokens": tokens}},
                result={"ok": True, "usage": {"total_tokens": tokens}},
            )
        )


def test_extract_tokens_supports_common_envelopes() -> None:
    assert extract_tokens({"usage": {"total_tokens": 12}}) == 12
    assert extract_tokens({"tokens": 7}) == 7
    assert extract_tokens({"input_tokens": 30, "output_tokens": 12}) == 42
    assert extract_tokens({"token_usage": {"prompt_tokens": 5, "completion_tokens": 6}}) == 11
    assert extract_tokens({"unrelated": "x"}) == 0
    assert extract_tokens({"usage": {"total_tokens": -1}}) == 0


@pytest_asyncio.fixture
async def stack(db) -> Stack:
    return await build_stack(db)


async def test_token_budget_rejects_over_limit(stack: Stack) -> None:
    ctx = make_ctx()
    stack.executor.register_policy(
        tool_policy("write.note", budget_max_tokens=100)
    )
    await _seed_tokens(stack.db, ctx.space_id, 150)

    result = await stack.executor.invoke(
        ctx,
        ToolCallRequest(
            tool_name="write.note",
            intent="写作",
            args={"n": 1},
            agent_name="workflow_runner",
            workflow_id=uuid4(),
            node_id="step-0",
            deterministic_target_id="target-0",
        ),
    )
    assert result.allowed is False
    assert result.error_code == "budget_tokens_exceeded"
    assert stack.write_calls == []


async def test_token_budget_allows_under_limit_and_records_usage(stack: Stack) -> None:
    ctx = make_ctx()
    await _seed_tokens(stack.db, ctx.space_id, 10)
    used = await sum_today_tokens(stack.db, ctx.space_id)
    assert used == 10

    stack.executor.register_policy(tool_policy("read.note", budget_max_tokens=100))
    allowed = await stack.executor.invoke(
        ctx,
        ToolCallRequest(
            tool_name="read.note",
            intent="读",
            args={"n": 1},
            agent_name="workflow_runner",
            workflow_id=uuid4(),
            node_id="step-0",
            deterministic_target_id="target-0",
        ),
    )
    assert allowed.allowed is True, allowed.error_message

    async with stack.db.session() as session:
        row = await session.scalar(
            select(AgentTask).where(AgentTask.idempotency_key == allowed.idempotency_key)
        )
    assert row is not None
    assert row.status == "completed"
    assert row.output_redacted["audit"]["ok"] is True


# ---------------------------------------------------------------------------
# Workflow resume
# ---------------------------------------------------------------------------
async def test_pause_accept_resume_full_chain(stack: Stack) -> None:
    ctx = make_ctx(role="admin")
    workflow_id = uuid4()
    plan = notes_plan(workflow_id)

    paused = await stack.runner.run(ctx, plan)
    assert paused.status == RUN_STATUS_AWAITING_APPROVAL
    assert paused.steps[0].status == STEP_STATUS_SUCCEEDED
    assert paused.steps[1].status == STEP_STATUS_AWAITING_APPROVAL
    assert paused.steps[1].requires_approval is True
    assert paused.steps[2].status == "skipped"
    assert len(stack.read_calls) == 1
    assert stack.write_calls == []

    tickets = await pending_tickets(stack.db, workflow_id)
    assert len(tickets) == 1
    await accept_ticket(stack.confirmations, ctx, tickets[0])

    resumed = await stack.runner.resume(ctx, workflow_id)
    assert resumed.status == RUN_STATUS_COMPLETED, resumed.error_message
    assert resumed.resumed is True
    assert resumed.skipped_completed == 1
    assert resumed.resume_index == 1
    assert [step.status for step in resumed.steps] == [
        STEP_STATUS_SUCCEEDED,
        STEP_STATUS_SUCCEEDED,
        STEP_STATUS_SUCCEEDED,
    ]
    # step 0 is replayed from agent_tasks, never re-executed
    assert resumed.steps[0].from_cache is True
    assert len(stack.read_calls) == 2  # original run + resume's last step
    assert len(stack.write_calls) == 1

    async with stack.db.session() as session:
        write_row = await session.scalar(
            select(AgentTask).where(AgentTask.tool_name == "write.note")
        )
    assert write_row is not None
    assert write_row.status == "completed"
    assert write_row.approval_user_id == ctx.user_id


async def test_resume_is_idempotent_when_nothing_left(stack: Stack) -> None:
    ctx = make_ctx(role="admin")
    workflow_id = uuid4()
    await stack.runner.run(ctx, notes_plan(workflow_id))
    tickets = await pending_tickets(stack.db, workflow_id)
    await accept_ticket(stack.confirmations, ctx, tickets[0])
    first = await stack.runner.resume(ctx, workflow_id)
    assert first.status == RUN_STATUS_COMPLETED

    calls_before = (len(stack.read_calls), len(stack.write_calls))
    with pytest.raises(Conflict) as excinfo:
        await stack.runner.resume(ctx, workflow_id)
    assert excinfo.value.code == ERROR_NOTHING_TO_RESUME
    assert excinfo.value.status_code == 409
    assert (len(stack.read_calls), len(stack.write_calls)) == calls_before


async def test_resume_refuses_before_approval(stack: Stack) -> None:
    ctx = make_ctx(role="admin")
    workflow_id = uuid4()
    await stack.runner.run(ctx, notes_plan(workflow_id))

    with pytest.raises(Conflict) as excinfo:
        await stack.runner.resume(ctx, workflow_id)
    assert excinfo.value.code == ERROR_APPROVAL_PENDING
    assert stack.write_calls == []


async def test_resume_after_restart_needs_steps(stack: Stack) -> None:
    ctx = make_ctx(role="admin")
    workflow_id = uuid4()
    plan = notes_plan(workflow_id)
    await stack.runner.run(ctx, plan)
    tickets = await pending_tickets(stack.db, workflow_id)
    await accept_ticket(stack.confirmations, ctx, tickets[0])

    # Simulate a process restart: a fresh runner has no paused-plan cache.
    restarted = WorkflowRunner(stack.executor, db=stack.db, auditor=stack.auditor)
    with pytest.raises(Conflict) as excinfo:
        await restarted.resume(ctx, workflow_id)
    assert excinfo.value.code == ERROR_RESUME_PLAN_MISSING

    recovered = await restarted.resume(ctx, workflow_id, plan=plan)
    assert recovered.status == RUN_STATUS_COMPLETED
    assert recovered.steps[0].from_cache is True

    # The resubmitted plan is validated against the breakpoint.
    other = build_plan(
        [WorkflowStep(tool_name="read.note", args={"n": 0})],
        workflow_id=workflow_id,
    )
    with pytest.raises(Conflict) as mismatch:
        await restarted.resume(ctx, workflow_id, plan=other)
    assert mismatch.value.code in {
        ERROR_NOTHING_TO_RESUME,
        ERROR_RESUME_PLAN_MISMATCH,
    }


async def test_resume_plan_mismatch_is_refused(stack: Stack) -> None:
    ctx = make_ctx(role="admin")
    workflow_id = uuid4()
    plan = notes_plan(workflow_id)
    await stack.runner.run(ctx, plan)
    tickets = await pending_tickets(stack.db, workflow_id)
    await accept_ticket(stack.confirmations, ctx, tickets[0])

    wrong = build_plan(
        [
            WorkflowStep(tool_name="read.note", args={"n": 0}),
            WorkflowStep(tool_name="read.note", args={"n": 1}),
            WorkflowStep(tool_name="read.note", args={"n": 2}),
        ],
        workflow_id=workflow_id,
    )
    with pytest.raises(Conflict) as excinfo:
        await stack.runner.resume(ctx, workflow_id, plan=wrong)
    assert excinfo.value.code == ERROR_RESUME_PLAN_MISMATCH


async def test_workflow_terminates_on_audit_failure(db) -> None:
    config = ConfigRegistry()
    audit = SqlAuditService(db)
    scrubber = RegexPiiScrubber(db)
    confirmations = SqlPendingConfirmationService(db)
    auditor = Auditor(
        {"bad.tool": ToolAuditSpec(expected_type="dict", required_keys=("note_id",))}
    )
    executor = DefaultToolExecutor(
        db=db,
        config=config,
        scrubber=scrubber,
        audit=audit,
        confirmations=confirmations,
        auditor=auditor,
    )

    async def bad_tool(ctx: RequestContext, args: dict[str, Any]) -> dict[str, Any]:
        return {"unexpected": True}

    executor.register_tool("bad.tool", bad_tool)
    executor.register_policy(tool_policy("bad.tool", allowed_roles=("owner",)))
    runner = WorkflowRunner(executor, db=db, auditor=auditor)

    ctx = make_ctx()
    workflow_id = uuid4()
    plan = build_plan(
        [
            WorkflowStep(tool_name="bad.tool", args={}, deterministic_target_id="t-0"),
            WorkflowStep(tool_name="bad.tool", args={}, deterministic_target_id="t-1"),
        ],
        workflow_id=workflow_id,
    )
    result = await runner.run(ctx, plan)

    assert result.status == RUN_STATUS_FAILED
    assert result.error_code == ERROR_AUDIT_FAILED
    assert result.steps[0].status == STEP_STATUS_AUDIT_FAILED
    assert result.steps[1].status == "skipped"

    async with db.session() as session:
        rows = (
            await session.scalars(
                select(AgentTask).where(AgentTask.workflow_id == workflow_id)
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].status == "audit_failed"
    assert rows[0].output_redacted["audit"]["ok"] is False
    assert rows[0].output_redacted["audit"]["code"] == AUDIT_REQUIRED_KEY
    assert "审计失败" in (rows[0].rollback_reason or "")


# ---------------------------------------------------------------------------
# HTTP: resume
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture
async def app_stack(app) -> SimpleNamespace:
    """Startup services of the running app + the fake approval tool registered."""

    executor = app.state.services.get(DefaultToolExecutor, requester="test")
    calls: list[dict] = []

    async def write_note(ctx: RequestContext, args: dict[str, Any]) -> dict[str, Any]:
        calls.append(dict(args))
        return {"ok": True, "note_id": str(uuid4())}

    executor.register_tool("write.note", write_note)
    executor.register_policy(tool_policy("write.note", requires_approval=True))
    return SimpleNamespace(executor=executor, calls=calls, app=app)


def _awaiting_ticket(client, *, space_id: UUID, role: str = "admin") -> dict[str, Any]:
    head = headers(role=role, space_id=space_id)
    response = client.get(f"{BASE}/agent-tasks?status=awaiting_approval", headers=head)
    assert response.status_code == 200, response.text
    rows = response.json()
    assert len(rows) == 1, rows
    return rows[0]


def _run_pause_plan(client, *, space_id: UUID, steps: list[dict[str, Any]], workflow_id=None):
    head = headers(space_id=space_id)
    return client.post(
        f"{BASE}/workflows/run",
        json={"workflow_id": str(workflow_id or uuid4()), "steps": steps},
        headers=head,
    )


def test_resume_endpoint_requires_admin(client, app_stack) -> None:
    space_id = uuid4()
    response = client.post(
        f"{BASE}/workflows/{uuid4()}/resume",
        json={},
        headers=headers(role="member", space_id=space_id),
    )
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "admin_required"


def test_http_resume_manual_flow(client, app_stack) -> None:
    space_id = uuid4()
    workflow_id = uuid4()
    steps = [
        {"tool_name": "read.note", "args": {}, "deterministic_target_id": "t-0"},
        {"tool_name": "write.note", "args": {"n": 1}, "deterministic_target_id": "t-1"},
    ]
    # Registry policy for read.note is not installed on the app executor; register
    # the same permissive policy the stack test uses.
    app_stack.executor.register_tool(
        "read.note",
        lambda ctx, args: {"ok": True, "value": 1},
    )
    app_stack.executor.register_policy(tool_policy("read.note"))

    # Turn OFF auto-resume so the explicit endpoint is what continues the run.
    app_stack.app.state.config.set_override(
        space_id,
        "workflow",
        {"auto_resume_on_approval": False},
    )
    app_stack.app.state.config.set_override(
        None,
        "workflow",
        {"auto_resume_on_approval": False},
    )

    paused = client.post(
        f"{BASE}/workflows/run",
        json={"workflow_id": str(workflow_id), "steps": steps},
        headers=headers(space_id=space_id),
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["status"] == RUN_STATUS_AWAITING_APPROVAL

    ticket = _awaiting_ticket(client, space_id=space_id)
    accepted = client.post(
        f"{BASE}/confirmations/{ticket['approval_ticket_id']}/accept",
        json={"note": "同意执行"},
        headers=headers(space_id=space_id),
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "accepted"
    # auto-resume is off: the step is still parked
    assert len(client.get(
        f"{BASE}/agent-tasks?status=awaiting_approval",
        headers=headers(space_id=space_id),
    ).json()) == 1

    resumed = client.post(
        f"{BASE}/workflows/{workflow_id}/resume",
        json={"steps": steps},
        headers=headers(space_id=space_id),
    )
    assert resumed.status_code == 200, resumed.text
    body = resumed.json()
    assert body["status"] == RUN_STATUS_COMPLETED
    assert body["resumed"] is True
    assert body["steps"][0]["from_cache"] is True
    assert len(app_stack.calls) == 1

    again = client.post(
        f"{BASE}/workflows/{workflow_id}/resume",
        json={"steps": steps},
        headers=headers(space_id=space_id),
    )
    assert again.status_code == 409, again.text
    assert again.json()["error"]["code"] == ERROR_NOTHING_TO_RESUME
    assert len(app_stack.calls) == 1


def test_http_auto_resume_after_accept(client, app_stack) -> None:
    space_id = uuid4()
    workflow_id = uuid4()
    # Only the first step needs approval; the resume must continue *through* it
    # and run the rest of the plan (a second approval step would legitimately
    # pause again with its own ticket).
    app_stack.executor.register_tool(
        "read.note",
        lambda ctx, args: {"ok": True, "value": 2},
    )
    app_stack.executor.register_policy(tool_policy("read.note"))
    steps = [
        {"tool_name": "write.note", "args": {"n": 1}, "deterministic_target_id": "t-0"},
        {"tool_name": "read.note", "args": {"n": 2}, "deterministic_target_id": "t-1"},
    ]
    # Default config = auto resume ON.
    paused = client.post(
        f"{BASE}/workflows/run",
        json={"workflow_id": str(workflow_id), "steps": steps},
        headers=headers(space_id=space_id),
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["status"] == RUN_STATUS_AWAITING_APPROVAL

    ticket = _awaiting_ticket(client, space_id=space_id)
    accepted = client.post(
        f"{BASE}/confirmations/{ticket['approval_ticket_id']}/accept",
        json={},
        headers=headers(space_id=space_id),
    )
    assert accepted.status_code == 200, accepted.text

    # accept triggered the resume synchronously: both steps executed.
    completed = client.get(
        f"{BASE}/agent-tasks?status=completed",
        headers=headers(space_id=space_id),
    ).json()
    assert len(completed) == 2, completed
    assert len(app_stack.calls) == 1

    with pytest.raises(AssertionError):
        _awaiting_ticket(client, space_id=space_id)

    again = client.post(
        f"{BASE}/workflows/{workflow_id}/resume",
        json={},
        headers=headers(space_id=space_id),
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == ERROR_NOTHING_TO_RESUME


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
_PARAM_LINE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})? .+$")
_NUMBER = re.compile(r"^(NaN|\+Inf|-Inf|-?\d+(\.\d+)?([eE][+-]?\d+)?)$")


def parse_exposition(body: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    """Minimal Prometheus text parser used to prove the body is well formed.

    Beyond syntax it enforces the family rule the exposition format requires:
    every sample belongs to a declared family (histograms may expose
    ``_bucket`` / ``_count`` / ``_sum`` suffixes of a declared family).
    """

    families: dict[str, list[tuple[dict[str, str], float]]] = {}
    types: dict[str, str] = {}
    current: str | None = None
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("# HELP "):
            current = line.split()[2]
            families.setdefault(current, [])
            continue
        if line.startswith("# TYPE "):
            name, kind = line.split()[2], line.split()[3]
            types[name] = kind
            families.setdefault(name, [])
            current = None
            continue
        assert not line.startswith("#"), line
        assert _PARAM_LINE.match(line), line
        name, _, rest = line.partition(" ")
        labels: dict[str, str] = {}
        if "{" in name:
            head, _, tail = name.partition("{")
            name = head
            label_text = tail.rsplit("}", 1)[0]
            for pair in re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"', label_text):
                labels[pair[0]] = pair[1]
        number_text = rest.strip()
        assert _NUMBER.match(number_text), number_text
        families.setdefault(name, []).append((labels, float(number_text)))
    assert types, "exposition 缺少 # TYPE 行"
    for name in families:
        if name in types:
            continue
        base = name
        for suffix in ("_bucket", "_count", "_sum"):
            if name.endswith(suffix):
                base = name[: -len(suffix)]
                break
        assert base in types, f"样本 {name!r} 没有对应的 # TYPE 声明（家族不一致）"
    return families


def test_render_exposition_is_deterministic_and_escaped() -> None:
    body = render_exposition(
        [
            Family("b_total", "counter", "help b", (Sample("b_total", 2),)),
            Family(
                "a_gauge",
                "gauge",
                "help a",
                (Sample("a_gauge", 1.5, {"route": 'x"y'}),),
            ),
        ]
    )
    assert body.index("a_gauge") < body.index("b_total")
    assert '# HELP a_gauge help a' in body
    assert 'route="x\\"y"' in body
    parse_exposition(body)


def test_request_metrics_record_counts_and_histogram() -> None:
    metrics = RequestMetrics(buckets=(0.1, 1.0))
    metrics.observe("get", "/x/{id}", 200, 0.05)
    metrics.observe("GET", "/x/{id}", 200, 2.0)
    metrics.observe("GET", "/x/{id}", 500, 0.2)
    metrics.observe("POST", "/y", 201, 0.001)
    metrics.observe("POST", "/y", 201, 0.001)

    assert metrics.total_requests == 5
    families = {family.name: family for family in metrics.families()}
    body = render_exposition(families.values())
    parsed = parse_exposition(body)

    counts = {
        (labels["method"], labels["route"], labels["status"]): value
        for labels, value in parsed["platform_http_requests_total"]
    }
    assert counts[("GET", "/x/{id}", "200")] == 2
    assert counts[("GET", "/x/{id}", "500")] == 1
    assert counts[("POST", "/y", "201")] == 2

    buckets = [
        (labels["le"], value)
        for labels, value in parsed["platform_http_request_duration_seconds_bucket"]
        if labels["method"] == "GET"
    ]
    assert dict(buckets)["0.1"] == 1
    # cumulative buckets: 0.05s and 0.2s are <= 1s, 2.0s is not
    assert dict(buckets)["1"] == 2
    assert dict(buckets)["+Inf"] == 3
    assert parsed["platform_http_request_duration_seconds_count"][0][1] == 3


def test_metrics_endpoint_returns_parseable_text(client) -> None:
    REQUEST_METRICS.reset()
    space_id = uuid4()
    head = headers(space_id=space_id)

    # Generate at least one sample through the route hook.
    assert client.get(f"{BASE}/tools", headers=head).status_code == 200

    response = client.get(f"{BASE}/metrics", headers=head)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(CONTENT_TYPE.split(";")[0])
    body = response.text

    parsed = parse_exposition(body)
    assert "platform_db_up" in parsed
    assert parsed["platform_db_up"][0][1] == 1
    assert "platform_modules_total" in parsed
    assert parsed["platform_modules_total"][0][1] >= 1
    assert "platform_worker_heartbeat_age_seconds" in parsed
    assert parsed["platform_worker_heartbeat_age_seconds"][0][1] <= 0  # never advanced
    assert "platform_backup_last_success_timestamp_seconds" in parsed
    assert "platform_http_requests_total" in parsed
    assert any(
        labels.get("route", "").endswith("/tools")
        for labels, _value in parsed["platform_http_requests_total"]
    ), parsed["platform_http_requests_total"]
    # windowed families are present even when the tables are empty
    assert "platform_llm_calls_24h" in parsed
    assert "platform_agent_tasks_24h" in parsed
    assert "platform_error_ratio_24h" in parsed


def test_metrics_endpoint_requires_admin(client) -> None:
    forbidden = client.get(f"{BASE}/metrics", headers=headers(role="member"))
    assert forbidden.status_code == 403


async def test_metrics_collection_merges_into_three_sql_statements(db) -> None:
    """N+1 栅栏：12 个 collector 合并到 1 个会话 / 整条 ``/metrics`` ≤ 3 条 SQL。

    历史实现每个 collector 各开一个 session（约 13 条 SQL）；现在 ping 1 条 +
    快照 2 条（标量子查询聚合 + ``UNION ALL`` 分组），与表数量无关。
    """

    from sqlalchemy import event as sa_event

    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    engine = db.engine.sync_engine
    sa_event.listen(engine, "before_cursor_execute", _record)
    try:
        body = await collect_all(db)
    finally:
        sa_event.remove(engine, "before_cursor_execute", _record)

    parsed = parse_exposition(body)
    for family in (
        "platform_db_up",
        "platform_worker_heartbeat_age_seconds",
        "platform_parse_tasks",
        "platform_llm_calls_24h",
        "platform_llm_tokens_24h",
        "platform_llm_cost_credits_24h",
        "platform_llm_unpriced_calls_24h",
        "platform_agent_tasks_24h",
        "platform_errors_24h",
        "platform_error_ratio_24h",
        "platform_confirmations",
        "platform_workflow_awaiting_approval",
    ):
        assert family in parsed, family

    assert len(statements) <= 3, [s[:120] for s in statements]
    # 一条 UNION ALL 分组 + 一条标量子查询聚合（其余只有 ping）。
    assert sum("UNION ALL" in statement.upper() for statement in statements) == 1
    assert len(statements) == 3, [s[:120] for s in statements]


# ---------------------------------------------------------------------------
# Cost reconciliation
# ---------------------------------------------------------------------------
def _month_rows(month: str = "2026-12") -> tuple[datetime, datetime]:
    start, end = month_bounds(month)
    middle = start + timedelta(days=3)
    assert start < middle < end
    return start, middle


def test_parse_month_accepts_only_yyyy_mm() -> None:
    assert parse_month("2026-12") == "2026-12"
    assert parse_month(None) == datetime.now(UTC).strftime("%Y-%m")
    for bad in ("2026-13", "2026-1", "26-12", "2026/12"):
        with pytest.raises(ValidationFailed) as excinfo:
            parse_month(bad)
        assert excinfo.value.code == "invalid_month"


def test_lookup_price_orders_provider_then_model() -> None:
    pricing = {
        "vendor/model-a": {"in": 10.0, "out": 30.0},
        "model-b": {"in_per_1k": 0.01, "out_per_1k": 0.03},
    }
    price = lookup_price(pricing, provider="vendor", model="model-a")
    assert price is not None
    assert price.input_per_token == pytest.approx(10.0 / 1_000_000)
    fallback = lookup_price(pricing, provider="other", model="model-b")
    assert fallback is not None
    assert fallback.input_per_token == pytest.approx(0.00001)
    assert lookup_price(pricing, provider="x", model="unknown") is None
    assert lookup_price({}, provider="x", model="y") is None


async def _seed_cost(db: Any, space_id: UUID, month: str = "2026-12") -> None:
    start, middle = _month_rows(month)
    async with db.session() as session:
        await session.execute(
            SPACE_COST_MONTHLY.insert().values(
                space_id=space_id,
                month=month,
                cost_class="text",
                used_credits=1.0,
                limit_credits=100.0,
                unpriced_calls=1,
                updated_at=middle,
            )
        )
        for model, tokens_in, tokens_out, credits in (
            ("model-a", 1_000, 500, 0.5),
            ("model-a", 2_000, 1_000, None),
        ):
            await session.execute(
                LLM_CALL_LOGS.insert().values(
                    id=uuid4(),
                    space_id=space_id,
                    task_type="tutor_chat",
                    model=model,
                    provider="vendor",
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    latency_ms=120,
                    cost_credits=credits,
                    cost_class="text",
                    cached=False,
                    status="ok",
                    pii_scrubbed=True,
                    created_at=middle,
                )
            )


async def test_cost_reconcile_reports_delta_and_unpriced(db) -> None:
    ctx = make_ctx()
    await _seed_cost(db, ctx.space_id)

    priced = await reconcile_month(
        db,
        space_id=ctx.space_id,
        month="2026-12",
        pricing={"vendor/model-a": {"in": 10.0, "out": 30.0}},
    )
    assert priced["pricing_configured"] is True
    assert priced["ledger_credits"] == pytest.approx(1.0)
    assert priced["unpriced_calls"] == 1
    line = priced["by_cost_class"][0]
    # logged 0.5 + estimated 2000*1e-5 + 1000*3e-5 = 0.55
    assert line["logged_credits"] == pytest.approx(0.5)
    assert line["estimated_unpriced_credits"] == pytest.approx(0.05)
    assert line["delta_credits"] == pytest.approx(0.45)
    assert line["reconciled"] is False

    unpriced = await reconcile_month(
        db,
        space_id=ctx.space_id,
        month="2026-12",
        pricing={},
    )
    assert unpriced["pricing_configured"] is False
    assert unpriced["unpriced_calls"] == 1
    assert unpriced["by_cost_class"][0]["estimated_unpriced_credits"] == 0.0
    assert unpriced["delta_credits"] == pytest.approx(0.5)


async def test_cost_reconcile_empty_month_is_zero(db) -> None:
    report = await reconcile_month(
        db,
        space_id=uuid4(),
        month="2026-12",
        pricing=None,
    )
    assert report["ledger_credits"] == 0.0
    assert report["logged_credits"] == 0.0
    assert report["delta_credits"] == 0.0
    assert report["delta_ratio"] == 0.0
    assert report["unpriced_calls"] == 0
    assert report["by_cost_class"] == []
    assert report["reconciled"] is True


async def test_cost_reconcile_reconciled_when_numbers_agree(db) -> None:
    ctx = make_ctx()
    await _seed_cost(db, ctx.space_id)
    async with db.session() as session:
        # Make the ledger equal logged + estimated (0.55) so the month reconciles.
        await session.execute(
            SPACE_COST_MONTHLY.update()
            .where(SPACE_COST_MONTHLY.c.space_id == ctx.space_id)
            .values(used_credits=0.55, unpriced_calls=1)
        )
    report = await reconcile_month(
        db,
        space_id=ctx.space_id,
        month="2026-12",
        pricing={"vendor/model-a": {"in": 10.0, "out": 30.0}},
    )
    assert report["reconciled"] is True
    assert report["delta_credits"] == pytest.approx(0.0, abs=1e-6)


def test_cost_reconcile_endpoint_validates_month(client) -> None:
    bad = client.get(f"{BASE}/cost/reconcile?month=2026-13", headers=headers())
    assert bad.status_code == 422, bad.text
    assert bad.json()["error"]["code"] == "invalid_month"

    ok = client.get(f"{BASE}/cost/reconcile?month=2026-12", headers=headers())
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["month"] == "2026-12"
    assert body["by_cost_class"] == []
    assert body["reconciled"] is True


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------
def make_sqlite_db(path: Path, rows: int = 3) -> Path:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        connection.executemany(
            "INSERT INTO notes (body) VALUES (?)",
            [(f"note-{index}",) for index in range(rows)],
        )
        connection.commit()
    finally:
        connection.close()
    return path


def test_backup_creates_verified_snapshot_and_rotates(tmp_path: Path) -> None:
    database = make_sqlite_db(tmp_path / "dev.db")
    backup_dir = tmp_path / "backups"
    moment = datetime(2026, 12, 1, 3, 0, 0, tzinfo=UTC)

    first = create_backup(
        database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
        backup_dir=backup_dir,
        keep=2,
        now=moment,
    )
    assert Path(first.path).is_file()
    assert first.integrity == "ok"
    assert first.method == "vacuum_into"
    assert first.kept == 1

    for day in range(1, 4):
        create_backup(
            database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
            backup_dir=backup_dir,
            keep=2,
            now=moment + timedelta(days=day),
        )

    snapshots = list_snapshots(backup_dir)
    assert len(snapshots) == 2, snapshots
    # newest first
    assert snapshots[0]["modified_at"] >= snapshots[1]["modified_at"]
    report = verify_backup(Path(snapshots[0]["path"]))
    assert report["integrity"] == "ok"
    assert report["table_count"] >= 1

    state = json.loads((backup_dir / ".last_backup.json").read_text(encoding="utf-8"))
    assert state["kept"] == 2
    assert state["last_success_at_epoch"] > 0
    assert state["integrity"] == "ok"


def test_backup_rotation_keeps_newest(tmp_path: Path) -> None:
    directory = tmp_path / "rot"
    directory.mkdir()
    created = []
    for index in range(5):
        path = directory / f"learning-2026120{index}T030000Z.db"
        path.write_bytes(b"x")
        created.append(path)
    removed = rotate(directory, 2)
    remaining = sorted(path.name for path in directory.iterdir())
    assert len(remaining) == 2
    assert len(removed) == 3
    assert remaining == sorted([p.name for p in created[-2:]])


def test_backup_rejects_missing_database(tmp_path: Path) -> None:
    with pytest.raises(BackupError):
        create_backup(
            database_url=f"sqlite+aiosqlite:///{(tmp_path / 'nope.db').as_posix()}",
            backup_dir=tmp_path / "bk",
        )
    with pytest.raises(BackupError):
        create_backup(database_url="sqlite+aiosqlite:///:memory:", backup_dir=tmp_path / "bk")


def test_restore_dry_run_changes_nothing(tmp_path: Path) -> None:
    database = make_sqlite_db(tmp_path / "dev.db", rows=5)
    backup_dir = tmp_path / "backups"
    snapshot = create_backup(
        database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
        backup_dir=backup_dir,
    )
    before = database.read_bytes()

    plan = restore_backup(source=snapshot.path, target=database, dry_run=True)
    assert plan["dry_run"] is True
    assert plan["written"] is False
    assert plan["integrity"] == "ok"
    assert len(plan["restore_steps"]) >= 5
    assert plan["safety_copy"] is None
    assert database.read_bytes() == before


def test_restore_writes_and_keeps_safety_copy(tmp_path: Path) -> None:
    source_db = make_sqlite_db(tmp_path / "source.db", rows=2)
    target_db = make_sqlite_db(tmp_path / "target.db", rows=9)
    backup_dir = tmp_path / "backups"
    snapshot = create_backup(
        database_url=f"sqlite+aiosqlite:///{source_db.as_posix()}",
        backup_dir=backup_dir,
    )

    plan = restore_backup(source=snapshot.path, target=target_db, dry_run=False)
    assert plan["written"] is True
    assert plan["safety_copy"] is not None
    assert Path(plan["safety_copy"]).is_file()
    connection = sqlite3.connect(target_db)
    try:
        count = connection.execute("SELECT count(*) FROM notes").fetchone()[0]
    finally:
        connection.close()
    assert count == 2

# ---------------------------------------------------------------------------
# Admin authority: ``users.platform_role`` (identity) beats the JWT claim
# ---------------------------------------------------------------------------
# identity only signs the *space* role (owner / teacher / student) or ``member``
# into the token, so a real platform admin arrives with ``role=owner``. The
# guard must consult the DB row first and only fall back to ``ctx.role`` when
# identity cannot answer (contract missing / lookup failed).


def _seed_user(app: Any, *, platform_role: str, email: str) -> UUID:
    """Insert one active user row and return its id (fresh loop, like seeding)."""

    async def _do() -> UUID:
        async with app.state.db.session() as session:
            user = User(
                email=email,
                password_hash="x",
                is_active=True,
                platform_role=platform_role,
            )
            session.add(user)
            await session.flush()
            return user.id

    return asyncio.run(_do())


def _auth(
    *,
    user_id: UUID | None,
    role: str = "owner",
    space_id: UUID | None = None,
) -> dict[str, str]:
    head = {"X-Role": role, "X-Space-Id": str(space_id or uuid4())}
    if user_id is not None:
        head["X-User-Id"] = str(user_id)
    return head


def test_platform_admin_row_reads_metrics_with_space_role_token(client, app) -> None:
    admin_id = _seed_user(app, platform_role="admin", email="platform-admin@example.com")
    head = _auth(user_id=admin_id, role="owner")

    response = client.get(f"{BASE}/metrics", headers=head)

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(CONTENT_TYPE.split(";")[0])
    assert "platform_db_up" in response.text


def test_platform_admin_row_reads_admin_surface_with_member_token(client, app) -> None:
    admin_id = _seed_user(
        app, platform_role="admin", email="platform-admin-read@example.com"
    )
    head = _auth(user_id=admin_id, role="member")

    for path in (f"{BASE}/tools", f"{BASE}/audit", f"{BASE}/pii/stats"):
        response = client.get(path, headers=head)
        assert response.status_code == 200, (path, response.text)


def test_platform_admin_row_writes_with_member_token(client, app) -> None:
    admin_id = _seed_user(
        app, platform_role="admin", email="platform-admin-write@example.com"
    )
    head = _auth(user_id=admin_id, role="member")

    response = client.post(
        f"{BASE}/killswitch",
        json={"level": "tool", "target": "backup", "enabled": True},
        headers=head,
    )

    assert response.status_code == 200, response.text


def test_non_admin_row_is_forbidden_despite_admin_claim(client, app) -> None:
    student_id = _seed_user(app, platform_role="student", email="student@example.com")
    head = _auth(user_id=student_id, role="admin")

    response = client.get(f"{BASE}/metrics", headers=head)

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "admin_required"


def test_non_admin_row_cannot_write_despite_admin_claim(client, app) -> None:
    student_id = _seed_user(app, platform_role="student", email="student-w@example.com")
    head = _auth(user_id=student_id, role="admin")

    response = client.post(
        f"{BASE}/killswitch",
        json={"level": "tool", "target": "backup", "enabled": False},
        headers=head,
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "admin_required"


def test_missing_identity_contract_falls_back_to_role_claim(
    client, monkeypatch
) -> None:
    from app.modules.platform import api as platform_api

    monkeypatch.setattr(platform_api, "_identity_contract", lambda: None)

    allowed = client.get(f"{BASE}/metrics", headers=headers(role="admin"))
    assert allowed.status_code == 200, allowed.text

    denied = client.get(f"{BASE}/metrics", headers=headers(role="owner"))
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "admin_required"


def test_identity_lookup_failure_falls_back_to_role_claim(client) -> None:
    # The dev-header user is not in ``users`` → ``get_user`` raises NotFound,
    # which the guard treats as "identity cannot answer" and falls back.
    allowed = client.get(f"{BASE}/metrics", headers=headers(role="admin"))
    assert allowed.status_code == 200, allowed.text

    denied = client.get(f"{BASE}/metrics", headers=headers(role="member"))
    assert denied.status_code == 403, denied.text


def test_missing_user_id_is_forbidden_even_with_admin_claim(client, app) -> None:
    admin_id = _seed_user(
        app, platform_role="admin", email="platform-admin-nouser@example.com"
    )
    head = {"X-Role": "admin", "X-Space-Id": str(uuid4())}

    response = client.get(f"{BASE}/metrics", headers=head)

    # No user identity at all: the platform admin bit cannot be resolved.
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "admin_required"
    del admin_id  # the seeded admin is irrelevant; the token carries no user
