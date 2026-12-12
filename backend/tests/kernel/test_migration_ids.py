"""迁移脚本元数据守卫：revision id 必须能塞进 alembic 的 VARCHAR(32)。

背景（2026-12-13 CI 事故）：``020_knowledge_chunk_content_index`` 有 33 个字符，
SQLite 不校验长度、本地 ``alembic upgrade head`` 全绿；但 PostgreSQL 的
``alembic_version.version_num`` 是 ``VARCHAR(32)``，e2e / pg smoke 两个 job 直接
在 ``UPDATE alembic_version`` 上炸掉。这个测试把「≤32 字符 + 链条完整」变成
离线可跑的约束，避免同类问题再进 CI。
"""

from __future__ import annotations

import re
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
VERSIONS_DIR = BACKEND_ROOT / "alembic" / "versions"
MAX_VERSION_NUM_LENGTH = 32

_REVISION_RE = re.compile(r'^revision: str = "([^"]+)"', re.MULTILINE)
_DOWN_REVISION_RE = re.compile(
    r'^down_revision: str \| Sequence\[str\] \| None = (?:None|"([^"]+)")',
    re.MULTILINE,
)


def _migration_meta() -> dict[str, str | None]:
    revisions: dict[str, str | None] = {}
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        revision = _REVISION_RE.search(text)
        if revision is None:
            continue
        down = _DOWN_REVISION_RE.search(text)
        revisions[revision.group(1)] = down.group(1) if down else None
    return revisions


def test_revision_ids_fit_postgres_varchar_32() -> None:
    too_long = [rid for rid in _migration_meta() if len(rid) > MAX_VERSION_NUM_LENGTH]
    assert not too_long, f"revision id 超过 alembic_version VARCHAR(32)：{too_long}"


def test_down_revisions_reference_existing_revisions() -> None:
    revisions = _migration_meta()
    known: set[str] = set()
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        for rid in re.findall(r'"(\d{3}_[^"]+)"', path.read_text(encoding="utf-8")):
            known.add(rid)
    dangling = [
        (rid, down)
        for rid, down in revisions.items()
        if down is not None and down not in revisions and down not in known
    ]
    assert not dangling, f"down_revision 指向不存在的迁移：{dangling}"
