"""Shared pytest fixtures: isolated SQLite file + TestClient application."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.kernel.config.settings import Settings
from app.kernel.db.database import Database
from app.main import create_app


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    # ``_env_file=None`` 让测试完全忽略仓库里的 ``.env``：否则本地一旦填了真实
    # SMTP 授权码 / AI Key，测试夹具就会真的发信、真的联网（2026-12-12 退信事故
    # 与 tutor 模型目录联网都由此而来）。
    return Settings(
        _env_file=None,
        env="test",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        jwt_secret="test-only-secret-that-is-at-least-32-bytes",
        jwt_algorithm="HS256",
        dev_auth_enabled=True,
        cors_origins=[],
    )


@pytest.fixture
def app(settings: Settings):
    application = create_app(settings=settings)
    # Tests use create_all instead of Alembic. The fixture is synchronous, so
    # run the async engine setup in its own short-lived loop (NullPool keeps the
    # SQLite engine safe to reuse from TestClient's loop).
    asyncio.run(application.state.db.create_all())
    try:
        yield application
    finally:
        asyncio.run(application.state.db.dispose())


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest_asyncio.fixture
async def db(settings: Settings) -> Database:
    database = Database(settings.database_url)
    await database.create_all()
    try:
        yield database
    finally:
        await database.drop_all()
        await database.dispose()