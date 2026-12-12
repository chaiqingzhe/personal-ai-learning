"""S2 权限矩阵：授权判定以数据库为准，不信任令牌/开发头里的 ``role`` 字符串。

覆盖 ``evaluation`` / ``ingestion`` / ``knowledge`` / ``tutor`` 四个模块的
管理员/编辑者门禁：

* ``users.platform_role == "admin"`` 平台管理员：DB 为准，即使请求头 ``X-Role``
  是 ``member``（或伪造的 ``admin``）也按 DB 判定；
* space 成员：``owner`` / ``teacher`` 按 ``space_memberships.role`` 判定；
* ``student`` / 非成员：一律 403；
* 开发头伪造 ``X-Role: admin`` 但 DB 里是 student：403（证明 DB 权威）。

测试用 dev header 直接构造上下文（``settings.dev_auth_enabled=True``），因此
不依赖登录流程；用户/空间/成员行由 ORM 直接落库。
"""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest

from app.modules.identity.models import Space, SpaceMembership, User

KNOWLEDGE_BASE = "/api/v1/knowledge"
EVALUATION_BASE = "/api/v1/evaluation"
INGESTION_BASE = "/api/v1/ingestion"
TUTOR_BASE = "/api/v1/tutor"


def _headers(user_id: UUID, space_id: UUID, role: str) -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


async def _seed_cast(app) -> dict[str, dict[str, object]]:
    """一个 space + 六种身份（admin / owner / teacher / student / nonmember / forged）。"""

    admin_id, owner_id, teacher_id, student_id, nonmember_id, forged_id = (
        uuid4() for _ in range(6)
    )
    space_id = uuid4()
    async with app.state.db.session() as session:
        session.add_all(
            [
                User(
                    id=admin_id,
                    email="admin@authz.test",
                    password_hash="x",
                    is_active=True,
                    platform_role="admin",
                ),
                User(
                    id=owner_id,
                    email="owner@authz.test",
                    password_hash="x",
                    is_active=True,
                    platform_role="student",
                ),
                User(
                    id=teacher_id,
                    email="teacher@authz.test",
                    password_hash="x",
                    is_active=True,
                    platform_role="student",
                ),
                User(
                    id=student_id,
                    email="student@authz.test",
                    password_hash="x",
                    is_active=True,
                    platform_role="student",
                ),
                User(
                    id=nonmember_id,
                    email="outsider@authz.test",
                    password_hash="x",
                    is_active=True,
                    platform_role="student",
                ),
                User(
                    id=forged_id,
                    email="forged@authz.test",
                    password_hash="x",
                    is_active=True,
                    platform_role="student",
                ),
            ]
        )
        session.add(
            Space(
                id=space_id,
                name="authz-space",
                stage_tag="middle",
                kind="class",
                owner_user_id=owner_id,
            )
        )
        # admin 同时是 owner（平台管理员 + 空间管理），便于验证平台级放行。
        session.add_all(
            [
                SpaceMembership(
                    space_id=space_id, user_id=admin_id, role="owner", status="active"
                ),
                SpaceMembership(
                    space_id=space_id, user_id=owner_id, role="owner", status="active"
                ),
                SpaceMembership(
                    space_id=space_id, user_id=teacher_id, role="teacher", status="active"
                ),
                SpaceMembership(
                    space_id=space_id, user_id=student_id, role="student", status="active"
                ),
                # forged：DB 里是 student，请求头却自称 admin。
                SpaceMembership(
                    space_id=space_id, user_id=forged_id, role="student", status="active"
                ),
            ]
        )
    return {
        "space_id": space_id,
        "admin": {"id": admin_id, "role": "member"},
        "owner": {"id": owner_id, "role": "owner"},
        "teacher": {"id": teacher_id, "role": "teacher"},
        "student": {"id": student_id, "role": "student"},
        "nonmember": {"id": nonmember_id, "role": "student"},
        "forged": {"id": forged_id, "role": "admin"},
    }


