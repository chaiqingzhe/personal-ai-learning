"""Growth overview / report / snapshot rebuild (12.3 / 2786).

``platform`` must not import other modules' internals (``check_boundaries``), so
the three external tables it reads are declared below as **read-only** Core
mirrors — the same pattern as ``PII_SCRUB_LOGS`` in ``api.py``. Every statement
against those mirrors is a ``SELECT``. The only write path is :func:`rebuild`
into ``platform``'s own ``growth_snapshots``; ``build_overview`` /
``build_report`` never write.

切日与口径（窗口都是半开区间 ``[start, stop)``）:

* 时区 Asia/Shanghai 切日，落库比较一律 UTC（SQLite 的 ``DateTime`` 读回是
  naive，统一按 UTC 归一）。
* ``period=day``   → ``end`` 当日 00:00 起 1 天。
* ``period=week``  → 含 ``end`` 的那一周，周一开始 00:00 起，到 ``end`` 当日
  24:00 止（未来日自然没有数据）。
* ``period=month`` → ``end`` 所在月 1 日 00:00 起，到 ``end`` 当日 24:00 止。
* ``tasks.planned`` = 窗内 ``created_at`` 的任务数；``tasks.done`` = 同一批任务
  中 ``status='done'`` 的数量；``tasks.avg_minutes`` = 这些已完成任务的
  ``completed_at − created_at`` 均值（分钟）；``tasks.used_minutes`` 取自账号级
  ``capacity_ledger`` 在窗口日历日上的合计。
* ``mastery`` 是账号级现状（``user_knowledge_states`` 无 ``space_id``），
  ``mastery_prob`` 按 Beta 后验在读取时懒衰减派生（与 attempts 估计器同公式，
  平台侧只做只读派生，不回写状态）。
* ``top_gains`` 与**窗口前一条同 period 快照**对比 ``mastery_points``：只报告
  提升（``delta > 0``）的知识点，按 ``delta`` 降序取前 5；没有历史快照（或旧
  快照 payload 没有逐点掌握度）→ ``[]``。
* ``rebuild`` 把 ``build_overview(include_mastery_points=True)`` 的 payload 写入
  本模块自己的 ``growth_snapshots``（唯一键 ``user_id + period_type +
  period_start``，幂等 upsert）。``growth_snapshots`` 是**账号级**行（表上没有
  ``space_id``），同一个账号在同一周期重复 rebuild 只会更新同一行；payload 的
  ``evidence`` / ``tasks`` 仍按调用方 space 汇总。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    Uuid,
    case,
    func,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.estimator import MasteryLevel
from app.kernel.contracts.evidence import EvidenceType
from app.kernel.db.database import Database
from app.modules.platform.models import GrowthSnapshot
from app.modules.platform.queries import clamp, iso

try:  # pragma: no cover - Windows 上没有 tzdata 时回落到等价的固定偏移
    from zoneinfo import ZoneInfo

    SHANGHAI_TZ: Any = ZoneInfo("Asia/Shanghai")
except Exception:  # noqa: BLE001 - Asia/Shanghai 自 1991 年起无夏令时，+08:00 精确
    SHANGHAI_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")

PERIOD_TYPES = ("day", "week", "month")

#: ``growth_snapshots.payload`` 的版本号（v2 起 payload 含 ``mastery_points``）。
SNAPSHOT_SCHEMA_VERSION = 2

#: ``top_gains`` 最多返回的知识点个数。
GAIN_LIMIT = 5

#: 证据类型全集：空窗口也要给出全 0 桶，前端无需区分「没有这个键」。
EVIDENCE_CODES = tuple(item.value for item in EvidenceType)
MASTERY_CODES = tuple(item.value for item in MasteryLevel)

#: 「薄弱」判定：掌握度低于该阈值且独立样本数达标（与报告建议同一口径）。
WEAK_MASTERY_THRESHOLD = 0.4
WEAK_MIN_INDEPENDENT = 2
WEAK_POINT_LIMIT = 5

#: 连续学习天数最多回看的天数与行数上限（只为了回答"连续几天"）。
STREAK_LOOKBACK_DAYS = 90
STREAK_MAX_ROWS = 5000

_EPS = 1e-9

# ---------------------------------------------------------------------------
# Read-only Core mirrors (never used for writes, never on Base.metadata)
# ---------------------------------------------------------------------------
ATTEMPT_EVENTS = Table(
    "attempt_events",
    MetaData(),
    Column("attempt_id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True), nullable=False),
    Column("user_id", Uuid(as_uuid=True), nullable=False),
    Column("question_id", Uuid(as_uuid=True), nullable=False),
    Column("knowledge_point_id", Uuid(as_uuid=True), nullable=True),
    Column("evidence_type", String(2), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

#: 每个薄弱点/进步条目最多回挂几次作答（用于「报告 → 那次作答」追溯）。
ATTEMPT_LINK_LIMIT = 5

USER_KNOWLEDGE_STATES = Table(
    "user_knowledge_states",
    MetaData(),
    Column("user_id", Uuid(as_uuid=True), primary_key=True),
    Column("knowledge_point_id", Uuid(as_uuid=True), primary_key=True),
    Column("evid_a", Float, nullable=False),
    Column("evid_b", Float, nullable=False),
    Column("as_of", DateTime(timezone=True), nullable=False),
    Column("prior_alpha", Float, nullable=False),
    Column("prior_beta", Float, nullable=False),
    Column("half_life_days", Float, nullable=False),
    Column("independent_sample_count", Integer, nullable=False),
    Column("mastery_level", String(16), nullable=False),
)

TASKS = Table(
    "tasks",
    MetaData(),
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True), nullable=False),
    Column("user_id", Uuid(as_uuid=True), nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("completed_at", DateTime(timezone=True), nullable=True),
)

CAPACITY_LEDGER = Table(
    "capacity_ledger",
    MetaData(),
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("user_id", Uuid(as_uuid=True), nullable=False),
    Column("day", Date, nullable=False),
    Column("used_minutes", Integer, nullable=False),
)


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------
def as_utc(value: datetime) -> datetime:
    """把任意 datetime 归一为 UTC aware；naive 视为已经是 UTC。"""

    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def days_between(later: datetime, earlier: datetime) -> float:
    """``later - earlier`` 的天数（负数归零），用于衰减计算。"""

    delta = as_utc(later) - as_utc(earlier)
    return max(0.0, delta.total_seconds() / 86400.0)


def decay_factor(delta_days: float, half_life_days: float) -> float:
    """``λ(Δ) = 2^(−Δ/H)``；``Δ = H`` 时为 0.5，``Δ <= 0`` 时为 1。"""

    if delta_days <= 0.0:
        return 1.0
    if half_life_days <= 0.0:
        return 0.0
    return 2.0 ** (-delta_days / half_life_days)


def mastery_probability(
    *,
    evid_a: float,
    evid_b: float,
    as_of: datetime | None,
    prior_alpha: float,
    prior_beta: float,
    half_life_days: float,
    now: datetime,
) -> float:
    """读时派生 ``mastery_prob``（Beta 后验均值，先验不衰减）。"""

    factor = (
        1.0 if as_of is None else decay_factor(days_between(now, as_of), half_life_days)
    )
    alpha = max(prior_alpha + float(evid_a) * factor, _EPS)
    beta = max(prior_beta + float(evid_b) * factor, _EPS)
    return alpha / (alpha + beta)


def coerce_end_date(value: date | datetime | str | None) -> date:
    """``end`` 参数归一为 Asia/Shanghai 的日历日（缺省今天）。"""

    if value is None:
        return datetime.now(SHANGHAI_TZ).date()
    if isinstance(value, datetime):
        return as_utc(value).astimezone(SHANGHAI_TZ).date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def resolve_window(
    period: str,
    end_date: date | datetime | str | None = None,
) -> tuple[datetime, datetime]:
    """返回 ``[start, stop)``（Asia/Shanghai aware）。

    ``day`` 只看 ``end`` 当日；``week`` 从周一开始；``month`` 从当月 1 日开始；
    三者都在 ``end`` 当日 24:00 结束（``end`` 是最后一个计入的日子）。
    """

    if period not in PERIOD_TYPES:
        raise ValueError(f"period 必须是 {', '.join(PERIOD_TYPES)} 之一")
    end_day = coerce_end_date(end_date)
    if period == "day":
        first_day = end_day
    elif period == "week":
        # weekday(): 周一 = 0 → 回退到本周周一 00:00。
        first_day = end_day - timedelta(days=end_day.weekday())
    else:
        first_day = end_day.replace(day=1)
    start = datetime.combine(first_day, time.min, tzinfo=SHANGHAI_TZ)
    stop = datetime.combine(end_day, time.min, tzinfo=SHANGHAI_TZ) + timedelta(days=1)
    return start, stop


def _iso_local(value: datetime) -> str:
    return value.astimezone(SHANGHAI_TZ).isoformat()


def _attempt_filters(
    user_id: UUID,
    start: datetime,
    stop: datetime,
    space_id: UUID | None,
) -> list[Any]:
    conditions = [
        ATTEMPT_EVENTS.c.user_id == user_id,
        ATTEMPT_EVENTS.c.created_at >= start,
        ATTEMPT_EVENTS.c.created_at < stop,
    ]
    if space_id is not None:
        # tenant 过滤永远显式：跨 space 的同账号事件不得计入本 space 概览。
        conditions.append(ATTEMPT_EVENTS.c.space_id == space_id)
    return conditions


# ---------------------------------------------------------------------------
# Aggregations
# ---------------------------------------------------------------------------
async def _evidence(
    session: AsyncSession,
    user_id: UUID,
    start: datetime,
    stop: datetime,
    space_id: UUID | None,
) -> dict[str, int]:
    statement = (
        select(
            ATTEMPT_EVENTS.c.evidence_type.label("evidence_type"),
            func.count().label("row_count"),
        )
        .where(*_attempt_filters(user_id, start, stop, space_id))
        .group_by(ATTEMPT_EVENTS.c.evidence_type)
        .order_by(ATTEMPT_EVENTS.c.evidence_type)
    )
    rows = (await session.execute(statement)).all()
    by_type = {code: 0 for code in EVIDENCE_CODES}
    for row in rows:
        code = str(row.evidence_type)
        by_type[code] = by_type.get(code, 0) + int(row.row_count or 0)
    return by_type


async def _mastery(
    session: AsyncSession,
    user_id: UUID,
    now: datetime,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 ``(summary, weak_points, mastery_points)``。

    ``mastery_points`` 是逐知识点现状（快照落库与 ``top_gains`` 对比用），按
    ``knowledge_point_id`` 排序以保证 payload 稳定、diff 友好。
    """

    statement = select(
        USER_KNOWLEDGE_STATES.c.knowledge_point_id,
        USER_KNOWLEDGE_STATES.c.evid_a,
        USER_KNOWLEDGE_STATES.c.evid_b,
        USER_KNOWLEDGE_STATES.c.as_of,
        USER_KNOWLEDGE_STATES.c.prior_alpha,
        USER_KNOWLEDGE_STATES.c.prior_beta,
        USER_KNOWLEDGE_STATES.c.half_life_days,
        USER_KNOWLEDGE_STATES.c.independent_sample_count,
        USER_KNOWLEDGE_STATES.c.mastery_level,
    ).where(USER_KNOWLEDGE_STATES.c.user_id == user_id)
    rows = (await session.execute(statement)).all()

    level_counts = {code: 0 for code in MASTERY_CODES}
    probabilities: list[float] = []
    weak: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []
    for row in rows:
        level = str(row.mastery_level)
        level_counts[level] = level_counts.get(level, 0) + 1
        prob = mastery_probability(
            evid_a=float(row.evid_a or 0.0),
            evid_b=float(row.evid_b or 0.0),
            as_of=row.as_of,
            prior_alpha=float(row.prior_alpha or 0.0),
            prior_beta=float(row.prior_beta or 0.0),
            half_life_days=float(row.half_life_days or 0.0),
            now=now,
        )
        probabilities.append(prob)
        n_independent = int(row.independent_sample_count or 0)
        point = {
            "knowledge_point_id": str(row.knowledge_point_id),
            "mastery_prob": round(prob, 6),
            "mastery_level": level,
            "independent_sample_count": n_independent,
        }
        points.append(point)
        if prob < WEAK_MASTERY_THRESHOLD and n_independent >= WEAK_MIN_INDEPENDENT:
            weak.append(dict(point))
    weak.sort(key=lambda item: (item["mastery_prob"], item["knowledge_point_id"]))
    points.sort(key=lambda item: item["knowledge_point_id"])
    summary = {
        "count": len(probabilities),
        "avg_mastery_prob": (
            round(sum(probabilities) / len(probabilities), 6) if probabilities else 0.0
        ),
        "level_counts": level_counts,
    }
    return summary, weak[:WEAK_POINT_LIMIT], points


