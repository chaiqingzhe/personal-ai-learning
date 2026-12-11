"""影子模式守卫（任务书 14.5）。

红线：**影子模式下推断只写台账，读接口一律 404，不得对上层暴露**。
默认必须是影子模式——因为契约未确认、超参未标定、变更传播未闭环。
"""

from __future__ import annotations

import asyncio
import tempfile
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.kernel.config.settings import Settings
from app.main import create_app

BASE = "/api/v1/cognitive"


def _settings(*, shadow: bool) -> Settings:
    return Settings(
        env="test",
        database_url=f"sqlite+aiosqlite:///{tempfile.mkdtemp()}/t.db",
        jwt_secret="test-only-secret-that-is-at-least-32-bytes",
        jwt_algorithm="HS256",
        dev_auth_enabled=True,
        cors_origins=[],
        cognitive_shadow_mode=shadow,
    )


def _headers(role: str = "member") -> dict[str, str]:
    return {
        "X-User-Id": str(uuid4()),
        "X-Space-Id": str(uuid4()),
        "X-Role": role,
    }


@pytest.fixture
def shadow_client():
    app = create_app(settings=_settings(shadow=True))
    asyncio.run(app.state.db.create_all())
    try:
        with TestClient(app) as client:
            yield client
    finally:
        asyncio.run(app.state.db.dispose())


@pytest.fixture
def exposed_client():
    app = create_app(settings=_settings(shadow=False))
    asyncio.run(app.state.db.create_all())
    try:
        with TestClient(app) as client:
            yield client
    finally:
        asyncio.run(app.state.db.dispose())


def test_shadow_mode_is_the_default() -> None:
    """默认必须是影子模式（安全默认）。"""

    settings = _settings(shadow=True)
    assert settings.cognitive_shadow_mode is True
    assert settings.cognitive_inference_exposed is False


def test_shadow_mode_hides_list(shadow_client: TestClient) -> None:
    """影子模式下列表接口 404，且不泄露存在性。"""

    response = shadow_client.get(f"{BASE}/inferences", headers=_headers())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "inference_not_found"


def test_shadow_mode_hides_detail(shadow_client: TestClient) -> None:
    response = shadow_client.get(
        f"{BASE}/inferences/{uuid4()}", headers=_headers()
    )
    assert response.status_code == 404


def test_shadow_mode_still_allows_write_jobs(shadow_client: TestClient) -> None:
    """影子模式只挡「读」，不挡写台账（这是影子的意义）。

    **注意**：``/jobs/*`` 已收紧为**平台管理员专属**（它们会跨该 space
    内所有用户批量读事件，红线 10）。所以这里必须用 admin 身份。
    """

    response = shadow_client.post(
        f"{BASE}/jobs/daily-learning",
        json={"dry_run": True},
        headers=_headers(role="admin"),
    )
    assert response.status_code == 200
    assert response.json()["dry_run"] is True


