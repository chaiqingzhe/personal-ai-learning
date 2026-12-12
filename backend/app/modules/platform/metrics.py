"""Prometheus text exposition for the ``platform`` module (P0-14 / 16.4).

Design constraints that shaped this file:

* **No new dependency.** ``prometheus_client`` is not in ``pyproject.toml`` and
  this change set does not own that file, so the exposition format is rendered
  by hand. The format is small and stable (``# HELP`` / ``# TYPE`` + samples,
  OpenMetrics-compatible text 0.0.4).
* **No kernel change.** A process-wide HTTP middleware would have to be added in
  ``app/main.py`` (owned by another change). Instead the router installs a
  *route-level* hook (``APIRoute`` subclass, see ``platform/api.py``) that reads
  the matched route template — no tenant ids or raw paths, so label cardinality
  stays bounded. The ``route`` label is module-relative (``/config/{section}``)
  because the module is always mounted at ``/api/v1/platform``.
* **Table aggregation.** Everything the process cannot observe directly (DB
  health, worker heartbeat, LLM usage/cost, approval backlog, parked workflows)
  is aggregated from the existing tables with read-only queries. No migration,
  no new columns.

Exposed metrics
---------------
``platform_http_requests_total{method,route,status}``           counter
``platform_http_request_duration_seconds{method,route}``        histogram
``platform_db_up``                                              gauge 0/1
``platform_db_ping_seconds``                                    gauge
``platform_modules_total``                                      gauge
``platform_module_started{module}``                             gauge 0/1
``platform_worker_last_scan_timestamp_seconds``                 gauge (epoch s)
``platform_worker_heartbeat_age_seconds``                       gauge (-1 = never)
``platform_parse_tasks{status}``                                 gauge (current)
``platform_llm_calls_24h{status}``                               gauge (windowed)
``platform_llm_tokens_24h``                                      gauge (windowed)
``platform_llm_cost_credits_24h``                                gauge (windowed)
``platform_llm_unpriced_calls_24h``                              gauge (windowed)
``platform_agent_tasks_24h{status}``                             gauge (windowed)
``platform_errors_24h{source}``                                  gauge (windowed)
``platform_error_ratio_24h``                                     gauge
``platform_confirmations{status}``                               gauge (current)
``platform_workflow_awaiting_approval``                          gauge (current)
``platform_backup_last_success_timestamp_seconds``               gauge (optional)

Windowed gauges carry the ``_24h`` suffix on purpose: they are not process
counters, and pretending otherwise would make ``rate()`` lie.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    Uuid,
    func,
    literal,
    select,
    union_all,
)

from app.kernel.db.database import Database

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

#: Latency buckets in seconds (project book 16.4: p95 of user-facing routes).
DEFAULT_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

#: Read-only mirror of ``parse_tasks`` (owned by ``ingestion``).
PARSE_TASKS = Table(
    "parse_tasks",
    MetaData(),
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True), nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

#: Read-only mirror of ``llm_call_logs`` (owned by ``tutor``).
LLM_CALL_LOGS = Table(
    "llm_call_logs",
    MetaData(),
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True), nullable=False),
    Column("status", String(16), nullable=False),
    Column("input_tokens", Integer, nullable=False),
    Column("output_tokens", Integer, nullable=False),
    Column("cost_credits", Float, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

#: Read-only mirror of ``pending_confirmations`` (owned by ``platform`` itself;
#: mirrored so the collector does not import the mutable ORM model).
PENDING_CONFIRMATIONS = Table(
    "pending_confirmations",
    MetaData(),
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True), nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

#: Read-only mirror of ``agent_tasks`` (aggregation only, never written here).
AGENT_TASKS = Table(
    "agent_tasks",
    MetaData(),
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True), nullable=False),
    Column("status", String(32), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

MetricKind = Literal["counter", "gauge", "histogram"]


# ---------------------------------------------------------------------------
# exposition rendering
# ---------------------------------------------------------------------------
def escape_label(value: str) -> str:
    """Escape a label value per the text exposition format."""

    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def format_value(value: float) -> str:
    """Render a sample value (ints stay ints; NaN/Inf use the Prometheus names)."""

    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    number = float(value)
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "+Inf" if number > 0 else "-Inf"
    if number.is_integer() and abs(number) < 1e15:
        return str(int(number))
    return repr(number)


@dataclass(frozen=True, slots=True)
class Sample:
    """One exposition line (``name{labels} value``)."""

    name: str
    value: float
    labels: Mapping[str, str] = field(default_factory=dict)

    def render(self) -> str:
        if not self.labels:
            return f"{self.name} {format_value(self.value)}"
        rendered = ",".join(
            f'{key}="{escape_label(str(self.labels[key]))}"' for key in sorted(self.labels)
        )
        return f"{self.name}{{{rendered}}} {format_value(self.value)}"


@dataclass(frozen=True, slots=True)
class Family:
    """A metric family: name, kind, help text and its samples."""

    name: str
    kind: MetricKind
    help: str
    samples: tuple[Sample, ...] = ()


def render_exposition(families: Iterable[Family]) -> str:
    """Render families to Prometheus text format (deterministic ordering)."""

    lines: list[str] = []
    for family in sorted(families, key=lambda item: item.name):
        lines.append(f"# HELP {family.name} {family.help}")
        lines.append(f"# TYPE {family.name} {family.kind}")
        for sample in sorted(family.samples, key=lambda item: (item.name, sorted(item.labels.items()))):
            lines.append(sample.render())
    return "\n".join(lines) + ("\n" if lines else "")


# ---------------------------------------------------------------------------
# in-process route metrics
# ---------------------------------------------------------------------------
class RequestMetrics:
    """Counters + histogram for the requests the platform router actually served.

    Cardinality is bounded because callers pass the route **template**
    (``/api/v1/platform/config/{section}``), never the raw path.
    """

    def __init__(self, buckets: Iterable[float] = DEFAULT_BUCKETS) -> None:
        ordered = tuple(sorted({float(bucket) for bucket in buckets}))
        if not ordered:
            raise ValueError("至少需要一个直方图 bucket")
        self._buckets = ordered
        # (method, route, status) -> count
        self._requests: dict[tuple[str, str, str], int] = {}
        # (method, route) -> [bucket counts..., total, sum]
        self._durations: dict[tuple[str, str], list[float]] = {}

    # -- recording --------------------------------------------------------
    def observe(
        self,
        method: str,
        route: str,
        status: int,
        duration_s: float,
    ) -> None:
        method = (method or "GET").upper()
        route = route or "unknown"
        self._requests[(method, route, str(int(status)))] = (
            self._requests.get((method, route, str(int(status))), 0) + 1
        )
        slot = self._durations.setdefault(
            (method, route),
            [0.0] * len(self._buckets) + [0.0, 0.0],
        )
        elapsed = max(0.0, float(duration_s))
        for index, bound in enumerate(self._buckets):
            if elapsed <= bound:
                slot[index] += 1
        slot[-2] += 1.0  # count
        slot[-1] += elapsed  # sum

    def reset(self) -> None:
        self._requests.clear()
        self._durations.clear()

    # -- rendering --------------------------------------------------------
    def families(self) -> tuple[Family, ...]:
        request_samples = tuple(
            Sample(
                "platform_http_requests_total",
                count,
                {"method": method, "route": route, "status": status},
            )
            for (method, route, status), count in self._requests.items()
        )
        histogram_samples: list[Sample] = []
        for (method, route), slot in self._durations.items():
            labels = {"method": method, "route": route}
            for index, bound in enumerate(self._buckets):
                histogram_samples.append(
                    Sample(
                        "platform_http_request_duration_seconds_bucket",
                        slot[index],
                        {**labels, "le": format_value(bound)},
                    )
                )
            histogram_samples.append(
                Sample(
                    "platform_http_request_duration_seconds_bucket",
                    slot[-2],
                    {**labels, "le": "+Inf"},
                )
            )
            histogram_samples.append(
                Sample(
                    "platform_http_request_duration_seconds_count",
                    slot[-2],
                    labels,
                )
            )
            histogram_samples.append(
                Sample(
                    "platform_http_request_duration_seconds_sum",
                    slot[-1],
                    labels,
                )
            )
        return (
            Family(
                "platform_http_requests_total",
                "counter",
                "平台路由已处理的请求数（method/route/status）。",
                request_samples,
            ),
            Family(
                "platform_http_request_duration_seconds",
                "histogram",
                "平台路由的响应时延直方图（秒）。",
                tuple(histogram_samples),
            ),
        )

    @property
    def total_requests(self) -> int:
        return sum(self._requests.values())


#: Process-wide recorder shared by the router hook and ``GET /metrics``.
REQUEST_METRICS = RequestMetrics()


# ---------------------------------------------------------------------------
# table aggregation
# ---------------------------------------------------------------------------
def _epoch(moment: datetime | None) -> float:
    if moment is None:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


async def _scalar(db: Database, statement: Any) -> Any:
    async with db.session() as session:
        return await session.scalar(statement)


async def _rows(db: Database, statement: Any) -> list[Any]:
    async with db.session() as session:
        return list((await session.execute(statement)).all())


# ---------------------------------------------------------------------------
# one-session table snapshot (N+1: 12 条聚合 SQL → 1 个会话 / 2 条 SQL)
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class TableSnapshot:
    """一次 ``/metrics`` 采集所需的全部表聚合结果。"""

    parse_last: datetime | None = None
    parse_counts: Mapping[str, int] = field(default_factory=dict)
    llm_counts: Mapping[str, int] = field(default_factory=dict)
    agent_counts: Mapping[str, int] = field(default_factory=dict)
    confirmation_counts: Mapping[str, int] = field(default_factory=dict)
    llm_tokens: int = 0
    llm_credits: float = 0.0
    llm_unpriced: int = 0
    llm_total: int = 0
    llm_failed: int = 0
    awaiting_approval: int = 0


def _grouped(
    rows: Iterable[tuple[str, str, int]], kind: str
) -> dict[str, int]:
    return {
        str(status): int(count or 0)
        for row_kind, status, count in rows
        if row_kind == kind
    }


async def collect_table_snapshot(
    db: Database, *, now: datetime | None = None
) -> TableSnapshot:
    """在**同一个 DB 会话**里跑两条聚合 SQL。

    * SQL 1：一个 ``SELECT`` 里用标量子查询拿 worker 心跳 / LLM token、成本、
      未计价数、窗口总数与失败数、待审批数；
    * SQL 2：``UNION ALL`` 一次拿 parse_tasks / llm_call_logs / agent_tasks /
      pending_confirmations 的按状态计数。

    历史实现是 12 条独立 ``SELECT``（每条各开一个 session）；这里把采集压到
    固定 2 条 SQL / 1 个会话，``/metrics`` 的整请求 SQL 预算 ≤ 3（含 ping）。
    """

    moment = now or datetime.now(UTC)
    since = moment - timedelta(hours=24)
    llm_window = LLM_CALL_LOGS.c.created_at >= since
    agent_window = AGENT_TASKS.c.created_at >= since
    aggregate = select(
        select(func.max(PARSE_TASKS.c.updated_at)).scalar_subquery(),
        select(
            func.coalesce(
                func.sum(
                    LLM_CALL_LOGS.c.input_tokens + LLM_CALL_LOGS.c.output_tokens
                ),
                0,
            )
        )
        .where(llm_window)
        .scalar_subquery(),
        select(func.coalesce(func.sum(LLM_CALL_LOGS.c.cost_credits), 0))
        .where(llm_window)
        .scalar_subquery(),
        select(func.count())
        .where(llm_window, LLM_CALL_LOGS.c.cost_credits.is_(None))
        .scalar_subquery(),
        select(func.count()).where(llm_window).scalar_subquery(),
        select(func.count())
        .where(llm_window, LLM_CALL_LOGS.c.status != "ok")
        .scalar_subquery(),
        select(func.count())
        .where(AGENT_TASKS.c.status == "awaiting_approval")
        .scalar_subquery(),
    )
    grouped = union_all(
        select(
            literal("parse").label("kind"),
            PARSE_TASKS.c.status.label("status"),
            func.count().label("count"),
        ).group_by(PARSE_TASKS.c.status),
        select(
            literal("llm").label("kind"),
            LLM_CALL_LOGS.c.status.label("status"),
            func.count().label("count"),
        )
        .where(llm_window)
        .group_by(LLM_CALL_LOGS.c.status),
        select(
            literal("agent").label("kind"),
            AGENT_TASKS.c.status.label("status"),
            func.count().label("count"),
        )
        .where(agent_window)
        .group_by(AGENT_TASKS.c.status),
        select(
            literal("confirmation").label("kind"),
            PENDING_CONFIRMATIONS.c.status.label("status"),
            func.count().label("count"),
        ).group_by(PENDING_CONFIRMATIONS.c.status),
    )
    async with db.session() as session:
        values = (await session.execute(aggregate)).one()
        count_rows = (await session.execute(grouped)).all()

    return TableSnapshot(
        parse_last=values[0],
        llm_tokens=int(values[1] or 0),
        llm_credits=float(values[2] or 0),
        llm_unpriced=int(values[3] or 0),
        llm_total=int(values[4] or 0),
        llm_failed=int(values[5] or 0),
        awaiting_approval=int(values[6] or 0),
        parse_counts=_grouped(count_rows, "parse"),
        llm_counts=_grouped(count_rows, "llm"),
        agent_counts=_grouped(count_rows, "agent"),
        confirmation_counts=_grouped(count_rows, "confirmation"),
    )


def _worker_families(
    snapshot: TableSnapshot, moment: datetime
) -> tuple[Family, ...]:
    last = snapshot.parse_last
    age = -1.0
    if last is not None:
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        age = (moment - last).total_seconds()
    last_epoch = _epoch(last)
    counts = sorted(snapshot.parse_counts.items())
    return (
        Family(
            "platform_worker_last_scan_timestamp_seconds",
            "gauge",
            "worker 最近一次推进 parse_tasks 的时间（epoch 秒）。",
            (Sample("platform_worker_last_scan_timestamp_seconds", last_epoch),),
        ),
        Family(
            "platform_worker_heartbeat_age_seconds",
            "gauge",
            "距 worker 上次推进的秒数；-1 表示从未推进。",
            (Sample("platform_worker_heartbeat_age_seconds", round(age, 3)),),
        ),
        Family(
            "platform_parse_tasks",
            "gauge",
            "parse_tasks 当前按状态计数。",
            tuple(
                Sample("platform_parse_tasks", count, {"status": status})
                for status, count in counts
            ),
        ),
    )


def _llm_families(snapshot: TableSnapshot) -> tuple[Family, ...]:
    status_rows = sorted(snapshot.llm_counts.items())
    return (
        Family(
            "platform_llm_calls_24h",
            "gauge",
            "最近 24h LLM 调用按状态计数。",
            tuple(
                Sample("platform_llm_calls_24h", count, {"status": status})
                for status, count in status_rows
            ),
        ),
        Family(
            "platform_llm_tokens_24h",
            "gauge",
            "最近 24h LLM 输入+输出 token 总量。",
            (Sample("platform_llm_tokens_24h", snapshot.llm_tokens),),
        ),
        Family(
            "platform_llm_cost_credits_24h",
            "gauge",
            "最近 24h 已计价 LLM 成本（credits）。",
            (Sample("platform_llm_cost_credits_24h", snapshot.llm_credits),),
        ),
        Family(
            "platform_llm_unpriced_calls_24h",
            "gauge",
            "最近 24h 未计价（cost_credits IS NULL）的调用数。",
            (Sample("platform_llm_unpriced_calls_24h", snapshot.llm_unpriced),),
        ),
    )


def _agent_families(snapshot: TableSnapshot) -> tuple[Family, ...]:
    status_counts = dict(snapshot.agent_counts)
    task_total = sum(status_counts.values())
    task_failed = status_counts.get("failed", 0) + status_counts.get(
        "audit_failed", 0
    )
    denominator = task_total + snapshot.llm_total
    ratio = (
        (task_failed + snapshot.llm_failed) / denominator if denominator else 0.0
    )
    return (
        Family(
            "platform_agent_tasks_24h",
            "gauge",
            "最近 24h agent_tasks 按状态计数。",
            tuple(
                Sample("platform_agent_tasks_24h", count, {"status": status})
                for status, count in sorted(status_counts.items())
            ),
        ),
        Family(
            "platform_errors_24h",
            "gauge",
            "最近 24h 失败来源计数（source=agent_task / llm_call）。",
            (
                Sample("platform_errors_24h", task_failed, {"source": "agent_task"}),
                Sample(
                    "platform_errors_24h",
                    snapshot.llm_failed,
                    {"source": "llm_call"},
                ),
            ),
        ),
        Family(
            "platform_error_ratio_24h",
            "gauge",
            "最近 24h 失败数 / 总执行数（无样本时为 0）。",
            (Sample("platform_error_ratio_24h", round(ratio, 6)),),
        ),
        Family(
            "platform_confirmations",
            "gauge",
            "pending_confirmations 当前按状态计数。",
            tuple(
                Sample(
                    "platform_confirmations",
                    count,
                    {"status": status},
                )
                for status, count in sorted(snapshot.confirmation_counts.items())
            ),
        ),
        Family(
            "platform_workflow_awaiting_approval",
            "gauge",
            "当前停在 awaiting_approval 的工作流步骤数（可 resume 的断点）。",
            (Sample("platform_workflow_awaiting_approval", snapshot.awaiting_approval),),
        ),
    )



async def collect_db(db: Database) -> tuple[Family, ...]:
    """``platform_db_up`` + ping latency; a broken DB reports 0, never raises."""

    started = time.perf_counter()
    try:
        up = await asyncio.wait_for(db.ping(), timeout=2.0)
    except Exception:  # noqa: BLE001 - a probe must not make /metrics fail
        up = False
    elapsed = time.perf_counter() - started
    return (
        Family("platform_db_up", "gauge", "数据库可达性：1=ok，0=不可用。", (Sample("platform_db_up", 1 if up else 0),)),
        Family(
            "platform_db_ping_seconds",
            "gauge",
            "最近一次数据库 ping 的耗时（秒）。",
            (Sample("platform_db_ping_seconds", round(elapsed, 6)),),
        ),
    )


def collect_modules(rows: Iterable[Mapping[str, Any]]) -> tuple[Family, ...]:
    """Registry view: module count + per-module started flag."""

    items = list(rows)
    started_samples = tuple(
        Sample(
            "platform_module_started",
            1 if item.get("started") else 0,
            {"module": str(item.get("name") or "unknown")},
        )
        for item in items
    )
    return (
        Family(
            "platform_modules_total",
            "gauge",
            "已发现模块数。",
            (Sample("platform_modules_total", len(items)),),
        ),
        Family(
            "platform_module_started",
            "gauge",
            "每个模块是否完成 startup（1/0）。",
            started_samples,
        ),
    )


async def collect_worker(db: Database, *, now: datetime | None = None) -> tuple[Family, ...]:
    """Worker heartbeat = newest ``parse_tasks.updated_at`` (P0-14)."""

    moment = now or datetime.now(UTC)
    snapshot = await collect_table_snapshot(db, now=moment)
    return _worker_families(snapshot, moment)


async def collect_llm(db: Database, *, now: datetime | None = None) -> tuple[Family, ...]:
    """LLM call counts / tokens / credits over the trailing 24h (P0-14)."""

    snapshot = await collect_table_snapshot(db, now=now)
    return _llm_families(snapshot)


async def collect_agent_activity(
    db: Database,
    *,
    now: datetime | None = None,
) -> tuple[Family, ...]:
    """Agent task status split, error ratio, approval backlog, parked workflows."""

    snapshot = await collect_table_snapshot(db, now=now)
    return _agent_families(snapshot)


def collect_backup(state_path: str | None = None) -> tuple[Family, ...]:
    """Optional backup freshness metrics (state file written by ``scripts/backup.py``)."""

    path = state_path or os.environ.get("APP_BACKUP_STATE_FILE", "")
    timestamp = 0.0
    count = 0
    if path:
        try:
            import json

            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
            timestamp = float(payload.get("last_success_at_epoch") or 0.0)
            count = int(payload.get("kept") or 0)
        except (OSError, ValueError, TypeError):
            timestamp, count = 0.0, 0
    return (
        Family(
            "platform_backup_last_success_timestamp_seconds",
            "gauge",
            "最近一次成功备份的时间（epoch 秒）；0 表示没有状态文件。",
            (Sample("platform_backup_last_success_timestamp_seconds", timestamp),),
        ),
        Family(
            "platform_backup_kept_files",
            "gauge",
            "备份目录里保留的快照份数。",
            (Sample("platform_backup_kept_files", count),),
        ),
    )


async def collect_all(
    db: Database,
    *,
    modules: Iterable[Mapping[str, Any]] = (),
    backup_state_path: str | None = None,
    now: datetime | None = None,
) -> str:
    """Collect every family and render the exposition body (never raises).

    N+1 修复后整条 ``/metrics`` 只有 3 条 SQL：``collect_db`` 的 ping（1 条）+
    ``collect_table_snapshot`` 的聚合（同一会话 2 条），全部表聚合共用这个快照。
    """

    families: list[Family] = list(REQUEST_METRICS.families())
    families.extend(collect_modules(modules))
    families.extend(collect_backup(backup_state_path))
    try:
        families.extend(await collect_db(db))
    except Exception:  # noqa: BLE001 - a probe failure must not blank /metrics
        families.append(
            Family("platform_db_up", "gauge", "数据库可达性：1=ok，0=不可用。", (Sample("platform_db_up", 0),))
        )
    moment = now or datetime.now(UTC)
    try:
        snapshot = await collect_table_snapshot(db, now=moment)
    except Exception:  # noqa: BLE001 - 表聚合失败只丢这组指标
        snapshot = None
    if snapshot is not None:
        families.extend(_worker_families(snapshot, moment))
        families.extend(_llm_families(snapshot))
        families.extend(_agent_families(snapshot))
    return render_exposition(families)


__all__ = [
    "CONTENT_TYPE",
    "DEFAULT_BUCKETS",
    "Family",
    "REQUEST_METRICS",
    "RequestMetrics",
    "Sample",
    "TableSnapshot",
    "collect_agent_activity",
    "collect_all",
    "collect_backup",
    "collect_db",
    "collect_llm",
    "collect_modules",
    "collect_table_snapshot",
    "collect_worker",
    "escape_label",
    "format_value",
    "render_exposition",
]