async def _tasks(
    session: AsyncSession,
    user_id: UUID,
    start: datetime,
    stop: datetime,
    space_id: UUID | None,
) -> dict[str, Any]:
    conditions = [
        TASKS.c.user_id == user_id,
        TASKS.c.created_at >= start,
        TASKS.c.created_at < stop,
    ]
    if space_id is not None:
        conditions.append(TASKS.c.space_id == space_id)

    counts = (
        await session.execute(
            select(
                func.count().label("planned"),
                func.coalesce(
                    func.sum(case((TASKS.c.status == "done", 1), else_=0)), 0
                ).label("done"),
            ).where(*conditions)
        )
    ).one()

    done_rows = (
        await session.execute(
            select(TASKS.c.created_at, TASKS.c.completed_at).where(
                *conditions, TASKS.c.status == "done"
            )
        )
    ).all()
    durations = [
        (as_utc(row.completed_at) - as_utc(row.created_at)).total_seconds() / 60.0
        for row in done_rows
        if row.completed_at is not None and row.created_at is not None
    ]
    return {
        "planned": int(counts.planned or 0),
        "done": int(counts.done or 0),
        "avg_minutes": round(sum(durations) / len(durations), 2) if durations else 0.0,
    }


async def _used_minutes(
    session: AsyncSession,
    user_id: UUID,
    first_day: date,
    last_day: date,
) -> int:
    statement = select(
        func.coalesce(func.sum(CAPACITY_LEDGER.c.used_minutes), 0)
    ).where(
        CAPACITY_LEDGER.c.user_id == user_id,
        CAPACITY_LEDGER.c.day >= first_day,
        CAPACITY_LEDGER.c.day <= last_day,
    )
    return int((await session.execute(statement)).scalar_one() or 0)