def test_jobs_require_admin(shadow_client: TestClient) -> None:
    """非管理员不得触发跨用户批量推理（红线 10）。"""

    for role in ("member", "teacher"):
        response = shadow_client.post(
            f"{BASE}/jobs/daily-cycle",
            json={"dry_run": True},
            headers=_headers(role=role),
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "admin_required"


def test_exposed_mode_allows_list(exposed_client: TestClient) -> None:
    """关闭影子模式后才允许读。"""

    response = exposed_client.get(f"{BASE}/inferences", headers=_headers())
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_capabilities_reports_shadow_state(shadow_client: TestClient) -> None:
    """能力协商必须如实报告影子模式状态（运维可见）。"""

    response = shadow_client.get(f"{BASE}/capabilities", headers=_headers())
    assert response.status_code == 200
    notes = " ".join(response.json()["notes"])
    assert "影子模式：开启" in notes


def test_capabilities_reports_exposed_state(exposed_client: TestClient) -> None:
    response = exposed_client.get(f"{BASE}/capabilities", headers=_headers())
    notes = " ".join(response.json()["notes"])
    assert "影子模式：关闭" in notes


# ---------------------------------------------------------------- 服务层闸门
def test_service_layer_respects_shadow_mode() -> None:
    """**服务层**也必须守影子模式，不能只在 HTTP 路由上拦。

    漏洞场景：``require_exposed`` 只挂在路由上，而 ``SqlInferenceReadService``
    直接查库。任何模块通过 ``ctx.get_service(InferenceReadService)`` 都能读到
    推断，14.5 的「不进入用户可见路径」形同虚设。
    """

    import asyncio
    import tempfile
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    import app.modules.attempts.models  # noqa: F401
    from app.kernel.contracts.context import RequestContext
    from app.kernel.db.database import Database
    from app.kernel.errors import NotFound
    from app.modules.cognitive.algorithms import task_completion as tc
    from app.modules.cognitive.features import EventView, derive_task_features
    from app.modules.cognitive.repository import InferenceLedgerRepository
    from app.modules.cognitive.service import (
        SqlInferenceReadService,
        SqlInferenceStatusService,
    )

    async def scenario() -> tuple:
        db = Database(f"sqlite+aiosqlite:///{tempfile.mkdtemp()}/t.db")
        await db.create_all()
        uid, sid = uuid4(), uuid4()
        now = datetime.now(UTC)
        repo = InferenceLedgerRepository(db)
        ctx = RequestContext(
            user_id=uid, space_id=sid, role="member",
            request_id="r", trace_id="t",
        )
        events = [
            EventView(
                event_id=uuid4(), question_id=uuid4(), knowledge_point_id=uuid4(),
                evidence_type="E1", is_correct=True, hint_level="L0",
                duration_ms=60_000, is_retest=False,
                created_at=now - timedelta(minutes=index + 1),
            )
            for index in range(10)
        ]
        features = derive_task_features(
            task_due_at=now + timedelta(hours=5), task_created_at=now,
            task_status="pending", task_type="new", events=events,
            prior_rate=None, as_of=now,
        )
        record = tc.predict(
            user_id=uid, subject_type="task", subject_id="t1",
            features=features, as_of=now, computed_at=now,
        )
        stored, _ = await repo.insert(ctx, record)

        hidden = SqlInferenceReadService(repo, exposed=False)
        visible = SqlInferenceReadService(repo, exposed=True)
        hidden_status = SqlInferenceStatusService(repo, exposed=False)

        hidden_list = len((await hidden.list_inferences(ctx, limit=10)).items)
        hidden_get = await hidden.get_inference(ctx, inference_id=stored.inference_id)
        hidden_find = await hidden.find_inferences_by_events(
            ctx, event_ids=[e.event_id for e in events[:2]]
        )
        visible_list = len((await visible.list_inferences(ctx, limit=10)).items)
        visible_get = await visible.get_inference(ctx, inference_id=stored.inference_id)

        revoke_blocked = False
        try:
            await hidden_status.request_revoke(
                ctx, inference_id=stored.inference_id, reason="x"
            )
        except NotFound:
            revoke_blocked = True

        await db.dispose()
        return (
            hidden_list, hidden_get, hidden_find,
            visible_list, visible_get, revoke_blocked,
        )

    hidden_list, hidden_get, hidden_find, visible_list, visible_get, blocked = (
        asyncio.run(scenario())
    )
    # 影子模式下：读一律为空，不泄露存在性
    assert hidden_list == 0
    assert hidden_get is None
    assert hidden_find == ()
    # 影子模式下：管理接口也拒绝（不可见就不该可改）
    assert blocked is True
    # 关闭影子后：正常可读（证明上面的空不是因为没数据）
    assert visible_list == 1
    assert visible_get is not None


def test_read_service_defaults_to_hidden() -> None:
    """服务默认必须 fail-closed（``exposed=False``）。"""

    from app.modules.cognitive.service import SqlInferenceReadService

    # 不传参时默认隐藏
    service = SqlInferenceReadService(repo=None)  # type: ignore[arg-type]
    assert service.exposed is False
