"""认知模块「可观测性」：指标快照 + 健康判定 + 告警阈值。

影子期的验收标准不是「指标好看」，而是**能发现「跑着但有问题」**：周期
本身 ``healthy=True``，但 stale 在积压、重算在失败、消费者有死信、某个
task_type 弃权泛滥——这些都只能靠计数与阈值发现。

每个用例对应一条「必须能响」的场景，另外钉住两条硬约束：

1. 空库（表不存在）**不许抛异常**，且必须 ``healthy=True``（cron 第一跑）；
2. 告警文案以规则名开头，日志与前端按规则名分组，不依赖自然语言匹配。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.kernel.db.database import Database
from app.modules.cognitive.metrics import (
    METRICS_VERSION,
    MetricsCollector,
)

BASE = "/api/v1/cognitive"


# ---------------------------------------------------------------------------
# 造数
# ---------------------------------------------------------------------------
def _row(*, computed_at: datetime, **over: object):
    """一条满足全部 CHECK 约束的台账行（默认 active / 非弃权 / 未软删）。"""

    from app.modules.cognitive.models import InferenceLedger

    values: dict[str, object] = {
        "user_id": uuid4(),
        "task_type": "behavior_pattern",
        "subject_type": "user",
        "subject_id": str(uuid4()),
        "scope_hash": "a" * 64,
        "scope_json": {"v": 1},
        "output_mode": "interval_only",
        "result_kind": "pattern_finding",
        "evidence_stage": "S1",
        "evidence_kind": "attempt_events",
        "evidence_scope_hash": "b" * 64,
        "evidence_event_ids": [],
        "evidence_utterance_refs": [],
        "evidence_memory_refs": [],
        "evidence_planning_refs": [],
        "evidence_source_of_truth": ["attempt_events"],
        "model_name": "interval-v1",
        "model_version": "1",
        "feature_version": "features-v1",
        "algorithm_version": "algo-v1",
        "as_of": computed_at,
        "computed_at": computed_at,
        "status": "active",
        "recompute_state": "none",
        "inference_key": str(uuid4()),
        "series_key": str(uuid4()),
    }
    values.update(over)
    return InferenceLedger(**values)


def _abstained(*, computed_at: datetime, task_type: str = "behavior_pattern"):
    """一条弃权行：``abstained`` 必须带原因且不得有 ``result_kind``。"""

    return _row(
        computed_at=computed_at,
        task_type=task_type,
        output_mode="abstained",
        abstain_reason="insufficient_data",
        result_kind=None,
    )


async def _seed(db: Database, rows: list[object]) -> None:
    async with db.session() as session:
        for row in rows:
            session.add(row)


async def _snapshot(db: Database):
    return await MetricsCollector(db).snapshot()


# ---------------------------------------------------------------------------
# 1. 空库：不许炸
# ---------------------------------------------------------------------------
async def test_missing_tables_return_zero_snapshot(tmp_path) -> None:
    """未迁移的库（表不存在）：全 0、无告警、healthy=True、help 标 table_missing。"""

    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'empty.db'}")
    try:
        snapshot = await _snapshot(database)
    finally:
        await database.dispose()

    assert snapshot.healthy is True
    assert snapshot.alerts == ()
    assert snapshot.as_dict()["version"] == METRICS_VERSION
    assert all(item.value == 0.0 for item in snapshot.values)
    assert snapshot.values, "空库也要给出全部指标名，下游按名取值不能 KeyError"
    assert all("table_missing" in item.help for item in snapshot.values)


async def test_existing_but_empty_tables_are_healthy(db: Database) -> None:
    """表已建但没有任何数据：同样 healthy，因为没有东西坏。"""

    snapshot = await _snapshot(db)

    assert snapshot.healthy is True
    assert snapshot.get("inference_active_total") == 0.0
    assert snapshot.get("inference_abstained_ratio") == 0.0
    assert snapshot.get("consumer_lag_hours") == 0.0


# ---------------------------------------------------------------------------
# 2. 计数与占比
# ---------------------------------------------------------------------------
async def test_active_inferences_are_counted(db: Database) -> None:
    """active 且未软删才计数：stale、软删都不进 ``active_total``。"""

    now = datetime.now(UTC)
    await _seed(
        db,
        [
            _row(computed_at=now - timedelta(hours=1)),
            _row(computed_at=now - timedelta(hours=1)),
            _row(computed_at=now - timedelta(hours=1), status="stale"),
            _row(
                computed_at=now - timedelta(hours=1),
                deleted_at=now - timedelta(minutes=5),
                deleted_by="system",
            ),
        ],
    )

    snapshot = await _snapshot(db)

    assert snapshot.get("inference_active_total") == 2.0
    assert snapshot.get("inference_stale_total") == 1.0
    assert snapshot.get("deleted_pending_cleanup_total") == 1.0
    assert snapshot.healthy is True, "只有 1 条新 stale，未到积压阈值"


async def test_abstained_ratio_split_by_task_type(db: Database) -> None:
    """弃权占比既给全局，也按 task_type 拆开（不引入标签体系）。"""

    now = datetime.now(UTC)
    rows = [
        _abstained(computed_at=now - timedelta(hours=1)),
        _abstained(computed_at=now - timedelta(hours=1)),
        _row(computed_at=now - timedelta(hours=1)),  # behavior_pattern 非弃权
        _row(
            computed_at=now - timedelta(hours=1),
            task_type="task_completion_probability",
        ),
    ]
    await _seed(db, rows)

    snapshot = await _snapshot(db)

    names = {item.name for item in snapshot.values}
    assert "inference_abstained_ratio{task_type=behavior_pattern}" in names
    assert "inference_abstained_ratio{task_type=task_completion_probability}" in names
    assert snapshot.get("inference_abstained_ratio{task_type=behavior_pattern}") == pytest.approx(2 / 3)
    assert snapshot.get("inference_abstained_ratio{task_type=task_completion_probability}") == 0.0
    assert snapshot.get("inference_abstained_ratio") == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# 3. stale 积压
# ---------------------------------------------------------------------------
async def test_stale_backlog_triggers_alert(db: Database) -> None:
    """最老 stale 超过 24h → ``stale_backlog``，整张快照 unhealthy。"""

    now = datetime.now(UTC)
    await _seed(
        db,
        [
            _row(computed_at=now - timedelta(hours=30), status="stale"),
            _row(computed_at=now - timedelta(hours=2), status="stale"),
        ],
    )

    snapshot = await _snapshot(db)

    assert snapshot.get("inference_stale_total") == 2.0
    assert snapshot.get("inference_stale_oldest_hours") > 24.0
    assert snapshot.healthy is False
    assert any(alert.startswith("stale_backlog") for alert in snapshot.alerts)


async def test_stale_within_grace_period_stays_healthy(db: Database) -> None:
    """刚被置 stale（几分钟）：允许下一轮重算收口，不告警。"""

    now = datetime.now(UTC)
    await _seed(db, [_row(computed_at=now - timedelta(minutes=5), status="stale")])

    snapshot = await _snapshot(db)

    assert snapshot.get("inference_stale_total") == 1.0
    assert snapshot.get("inference_stale_oldest_hours") < 24.0
    assert snapshot.healthy is True
    assert snapshot.alerts == ()


# ---------------------------------------------------------------------------
# 4. 弃权泛滥 / 重算失败 / 消费者
# ---------------------------------------------------------------------------
async def test_abstain_flood_alerts_when_almost_all_abstain(db: Database) -> None:
    """10 条全 abstained：占比 1.0 ≥ 0.9 且样本够 10 → ``abstain_flood``。"""

    now = datetime.now(UTC)
    await _seed(db, [_abstained(computed_at=now - timedelta(hours=1)) for _ in range(10)])

    snapshot = await _snapshot(db)

    assert snapshot.get("inference_active_total") == 10.0
    assert snapshot.get("inference_abstained_ratio{task_type=behavior_pattern}") == 1.0
    assert any(
        alert.startswith("abstain_flood[behavior_pattern]") for alert in snapshot.alerts
    )
    assert snapshot.healthy is False


async def test_abstain_flood_needs_minimum_sample(db: Database) -> None:
    """样本不足 10 条时不许告警：1 条弃权就是 100%，否则天天误报。"""

    now = datetime.now(UTC)
    await _seed(db, [_abstained(computed_at=now - timedelta(hours=1)) for _ in range(3)])

    snapshot = await _snapshot(db)

    assert snapshot.get("inference_abstained_ratio") == 1.0
    assert not any(alert.startswith("abstain_flood") for alert in snapshot.alerts)
    assert snapshot.healthy is True


async def test_recompute_failures_alert(db: Database) -> None:
    """``recompute_state=failed`` 零容忍。"""

    now = datetime.now(UTC)
    await _seed(
        db,
        [_row(computed_at=now - timedelta(hours=1), recompute_state="failed")],
    )

    snapshot = await _snapshot(db)

    assert snapshot.get("recompute_failed_total") == 1.0
    assert any(alert.startswith("recompute_failures") for alert in snapshot.alerts)


async def test_consumer_dead_and_lag_alerts(db: Database) -> None:
    """死信非零 + 有 active 推断却 60h 没跑：两条告警都要响。"""

    from app.modules.cognitive.models import CognitiveConsumerState

    now = datetime.now(UTC)
    await _seed(db, [_row(computed_at=now - timedelta(hours=1))])
    await _seed(
        db,
        [
            CognitiveConsumerState(
                user_id=uuid4(),
                consumer_name="daily_learning",
                processed_count=10,
                failed_count=2,
                dead_count=3,
                last_run_at=now - timedelta(hours=60),
            )
        ],
    )

    snapshot = await _snapshot(db)

    assert snapshot.get("consumer_dead_total") == 3.0
    assert snapshot.get("consumer_lag_hours") == pytest.approx(60.0, abs=0.1)
    assert any(alert.startswith("consumer_dead") for alert in snapshot.alerts)
    assert any(alert.startswith("no_recent_run") for alert in snapshot.alerts)


# ---------------------------------------------------------------------------
# 5. 两个入口：HTTP 与 CLI
# ---------------------------------------------------------------------------
def _headers() -> dict[str, str]:
    return {
        "X-User-Id": str(uuid4()),
        "X-Space-Id": str(uuid4()),
        "X-Role": "member",
    }


def test_metrics_endpoint_returns_snapshot(client) -> None:
    """/metrics 挂在 space_guard 下，影子模式也必须可见（只有计数）。"""

    response = client.get(f"{BASE}/metrics", headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert {"version", "as_of", "values", "alerts", "healthy"} <= set(body)
    assert body["version"] == METRICS_VERSION
    assert body["healthy"] is True
    names = {item["name"] for item in body["values"]}
    assert "inference_active_total" in names
    assert "consumer_lag_hours" in names


def test_cli_metrics_prints_json(monkeypatch, capsys, tmp_path) -> None:
    """``--metrics`` 只打印 JSON 并退出，不跑周期、不写库。"""

    from app.modules.cognitive.__main__ import main

    monkeypatch.setenv(
        "APP_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}"
    )
    monkeypatch.setenv("APP_ENV", "dev")

    code = main(["--metrics"])
    payload = json.loads(capsys.readouterr().out)

    assert code in (0, 1)
    assert payload["version"] == METRICS_VERSION
    assert set(payload) >= {"values", "alerts", "healthy"}
    assert payload["ok"] is True
    # 空库 → 健康 → 退出码 0（cron 不会因为没迁移就报警）
    assert payload["healthy"] is True
    assert code == 0
