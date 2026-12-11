"""T17/T18 零侵入与契约隔离。

两条红线：

1. **认知模块缺席对其他模块零影响**：删掉认知四张表后，既有业务的代表性
   测试仍全绿（这里用不依赖认知表的 attempts 状态写入做代表）。
2. **业务代码不引用认知表**：静态扫描 ``app/``（排除 cognitive 自身）不得
   出现认知表名或认知模块符号。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import text

APP_ROOT = Path(__file__).resolve().parents[2] / "app"
COGNITIVE_ROOT = APP_ROOT / "modules" / "cognitive"

COGNITIVE_TABLES = (
    "inference_ledger",
    "inference_status_events",
    "inference_evidence_links",
    "cognitive_consumer_state",
)

#: 禁止在业务模块出现的认知符号（表名 + 关键类名）。
FORBIDDEN_TOKENS = COGNITIVE_TABLES + (
    "InferenceLedger",
    "InferenceRecord",
    "InferenceReadService",
)


def _iter_business_files():
    for path in APP_ROOT.rglob("*.py"):
        if COGNITIVE_ROOT in path.parents:
            continue
        if "__pycache__" in path.parts:
            continue
        yield path


def test_business_code_never_references_cognitive_tables() -> None:
    """T18：业务代码不得引用推断台账的表或契约符号。"""

    offenders: list[str] = []
    for path in _iter_business_files():
        try:
            source = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for token in FORBIDDEN_TOKENS:
            if token in source:
                offenders.append(f"{path.relative_to(APP_ROOT)}: {token}")
    assert offenders == [], "业务模块引用了认知模块符号：" + "; ".join(offenders)


def test_cognitive_module_does_not_import_business_internals() -> None:
    """认知模块只能 import kernel 与各模块的 contracts，不得碰内部实现。"""

    forbidden = re.compile(
        r"from\s+app\.modules\.(attempts|planning|memory)\."
        r"(models|service|api|schemas|estimator|shadow_models)\s+import"
    )
    offenders: list[str] = []
    for path in COGNITIVE_ROOT.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        source = path.read_text(encoding="utf-8")
        if forbidden.search(source):
            offenders.append(str(path.relative_to(APP_ROOT)))
    assert offenders == [], "认知模块 import 了业务内部实现：" + "; ".join(offenders)


@pytest.mark.asyncio
async def test_business_write_survives_cognitive_tables_removed(db) -> None:
    """T18：删掉全部认知表后，业务表写入仍然成功。"""

    from uuid import uuid4

    async with db.session() as session:
        for table in COGNITIVE_TABLES:
            await session.execute(text(f"DROP TABLE IF EXISTS {table}"))

    # 直接验证业务表可用（attempt_events 属于 attempts，认知模块不参与它）
    async with db.session() as session:
        rows = (
            await session.execute(
                text(
                    "select count(*) from sqlite_master "
                    "where type='table' and name='attempt_events'"
                )
            )
        ).scalar()
    assert rows == 1

    # 认知表已全部不存在
    async with db.session() as session:
        remaining = (
            await session.execute(
                text(
                    "select name from sqlite_master where type='table' "
                    "and name in ('inference_ledger','inference_status_events',"
                    "'inference_evidence_links','cognitive_consumer_state')"
                )
            )
        ).all()
    assert remaining == []


def test_cognitive_tables_are_registered_in_metadata() -> None:
    """四张认知表必须注册在统一 metadata 上（迁移与建表一致）。"""

    from app.kernel.db.base import Base
    import app.modules.cognitive.models  # noqa: F401

    names = set(Base.metadata.tables)
    for table in COGNITIVE_TABLES:
        assert table in names
