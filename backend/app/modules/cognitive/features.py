"""证据与任务特征派生（纯计算，无 I/O，无第三方数值库）。

本文件是认知算法的**唯一特征来源**。三条硬约定：

1. **只读投影**：``EventView`` 是认知侧自建的事件视图，不 import
   ``attempts`` 内部实现。
2. **provenance 三态**：每个特征都标 ``parsed`` / ``fallback`` / ``absent``。
   ``fallback``（数据缺失）与 ``absent``（契约未暴露）**严格区分**。
3. **权重口径权威**：独立证据 = E1/E4/E5，权重按权威表。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Callable
from uuid import UUID

from app.modules.cognitive.censoring import CENSORING_VERSION
from app.modules.cognitive.enums import EVIDENCE_STAGE_BOUNDS, EvidenceStage

__all__ = [
    "ABSENT",
    "BehaviorFeatureBundle",
    "EVIDENCE_WEIGHT_BY_CODE",
    "EventView",
    "FALLBACK",
    "INDEPENDENT_CODES",
    "PARSED",
    "PatternStratum",
    "TaskFeatureBundle",
    "WEIGHTED_RATE_VERSION",
    "count_effective_evidence",
    "derive_behavior_features",
    "derive_evidence_stage",
    "derive_task_features",
    "weighted_accuracy",
    "wilson_interval",
]

PARSED = "parsed"
FALLBACK = "fallback"
ABSENT = "absent"

INDEPENDENT_CODES: frozenset[str] = frozenset({"E1", "E4", "E5"})

EVIDENCE_WEIGHT_BY_CODE: dict[str, float] = {
    "E1": 1.00,
    "E5": 0.95,
    "E4": 0.90,
    "E6": 0.85,
    "E2": 0.40,
    "E3": 0.20,
}

RECENT_WINDOW = 20

#: 证据衰减半衰期（天）。**待标定超参，不是事实**（任务书 9.0-8）。
#: 与 ``attempts/estimator.py`` 的 ``DEFAULT_HALF_LIFE_DAYS`` 对齐，便于跨口径比较。
#: 真正标定需要带真实时间戳的数据（``attempt_events`` 目前只有 ``created_at``）。
DEFAULT_HALF_LIFE_DAYS = 45.0


def decay_factor(delta_days: float, half_life_days: float) -> float:
    """``λ(Δ) = 2^(−Δ/H)``；``Δ <= 0`` 时返回 1.0。

    与 ``attempts.estimator.decay_factor`` 同一公式（此处独立实现，避免
    import 其他模块内部）。任务书 9.0-8 要求「时间衰减：半衰期为待标定参数，
    变更须版本化」——本函数即该要求的落地点。
    """

    if delta_days <= 0.0:
        return 1.0
    if half_life_days <= 0.0:
        return 0.0
    return 2.0 ** (-delta_days / half_life_days)

#: 加权比例口径版本。
#:
#: T5-③「提示降权」修复前：``past_completion_rate`` / ``recent_accuracy`` /
#: ``success_rate`` 都是**未加权的条数比例**，``_weight_of`` 算出的权重只进
#: ``effective_n``，不进任何比率——于是 E1(1.0) 与 E4(0.90)/E5(0.95) 对
#: ``p_done`` 的贡献完全相同，权重表在比率侧形同虚设。
#:
#: 修复后比率按 ``_weight_of`` 加权（缺失时回退权威表），并并入
#: ``feature_version``——因为比率语义变了，旧记录不可与新记录混算。
WEIGHTED_RATE_VERSION = "wrate-v1"


@dataclass(frozen=True, slots=True)
class EventView:
    """事件只读投影（认知侧自建，不依赖 attempts 内部实现）。"""

    event_id: UUID
    question_id: UUID
    knowledge_point_id: UUID | None
    evidence_type: str
    is_correct: bool
    hint_level: str
    duration_ms: int | None
    is_retest: bool
    created_at: datetime
    corrects_attempt_id: UUID | None = None
    evidence_weight: float | None = None
    weight_source: str | None = None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def decayed_weight(
    event: EventView,
    as_of: datetime | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> float:
    """证据权重 × 时间衰减。**与 ``count_effective_evidence`` 同口径**。

    为什么要统一：如果 ``effective_n`` 衰减而 ``past_completion_rate`` 不衰减，
    就是「有效样本只有 2.5 条，但率用全部 10 条算」的口径矛盾。
    """

    weight = _weight_of(event)
    if as_of is None:
        return weight
    delta_days = (
        _as_utc(as_of) - _as_utc(event.created_at)
    ).total_seconds() / 86400.0
    if delta_days <= 0.0:
        return weight
    return weight * decay_factor(delta_days, half_life_days)


def _weight_of(event: EventView) -> float:
    if event.evidence_weight is not None:
        try:
            return float(event.evidence_weight)
        except (TypeError, ValueError):
            pass
    code = (event.evidence_type or "").upper()
    return EVIDENCE_WEIGHT_BY_CODE.get(code, 0.0)


def weighted_accuracy(
    events: Sequence[EventView], *, default: float = 0.5
) -> tuple[float, float, float]:
    """按证据权重算成功率，返回 ``(率, 加权正确量, 加权总量)``。

    * 权重取 ``_weight_of``（``evidence_weight`` 优先，否则回退权威表）；
    * 加权总量为 0（空集，或全部权重为 0）时返回 ``default``；
      「无历史」用 0.5，行为分组用 0.0（没有加权样本就不编造成功率）；
    * **不**按 ``INDEPENDENT_CODES`` 过滤——调用方自行决定喂哪个子集。
    """

    weighted_ok = 0.0
    weighted_all = 0.0
    for event in events or ():
        weight = _weight_of(event)
        if weight <= 0.0:
            continue
        weighted_all += weight
        if event.is_correct:
            weighted_ok += weight
    if weighted_all <= 0.0:
        return default, weighted_ok, weighted_all
    return weighted_ok / weighted_all, weighted_ok, weighted_all


def count_effective_evidence(
    events: Sequence[EventView],
    *,
    as_of: datetime | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> tuple[int, float]:
    """返回 ``(条数, 权重和)``；只有 E1/E4/E5 计入。

    去重：若某事件 ``event_id`` 出现在别的事件的 ``corrects_attempt_id`` 里，
    说明它已被更正，不再计入。

    **时间衰减**（任务书 9.0-8）：给出 ``as_of`` 时，每条证据的权重按
    ``λ(Δ)=2^(−Δ/H)`` 衰减，``Δ = as_of − event.created_at``。
    不传 ``as_of`` 时退化为「不衰减」（向后兼容，但**不应**在生产路径使用）。

    为什么要修这条：此前本函数签名没有 ``as_of``，全仓无衰减实现，而
    ``features.py`` / ``task_completion.py`` 的文档都声称「含衰减」。
    实测 ``as_of`` 推后 90 天 ``effective_n`` 不变（10.0 → 10.0），
    「文档声称 ≠ 代码事实」。
    """

    superseded: set[UUID] = set()
    for event in events or ():
        if event.corrects_attempt_id is not None:
            superseded.add(event.corrects_attempt_id)

    count = 0
    weight_sum = 0.0
    for event in events or ():
        code = (event.evidence_type or "").upper()
        if code not in INDEPENDENT_CODES:
            continue
        if event.event_id in superseded:
            continue
        count += 1
        weight = _weight_of(event)
        if as_of is not None:
            delta_days = (
                _as_utc(as_of) - _as_utc(event.created_at)
            ).total_seconds() / 86400.0
            if delta_days > 0.0:
                weight *= decay_factor(delta_days, half_life_days)
        weight_sum += weight
    return count, weight_sum


def derive_evidence_stage(effective_n: float) -> EvidenceStage:
    """按 ``EVIDENCE_STAGE_BOUNDS`` 判定 S0-S4（**半开区间** ``[lower, upper)``）。

    必须用半开区间：``effective_n`` 是加权浮点数，闭区间会在整数边界之间留缝，
    让 15.5 之类的值掉进兜底分支被判成 S4（最充分）——方向性错误。
    """

    value = float(effective_n) if effective_n else 0.0
    if value < 0.0:
        value = 0.0
    for stage, lower, upper in EVIDENCE_STAGE_BOUNDS:
        if value >= lower and (upper is None or value < upper):
            return EvidenceStage(stage)
    return EvidenceStage.S4


@dataclass(frozen=True, slots=True)
class TaskFeatureBundle:
    """任务完成概率的特征向量 + provenance 三态。"""

    feature_version: str
    values: Mapping[str, float]
    provenance: Mapping[str, str]
    notes: tuple[str, ...] = ()
    n_effective: int = 0
    effective_n: float = 0.0
    evidence_stage: EvidenceStage = EvidenceStage.S0
    event_ids: tuple[UUID, ...] = ()

    def get(self, name: str, default: float = 0.0) -> float:
        return float(self.values.get(name, default))

    def is_absent(self, name: str) -> bool:
        return self.provenance.get(name) == ABSENT


@dataclass(frozen=True, slots=True)
class PatternStratum:
    """一个分组维度的统计结果。"""

    dimension: str
    stratum: str
    support_n: int
    success_rate: float
    avg_duration_minutes: float | None


@dataclass(frozen=True, slots=True)
class BehaviorFeatureBundle:
    """行为规律发现所需的四维统计。"""

    feature_version: str
    total_n: int
    overall_rate: float
    strata: tuple[PatternStratum, ...]
    provenance: Mapping[str, str] = field(default_factory=dict)
    notes: tuple[str, ...] = ()


def _hour_bucket(moment: datetime) -> str:
    hour = _as_utc(moment).hour
    if hour < 6:
        return "凌晨0-6"
    if hour < 12:
        return "上午6-12"
    if hour < 18:
        return "下午12-18"
    return "晚上18-24"


_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def derive_task_features(
    *,
    task_due_at: datetime | None,
    task_created_at: datetime | None,
    task_completed_at: datetime | None = None,
    task_status: str,
    task_type: str,
    events: Sequence[EventView],
    prior_rate: float | None,
    as_of: datetime,
) -> TaskFeatureBundle:
    """派生任务完成概率所需特征。

    =========================  ============================================
    特征                       缺数据时的行为
    =========================  ============================================
    ``due_urgency_hours``      ``due_at`` 缺失 -> ``absent`` + 0.0
    ``past_completion_rate``   无历史 -> ``fallback`` + prior_rate/0.5
    ``past_late_ratio``        无历史 -> ``fallback`` + 0.0
    ``recent_accuracy``        无近期证据 -> ``fallback`` + 0.5
    ``avg_duration_minutes``   无 duration_ms -> ``absent`` + 0.0
    ``n_effective``            恒 ``parsed``
    ``is_retest``              恒 ``parsed``
    =========================  ============================================

    ``past_completion_rate`` / ``recent_accuracy`` 自 ``wrate-v1`` 起按证据
    权重加权（见 :func:`weighted_accuracy`）；同时输出
    ``unweighted_completion_rate`` 以便审计加权前后的差异。
    ``past_late_ratio`` 保持未加权——它统计的是「慢」的**条数占比**，不是
    正确率，加权会把「一次慢的独立作答」和「一次慢的复测」混成不同口径。
    """

    moment = _as_utc(as_of)
    values: dict[str, float] = {}
    provenance: dict[str, str] = {}
    notes: list[str] = []

    if task_due_at is None:
        values["due_urgency_hours"] = 0.0
        provenance["due_urgency_hours"] = ABSENT
        notes.append("due_at 未暴露（Planning 无读取契约），due_urgency 置0.0")
    else:
        delta = (_as_utc(task_due_at) - moment).total_seconds() / 3600.0
        values["due_urgency_hours"] = max(-720.0, min(720.0, delta))
        provenance["due_urgency_hours"] = PARSED

    independent = [
        event
        for event in (events or ())
        if (event.evidence_type or "").upper() in INDEPENDENT_CODES
    ]
    if not independent:
        fallback_rate = 0.5 if prior_rate is None else float(prior_rate)
        values["past_completion_rate"] = max(0.0, min(1.0, fallback_rate))
        provenance["past_completion_rate"] = FALLBACK
        values["past_late_ratio"] = 0.0
        provenance["past_late_ratio"] = FALLBACK
        notes.append("无独立证据，完成率回退到 prior_rate 或 0.5")
    else:
        # T5-③ 修复：比率按证据权重加权，不再用未加权的条数比例。
        # 之前 ``correct / len(independent)`` 让 E1(1.0) 与 E4(0.90)/E5(0.95)
        # 对 p_done 的贡献完全相同，权重只在 effective_n 里生效。
        rate, weighted_ok, weighted_all = weighted_accuracy(independent)
        values["past_completion_rate"] = max(0.0, min(1.0, rate))
        provenance["past_completion_rate"] = PARSED
        unweighted = sum(1 for event in independent if event.is_correct) / len(
            independent
        )
        values["unweighted_completion_rate"] = unweighted
        provenance["unweighted_completion_rate"] = PARSED
        notes.append(
            f"正确率已按证据权重加权（{WEIGHTED_RATE_VERSION}）："
            f"加权 {rate:.3f} / 未加权 {unweighted:.3f}"
            f"（加权正确量 {weighted_ok:.3f} / 加权总量 {weighted_all:.3f}）"
        )
        if abs(unweighted - rate) > 0.1:
            direction = "下调" if rate < unweighted else "上调"
            notes.append(
                f"证据权重口径对完成率影响显著：加权 {rate:.3f} vs 未加权 "
                f"{unweighted:.3f}（{direction} {abs(unweighted - rate):.3f} > 0.1，"
                "低权重证据占比高）"
            )
        slow = [
            event
            for event in independent
            if event.duration_ms is not None and event.duration_ms > 45 * 60 * 1000
        ]
        with_duration = [
            event for event in independent if event.duration_ms is not None
        ]
        if with_duration:
            values["past_late_ratio"] = len(slow) / len(with_duration)
            provenance["past_late_ratio"] = PARSED
        else:
            values["past_late_ratio"] = 0.0
            provenance["past_late_ratio"] = ABSENT
            notes.append("全部事件缺 duration_ms，past_late_ratio 置 0.0")

    ordered = sorted(independent, key=lambda item: _as_utc(item.created_at))
    recent = ordered[-RECENT_WINDOW:]
    if recent:
        # T5-③：近期窗口同样加权（否则近 20 条里的低权重证据又被算成全权重）。
        recent_rate, _, _ = weighted_accuracy(recent)
        values["recent_accuracy"] = max(0.0, min(1.0, recent_rate))
        provenance["recent_accuracy"] = PARSED
    else:
        values["recent_accuracy"] = 0.5
        provenance["recent_accuracy"] = FALLBACK

    durations = [
        event.duration_ms / 60000.0
        for event in ordered
        if event.duration_ms is not None and event.duration_ms >= 0
    ]
    avg_duration = _mean(durations)
    if avg_duration is None:
        values["avg_duration_minutes"] = 0.0
        provenance["avg_duration_minutes"] = ABSENT
        notes.append("无可用 duration_ms，avg_duration_minutes 置 0.0")
    else:
        values["avg_duration_minutes"] = avg_duration
        provenance["avg_duration_minutes"] = PARSED

    # ---- 删失（DP-9）：真正调用，不再只是「声称用了」 -------------------
    # 之前 feature_version 写了 ``+censor-v1`` 但 derive_censoring 从未被调用，
    # 属「版本号声称与实际不符」。这里接进去，让版本号名副其实。
    from app.modules.cognitive.censoring import derive_censoring

    censoring = derive_censoring(
        due_at=task_due_at,
        completed_at=task_completed_at,
        status=task_status,
        created_at=task_created_at,
        as_of=as_of,
    )
    if censoring.available and censoring.censored is not None:
        values["is_censored"] = 1.0 if censoring.censored else 0.0
        provenance["is_censored"] = PARSED
    else:
        values["is_censored"] = 0.0
        provenance["is_censored"] = ABSENT
        if censoring.reason:
            notes.append(f"删失不可判定：{censoring.reason}")
    if censoring.observed_hours is not None:
        values["observed_hours"] = float(censoring.observed_hours)
        provenance["observed_hours"] = PARSED
    else:
        values["observed_hours"] = 0.0
        provenance["observed_hours"] = ABSENT

    n_count, effective_n = count_effective_evidence(
        events or (), as_of=as_of, half_life_days=DEFAULT_HALF_LIFE_DAYS
    )
    values["n_effective"] = float(n_count)
    provenance["n_effective"] = PARSED
    values["effective_n"] = float(effective_n)
    provenance["effective_n"] = PARSED

    values["is_retest"] = 1.0 if (task_type or "").strip().lower() == "retest" else 0.0
    provenance["is_retest"] = PARSED

    return TaskFeatureBundle(
        feature_version=f"tc-features-v2+{CENSORING_VERSION}+{WEIGHTED_RATE_VERSION}",
        values=values,
        provenance=provenance,
        notes=tuple(notes),
        n_effective=n_count,
        effective_n=effective_n,
        evidence_stage=derive_evidence_stage(effective_n),
        event_ids=tuple(event.event_id for event in ordered),
    )


def _group(
    events: Sequence[EventView],
    key_of: Callable[[EventView], str | None],
    dimension: str,
) -> list[PatternStratum]:
    buckets: dict[str, list[EventView]] = {}
    for event in events:
        label = key_of(event)
        if label is None:
            continue
        buckets.setdefault(str(label), []).append(event)
    result: list[PatternStratum] = []
    for label, items in buckets.items():
        # T5-③：分组成功率也按权重加权；``support_n`` 保持条数不变。
        rate, _, _ = weighted_accuracy(items, default=0.0)
        durations = [
            item.duration_ms / 60000.0
            for item in items
            if item.duration_ms is not None and item.duration_ms >= 0
        ]
        result.append(
            PatternStratum(
                dimension=dimension,
                stratum=label,
                support_n=len(items),
                success_rate=max(0.0, min(1.0, rate)),
                avg_duration_minutes=_mean(durations),
            )
        )
    result.sort(key=lambda item: item.stratum)
    return result


def _hint_bucket(event: EventView) -> str:
    level = (event.hint_level or "L0").upper()
    return "L2+" if level in {"L2", "L3", "L4"} else "L0-L1"


def derive_behavior_features(
    *,
    events: Sequence[EventView],
    as_of: datetime,
) -> BehaviorFeatureBundle:
    """按四维（时段/星期/连续失败/提示依赖）分组统计。"""

    moment = _as_utc(as_of)
    ordered = sorted(events or (), key=lambda item: _as_utc(item.created_at))
    total = len(ordered)
    # T5-③：总体基线与分组同口径（都加权），否则「分组 vs 总体」的差异
    # 会混入口径差，产生假规律。
    overall = (
        weighted_accuracy(ordered, default=0.0)[0] if total else 0.0
    )

    strata: list[PatternStratum] = []
    strata.extend(_group(ordered, lambda e: _hour_bucket(e.created_at), "hour_bucket"))
    strata.extend(
        _group(
            ordered,
            lambda e: _WEEKDAYS[_as_utc(e.created_at).weekday()],
            "weekday",
        )
    )

    streak_items: dict[str, list[EventView]] = {"2+": [], "3+": []}
    failures = 0
    for event in ordered:
        if failures >= 3:
            streak_items["3+"].append(event)
            streak_items["2+"].append(event)
        elif failures >= 2:
            streak_items["2+"].append(event)
        failures = 0 if event.is_correct else failures + 1
    for label, items in streak_items.items():
        if not items:
            continue
        # T5-③：streak 分组与 _group 同口径加权（否则同一 bundle 里两套口径）。
        rate, _, _ = weighted_accuracy(items, default=0.0)
        durations = [
            item.duration_ms / 60000.0
            for item in items
            if item.duration_ms is not None
        ]
        strata.append(
            PatternStratum(
                dimension="streak",
                stratum=label,
                support_n=len(items),
                success_rate=max(0.0, min(1.0, rate)),
                avg_duration_minutes=_mean(durations),
            )
        )

    strata.extend(_group(ordered, _hint_bucket, "hint_reliance"))

    provenance = {
        "hour_bucket": PARSED if total else FALLBACK,
        "weekday": PARSED if total else FALLBACK,
        "streak": PARSED if any(streak_items.values()) else FALLBACK,
        "hint_reliance": PARSED if total else FALLBACK,
    }
    notes: list[str] = []
    if total == 0:
        notes.append("无事件：所有维度回退为空统计")
    if total:
        notes.append(
            f"分组成功率与 overall_rate 已按证据权重加权（{WEIGHTED_RATE_VERSION}）；"
            "support_n 仍为事件条数，不做权重折算"
        )
    if moment is None:  # pragma: no cover - 类型上不可达
        notes.append("as_of 缺失")

    return BehaviorFeatureBundle(
        # 口径已变（加权），但 ``behavior_pattern.FEATURE_VERSION`` 是另一文件的
        # 常量，本次修复范围不含该文件 —— 见
        # ``docs/cognitive/T5-EVIDENCE-POLICY.md``「遗留版本号」一节。
        feature_version=f"bp-features-v2+{WEIGHTED_RATE_VERSION}",
        total_n=total,
        overall_rate=overall,
        strata=tuple(strata),
        provenance=provenance,
        notes=tuple(notes),
    )


def wilson_interval(
    successes: int,
    total: int,
    *,
    z: float = 1.6448536269514722,
) -> tuple[float, float]:
    """Wilson score interval（纯 Python，默认 90% 对应 z=1.645）。"""

    if total <= 0:
        return 0.0, 1.0
    successes = max(0, min(successes, total))
    p = successes / total
    z2 = z * z
    denominator = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denominator
    margin = (
        z
        * ((p * (1.0 - p) / total + z2 / (4.0 * total * total)) ** 0.5)
        / denominator
    )
    lower = max(0.0, center - margin)
    upper = min(1.0, center + margin)
    return lower, upper
