"""认知模块指标快照（纯 Python，无第三方依赖，无 Prometheus 客户端）。

## 为什么不用 Prometheus 客户端

影子期要解决的不是「有没有仪表盘」，而是**cron 自己能不能判死**：每天跑完
周期顺手算一次快照，``healthy=False`` 就 ``exit 1`` 让调度器告警。这只需要

* 一组稳定的计数 / 比值 / 时长；
* 几条阈值可调的规则；
* 一个能 ``json.dumps`` 的 dict。

引入 ``prometheus_client`` 会额外带来「进程内全局注册表」「多实例聚合口径」
「进程退出后指标消失」三个问题，对本模块收益为零。

## 口径

1. **只做聚合计数**：不按 user 拆维度，不输出推断内容 / 主体 ID / 证据。指标
   本身不含任何可反推到个人的信息，因此不需要 ``inference_exposed`` 开关。
2. **只读**：全部走 ``SELECT``，监控路径绝不写库（连消费者高水位都不动）。
3. **空库不炸**：表不存在（未迁移 / 新环境）时返回全 0 快照、
   ``alerts=()``、``healthy=True``，``help`` 标 ``table_missing``。cron 不能
   因为「库还没迁移」就把告警打满。
4. **阈值是常量**：默认写死并标「待实测调整」——影子期没有基线，任何阈值都
   是拍出来的，先让它能响，再按真实分布收。

参与指标的表只有两张：``inference_ledger``（台账）与
``cognitive_consumer_state``（消费者高水位）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy import inspect as sa_inspect

from app.kernel.db.database import Database
from app.modules.cognitive.enums import InferenceStatus, OutputMode, RecomputeState
from app.modules.cognitive.models import CognitiveConsumerState, InferenceLedger

__all__ = [
    "ABSTAIN_FLOOD_MIN_ACTIVE",
    "ABSTAIN_FLOOD_RATIO",
    "CONSUMER_DEAD_MAX",
    "CONSUMER_LAG_MAX_HOURS",
    "METRICS_VERSION",
    "RECOMPUTE_FAILURES_MAX",
    "STALE_BACKLOG_MAX_HOURS",
    "MetricValue",
    "MetricsCollector",
    "MetricsSnapshot",
]

logger = logging.getLogger(__name__)

METRICS_VERSION = "cognitive-metrics-v1"


# ---------------------------------------------------------------------------
# 告警阈值（**待实测调整**）
# ---------------------------------------------------------------------------
# 影子期没有生产基线，下面每个数字都是拍的。取值的两条原则：
#
# * 「不该出现」的量（failed / dead）阈值设 0，出现即响——这类量一旦非零，
#   说明有东西坏了，不需要观察趋势；
# * 「会自然积累」的量（stale backlog / consumer lag）给宽限期，否则一次周末
#   停机、一次补跑就会天天误报；
# * 「占比」类必须配最小样本量，否则 1 条 abstained 就是 100%，天天误报。
#
# 上线两周后按真实分布重设这里，别在代码里散落魔数。

#: stale 最老一条超过该小时数才算「积压」（**待实测调整**）
STALE_BACKLOG_MAX_HOURS = 24.0
#: ``recompute_state=failed`` 的容忍条数（**待实测调整**，默认零容忍）
RECOMPUTE_FAILURES_MAX = 0
#: 消费者死信累计容忍条数（**待实测调整**，默认零容忍）
CONSUMER_DEAD_MAX = 0
#: 消费停摆容忍时长（**待实测调整**）
CONSUMER_LAG_MAX_HOURS = 48.0
#: 单一 task_type 的弃权占比上限（**待实测调整**）
ABSTAIN_FLOOD_RATIO = 0.9
#: 触发弃权告警所需的最小 active 样本量（**待实测调整**）
ABSTAIN_FLOOD_MIN_ACTIVE = 10


#: 指标依赖的表；任一缺失即视为「空库」（未迁移 / 新环境）。
_REQUIRED_TABLES: tuple[str, ...] = (
    InferenceLedger.__tablename__,
    CognitiveConsumerState.__tablename__,
)


class _TableMissing(Exception):
    """内部信号：表不存在，按空库降级。**不外抛**。"""


@dataclass(frozen=True, slots=True)
class MetricValue:
    """一个指标样本。

    ``unit`` 只用四个值：``ratio`` / ``count`` / ``seconds`` / ``""``。
    两个 ``*_hours`` 指标按约定沿用 ``seconds`` 表示「时长类」，**数值单位是
    小时**（指标名即单位声明，见 ``help``）。这样阈值常量可以直接按小时写。
    """

    name: str
    value: float
    unit: str = ""
    help: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "value": self.value,
            "unit": self.unit,
            "help": self.help,
        }


@dataclass(frozen=True, slots=True)
class MetricsSnapshot:
    """某一时刻的完整快照。``healthy`` 等价于「没有触发任何告警」。"""

    as_of: datetime
    values: tuple[MetricValue, ...]
    alerts: tuple[str, ...]
    healthy: bool

    def get(self, name: str) -> float | None:
        """按名取指标值（测试与排障用，不存在返回 ``None``）。"""

        for item in self.values:
            if item.name == name:
                return item.value
        return None

    def as_dict(self) -> dict[str, object]:
        return {
            "version": METRICS_VERSION,
            "as_of": self.as_of.isoformat(),
            "healthy": self.healthy,
            "alerts": list(self.alerts),
            "values": [item.as_dict() for item in self.values],
        }


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _as_utc(moment: datetime | None) -> datetime | None:
    """统一时区：SQLite 读回来的是 naive datetime，按 UTC 解释。"""

    if moment is None:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _hours_since(moment: datetime | None, now: datetime) -> float:
    """距今小时数；``None`` 返回 0（表示「没有可算的样本」）。"""

    stamp = _as_utc(moment)
    if stamp is None:
        return 0.0
    return max(0.0, (now - stamp).total_seconds() / 3600.0)


def _ratio(numerator: float, denominator: float) -> float:
    """比值；分母为 0 时返回 0（不是 NaN——NaN 会污染 JSON 与比较）。"""

    if denominator <= 0:
        return 0.0
    return numerator / denominator


def _count(value: Any) -> int:
    return int(value or 0)


class MetricsCollector:
    """采集一次快照。**只读**，任何异常都不外抛（cron 场景）。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def snapshot(self, *, as_of: datetime | None = None) -> MetricsSnapshot:
        moment = _as_utc(as_of) or datetime.now(UTC)
        try:
            if not await self._tables_present():
                raise _TableMissing(tuple(_REQUIRED_TABLES))
            values, active_by_type = await self._collect(moment)
        except _TableMissing as exc:
            # 未迁移的空库：安静降级，不刷 SQLAlchemy 的 SQL 报错日志。
            logger.debug("认知指标降级（表缺失）：%s", exc)
            values, active_by_type = _missing_values(exc), {}
        except Exception as exc:  # noqa: BLE001 - cron 入口不许抛
            logger.warning("认知指标采集失败，按「表缺失」返回空快照：%s", exc)
            values, active_by_type = _missing_values(exc), {}
        alerts = _evaluate(values, active_by_type)
        return MetricsSnapshot(
            as_of=moment,
            values=tuple(values),
            alerts=alerts,
            healthy=not alerts,
        )

    async def _tables_present(self) -> bool:
        """所有必需表是否都存在（不存在就走「空库」分支，不触发 SQL 报错）。"""

        needed = set(_REQUIRED_TABLES)

        async with self._db.engine.connect() as connection:
            names = await connection.run_sync(
                lambda conn: set(sa_inspect(conn).get_table_names())
            )
        return needed.issubset(names)

    async def _collect(
        self, moment: datetime
    ) -> tuple[list[MetricValue], dict[str, int]]:
        """一次会话内跑完全部 SELECT，保证同一时刻口径一致。"""

        async with self._db.session() as session:
            grouped = (
                await session.execute(
                    select(
                        InferenceLedger.task_type,
                        InferenceLedger.output_mode,
                        func.count(InferenceLedger.inference_id),
                    )
                    .where(
                        InferenceLedger.status == InferenceStatus.ACTIVE.value,
                        InferenceLedger.deleted_at.is_(None),
                    )
                    .group_by(InferenceLedger.task_type, InferenceLedger.output_mode)
                )
            ).all()

            stale_total, oldest_stale = (
                await session.execute(
                    select(
                        func.count(InferenceLedger.inference_id),
                        func.min(InferenceLedger.computed_at),
                    ).where(
                        InferenceLedger.status == InferenceStatus.STALE.value,
                        InferenceLedger.deleted_at.is_(None),
                    )
                )
            ).one()

            recompute_failed = (
                await session.execute(
                    select(func.count(InferenceLedger.inference_id)).where(
                        InferenceLedger.recompute_state
                        == RecomputeState.FAILED.value
                    )
                )
            ).scalar_one()

            deleted_total = (
                await session.execute(
                    select(func.count(InferenceLedger.inference_id)).where(
                        InferenceLedger.deleted_at.is_not(None)
                    )
                )
            ).scalar_one()

            dead_total, oldest_run = (
                await session.execute(
                    select(
                        func.coalesce(
                            func.sum(CognitiveConsumerState.dead_count), 0
                        ),
                        func.min(CognitiveConsumerState.last_run_at),
                    )
                )
            ).one()

        active_by_type: dict[str, int] = {}
        abstained_by_type: dict[str, int] = {}
        for task_type, output_mode, amount in grouped:
            key = str(task_type)
            active_by_type[key] = active_by_type.get(key, 0) + _count(amount)
            if output_mode == OutputMode.ABSTAINED.value:
                abstained_by_type[key] = abstained_by_type.get(key, 0) + _count(
                    amount
                )

        active_total = sum(active_by_type.values())
        abstained_total = sum(abstained_by_type.values())
        stale_hours = _hours_since(oldest_stale, moment)
        lag_hours = _hours_since(oldest_run, moment)

        values: list[MetricValue] = [
            MetricValue(
                "inference_active_total",
                float(active_total),
                "count",
                "active 且未软删的推断条数",
            ),
            MetricValue(
                "inference_abstained_ratio",
                _ratio(abstained_total, active_total),
                "ratio",
                "abstained 占 active 的比例（分母为 0 时取 0）",
            ),
        ]
        for task_type in sorted(active_by_type):
            values.append(
                MetricValue(
                    f"inference_abstained_ratio{{task_type={task_type}}}",
                    _ratio(abstained_by_type.get(task_type, 0), active_by_type[task_type]),
                    "ratio",
                    f"{task_type} 的弃权占比（按 task_type 拆分，无标签体系）",
                )
            )
        values.extend(
            [
                MetricValue(
                    "inference_stale_total",
                    float(_count(stale_total)),
                    "count",
                    "stale 且未软删的推断条数（等待重算收口）",
                ),
                MetricValue(
                    "inference_stale_oldest_hours",
                    stale_hours,
                    "seconds",
                    "最老一条 stale 距今小时数（以 computed_at 为锚，0 表示无）",
                ),
                MetricValue(
                    "recompute_failed_total",
                    float(_count(recompute_failed)),
                    "count",
                    "recompute_state=failed 的条数（重算跑挂了）",
                ),
                MetricValue(
                    "deleted_pending_cleanup_total",
                    float(_count(deleted_total)),
                    "count",
                    "deleted_at 非空的条数（软删待物理清理量）",
                ),
                MetricValue(
                    "consumer_dead_total",
                    float(_count(dead_total)),
                    "count",
                    "cognitive_consumer_state.dead_count 之和（累计死信）",
                ),
                MetricValue(
                    "consumer_lag_hours",
                    lag_hours,
                    "seconds",
                    "最老 last_run_at 距今小时数（0 表示消费者从未跑过或表为空）",
                ),
            ]
        )
        return values, active_by_type