async def _streak_days(
    session: AsyncSession,
    user_id: UUID,
    last_day: date,
    stop: datetime,
    space_id: UUID | None,
) -> int:
    """从 ``last_day`` 往前数连续「有作答」的日历日数。"""

    first_day = last_day - timedelta(days=STREAK_LOOKBACK_DAYS - 1)
    since = datetime.combine(first_day, time.min, tzinfo=SHANGHAI_TZ)
    conditions = [
        ATTEMPT_EVENTS.c.user_id == user_id,
        ATTEMPT_EVENTS.c.created_at >= as_utc(since),
        ATTEMPT_EVENTS.c.created_at < stop,
    ]
    if space_id is not None:
        conditions.append(ATTEMPT_EVENTS.c.space_id == space_id)
    rows = (
        await session.execute(
            select(ATTEMPT_EVENTS.c.created_at)
            .where(*conditions)
            .order_by(ATTEMPT_EVENTS.c.created_at.desc())
            .limit(STREAK_MAX_ROWS)
        )
    ).scalars()
    active_days = {as_utc(value).astimezone(SHANGHAI_TZ).date() for value in rows}

    streak = 0
    cursor = last_day
    while cursor in active_days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


# ---------------------------------------------------------------------------
# Growth deltas (top_gains)
# ---------------------------------------------------------------------------
async def previous_snapshot(
    session: AsyncSession,
    user_id: UUID,
    period_type: str,
    window_start: datetime,
) -> GrowthSnapshot | None:
    """最近一条「同 period、且在本窗口之前」的账号级快照（没有则 ``None``）。"""

    statement = (
        select(GrowthSnapshot)
        .where(
            GrowthSnapshot.user_id == user_id,
            GrowthSnapshot.period_type == period_type,
            # 当前窗口自己的快照不算基线（period_start 相等 → 严格小于排除）。
            GrowthSnapshot.period_start < as_utc(window_start),
        )
        .order_by(GrowthSnapshot.period_start.desc())
        .limit(1)
    )
    return await session.scalar(statement)