def _probe(client, cast: dict[str, object], who: str) -> dict[str, int]:
    """以某个身份访问四个门禁端点，返回 ``{endpoint: status_code}``。"""

    actor = cast[who]
    assert isinstance(actor, dict)
    head = _headers(
        actor["id"],  # type: ignore[arg-type]
        cast["space_id"],  # type: ignore[arg-type]
        str(actor["role"]),
    )
    node_code = f"code-{uuid4().hex[:10]}"
    results: dict[str, int] = {}
    results["knowledge.create"] = client.post(
        f"{KNOWLEDGE_BASE}/nodes",
        json={
            "stage_tag": "middle",
            "subject": "math",
            "code": node_code,
            "name": "权限矩阵节点",
        },
        headers=head,
    ).status_code
    results["evaluation.run"] = client.post(
        f"{EVALUATION_BASE}/run", json={}, headers=head
    ).status_code
    results["ingestion.retrieval_metrics"] = client.get(
        f"{INGESTION_BASE}/retrieval/metrics", headers=head
    ).status_code
    results["tutor.llm_config"] = client.get(
        f"{TUTOR_BASE}/llm/config", headers=head
    ).status_code
    results["tutor.llm_calls"] = client.get(
        f"{TUTOR_BASE}/llm/calls", headers=head
    ).status_code
    return results


def test_permission_matrix_is_database_authoritative(client, app) -> None:
    """admin/owner/teacher/student/非成员/伪造头 × 5 个端点 的完整矩阵。"""

    cast = asyncio.run(_seed_cast(app))

    observed = {who: _probe(client, cast, who) for who in (
        "admin",
        "owner",
        "teacher",
        "student",
        "nonmember",
        "forged",
    )}

    allowed: dict[str, set[str]] = {
        "knowledge.create": {"admin", "owner", "teacher"},
        "evaluation.run": {"admin"},
        "ingestion.retrieval_metrics": {"admin"},
        "tutor.llm_config": {"admin", "owner"},
        "tutor.llm_calls": {"admin", "owner"},
    }

    for endpoint, permitted in allowed.items():
        for who, statuses in observed.items():
            status = statuses[endpoint]
            if who in permitted:
                assert status not in (401, 403), (endpoint, who, status)
            else:
                assert status == 403, (endpoint, who, status)

    # 伪造 ``X-Role: admin`` 且 DB 为 student：四个模块都 403，证明 DB 权威。
    forged = observed["forged"]
    assert forged["evaluation.run"] == 403
    assert forged["ingestion.retrieval_metrics"] == 403
    assert forged["knowledge.create"] == 403
    assert forged["tutor.llm_config"] == 403

    # 反方向：DB 平台管理员请求头自称 ``member`` 仍按 DB 放行。
    assert observed["admin"]["evaluation.run"] not in (401, 403)
    assert observed["admin"]["tutor.llm_config"] not in (401, 403)


async def _seed_lone_admin(app) -> tuple[UUID, UUID]:
    admin_id, space_id = uuid4(), uuid4()
    async with app.state.db.session() as session:
        session.add(
            User(
                id=admin_id,
                email="lone-admin@authz.test",
                password_hash="x",
                is_active=True,
                platform_role="admin",
            )
        )
        session.add(
            Space(
                id=space_id,
                name="lone",
                stage_tag="middle",
                kind="individual",
                owner_user_id=admin_id,
            )
        )
    return admin_id, space_id


def test_platform_admin_blocked_by_db_space_role_was_not_required(client, app) -> None:
    """平台管理员没有 space 成员行时，平台级只读能力仍按 DB 放行。"""

    admin_id, space_id = asyncio.run(_seed_lone_admin(app))

    head = _headers(admin_id, space_id, "member")
    response = client.get(f"{TUTOR_BASE}/llm/config", headers=head)
    assert response.status_code == 200, response.text
    response = client.get(f"{INGESTION_BASE}/retrieval/metrics", headers=head)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("actor", "expected_status"),
    (
        ("teacher", 403),
        ("student", 403),
        ("nonmember", 403),
    ),
)
def test_tutor_ai_admin_rejects_non_owner_roles(
    client, app, actor: str, expected_status: int
) -> None:
    """tutor AI 配置只放行平台 admin / space owner，teacher 也不行。"""

    cast = asyncio.run(_seed_cast(app))
    member = cast[actor]
    assert isinstance(member, dict)
    head = _headers(
        member["id"],  # type: ignore[arg-type]
        cast["space_id"],  # type: ignore[arg-type]
        str(member["role"]),
    )
    response = client.get(f"{TUTOR_BASE}/llm/config", headers=head)
    assert response.status_code == expected_status, response.text