# ---------------------------------------------------------------------------
# 告警规则
# ---------------------------------------------------------------------------
def _evaluate(
    values: Sequence[MetricValue],
    active_by_type: Mapping[str, int],
) -> tuple[str, ...]:
    """把指标值翻成告警文案。空 tuple 即 healthy。

    文案以规则名开头（``stale_backlog: ...``），便于日志 grep 与前端按规则
    分组；不使用结构化对象，避免为告警再造一套 schema。
    """

    metrics = {item.name: item.value for item in values}
    alerts: list[str] = []

    stale_total = metrics.get("inference_stale_total", 0.0)
    stale_hours = metrics.get("inference_stale_oldest_hours", 0.0)
    if stale_total > 0 and stale_hours > STALE_BACKLOG_MAX_HOURS:
        alerts.append(
            f"stale_backlog: {stale_total:.0f} 条 stale，最老 {stale_hours:.1f}h"
            f" > {STALE_BACKLOG_MAX_HOURS:.0f}h（重算没跟上）"
        )

    failed = metrics.get("recompute_failed_total", 0.0)
    if failed > RECOMPUTE_FAILURES_MAX:
        alerts.append(
            f"recompute_failures: {failed:.0f} 条 recompute_state=failed"
            f"（容忍 {RECOMPUTE_FAILURES_MAX:.0f}）"
        )

    dead = metrics.get("consumer_dead_total", 0.0)
    if dead > CONSUMER_DEAD_MAX:
        alerts.append(
            f"consumer_dead: 累计 {dead:.0f} 条死信"
            f"（容忍 {CONSUMER_DEAD_MAX:.0f}）"
        )

    active_total = metrics.get("inference_active_total", 0.0)
    lag_hours = metrics.get("consumer_lag_hours", 0.0)
    if active_total > 0 and lag_hours > CONSUMER_LAG_MAX_HOURS:
        alerts.append(
            f"no_recent_run: 消费者已 {lag_hours:.1f}h 未运行"
            f"（> {CONSUMER_LAG_MAX_HOURS:.0f}h），仍有 {active_total:.0f} 条 active 推断"
        )

    for task_type in sorted(active_by_type):
        name = f"inference_abstained_ratio{{task_type={task_type}}}"
        ratio = metrics.get(name)
        if ratio is None:
            continue
        sample = active_by_type[task_type]
        if ratio > ABSTAIN_FLOOD_RATIO and sample >= ABSTAIN_FLOOD_MIN_ACTIVE:
            alerts.append(
                f"abstain_flood[{task_type}]: 弃权占比 {ratio:.1%}"
                f" > {ABSTAIN_FLOOD_RATIO:.0%}，样本 {sample}"
                f" >= {ABSTAIN_FLOOD_MIN_ACTIVE}（特征/阈值可能坏了）"
            )

    return tuple(alerts)


_ZERO_SPECS: tuple[tuple[str, str], ...] = (
    ("inference_active_total", "count"),
    ("inference_abstained_ratio", "ratio"),
    ("inference_stale_total", "count"),
    ("inference_stale_oldest_hours", "seconds"),
    ("recompute_failed_total", "count"),
    ("deleted_pending_cleanup_total", "count"),
    ("consumer_dead_total", "count"),
    ("consumer_lag_hours", "seconds"),
)


def _missing_values(exc: Exception) -> list[MetricValue]:
    """表缺失（或读不动）时的全 0 快照。

    保留全部指标名：下游按名取值不会 KeyError，只是值恒为 0、
    ``help`` 里标明 ``table_missing``，一眼能看出「这不是真的健康，
    只是还没数据」。``alerts`` 为空、``healthy=True``——cron 不能因为
    新环境没迁移就报红。
    """

    note = f"table_missing: {type(exc).__name__}（未迁移/空库，按 0 处理）"
    return [MetricValue(name, 0.0, unit, note) for name, unit in _ZERO_SPECS]