def compute_top_gains(
    mastery_points: list[dict[str, Any]],
    baseline_payload: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """当前逐点掌握度 − 基线快照逐点掌握度，只留提升，按 delta 降序取前 5。

    基线 payload 没有 ``mastery_points``（V1 空壳 / 旧 schema）时视为「无历史」，
    返回 ``[]`` —— 与「没有快照」同一口径，不猜基线。
    """

    if not baseline_payload:
        return []
    baseline: dict[str, float] = {}
    for item in baseline_payload.get("mastery_points") or []:
        if not isinstance(item, dict):
            continue
        key = item.get("knowledge_point_id")
        try:
            baseline[str(key)] = float(item["mastery_prob"])
        except (KeyError, TypeError, ValueError):
            continue
    gains: list[dict[str, Any]] = []
    for point in mastery_points:
        key = str(point["knowledge_point_id"])
        previous = baseline.get(key)
        if previous is None:
            continue
        delta = float(point["mastery_prob"]) - previous
        if delta <= 0.0:
            continue  # 只报告进步；退步不写进 top_gains
        gains.append(
            {
                "knowledge_point_id": key,
                "delta": round(delta, 6),
                "previous_mastery_prob": round(previous, 6),
                "mastery_prob": round(float(point["mastery_prob"]), 6),
                "mastery_level": str(point.get("mastery_level") or ""),
                "independent_sample_count": int(
                    point.get("independent_sample_count") or 0
                ),
            }
        )
    gains.sort(key=lambda item: (-item["delta"], item["knowledge_point_id"]))
    return gains[:GAIN_LIMIT]


async def _attempt_links(
    session: AsyncSession,
    user_id: UUID,
    points: list[dict[str, Any]],
    start: datetime,
    stop: datetime,
    space_id: UUID | None,
) -> dict[str, list[str]]:
    """把薄弱点/进步条目回挂到具体作答（``attempt_id``），供前端点开核对。

    优先取**本期窗口内**的作答；窗口内没有时退回该知识点最近一次作答（仍限本人 +
    本 space），这样「本期没练但知识点薄弱」也能点回上次那条证据。每条最多
    ``ATTEMPT_LINK_LIMIT`` 个，按时间倒序。
    """

    ids = []
    for item in points:
        raw = item.get("knowledge_point_id")
        if raw:
            try:
                ids.append(UUID(str(raw)))
            except ValueError:
                continue
    if not ids:
        return {}

    def _query(conditions: list[Any]) -> Any:
        return (
            select(
                ATTEMPT_EVENTS.c.knowledge_point_id,
                ATTEMPT_EVENTS.c.attempt_id,
                ATTEMPT_EVENTS.c.question_id,
                ATTEMPT_EVENTS.c.evidence_type,
                ATTEMPT_EVENTS.c.created_at,
            )
            .where(*conditions)
            .order_by(ATTEMPT_EVENTS.c.created_at.desc())
        )

    base = [
        ATTEMPT_EVENTS.c.user_id == user_id,
        ATTEMPT_EVENTS.c.knowledge_point_id.in_(ids),
    ]
    if space_id is not None:
        base.append(ATTEMPT_EVENTS.c.space_id == space_id)

    links: dict[str, list[dict[str, Any]]] = {}
    for with_window in (True, False):
        missing = [kp for kp in ids if str(kp) not in links]
        if not missing:
            break
        conditions = [*base, ATTEMPT_EVENTS.c.knowledge_point_id.in_(missing)]
        if with_window:
            conditions.extend(
                [ATTEMPT_EVENTS.c.created_at >= start, ATTEMPT_EVENTS.c.created_at < stop]
            )
        rows = (await session.execute(_query(conditions))).all()
        for row in rows:
            key = str(row.knowledge_point_id)
            bucket = links.setdefault(key, [])
            if len(bucket) >= ATTEMPT_LINK_LIMIT:
                continue
            if any(entry["attempt_id"] == str(row.attempt_id) for entry in bucket):
                continue
            bucket.append(
                {
                    "attempt_id": str(row.attempt_id),
                    "question_id": str(row.question_id),
                    "evidence_type": str(row.evidence_type),
                    "created_at": iso(as_utc(row.created_at)),
                }
            )
    return links


def _attach_attempts(
    items: list[dict[str, Any]], links: dict[str, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """给每条薄弱点/进步追加 ``attempts``（无证据 → 空数组，不省略键）。"""

    for item in items:
        item["attempts"] = list(links.get(str(item.get("knowledge_point_id")), []))
    return items


async def _top_gains(
    session: AsyncSession,
    user_id: UUID,
    period_type: str,
    window_start: datetime,
    mastery_points: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not mastery_points:
        return []
    baseline = await previous_snapshot(session, user_id, period_type, window_start)
    if baseline is None:
        return []
    return compute_top_gains(mastery_points, baseline.payload)


# ---------------------------------------------------------------------------
# Public aggregators
# ---------------------------------------------------------------------------
async def build_overview(
    session: AsyncSession,
    user_id: UUID,
    period: str,
    end_date: date | datetime | str | None = None,
    *,
    space_id: UUID | None = None,
    now: datetime | None = None,
    include_mastery_points: bool = False,
) -> dict[str, Any]:
    """读-only 聚合单个用户在当前 space 的成长概览。

    ``space_id`` 缺省时只按 ``user_id`` 过滤（账号级调用）；传了则额外限定
    ``attempt_events`` / ``tasks`` 的 tenant，永不跨 space 汇总。

    ``include_mastery_points=True`` 时额外返回逐知识点掌握度（``mastery_points``）
    供 ``rebuild`` 落快照；HTTP 响应不含该字段（response_model 会丢弃）。
    """

    start_local, stop_local = resolve_window(period, end_date)
    start_utc, stop_utc = as_utc(start_local), as_utc(stop_local)
    moment = as_utc(now) if now is not None else datetime.now(UTC)

    by_type = await _evidence(session, user_id, start_utc, stop_utc, space_id)
    mastery, weak_points, mastery_points = await _mastery(session, user_id, moment)
    tasks = await _tasks(session, user_id, start_utc, stop_utc, space_id)
    last_day = (stop_local - timedelta(days=1)).date()
    tasks["used_minutes"] = await _used_minutes(
        session, user_id, start_local.date(), last_day
    )
    streak = await _streak_days(session, user_id, last_day, stop_utc, space_id)
    top_gains = await _top_gains(
        session, user_id, period, start_local, mastery_points
    )
    # 追溯：给薄弱点与进步条目回挂具体作答 ID（缺失 → 空数组，不是 null）。
    links = await _attempt_links(
        session, user_id, [*weak_points, *top_gains], start_utc, stop_utc, space_id
    )
    _attach_attempts(weak_points, links)
    _attach_attempts(top_gains, links)

    overview: dict[str, Any] = {
        "period": period,
        "start": _iso_local(start_local),
        "end": _iso_local(stop_local),
        "evidence": {
            "total": sum(by_type.values()),
            "by_type": by_type,
        },
        "mastery": mastery,
        "tasks": tasks,
        "streak_days": streak,
        "weak_points": weak_points,
        # 与「窗口前一条同 period 快照」的逐点掌握度差值；无历史 → []。
        "top_gains": top_gains,
        "snapshot_at": iso(moment),
    }
    if include_mastery_points:
        overview["mastery_points"] = mastery_points
    return overview


def build_suggestions(overview: dict[str, Any]) -> list[str]:
    """确定性的报告建议：薄弱点优先，其次节奏与计划完成度。"""

    suggestions: list[str] = []
    weak_points = overview.get("weak_points") or []
    if weak_points:
        ids = "、".join(item["knowledge_point_id"] for item in weak_points[:3])
        suggestions.append(
            f"有 {len(weak_points)} 个知识点掌握度低于 {WEAK_MASTERY_THRESHOLD}"
            f"（独立样本≥{WEAK_MIN_INDEPENDENT}），建议优先复习：{ids}"
        )

    evidence_total = int((overview.get("evidence") or {}).get("total") or 0)
    if evidence_total == 0:
        suggestions.append("本周期没有作答记录，建议先完成一轮练习以积累证据。")

    tasks = overview.get("tasks") or {}
    planned = int(tasks.get("planned") or 0)
    done = int(tasks.get("done") or 0)
    if planned > done:
        suggestions.append(f"本周期计划 {planned} 个任务，已完成 {done} 个，建议补齐未完成任务。")

    streak = int(overview.get("streak_days") or 0)
    if streak >= 3:
        suggestions.append(f"已连续 {streak} 天学习，保持当前节奏。")
    return suggestions


async def build_report(
    session: AsyncSession,
    user_id: UUID,
    period: str,
    end_date: date | datetime | str | None = None,
    *,
    space_id: UUID | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """:func:`build_overview` + ``suggestions``（只读，不写库）。"""

    overview = await build_overview(
        session,
        user_id,
        period,
        end_date,
        space_id=space_id,
        now=now,
    )
    overview["suggestions"] = build_suggestions(overview)
    return overview


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------
async def list_snapshots(
    db: Database,
    *,
    user_id: UUID | None,
    period_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """账号级快照列表（按 ``period_start`` 倒序）；``period_start`` 用 UTC ISO。

    真实数据行由 :func:`rebuild` 写入；``payload`` 原样返回（含逐点掌握度），
    前端/运营可以直接核对某次 rebuild 的聚合口径。
    """

    limit, offset = clamp(limit, offset)
    statement = select(GrowthSnapshot)
    if user_id is not None:
        statement = statement.where(GrowthSnapshot.user_id == user_id)
    if period_type:
        statement = statement.where(GrowthSnapshot.period_type == period_type)
    statement = (
        statement.order_by(GrowthSnapshot.period_start.desc())
        .limit(limit)
        .offset(offset)
    )
    async with db.session() as session:
        rows = (await session.scalars(statement)).all()
    return [
        {
            "id": str(row.id),
            "user_id": str(row.user_id),
            "period_type": row.period_type,
            "period_start": iso(row.period_start),
            "payload": row.payload,
            "schema_version": row.schema_version,
            "created_at": iso(row.created_at),
        }
        for row in rows
    ]


def _resolve_rebuild_window(
    period_type: str,
    start: date | datetime | str | None,
    end: date | datetime | str | None,
) -> tuple[datetime, datetime]:
    """把 ``(period, start?, end?)`` 归一为 ``[window_start, window_stop)``。

    * ``end`` 决定「哪个周期」；只给 ``start`` 时以它为锚点；都不给用今天。
    * ``start`` 若给出，必须是该周期的第一天（``week`` = 周一、``month`` = 1 日），
      只做显式校验，不再二次收缩窗口 —— 窗口永远由 period 语义唯一决定。
    """

    if period_type not in PERIOD_TYPES:
        raise ValueError(f"period_type 必须是 {', '.join(PERIOD_TYPES)} 之一")
    anchor = end if end is not None else start
    window_start, window_stop = resolve_window(period_type, anchor)
    if start is not None:
        start_day = coerce_end_date(start)
        if datetime.combine(start_day, time.min, tzinfo=SHANGHAI_TZ) != window_start:
            raise ValueError(
                f"start 必须是 {period_type} 周期的第一天（week=周一、month=1 日）"
            )
    if start is not None and end is not None:
        if coerce_end_date(end) < coerce_end_date(start):
            raise ValueError("end 不能早于 start")
    return window_start, window_stop


async def rebuild(
    db: Database,
    *,
    user_id: UUID,
    period_type: str = "week",
    start: date | datetime | str | None = None,
    end: date | datetime | str | None = None,
    space_id: UUID | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """把某个周期的 growth 概览写进 ``growth_snapshots``（幂等 upsert）。

    聚合口径与 ``GET /growth/overview`` 完全一致：直接调用 :func:`build_overview`
    （``include_mastery_points=True``，payload 里额外带逐点掌握度，供 ``top_gains``
    对比）。唯一键是 ``(user_id, period_type, period_start)``，所以同一周期重复
    rebuild 是更新而不是插入 —— 返回的 ``created`` / ``updated`` 精确区分两种情形，
    ``total`` 是本次写入的行数（成功即 1）。

    ``start`` 非法（不是周期第一天）、``end < start``、``period_type`` 不在
    ``day/week/month`` 里都会抛 ``ValueError``，由 API 层映射成 422。
    """

    window_start, window_stop = _resolve_rebuild_window(period_type, start, end)
    last_day = (window_stop - timedelta(days=1)).date()
    moment = as_utc(now) if now is not None else datetime.now(UTC)
    period_start = as_utc(window_start)

    async with db.session() as session:
        payload = await build_overview(
            session,
            user_id,
            period_type,
            last_day,
            space_id=space_id,
            now=moment,
            include_mastery_points=True,
        )
        existing = await session.scalar(
            select(GrowthSnapshot).where(
                GrowthSnapshot.user_id == user_id,
                GrowthSnapshot.period_type == period_type,
                GrowthSnapshot.period_start == period_start,
            )
        )
        created = updated = 0
        if existing is None:
            snapshot = GrowthSnapshot(
                user_id=user_id,
                period_type=period_type,
                period_start=period_start,
                payload=payload,
                schema_version=SNAPSHOT_SCHEMA_VERSION,
            )
            session.add(snapshot)
            try:
                await session.flush()
            except IntegrityError:
                # 并发 rebuild（运维并发触发 / 多进程）：另一个事务刚插入同一键，
                # 幂等语义退化为更新，而不是把唯一约束暴露成 500。
                await session.rollback()
                snapshot = await session.scalar(
                    select(GrowthSnapshot).where(
                        GrowthSnapshot.user_id == user_id,
                        GrowthSnapshot.period_type == period_type,
                        GrowthSnapshot.period_start == period_start,
                    )
                )
                if snapshot is None:  # pragma: no cover - 冲突行随后又消失
                    raise
                snapshot.payload = payload
                snapshot.schema_version = SNAPSHOT_SCHEMA_VERSION
                updated = 1
            else:
                created = 1
        else:
            # 幂等：同一周期重算只覆盖 payload，不产生第二行。
            existing.payload = payload
            existing.schema_version = SNAPSHOT_SCHEMA_VERSION
            snapshot = existing
            updated = 1
        await session.flush()
        snapshot_id = snapshot.id

    return {
        "status": "ok",
        "user_id": str(user_id),
        "period_type": period_type,
        "period_start": iso(period_start),
        "period_start_local": _iso_local(window_start),
        "period_end_local": _iso_local(window_stop),
        "snapshot_id": str(snapshot_id),
        "created": created,
        "updated": updated,
        "total": created + updated,
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "generated_at": iso(moment),
    }


__all__ = [
    "GAIN_LIMIT",
    "PERIOD_TYPES",
    "SNAPSHOT_SCHEMA_VERSION",
    "WEAK_MASTERY_THRESHOLD",
    "WEAK_MIN_INDEPENDENT",
    "as_utc",
    "build_overview",
    "build_report",
    "build_suggestions",
    "coerce_end_date",
    "compute_top_gains",
    "days_between",
    "decay_factor",
    "list_snapshots",
    "mastery_probability",
    "previous_snapshot",
    "rebuild",
    "resolve_window",
]