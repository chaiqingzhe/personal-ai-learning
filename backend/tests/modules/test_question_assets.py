"""``question_assets``（题目 ↔ 图片资源绑定）表与 HTTP 接口测试。

覆盖：

* 迁移 018 在临时 SQLite 上可升级/降级/再升级，表结构与索引符合契约；
* ORM 绑定行可写入、可按 ``question_id`` 查到；
* ``GET /api/v1/questions/{question_id}/assets`` 的返回结构与页序；
* ``GET /api/v1/questions/assets/{asset_id}/file`` 正常返回文件、缺失 404；
* ``missing``（需配图）行 ``url`` 为 null 且文件接口 404。

测试不依赖真实 ``backend/data/question_assets``：用 ``APP_QUESTION_ASSET_DIR``
把图片根目录指到 ``tmp_path``，避免污染仓库数据。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.modules.questions.assets import (
    ASSET_ROOT_ENV,
    asset_file_path,
    asset_storage_relpath,
    figure_references,
)
from app.modules.questions.models import Question, QuestionAsset

BACKEND_ROOT = Path(__file__).resolve().parents[2]
BASE = "/api/v1/questions"
PARENT_REVISION = "017_merge_ab_heads"

# 1x1 透明 PNG（最小合法文件）。
PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000000020001e221bc330000000049454e44ae426082"
)

CONTRACT_COLUMNS = {
    "id",
    "question_id",
    "asset_kind",
    "status",
    "role",
    "storage_relpath",
    "sha256",
    "mime",
    "width",
    "height",
    "page_index",
    "bbox",
    "confidence",
    "source_ref",
    "created_at",
    "updated_at",
}
CONTRACT_INDEXES = {
    "ix_question_assets_question",
    "ix_question_assets_sha256",
    "ix_question_assets_status",
}


# --------------------------------------------------------------------- helpers
def _run(coro):  # noqa: ANN001 - 同步测试里的 async helper
    return asyncio.run(coro)


def _headers(user_id: UUID | None = None, space_id: UUID | None = None) -> dict[str, str]:
    return {
        "X-User-Id": str(user_id or uuid4()),
        "X-Space-Id": str(space_id or uuid4()),
        "X-Role": "student",
    }


def _make_question(app, *, status: str = "published") -> UUID:  # noqa: ANN001
    async def _do() -> UUID:
        async with app.state.db.session() as session:
            row = Question(
                scope="public",
                stage_tag="middle",
                subject="computer_science",
                question_type="choice",
                stem="下列二叉树的中序遍历结果是？",
                answer={"value": "A"},
                status=status,
                source="import",
            )
            session.add(row)
            await session.flush()
            return row.id

    return _run(_do())


def _make_asset(app, question_id: UUID, **overrides) -> UUID:  # noqa: ANN001
    payload = {
        "question_id": question_id,
        "asset_kind": "image",
        "status": "bound",
        "role": "page_image",
        "storage_relpath": None,
        "sha256": uuid4().hex * 2,
        "mime": "image/png",
        "width": 10,
        "height": 20,
        "page_index": 3,
        "bbox": [0.0, 0.0, 10.0, 20.0],
        "confidence": 0.9,
        "source_ref": {"qbank_asset_id": uuid4().hex},
    }
    payload.update(overrides)

    async def _do() -> UUID:
        async with app.state.db.session() as session:
            row = QuestionAsset(**payload)
            session.add(row)
            await session.flush()
            return row.id

    return _run(_do())


def _write_asset_file(root: Path, relpath: str) -> Path:
    path = root / Path(relpath)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PNG_BYTES)
    return path


@pytest.fixture
def asset_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "question_assets"
    root.mkdir()
    monkeypatch.setenv(ASSET_ROOT_ENV, str(root))
    return root


# ------------------------------------------------------------------ migration
def _run_alembic(database_url: str, *args: str) -> None:
    env = {**os.environ, "APP_DATABASE_URL": database_url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _table_exists(path: Path, table: str) -> bool:
    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
    return row is not None


def _columns(path: Path, table: str) -> dict[str, sqlite3.Row]:
    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {row["name"]: row for row in rows}


def _versions(path: Path) -> set[str]:
    with sqlite3.connect(path) as connection:
        return {row[0] for row in connection.execute("SELECT version_num FROM alembic_version")}


def _script_heads() -> set[str]:
    """当前迁移链的 head 集合（不写死版本号，迁移新增后本测试无需改）。"""

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    return set(ScriptDirectory.from_config(Config(str(BACKEND_ROOT / "alembic.ini"))).get_heads())


def test_migration_creates_and_drops_question_assets(tmp_path: Path) -> None:
    db_path = tmp_path / "migration.db"
    database_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    _run_alembic(database_url, "upgrade", "head")
    assert _versions(db_path) == _script_heads()
    assert _table_exists(db_path, "question_assets")

    columns = _columns(db_path, "question_assets")
    assert set(columns) == CONTRACT_COLUMNS
    assert columns["question_id"]["type"].upper() == "CHAR(32)"
    assert columns["question_id"]["notnull"] == 1
    assert columns["asset_kind"]["notnull"] == 1
    assert columns["status"]["notnull"] == 1
    for nullable in (
        "role",
        "storage_relpath",
        "sha256",
        "mime",
        "width",
        "height",
        "page_index",
        "bbox",
        "confidence",
        "source_ref",
    ):
        assert columns[nullable]["notnull"] == 0, nullable

    with sqlite3.connect(db_path) as connection:
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = 'question_assets'"
            )
        }
        foreign_keys = connection.execute(
            "PRAGMA foreign_key_list(question_assets)"
        ).fetchall()
    assert CONTRACT_INDEXES <= indexes
    assert any(
        row[2] == "questions" and row[3] == "question_id" for row in foreign_keys
    )
    assert any(
        row[2] == "questions" and (row[6] or "").upper() == "CASCADE"
        for row in foreign_keys
    )

    _run_alembic(database_url, "downgrade", PARENT_REVISION)
    assert "018_question_assets" not in _versions(db_path)
    assert not _table_exists(db_path, "question_assets")

    _run_alembic(database_url, "upgrade", "head")
    assert _versions(db_path) == _script_heads()
    assert _table_exists(db_path, "question_assets")


def test_orm_model_declares_contract_columns_and_indexes() -> None:
    table = QuestionAsset.__table__
    assert CONTRACT_COLUMNS == set(table.c.keys())
    assert {index.name for index in table.indexes} >= CONTRACT_INDEXES
    assert table.c.question_id.foreign_keys


# ------------------------------------------------------------------ DB 绑定行
def test_bound_row_is_queryable_by_question_id(app, asset_root: Path) -> None:  # noqa: ANN001
    question_id = _make_question(app)
    sha = "ab" * 32
    relpath = asset_storage_relpath(sha, ".png")
    _write_asset_file(asset_root, relpath)
    asset_id = _make_asset(
        app,
        question_id,
        sha256=sha,
        storage_relpath=relpath,
        page_index=1,
    )

    async def _fetch() -> QuestionAsset | None:
        async with app.state.db.session() as session:
            return await session.get(QuestionAsset, asset_id)

    row = _run(_fetch())
    assert row is not None
    assert row.question_id == question_id
    assert row.asset_kind == "image"
    assert row.status == "bound"
    assert row.role == "page_image"
    assert row.storage_relpath == relpath
    assert row.bbox == [0.0, 0.0, 10.0, 20.0]
    assert row.source_ref is not None


def test_asset_file_path_rejects_traversal(asset_root: Path) -> None:
    assert asset_file_path("../etc/passwd") is None
    assert asset_file_path("/abs/path.png") is None
    assert asset_file_path(None) is None
    inside = asset_file_path("ab/abcdef123456.png")
    assert inside is not None and inside.is_relative_to(asset_root)


# ------------------------------------------------------------------- HTTP API
def test_list_question_assets_returns_items_in_page_order(
    app, client: TestClient, asset_root: Path
) -> None:  # noqa: ANN001
    question_id = _make_question(app)
    sha_one = "11" * 32
    rel_one = asset_storage_relpath(sha_one, ".png")
    _write_asset_file(asset_root, rel_one)
    bound_id = _make_asset(
        app,
        question_id,
        sha256=sha_one,
        storage_relpath=rel_one,
        page_index=2,
        width=111,
        height=222,
    )
    missing_id = _make_asset(
        app,
        question_id,
        status="missing",
        role="needs_asset",
        storage_relpath=None,
        sha256=None,
        mime=None,
        width=None,
        height=None,
        page_index=None,
        bbox=None,
        confidence=None,
        source_ref={"reason": "source_marked_needs_asset"},
    )
    sha_two = "22" * 32
    rel_two = asset_storage_relpath(sha_two, ".png")
    _write_asset_file(asset_root, rel_two)
    no_page_id = _make_asset(
        app,
        question_id,
        page_index=None,
        sha256=sha_two,
        storage_relpath=rel_two,
    )
    other_question_id = _make_question(app)
    _make_asset(app, other_question_id, page_index=0)

    response = client.get(f"{BASE}/{question_id}/assets", headers=_headers())
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"items"}
    items = body["items"]
    assert [item["id"] for item in items] == [
        str(bound_id),
        str(missing_id),
        str(no_page_id),
    ]

    bound = items[0]
    assert set(bound) == {
        "id",
        "asset_kind",
        "role",
        "status",
        "url",
        "width",
        "height",
        "page_index",
        "sha256",
    }
    assert bound["status"] == "bound"
    assert bound["url"] == f"{BASE}/assets/{bound_id}/file"
    assert bound["width"] == 111 and bound["height"] == 222
    assert bound["page_index"] == 2
    assert bound["sha256"] == sha_one

    missing = items[1]
    assert missing["status"] == "missing"
    assert missing["role"] == "needs_asset"
    assert missing["url"] is None
    assert missing["width"] is None and missing["height"] is None
    assert missing["sha256"] is None
    # 无页码的 bound 行排在最后，但仍给 URL。
    no_page = items[2]
    assert no_page["page_index"] is None
    assert no_page["url"] == f"{BASE}/assets/{no_page_id}/file"


def test_list_question_assets_404_for_unknown_question(
    client: TestClient, asset_root: Path
) -> None:
    response = client.get(f"{BASE}/{uuid4()}/assets", headers=_headers())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "question_not_found"


def test_question_without_assets_returns_empty_list(
    app, client: TestClient, asset_root: Path
) -> None:  # noqa: ANN001
    question_id = _make_question(app)
    response = client.get(f"{BASE}/{question_id}/assets", headers=_headers())
    assert response.status_code == 200
    assert response.json() == {"items": []}


def test_asset_file_download_returns_bytes_with_mime(
    app, client: TestClient, asset_root: Path
) -> None:  # noqa: ANN001
    question_id = _make_question(app)
    sha = "cd" * 32
    relpath = asset_storage_relpath(sha, ".png")
    _write_asset_file(asset_root, relpath)
    asset_id = _make_asset(app, question_id, sha256=sha, storage_relpath=relpath)

    response = client.get(f"{BASE}/assets/{asset_id}/file", headers=_headers())
    assert response.status_code == 200, response.text
    assert response.content == PNG_BYTES
    assert response.headers["content-type"].startswith("image/png")


def test_asset_file_404_for_missing_status_row(
    app, client: TestClient, asset_root: Path
) -> None:  # noqa: ANN001
    question_id = _make_question(app)
    asset_id = _make_asset(
        app,
        question_id,
        status="missing",
        role="needs_asset",
        storage_relpath=None,
        sha256=None,
        mime=None,
    )
    response = client.get(f"{BASE}/assets/{asset_id}/file", headers=_headers())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "asset_file_not_found"


def test_asset_file_404_when_file_absent_on_disk(
    app, client: TestClient, asset_root: Path
) -> None:  # noqa: ANN001
    question_id = _make_question(app)
    sha = "ef" * 32
    relpath = asset_storage_relpath(sha, ".png")  # 不写文件
    asset_id = _make_asset(app, question_id, sha256=sha, storage_relpath=relpath)

    response = client.get(f"{BASE}/assets/{asset_id}/file", headers=_headers())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "asset_file_not_found"


def test_asset_file_404_for_unknown_asset(client: TestClient, asset_root: Path) -> None:
    response = client.get(f"{BASE}/assets/{uuid4()}/file", headers=_headers())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "asset_not_found"


# --------------------------------------------------------------- 缺图占位补齐
def test_figure_references_only_matches_explicit_pointers() -> None:
    assert figure_references("如图1，在△ABC中，AB=3") == ["如图"]
    assert figure_references("图中阴影部分的面积是多少") == ["图中"]
    assert figure_references("如下图所示，把两个三角形拼在一起") == ["如下图"]
    assert figure_references("如图 2 与图 3 所示") == ["如图", "图 3"]
    # 无关语境不误判：「图片」「地图」不算指图。
    assert figure_references("图片仅供参考，地图见附录") == []
    assert figure_references("地图中标注了各省会") == ["图中"]
    assert figure_references(None) == []
    assert figure_references("") == []
    # 去重且保持出现顺序。
    assert figure_references("如图，见图 1，如图") == ["如图", "图 1"]


def _figure_question(
    app,  # noqa: ANN001
    *,
    stem: str,
    subject: str = "math",
    status: str = "published",
) -> UUID:
    async def _do() -> UUID:
        async with app.state.db.session() as session:
            row = Question(
                scope="public",
                stage_tag="middle",
                subject=subject,
                question_type="choice",
                stem=stem,
                answer={"value": "A"},
                status=status,
                source="import",
            )
            session.add(row)
            await session.flush()
            return row.id

    return _run(_do())


def test_mark_missing_figure_assets_is_idempotent_and_skips_bound(
    app, client: TestClient, asset_root: Path
) -> None:  # noqa: ANN001
    space_id = uuid4()
    suspect = _figure_question(app, stem="如图，在△ABC 中，AB=3，求 BC 的长。")
    _figure_question(app, stem="计算 1+1 的值。")
    # 已有真实图片行的题不能被覆盖成 missing。
    bound_question = _figure_question(app, stem="如图，求阴影面积。")
    _make_asset(app, bound_question, status="bound")

    from app.modules.questions.asset_gap import (
        FIGURE_REFERENCE_REASON,
        mark_missing_figure_assets,
    )

    async def _run_gap(*, dry_run: bool):  # noqa: ANN202
        async with app.state.db.session() as session:
            result = await mark_missing_figure_assets(
                session, space_id=space_id, dry_run=dry_run
            )
            if not dry_run:
                await session.commit()
            return result

    preview = _run(_run_gap(dry_run=True))
    assert preview.matched == 1
    assert preview.created == 0
    assert preview.samples[0]["question_id"] == str(suspect)

    first = _run(_run_gap(dry_run=False))
    assert first.created == 1

    async def _assets(question_id: UUID) -> list[QuestionAsset]:
        async with app.state.db.session() as session:
            rows = (
                await session.execute(
                    QuestionAsset.__table__.select().where(
                        QuestionAsset.question_id == question_id
                    )
                )
            ).all()
            return rows

    assets = _run(_assets(suspect))
    assert len(assets) == 1
    row = assets[0]
    assert row.status == "missing"
    assert row.role == "needs_asset"
    assert row.storage_relpath is None
    assert row.source_ref == {"reason": FIGURE_REFERENCE_REASON, "matched": ["如图"]}

    second = _run(_run_gap(dry_run=False))
    assert second.matched == 0 and second.created == 0
    assert len(_run(_assets(suspect))) == 1