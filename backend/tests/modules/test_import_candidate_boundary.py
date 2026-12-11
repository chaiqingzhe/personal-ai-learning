"""A1 边界：导入 = 候选（pending），发布需审核。

锁定四条边界：

* 经 ``POST /questions/import`` 进入的公共题一律 ``pending``，不进入默认
  列表 / 取题候选，作答契约拒绝；直接 ``POST /questions`` 行为不变；
* ``POST /questions/{id}/publish`` 仅平台管理员、仅公共题、仅 pending →
  published（version+1 + 版本审计），重复发布幂等；
* 公共题 import_key 跨管理员全局去重，同一候选包只创建一次；批中失败后
  重跑只补缺失项；
* 个人/空间题的 import_key 仍按 created_by 隔离，不同用户互不干扰。

身份约定同 ``test_questions.py``：管理员以 identity 表的 ``platform_role``
为准，``X-Role: admin`` 开发头不能提权。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.kernel.errors import Forbidden
from app.modules.questions.contracts import QuestionBankService
from app.modules.questions.models import Question
from app.modules.questions.service import SqlQuestionBankService

BASE = "/api/v1/questions"


# --------------------------------------------------------------------- helpers
def _run(coro):  # noqa: ANN001 - 同步测试里的短异步片段
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID, role: str = "student") -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


def _service(client: TestClient) -> QuestionBankService:
    return client.app.state.ctx.with_module("questions").get_service(
        QuestionBankService
    )


def _context(user_id: UUID, space_id: UUID):
    from app.kernel.contracts.context import RequestContext

    return RequestContext(
        user_id=user_id,
        space_id=space_id,
        role="student",
        request_id="test-request",
        trace_id="test-trace",
    )


def _public_item(key: str, stage: str, stem: str) -> dict[str, Any]:
    return {
        "scope": "public",
        "stage_tag": stage,
        "question_type": "choice",
        "stem": stem,
        "answer": {"value": "A"},
        "idempotency_key": key,
    }


def _import(
    client: TestClient, headers: dict[str, str], body: dict[str, Any]
) -> dict[str, Any]:
    response = client.post(f"{BASE}/import", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _fetch_question(client: TestClient, question_id: str) -> Question:
    async def _do() -> Question:
        async with client.app.state.db.session() as session:
            row = await session.get(Question, UUID(question_id))
            assert row is not None
            return row

    return _run(_do())


def _count_import_rows(client: TestClient, *, scope: str | None = None) -> int:
    async def _do() -> int:
        async with client.app.state.db.session() as session:
            stmt = select(func.count()).select_from(Question).where(
                Question.source == "import"
            )
            if scope is not None:
                stmt = stmt.where(Question.scope == scope)
            return int(await session.scalar(stmt) or 0)

    return _run(_do())


def _import_keys(client: TestClient, *, scope: str) -> list[str]:
    async def _do() -> list[str]:
        async with client.app.state.db.session() as session:
            rows = (
                await session.execute(
                    select(Question.source_ref).where(
                        Question.source == "import",
                        Question.scope == scope,
                    )
                )
            ).scalars().all()
            return [
                ref["import_key"]
                for ref in rows
                if isinstance(ref, dict) and ref.get("import_key")
            ]

    return _run(_do())


def _set_platform_role(client: TestClient, user_id: UUID, role: str) -> None:
    """平台只允许一个 admin（唯一局部索引），跨管理员用例按顺序换人。"""

    from app.modules.identity.models import User

    async def _do() -> None:
        async with client.app.state.db.session() as session:
            row = await session.get(User, user_id)
            assert row is not None
            row.platform_role = role

    _run(_do())


# ------------------------------------------------------------------- fixtures
@dataclass(slots=True)
class CandidateEnv:
    user_id: UUID
    other_id: UUID
    admin_id: UUID
    admin2_id: UUID
    space_id: UUID
    other_space_id: UUID
    stage: str
    other_stage: str
    user: dict[str, str]
    other: dict[str, str]
    admin: dict[str, str]
    admin2: dict[str, str]


@pytest.fixture
def identity_ready() -> None:
    pytest.importorskip("app.modules.identity.contracts")


@pytest.fixture
def env(identity_ready: None, app) -> CandidateEnv:  # noqa: ANN001
    from datetime import UTC, datetime

    from app.modules.identity.models import Space, SpaceMembership, User

    profiles = app.state.config.get(None, "stage_profiles")
    stage_tags = list(profiles) or ["middle"]
    stage = stage_tags[0]
    other_stage = stage_tags[1] if len(stage_tags) > 1 else stage_tags[0]

    user_id, other_id = uuid4(), uuid4()
    admin_id, admin2_id = uuid4(), uuid4()
    space_id, other_space_id = uuid4(), uuid4()
    joined = datetime.now(UTC)

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        email=f"{user_id}@import-boundary.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=other_id,
                        email=f"{other_id}@import-boundary.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=admin_id,
                        email=f"{admin_id}@import-boundary.test",
                        password_hash="x",
                        is_active=True,
                        platform_role="admin",
                    ),
                    User(
                        id=admin2_id,
                        email=f"{admin2_id}@import-boundary.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    Space(
                        id=space_id,
                        name="导入边界空间 A",
                        stage_tag=stage,
                        kind="individual",
                        owner_user_id=user_id,
                        status="active",
                    ),
                    Space(
                        id=other_space_id,
                        name="导入边界空间 B",
                        stage_tag=other_stage,
                        kind="individual",
                        owner_user_id=other_id,
                        status="active",
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=user_id,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=other_id,
                        role="student",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=admin_id,
                        role="student",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=admin2_id,
                        role="student",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=other_space_id,
                        user_id=other_id,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                ]
            )

    _run(_seed())
    return CandidateEnv(
        user_id=user_id,
        other_id=other_id,
        admin_id=admin_id,
        admin2_id=admin2_id,
        space_id=space_id,
        other_space_id=other_space_id,
        stage=stage,
        other_stage=other_stage,
        user=_headers(user_id, space_id),
        other=_headers(other_id, other_space_id),
        admin=_headers(admin_id, space_id),
        admin2=_headers(admin2_id, space_id),
    )


# ------------------------------------------------------- 候选不可用（pending）
def test_imported_public_question_stays_pending_and_unusable(
    client: TestClient, env: CandidateEnv
) -> None:
    result = _import(
        client,
        env.admin,
        {
            "idempotency_key": "candidate-batch",
            "items": [_public_item("candidate-1", env.stage, "导入的公共候选题")],
        },
    )
    assert result["created"] == 1, result
    question_id = result["items"][0]["question_id"]
    assert question_id

    row = _fetch_question(client, question_id)
    assert row.scope == "public"
    assert row.status == "pending"

    # 默认列表不含 pending 公共题。
    listed = client.get(f"{BASE}/", headers=env.user)
    assert listed.status_code == 200, listed.text
    assert question_id not in {
        item["question_id"] for item in listed.json()["items"]
    }

    # 取题候选（planning 契约）同样不含。
    service = _service(client)
    candidates = _run(
        service.list_candidates(
            _context(env.user_id, env.space_id), stage_tag=env.stage
        )
    )
    assert question_id not in {
        str(item.question_id) for item in candidates
    }

    # 即使管理员直接读取，未发布也不可见。
    assert (
        client.get(f"{BASE}/{question_id}", headers=env.admin).status_code == 404
    )

    # 作答契约拒绝 pending 公共题。
    with pytest.raises(Forbidden) as excinfo:
        _run(
            service.get_question_for_attempt(
                _context(env.user_id, env.space_id), UUID(question_id)
            )
        )
    assert excinfo.value.code == "question_out_of_scope"


# ------------------------------------------------------- 审核发布 / 幂等 / 拒绝
def test_admin_publish_makes_question_available_and_is_idempotent(
    client: TestClient, env: CandidateEnv
) -> None:
    question_id = _import(
        client,
        env.admin,
        {"items": [_public_item("publish-1", env.stage, "待审核公共题")]},
    )["items"][0]["question_id"]

    # 非管理员（含伪造 X-Role: admin）不能发布。
    fake_admin = _headers(env.user_id, env.space_id, role="admin")
    denied = client.post(f"{BASE}/{question_id}/publish", headers=fake_admin, json={})
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "admin_required"

    published = client.post(
        f"{BASE}/{question_id}/publish",
        headers=env.admin,
        json={"note": "独立校验通过"},
    )
    assert published.status_code == 200, published.text
    body = published.json()
    assert body["status"] == "published"
    assert body["version"] == 2
    assert body["source_ref"]["review_status"] == "approved"
    assert body["source_ref"]["reviewed_by"] == str(env.admin_id)
    assert body["source_ref"]["review_note"] == "独立校验通过"

    # 发布后进入默认列表 / 取题候选，并可被读取、作答取题。
    assert (
        client.get(f"{BASE}/{question_id}", headers=env.user).status_code == 200
    )
    listed = client.get(f"{BASE}/", headers=env.user)
    assert question_id in {
        item["question_id"] for item in listed.json()["items"]
    }
    service = _service(client)
    candidates = _run(
        service.list_candidates(
            _context(env.user_id, env.space_id), stage_tag=env.stage
        )
    )
    assert question_id in {str(item.question_id) for item in candidates}
    info = _run(
        service.get_question_for_attempt(
            _context(env.user_id, env.space_id), UUID(question_id)
        )
    )
    assert info.question_id == UUID(question_id)

    # 版本审计：create + publish。
    versions = client.get(f"{BASE}/{question_id}/versions", headers=env.admin)
    assert versions.status_code == 200, versions.text
    assert [row["version"] for row in versions.json()] == [1, 2]
    assert versions.json()[1]["change_note"].startswith("publish")

    # 重复发布幂等：不升版本、不再写审计。
    again = client.post(f"{BASE}/{question_id}/publish", headers=env.admin, json={})
    assert again.status_code == 200, again.text
    assert again.json()["status"] == "published"
    assert again.json()["version"] == 2
    versions = client.get(f"{BASE}/{question_id}/versions", headers=env.admin)
    assert [row["version"] for row in versions.json()] == [1, 2]


def test_publish_rejects_rejected_and_archived(
    client: TestClient, env: CandidateEnv
) -> None:
    rejected_id = _import(
        client,
        env.admin,
        {"items": [_public_item("rejected-1", env.stage, "将被拒绝的候选")]},
    )["items"][0]["question_id"]
    patched = client.patch(
        f"{BASE}/{rejected_id}",
        headers=env.admin,
        json={"status": "rejected", "change_note": "审核拒绝"},
    )
    assert patched.status_code == 200, patched.text
    denied = client.post(
        f"{BASE}/{rejected_id}/publish", headers=env.admin, json={}
    )
    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == "question_rejected"

    archived_id = _import(
        client,
        env.admin,
        {"items": [_public_item("archived-1", env.stage, "将被归档的候选")]},
    )["items"][0]["question_id"]
    archived = client.delete(f"{BASE}/{archived_id}", headers=env.admin)
    assert archived.status_code == 200, archived.text
    gone = client.post(
        f"{BASE}/{archived_id}/publish", headers=env.admin, json={}
    )
    assert gone.status_code == 404


# --------------------------------------------------- 公共题跨管理员全局去重
def test_same_public_package_across_admins_creates_once(
    client: TestClient, env: CandidateEnv
) -> None:
    body = {
        "idempotency_key": "shared-package",
        "items": [_public_item("shared-package-item-1", env.stage, "跨管理员同包")],
    }
    first = _import(client, env.admin, body)
    assert first["created"] == 1, first
    question_id = first["items"][0]["question_id"]

    # 平台只允许一个 admin，按顺序切换管理员账号模拟“另一位管理员”。
    _set_platform_role(client, env.admin_id, "student")
    _set_platform_role(client, env.admin2_id, "admin")
    second = _import(client, env.admin2, body)
    assert second["created"] == 0
    assert second["duplicate"] == 1
    assert second["items"][0]["status"] == "duplicate"
    assert second["items"][0]["question_id"] == question_id
    assert _count_import_rows(client, scope="public") == 1


# ------------------------------------------------- 批中失败 → 重跑只补缺失
def test_failed_item_resume_creates_only_missing(
    client: TestClient, env: CandidateEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {
        "idempotency_key": "resume-package",
        "items": [
            _public_item("resume-item-1", env.stage, "断点题 1"),
            _public_item("resume-item-2", env.stage, "断点题 2"),
            _public_item("resume-item-3", env.stage, "断点题 3"),
        ],
    }
    original = SqlQuestionBankService._create_in_session
    calls = {"n": 0}

    async def flaky(self_, session, ctx_, data, **kwargs):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("simulated create failure")
        return await original(self_, session, ctx_, data, **kwargs)

    monkeypatch.setattr(SqlQuestionBankService, "_create_in_session", flaky)
    first = _import(client, env.admin, body)
    assert [item["status"] for item in first["items"]] == [
        "created",
        "created",
        "failed",
    ]
    assert first["created"] == 2 and first["failed"] == 1

    monkeypatch.setattr(SqlQuestionBankService, "_create_in_session", original)
    second = _import(client, env.admin, body)
    assert [item["status"] for item in second["items"]] == [
        "duplicate",
        "duplicate",
        "created",
    ]
    assert second["created"] == 1 and second["duplicate"] == 2

    keys = _import_keys(client, scope="public")
    assert len(keys) == 3
    assert len(set(keys)) == 3


# --------------------------------------------- 个人/空间题按 created_by 隔离
def test_owner_scoped_import_keys_do_not_collide_across_users(
    client: TestClient, env: CandidateEnv
) -> None:
    personal = {
        "items": [
            {
                "scope": "personal",
                "question_type": "choice",
                "stem": "同一 key 的个人题",
                "idempotency_key": "owner-key",
            }
        ]
    }
    assert _import(client, env.user, personal)["created"] == 1
    assert _import(client, env.other, personal)["created"] == 1
    # 同一用户重复提交只创建一次。
    assert _import(client, env.user, personal)["duplicate"] == 1
    assert _count_import_rows(client, scope="personal") == 2

    space_a = {
        "items": [
            {
                "scope": "space",
                "stage_tag": env.stage,
                "question_type": "choice",
                "stem": "空间 A 题",
                "idempotency_key": "space-key",
            }
        ]
    }
    space_b = {
        "items": [
            {
                "scope": "space",
                "stage_tag": env.other_stage,
                "question_type": "choice",
                "stem": "空间 B 题",
                "idempotency_key": "space-key",
            }
        ]
    }
    assert _import(client, env.user, space_a)["created"] == 1
    assert _import(client, env.other, space_b)["created"] == 1
    assert _count_import_rows(client, scope="space") == 2

    # 公共题使用与个人题相同的 import_key 也不互相干扰。
    public = {"items": [_public_item("owner-key", env.stage, "同 key 公共题")]}
    assert _import(client, env.admin, public)["created"] == 1
    assert _count_import_rows(client, scope="public") == 1
    assert _import(client, env.user, personal)["duplicate"] == 1


# ------------------------------------- 候选包：首次导入 → 重复导入 → 撤回
def test_candidate_package_first_duplicate_and_withdraw(
    client: TestClient, env: CandidateEnv
) -> None:
    """演示隔离库里的完整生命周期，撤回后重导不会复活。"""

    body = {
        "idempotency_key": "withdraw-package",
        "items": [_public_item("withdraw-item-1", env.stage, "可撤回候选题")],
    }
    first = _import(client, env.admin, body)
    assert first["created"] == 1 and first["duplicate"] == 0, first
    question_id = first["items"][0]["question_id"]
    assert _fetch_question(client, question_id).status == "pending"

    second = _import(client, env.admin, body)
    assert second["created"] == 0 and second["duplicate"] == 1, second
    assert second["items"][0]["question_id"] == question_id

    withdrawn = client.delete(f"{BASE}/{question_id}", headers=env.admin)
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["status"] == "archived"
    assert _fetch_question(client, question_id).status == "archived"

    # 撤回后同包重导仍是 duplicate，不会悄悄复活成新的候选题。
    third = _import(client, env.admin, body)
    assert third["created"] == 0 and third["duplicate"] == 1, third
    assert third["items"][0]["question_id"] == question_id
    assert _count_import_rows(client, scope="public") == 1


# --------------------------------------------------- 批内 / 跨批重复键
def test_duplicate_key_within_and_across_batches_creates_once(
    client: TestClient, env: CandidateEnv
) -> None:
    body = {
        "idempotency_key": "dup-batch",
        "items": [
            {
                "question_type": "choice",
                "stem": "批内重复 A",
                "idempotency_key": "dup-key",
            },
            {
                "question_type": "choice",
                "stem": "批内重复 B",
                "idempotency_key": "dup-key",
            },
        ],
    }
    first = _import(client, env.user, body)
    assert [item["status"] for item in first["items"]] == [
        "created",
        "duplicate",
    ]
    assert first["created"] == 1 and first["duplicate"] == 1
    created_id = first["items"][0]["question_id"]
    assert first["items"][1]["question_id"] == created_id

    # 跨批重跑仍去重，且不新增行。
    second = _import(client, env.user, body)
    assert [item["status"] for item in second["items"]] == [
        "duplicate",
        "duplicate",
    ]
    assert second["created"] == 0 and second["duplicate"] == 2
    assert _count_import_rows(client) == 1


# --------------------------------------------- 去重查询只扫本批候选键
def test_existing_import_keys_only_queries_batch_candidates(
    client: TestClient, env: CandidateEnv
) -> None:
    batch_id = _import(
        client,
        env.admin,
        {"items": [_public_item("scan-key-a", env.stage, "扫描范围 A")]},
    )["items"][0]["question_id"]
    _import(
        client,
        env.admin,
        {"items": [_public_item("scan-key-b", env.stage, "扫描范围 B")]},
    )
    service = _service(client)

    async def _lookup(keys: set[str]):  # noqa: ANN202
        async with client.app.state.db.session() as session:
            return await service._existing_import_keys(  # noqa: SLF001
                session, env.admin_id, keys
            )

    owner_keys, public_keys = _run(_lookup({"scan-key-a"}))
    # 库里还有 scan-key-b，但查询只带回本批候选键 → 扫描范围有界。
    assert owner_keys == {}
    assert set(public_keys) == {"scan-key-a"}
    assert public_keys["scan-key-a"] == UUID(batch_id)
    # 候选键为空时直接跳过查库。
    assert _run(_lookup(set())) == ({}, {})

