"""``questions`` 模块测试。

覆盖三个层次：

* **纯逻辑**（不需要 FastAPI / identity）：质量分级派生、scope 数据库约束；
* **契约层**：``QuestionBankService.get_question`` / ``get_question_for_attempt``
  的可见性（跨 space、personal 仅 owner）；
* **HTTP 集成**：CRUD、版本快照、列表默认过滤、贡献审核、批量导入幂等、
  账号级错题集跨 space 保留。

身份来源约定：业务路由要求 ``X-Space-Id``；测试直接向 identity 表种子
User/Space/SpaceMembership，并让平台管理员 ``platform_role='admin'``——
``is_admin`` 以 identity 契约的 ``get_user`` 为准，``X-Role: admin`` 只是
开发头兜底，单靠它不能让用户变成管理员。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import CheckConstraint, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.kernel.errors import Forbidden, NotFound
from app.modules.questions.contracts import QuestionBankService
from app.modules.questions.models import Question, QuestionVersion
from app.modules.questions.quality import derive_quality_grade, lower_grade

BASE = "/api/v1/questions"

DEFAULT_CREATE: dict[str, Any] = {
    "question_type": "choice",
    "stem": "默认题干",
    "answer": {"value": "A"},
}


# --------------------------------------------------------------------- helpers
def _run(coro):  # noqa: ANN001 - small sync helper for async service calls
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID, role: str = "student") -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


def _create(
    client: TestClient,
    headers: dict[str, str],
    **overrides: Any,
) -> dict[str, Any]:
    payload = {**DEFAULT_CREATE, **overrides}
    response = client.post(f"{BASE}/", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _versions(app, question_id: str) -> list[tuple[int, dict[str, Any]]]:
    async def _do() -> list[tuple[int, dict[str, Any]]]:
        async with app.state.db.session() as session:
            rows = (
                (
                    await session.execute(
                        select(QuestionVersion)
                        .where(
                            QuestionVersion.question_id == UUID(question_id)
                        )
                        .order_by(QuestionVersion.version)
                    )
                )
                .scalars()
                .all()
            )
            return [(row.version, dict(row.snapshot)) for row in rows]

    return _run(_do())


# ------------------------------------------------------------------- fixtures
@dataclass(slots=True)
class QuestionEnv:
    """Seeded identities / spaces and convenient dev-header bundles."""

    user_id: UUID
    other_id: UUID
    admin_id: UUID
    space_id: UUID
    other_space_id: UUID
    stage: str
    other_stage: str
    user: dict[str, str]
    other: dict[str, str]
    other_in_space_a: dict[str, str]
    user_in_other_space: dict[str, str]
    admin: dict[str, str]


@pytest.fixture
def identity_ready() -> None:
    """集成用例需要 identity 模块；纯逻辑用例不依赖它。"""

    pytest.importorskip("app.modules.identity.contracts")


@pytest.fixture
def env(identity_ready: None, app) -> QuestionEnv:  # noqa: ANN001
    from datetime import UTC, datetime

    from app.modules.identity.models import Space, SpaceMembership, User

    profiles = app.state.config.get(None, "stage_profiles")
    stage_tags = list(profiles) or ["middle"]
    stage = stage_tags[0]
    other_stage = stage_tags[1] if len(stage_tags) > 1 else stage_tags[0]

    user_id, other_id, admin_id = uuid4(), uuid4(), uuid4()
    space_id, other_space_id = uuid4(), uuid4()
    joined = datetime.now(UTC)

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        email=f"{user_id}@questions.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=other_id,
                        email=f"{other_id}@questions.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=admin_id,
                        email=f"{admin_id}@questions.test",
                        password_hash="x",
                        is_active=True,
                        platform_role="admin",
                    ),
                    Space(
                        id=space_id,
                        name="空间 A",
                        stage_tag=stage,
                        kind="individual",
                        owner_user_id=user_id,
                        status="active",
                    ),
                    Space(
                        id=other_space_id,
                        name="空间 B",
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
                        space_id=other_space_id,
                        user_id=other_id,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                    # 同一账号同时属于两个 space：错题集跨 space 用例需要。
                    SpaceMembership(
                        space_id=other_space_id,
                        user_id=user_id,
                        role="student",
                        status="active",
                        joined_at=joined,
                    ),
                ]
            )

    _run(_seed())
    return QuestionEnv(
        user_id=user_id,
        other_id=other_id,
        admin_id=admin_id,
        space_id=space_id,
        other_space_id=other_space_id,
        stage=stage,
        other_stage=other_stage,
        user=_headers(user_id, space_id),
        other=_headers(other_id, other_space_id),
        other_in_space_a=_headers(other_id, space_id),
        user_in_other_space=_headers(user_id, other_space_id),
        admin=_headers(admin_id, space_id, role="admin"),
    )


# --------------------------------------------------------------- quality logic
@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {"user_confirmed": True},
        {"contributor_self_report": True},
        {"user_confirmed": True, "contributor_self_report": True},
        {"structure_ok": True},
    ],
)
def test_quality_self_report_alone_is_c(evidence: dict[str, Any]) -> None:
    assert derive_quality_grade(evidence) == "C"


@pytest.mark.parametrize(
    "evidence",
    [
        {"rule_validated": True},
        {"solver_verified": True},
        {"authority_ref": "人教版八年级上册 P42"},
    ],
)
def test_quality_independent_evidence_is_b(evidence: dict[str, Any]) -> None:
    assert derive_quality_grade(evidence) == "B"


@pytest.mark.parametrize(
    "marker", ["independent_evidence", "admin_verified"]
)
def test_quality_admin_independent_evidence_is_a(marker: str) -> None:
    assert (
        derive_quality_grade({"rule_validated": True, marker: True}) == "A"
    )


def test_quality_admin_flag_without_independent_proof_stays_c() -> None:
    # 管理员的"印象"不是独立证据，不能单独升级。
    assert derive_quality_grade({"independent_evidence": True}) == "C"
    assert (
        derive_quality_grade(
            {"user_confirmed": True, "independent_evidence": True}
        )
        == "C"
    )


@pytest.mark.parametrize("marker", ["unreviewed_ai", "ai_draft", "disputed"])
def test_quality_untrusted_content_caps_at_c_even_with_proof(
    marker: str,
) -> None:
    assert (
        derive_quality_grade(
            {marker: True, "rule_validated": True, "independent_evidence": True}
        )
        == "C"
    )


def test_quality_grade_cap_and_lower_grade() -> None:
    # 数据源批次上限 B：即使有 admin 独立证据也不得给 A。
    assert (
        derive_quality_grade(
            {
                "rule_validated": True,
                "independent_evidence": True,
                "grade_cap": "B",
            }
        )
        == "B"
    )
    assert lower_grade("A", "B") == "B"
    assert lower_grade("C", "B") == "C"
    assert lower_grade("B", "A") == "B"


# ---------------------------------------------------------- scope constraints
def test_scope_ownership_check_constraint_is_declared() -> None:
    checks = {
        str(constraint.name): str(constraint.sqltext).lower()
        for constraint in Question.__table__.constraints
        if isinstance(constraint, CheckConstraint) and constraint.name
    }
    key = next(
        (name for name in checks if name.endswith("scope_ownership")), None
    )
    assert key, f"缺少 scope_ownership 约束，现有约束：{sorted(checks)}"
    sql = checks[key]
    assert "scope <> 'public'" in sql and "space_id is null" in sql
    assert "scope <> 'space'" in sql and "space_id is not null" in sql
    assert "scope <> 'personal'" in sql and "owner_user_id is not null" in sql


def test_scope_constraints_reject_invalid_rows_on_sqlite(tmp_path) -> None:
    """SQLite 也要真正触发三条归属约束（不只是写在模型里）。"""

    script = tmp_path / "scope_constraints.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{script}")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    base = {
        "stage_tag": "middle",
        "question_type": "choice",
        "stem": "非法归属",
    }
    invalid = [
        {"scope": "public", "space_id": uuid4(), "owner_user_id": None},
        {"scope": "space", "space_id": None, "owner_user_id": None},
        {"scope": "personal", "space_id": None, "owner_user_id": None},
    ]
    valid = [
        {"scope": "public", "space_id": None, "owner_user_id": None},
        {"scope": "space", "space_id": uuid4(), "owner_user_id": None},
        {"scope": "personal", "space_id": None, "owner_user_id": uuid4()},
    ]

    async def _do() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Question.__table__.create)

        for payload in invalid:
            async with maker() as session:
                session.add(Question(**{**base, **payload}))
                with pytest.raises(IntegrityError) as excinfo:
                    await session.flush()
                assert "scope_ownership" in str(excinfo.value.orig)
                await session.rollback()

        async with maker() as session:
            for payload in valid:
                session.add(Question(**{**base, **payload}))
            await session.commit()

        async with maker() as session:
            total = await session.scalar(
                select(func.count()).select_from(Question)
            )
        assert total == len(valid)
        await engine.dispose()

    _run(_do())


# --------------------------------------------------------------------- CRUD
def test_personal_question_crud_roundtrip(client: TestClient, env) -> None:
    created = _create(client, env.user, stem="1 + 1 = ?", answer={"value": "2"})
    question_id = created["question_id"]
    assert created["scope"] == "personal"
    assert created["owner_user_id"] == str(env.user_id)
    assert created["space_id"] is None
    assert created["stage_tag"] == env.stage
    assert created["version"] == 1
    assert created["quality_grade"] == "C"

    fetched = client.get(f"{BASE}/{question_id}", headers=env.user)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["stem"] == "1 + 1 = ?"

    patched = client.patch(
        f"{BASE}/{question_id}",
        headers=env.user,
        json={"stem": "1 + 2 = ?", "answer": {"value": "3"}},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["stem"] == "1 + 2 = ?"
    assert patched.json()["answer"] == {"value": "3"}
    assert patched.json()["version"] == 2

    listed = client.get(f"{BASE}/", headers=env.user)
    assert listed.status_code == 200, listed.text
    assert question_id in {item["question_id"] for item in listed.json()["items"]}

    deleted = client.delete(f"{BASE}/{question_id}", headers=env.user)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["status"] == "archived"

    assert (
        client.get(f"{BASE}/{question_id}", headers=env.user).status_code == 404
    )
    assert question_id not in {
        item["question_id"]
        for item in client.get(f"{BASE}/", headers=env.user).json()["items"]
    }


def test_patch_bumps_version_and_writes_snapshot(
    client: TestClient, app, env
) -> None:
    created = _create(client, env.user, stem="原题干")
    question_id = created["question_id"]

    patched = client.patch(
        f"{BASE}/{question_id}",
        headers=env.user,
        json={"stem": "新题干", "change_note": "修正题干"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2

    rows = _versions(app, question_id)
    assert [version for version, _snapshot in rows] == [1, 2]
    first, second = rows[0][1], rows[1][1]
    assert first["version"] == 1 and first["stem"] == "原题干"
    assert second["version"] == 2 and second["stem"] == "新题干"

    # 空 PATCH 不应产生版本（服务在写版本前就拒绝）。
    empty = client.patch(f"{BASE}/{question_id}", headers=env.user, json={})
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "empty_patch"
    assert [version for version, _ in _versions(app, question_id)] == [1, 2]


def test_patch_can_clear_nullable_fields(client: TestClient, env) -> None:
    """options/difficulty/source_ref 显式 null 表示清空；其他列 null 视为未提供。"""

    created = _create(
        client,
        env.user,
        stem="可清空字段",
        options=[{"label": "A"}, {"label": "B"}],
        difficulty=0.4,
        source_ref={"authority_ref": "教材 P1"},
    )
    question_id = created["question_id"]
    assert created["options"] == [{"label": "A"}, {"label": "B"}]
    assert created["difficulty"] == 0.4

    cleared = client.patch(
        f"{BASE}/{question_id}",
        headers=env.user,
        json={
            "options": None,
            "difficulty": None,
            "source_ref": None,
            "change_note": "清空可选字段",
        },
    )
    assert cleared.status_code == 200, cleared.text
    body = cleared.json()
    assert body["options"] is None
    assert body["difficulty"] is None
    assert body["source_ref"] is None
    assert body["version"] == 2

    # 非可空列传 null 不等于清空：没有实际变更 → empty_patch。
    ignored = client.patch(
        f"{BASE}/{question_id}", headers=env.user, json={"stem": None}
    )
    assert ignored.status_code == 422
    assert ignored.json()["error"]["code"] == "empty_patch"


def test_patch_requires_author_or_admin(client: TestClient, env) -> None:
    created = _create(client, env.user, stem="只有作者能改")
    question_id = created["question_id"]
    # env.other 是本 space 的成员，但不是作者；个人题仅 owner 可写。
    denied = client.patch(
        f"{BASE}/{question_id}",
        headers=env.other,
        json={"stem": "越权修改"},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "not_question_author"
    # 平台管理员可以维护。
    allowed = client.patch(
        f"{BASE}/{question_id}",
        headers=env.admin,
        json={"stem": "管理员修正"},
    )
    assert allowed.status_code == 200, allowed.text


def test_public_question_create_requires_admin(
    client: TestClient, env
) -> None:
    denied = client.post(
        f"{BASE}/",
        headers=env.user,
        json={**DEFAULT_CREATE, "scope": "public"},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "admin_required"

    created = _create(
        client, env.admin, scope="public", stage_tag=env.stage, stem="公共题"
    )
    assert created["status"] == "published"
    assert created["scope"] == "public"
    assert created["space_id"] is None
    assert created["owner_user_id"] is None


# -------------------------------------------------------------- visibility
def test_cross_space_question_denied(client: TestClient, env) -> None:
    created = _create(
        client, env.user, scope="space", stage_tag=env.stage, stem="A 空间题"
    )
    question_id = created["question_id"]
    assert created["space_id"] == str(env.space_id)

    denied = client.get(f"{BASE}/{question_id}", headers=env.other)
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "question_out_of_scope"

    # 列表也绝不跨 space。
    listed = client.get(f"{BASE}/", headers=env.other)
    assert listed.status_code == 200
    assert question_id not in {
        item["question_id"] for item in listed.json()["items"]
    }


def test_attempt_contract_is_stricter_than_read(
    client: TestClient, env
) -> None:
    created = _create(
        client, env.user, scope="space", stage_tag=env.stage, stem="作答越界题"
    )
    question_id = UUID(created["question_id"])
    service = env_app_service(client)
    ctx = _context(env.other_id, env.other_space_id)

    with pytest.raises(Forbidden) as excinfo:
        _run(service.get_question_for_attempt(ctx, question_id))
    assert excinfo.value.code == "question_out_of_scope"

    with pytest.raises(Forbidden) as excinfo:
        _run(service.get_question(ctx, question_id))
    assert excinfo.value.code == "question_out_of_scope"

    # public 题必须命中当前 space 的 stage：作答契约拒绝，普通读取 404。
    other_stage_public = _create(
        client,
        env.admin,
        scope="public",
        stage_tag=env.other_stage,
        stem="其他学段公共题",
    )
    public_id = UUID(other_stage_public["question_id"])
    in_scope = _context(env.user_id, env.space_id)
    with pytest.raises(Forbidden) as excinfo:
        _run(service.get_question_for_attempt(in_scope, public_id))
    assert excinfo.value.code == "question_out_of_scope"
    with pytest.raises(NotFound):
        _run(service.get_question(in_scope, public_id))


def test_personal_question_only_visible_to_owner(
    client: TestClient, env
) -> None:
    created = _create(client, env.user, stem="我的私有题")
    question_id = created["question_id"]

    # 同一 space 的其他成员也看不到 personal 题。
    assert (
        client.get(f"{BASE}/{question_id}", headers=env.other).status_code
        == 404
    )
    # 跨 space 同样不可见。
    cross = _headers(env.other_id, env.other_space_id)
    assert client.get(f"{BASE}/{question_id}", headers=cross).status_code == 404
    # owner 自己可见。
    assert client.get(f"{BASE}/{question_id}", headers=env.user).status_code == 200

    service = env_app_service(client)
    with pytest.raises(NotFound):
        _run(
            service.get_question(
                _context(env.other_id, env.other_space_id), UUID(question_id)
            )
        )


def test_list_default_scope_filter(client: TestClient, env) -> None:
    personal_mine = _create(client, env.user, stem="我的个人题")["question_id"]
    personal_other = _create(client, env.other, stem="别人的个人题")[
        "question_id"
    ]
    space_a = _create(
        client, env.user, scope="space", stage_tag=env.stage, stem="空间 A 题"
    )["question_id"]
    space_b = _create(
        client,
        env.other,
        scope="space",
        stage_tag=env.other_stage,
        stem="空间 B 题",
    )["question_id"]
    public_current = _create(
        client, env.admin, scope="public", stage_tag=env.stage, stem="当前学段公共题"
    )["question_id"]
    public_other_stage = _create(
        client,
        env.admin,
        scope="public",
        stage_tag=env.other_stage,
        stem="其他学段公共题",
    )["question_id"]

    listed = client.get(f"{BASE}/", headers=env.user)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    visible_ids = {item["question_id"] for item in body["items"]}
    assert visible_ids == {personal_mine, space_a, public_current}
    assert body["total"] == 3
    assert personal_other not in visible_ids
    assert space_b not in visible_ids
    assert public_other_stage not in visible_ids

    # 直接按 id 取其他学段公共题也不可见（public 必须 stage 匹配当前 space）。
    assert (
        client.get(
            f"{BASE}/{public_other_stage}", headers=env.user
        ).status_code
        == 404
    )


# --------------------------------------------------------------- pagination
def test_list_paginates_past_scan_cap_and_counts_in_sql(
    client: TestClient, app, env
) -> None:
    """1200 题：total 精确、offset>=1000 仍有数据、过滤后计数正确。

    旧实现 ``_SCAN_CAP=1000`` 只取前 1000 行再在内存里切页，导致 total 封顶
    1000、offset>=1000 恒为空页。
    """

    from datetime import UTC, datetime, timedelta

    total_rows = 1200
    page_size = 200
    shared_kp = uuid4()
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ids: list[UUID] = []

    async def _seed() -> None:
        async with app.state.db.session() as session:
            rows: list[Question] = []
            for index in range(total_rows):
                question_id = uuid4()
                ids.append(question_id)
                created = base + timedelta(seconds=index)
                rows.append(
                    Question(
                        id=question_id,
                        scope="personal",
                        space_id=None,
                        owner_user_id=env.user_id,
                        stage_tag=env.stage,
                        subject="math" if index < 900 else "physics",
                        question_type="choice",
                        stem=f"批量题 {index:04d}",
                        answer={"value": "A"},
                        solution_steps=[],
                        error_taxonomy=[],
                        knowledge_point_ids=(
                            [str(shared_kp)] if index < 5 else []
                        ),
                        quality_grade="C",
                        status="draft",
                        version=1,
                        source="manual",
                        created_by=env.user_id,
                        created_at=created,
                        updated_at=created,
                    )
                )
            session.add_all(rows)
            await session.flush()

    _run(_seed())

    # 第 1001~1200 条（created_at desc → 批次内 index 1199..0；offset=1000 的首页
    # 对应 index 199）。旧实现这里返回 0 条。
    first_page = client.get(
        f"{BASE}/", headers=env.user, params={"limit": page_size, "offset": 1000}
    )
    assert first_page.status_code == 200, first_page.text
    body = first_page.json()
    assert body["total"] == total_rows
    assert body["offset"] == 1000
    assert len(body["items"]) == page_size
    assert [item["stem"] for item in body["items"]] == [
        f"批量题 {index:04d}" for index in range(199, -1, -1)
    ]
    # 第 1001 条本身仍可按 id 访问。
    thousandth = client.get(f"{BASE}/{ids[199]}", headers=env.user)
    assert thousandth.status_code == 200, thousandth.text
    assert thousandth.json()["stem"] == "批量题 0199"

    # SQL 过滤后 total / 分页都正确（physics = index 900..1199）。
    filtered = client.get(
        f"{BASE}/",
        headers=env.user,
        params={"subject": "physics", "limit": page_size, "offset": 200},
    )
    assert filtered.status_code == 200, filtered.text
    filtered_body = filtered.json()
    assert filtered_body["total"] == 300
    assert [item["stem"] for item in filtered_body["items"]] == [
        f"批量题 {index:04d}" for index in range(999, 899, -1)
    ]

    # 知识点过滤仍是精确匹配，并保持分页语义。
    by_kp = client.get(
        f"{BASE}/",
        headers=env.user,
        params={
            "knowledge_point_id": str(shared_kp),
            "limit": 2,
            "offset": 3,
        },
    )
    assert by_kp.status_code == 200, by_kp.text
    by_kp_body = by_kp.json()
    assert by_kp_body["total"] == 5
    assert [item["stem"] for item in by_kp_body["items"]] == [
        "批量题 0001",
        "批量题 0000",
    ]

    # 可见性过滤仍然生效：其他账号看不到这批个人题。
    hidden = client.get(f"{BASE}/", headers=env.other)
    assert hidden.status_code == 200
    assert hidden.json()["total"] == 0
    assert hidden.json()["items"] == []


# ------------------------------------------------------------ contributions
def _submit(client: TestClient, headers: dict[str, str], question_id: str):
    response = client.post(
        f"{BASE}/{question_id}/submit", headers=headers, json={"submit_note": "请审核"}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _admin_contributions(client: TestClient, headers: dict[str, str]):
    response = client.get(f"{BASE}/contributions", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _public_copies(app, parent_id: str) -> list[Question]:
    async def _do() -> list[Question]:
        async with app.state.db.session() as session:
            return list(
                (
                    await session.execute(
                        select(Question).where(
                            Question.parent_question_id == UUID(parent_id),
                            Question.scope == "public",
                        )
                    )
                )
                .scalars()
                .all()
            )

    return _run(_do())


def test_contribution_approve_copies_to_independent_public_question(
    client: TestClient, app, env
) -> None:
    source = _create(client, env.user, stem="贡献来源个人题")
    source_id = source["question_id"]
    contribution = _submit(client, env.user, source_id)
    assert contribution["status"] == "pending"
    contribution_id = contribution["contribution_id"]

    queue = _admin_contributions(client, env.admin)
    assert contribution_id in {row["contribution_id"] for row in queue}
    review_queue = client.get(f"{BASE}/admin/review-queue", headers=env.admin)
    assert review_queue.status_code == 200
    assert contribution_id in {
        row["contribution_id"] for row in review_queue.json()["items"]
    }

    reviewed = client.post(
        f"{BASE}/contributions/{contribution_id}/review",
        headers=env.admin,
        json={
            "action": "approve",
            "reason": "独立校验通过",
            "independent_evidence": True,
            "quality_evidence": {"rule_validated": True},
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    body = reviewed.json()
    assert body["contribution"]["status"] == "approved"
    assert body["idempotent"] is False
    public = body["question"]
    assert public is not None
    assert public["scope"] == "public"
    assert public["status"] == "published"
    assert public["space_id"] is None
    assert public["owner_user_id"] is None
    assert public["parent_question_id"] == source_id
    assert public["question_id"] != source_id
    assert public["quality_grade"] == "A"
    assert public["source"] == "contribution"
    assert public["stage_tag"] == env.stage

    # 个人原题保留，且仍是 personal。
    kept = client.get(f"{BASE}/{source_id}", headers=env.user)
    assert kept.status_code == 200, kept.text
    assert kept.json()["scope"] == "personal"
    assert kept.json()["owner_user_id"] == str(env.user_id)

    # 公共题按学段对所有 space 成员可见；个人原题仍只对 owner 可见。
    public_id = public["question_id"]
    assert (
        client.get(
            f"{BASE}/{public_id}", headers=env.other_in_space_a
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"{BASE}/{source_id}", headers=env.other_in_space_a
        ).status_code
        == 404
    )
    assert len(_public_copies(app, source_id)) == 1


def test_review_requires_platform_admin(client: TestClient, env) -> None:
    source = _create(client, env.user, stem="非管理员不能审核")
    contribution = _submit(client, env.user, source["question_id"])
    contribution_id = contribution["contribution_id"]

    # 只带 X-Role: admin 的开发头不够：platform_role 由 identity 的 DB 决定。
    fake_admin = _headers(env.user_id, env.space_id, role="admin")
    denied = client.post(
        f"{BASE}/contributions/{contribution_id}/review",
        headers=fake_admin,
        json={"action": "approve"},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "admin_required"

    assert (
        client.get(f"{BASE}/contributions", headers=fake_admin).status_code
        == 403
    )
    assert (
        client.get(f"{BASE}/admin/review-queue", headers=fake_admin).status_code
        == 403
    )


def test_repeat_approve_is_idempotent(client: TestClient, app, env) -> None:
    source = _create(client, env.user, stem="重复审核幂等")
    source_id = source["question_id"]
    contribution_id = _submit(client, env.user, source_id)["contribution_id"]
    payload = {
        "action": "approve",
        "independent_evidence": True,
        "quality_evidence": {"rule_validated": True},
    }
    first = client.post(
        f"{BASE}/contributions/{contribution_id}/review",
        headers=env.admin,
        json=payload,
    )
    assert first.status_code == 200, first.text
    second = client.post(
        f"{BASE}/contributions/{contribution_id}/review",
        headers=env.admin,
        json=payload,
    )
    assert second.status_code == 200, second.text
    assert second.json()["idempotent"] is True
    assert second.json()["question"]["question_id"] == first.json()["question"][
        "question_id"
    ]
    assert second.json()["contribution"]["status"] == "approved"

    # 不能因为重复审核复制出第二道公共题。
    assert len(_public_copies(app, source_id)) == 1


def test_contribution_requires_owned_personal_question(
    client: TestClient, env
) -> None:
    space_question = _create(
        client, env.user, scope="space", stage_tag=env.stage, stem="空间题不能贡献"
    )
    denied = client.post(
        f"{BASE}/{space_question['question_id']}/submit",
        headers=env.user,
        json={},
    )
    assert denied.status_code == 403
    assert (
        denied.json()["error"]["code"]
        == "contribution_requires_owned_personal_question"
    )


# -------------------------------------------------------------------- import
def test_import_idempotency(client: TestClient, app, env) -> None:
    body = {
        "idempotency_key": "batch-q1",
        "items": [
            {
                "question_type": "choice",
                "stem": "导入题 1",
                "idempotency_key": "q1-item-1",
            },
            {
                "question_type": "choice",
                "stem": "导入题 2",
                "idempotency_key": "q1-item-2",
            },
        ],
    }
    first = client.post(f"{BASE}/import", headers=env.user, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["created"] == 2
    assert first.json()["duplicate"] == 0
    created_ids = [item["question_id"] for item in first.json()["items"]]
    assert all(created_ids)

    second = client.post(f"{BASE}/import", headers=env.user, json=body)
    assert second.status_code == 200, second.text
    assert second.json()["created"] == 0
    assert second.json()["duplicate"] == 2
    assert {
        (item["status"], item["question_id"])
        for item in second.json()["items"]
    } == {("duplicate", question_id) for question_id in created_ids}

    async def _count() -> int:
        async with app.state.db.session() as session:
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(Question)
                    .where(
                        Question.created_by == env.user_id,
                        Question.source == "import",
                    )
                )
                or 0
            )

    assert _run(_count()) == 2

    # 一行坏数据不会中断整批。
    partial = client.post(
        f"{BASE}/import",
        headers=env.user,
        json={
            "items": [
                {"question_type": "choice", "stem": ""},
                {"question_type": "choice", "stem": "坏行之后的合法题"},
            ]
        },
    )
    assert partial.status_code == 200, partial.text
    item_rows = partial.json()["items"]
    assert [item["status"] for item in item_rows] == ["failed", "created"]


# ------------------------------------------------------------- personal set
def test_set_items_are_account_level_across_space_switch(
    client: TestClient, env
) -> None:
    source = _create(client, env.user, stem="跨 space 仍在我的错题集")
    question_id = source["question_id"]

    added = client.post(
        f"{BASE}/my/set",
        headers=env.user,
        json={"question_id": question_id, "kind": "wrong", "note": "粗心"},
    )
    assert added.status_code == 201, added.text
    item_id = added.json()["item_id"]

    # 同一账号切到另一个 space：条目仍在，题目（personal）仍可见。
    switched = client.get(f"{BASE}/my/set", headers=env.user_in_other_space)
    assert switched.status_code == 200, switched.text
    assert switched.json()["total"] == 1
    assert switched.json()["items"][0]["item_id"] == item_id
    assert (
        client.get(
            f"{BASE}/{question_id}", headers=env.user_in_other_space
        ).status_code
        == 200
    )

    # 删除只删账号级记录，不影响题目本身。
    deleted = client.delete(
        f"{BASE}/my/set/{item_id}", headers=env.user_in_other_space
    )
    assert deleted.status_code == 200, deleted.text
    assert (
        client.get(f"{BASE}/my/set", headers=env.user).json()["total"] == 0
    )
    assert (
        client.get(f"{BASE}/{question_id}", headers=env.user).status_code == 200
    )


# ------------------------------------------------------------------ quality
def test_only_admin_can_pin_grade_a_when_creating(
    client: TestClient, env
) -> None:
    evidence = {"rule_validated": True, "independent_evidence": True}
    by_user = _create(
        client,
        env.user,
        scope="space",
        stage_tag=env.stage,
        stem="用户自评不能拿 A",
        quality_evidence=evidence,
    )
    assert by_user["quality_grade"] == "B"

    by_admin = _create(
        client,
        env.admin,
        scope="space",
        stage_tag=env.stage,
        stem="管理员确认独立证据",
        quality_evidence=evidence,
    )
    assert by_admin["quality_grade"] == "A"


# --------------------------------------------------------------------- utils
def env_app_service(client: TestClient) -> QuestionBankService:
    """Resolve the registered singleton from the running app."""

    app = client.app
    return app.state.ctx.with_module("questions").get_service(QuestionBankService)


def _context(user_id: UUID, space_id: UUID):
    from app.kernel.contracts.context import RequestContext

    return RequestContext(
        user_id=user_id,
        space_id=space_id,
        role="student",
        request_id="test-request",
        trace_id="test-trace",
    )


# ------------------------------------------------------- 标签规范（2026-12-12）
def test_create_question_persists_normalized_tags(
    client: TestClient, env: QuestionEnv
) -> None:
    """入库即打标签：年级/学期/版本/章节/学科大类/能力层级都能回读。"""

    created = _create(
        client,
        env.user,
        stage_tag=env.stage,
        subject="math",
        stem="下列不等式组正确的是（ ）",
        source_ref={
            "grade": "七年级上册",
            "semester": "上册",
            "edition": "人教版",
            "domain": "数与代数",
            "chapter": "不等式与不等式组",
            "unit": "不等式与不等式组",
            "bloom": "应用",
        },
    )
    assert created["grade"] == "七年级"
    assert created["semester"] == "上册"
    assert created["edition"] == "人教版"
    assert created["domain"] == "数与代数"
    assert created["chapter"] == "不等式与不等式组"
    assert created["unit"] == "不等式与不等式组"
    assert created["subject_family"] == "math"
    assert created["ability_level"] == "应用"

    # 详情与列表两个读路径都要带上标签（配卷会直接读列表）。
    detail = client.get(f"{BASE}/{created['question_id']}", headers=env.user)
    assert detail.status_code == 200, detail.text
    assert detail.json()["ability_level"] == "应用"
    assert detail.json()["subject_family"] == "math"

    listed = client.get(
        f"{BASE}/",
        headers=env.user,
        params={"grade": "七年级", "ability_level": "应用", "subject_family": "math"},
    )
    assert listed.status_code == 200, listed.text
    payload = listed.json()
    assert payload["total"] >= 1
    assert any(
        item["question_id"] == created["question_id"] for item in payload["items"]
    )


def test_patch_question_recomputes_ability_tag(
    client: TestClient, env: QuestionEnv
) -> None:
    """改了题干，派生的能力层级要跟着重算，不能停在旧值。"""

    created = _create(
        client,
        env.user,
        stage_tag=env.stage,
        subject="math",
        stem="以下哪项正确（ ）",
        source_ref={"grade": "八年级"},
    )
    assert created["ability_level"] == "理解"

    patched = client.patch(
        f"{BASE}/{created['question_id']}",
        headers=env.user,
        json={"stem": "请计算该物体的密度，并写出计算过程"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["ability_level"] == "应用"
    assert patched.json()["grade"] == "八年级"