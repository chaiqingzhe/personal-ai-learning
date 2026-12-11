"""AQSE two-stage question selection (project book 5.1 / 5.2).

Stage 1 is a deterministic hard filter the LLM can never bypass:

* stage match and space isolation (candidates are already space-scoped by the
  question bank; the active stage comes from config / request context),
* prerequisite condition — **calls ``SchedulerKernel.prereq_gap()``**, the only
  implementation, never a second threshold set. The whole candidate set is
  resolved through its batch form ``SchedulerKernel.prereq_gaps()`` when
  available, so one selection walks the prerequisite graph once, not once per
  candidate (any other kernel callable keeps the per-point path),
* quality: formal assessment only accepts configured grades (A/B), and a task
  profile may additionally require a ``quality_floor``,
* difficulty inside the configured range (a narrower request or task profile
  may only narrow it),
* exclude list / short-term repeat / cooldown: ``aqse.cooldown_days`` plus the
  task profile's ``exclude_recent_days`` drop questions answered too recently
  (the last answer time comes from ``attempt_events`` through a read-only Core
  mirror, or from the candidate ``metadata`` keys the caller may provide).

Stage 2 is rule ranking with configurable weights; ties break on
``question_id`` string, so repeated calls are byte-identical.

Task profiles (``aqse.task_profiles``) parameterise the *same* hard filter for
``new / review / ability / exam_prep / retest / diagnosis``: each entry may set
``difficulty_range``, ``max_per_kp``, ``exclude_recent_days`` and
``quality_floor``. Profiles can only narrow (never widen) the global bounds.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Table, Uuid, func, select

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.selector import (
    QuestionCandidate,
    QuestionSelector,
    SelectedQuestion,
    SelectionLimits,
)
from app.kernel.errors import ValidationFailed
from app.modules.planning.ranking import (
    DEFAULT_EXAM_HORIZON_DAYS,
    DEFAULT_PREREQ_REFERENCE_GAP,
    DEFAULT_REVIEW_URGENCY_DAYS,
    diversity_score,
    normalize_weights,
    score_question,
)

DEFAULT_FORMAL_TASK_TYPES: tuple[str, ...] = (
    "exam",
    "exam_prep",
    "assessment",
    "formal_assessment",
    "retest",
)
DEFAULT_FORMAL_QUALITY_GRADES: tuple[str, ...] = ("A", "B")
DEFAULT_MAX_PER_KNOWLEDGE_POINT = 3
DEFAULT_ITEM_SECONDS = 180.0
DEFAULT_COST_REFERENCE_SECONDS = 600.0
DEFAULT_OFF_SCOPE_EXAM_FACTOR = 0.5

#: Grade ranking used by ``quality_floor`` (only A/B/C exist in V1).
GRADE_RANK: dict[str, int] = {"A": 3, "B": 2, "C": 1}

#: Built-in task profiles. ``defaults.json`` mirrors these values and a space
#: override is deep-merged on top, so a bare ``ConfigRegistry`` still has all
#: six profiles. Values only narrow the global filter.
DEFAULT_TASK_PROFILES: dict[str, dict[str, Any]] = {
    "new": {
        "difficulty_range": [0.2, 0.7],
        "max_per_kp": 2,
        "exclude_recent_days": 0,
        "quality_floor": "B",
    },
    "review": {
        "difficulty_range": [0.2, 0.7],
        "max_per_kp": 3,
        "exclude_recent_days": 0,
        "quality_floor": "C",
    },
    "ability": {
        "difficulty_range": [0.45, 0.85],
        "max_per_kp": 2,
        "exclude_recent_days": 0,
        "quality_floor": "B",
    },
    "exam_prep": {
        "difficulty_range": [0.3, 0.8],
        "max_per_kp": 2,
        "exclude_recent_days": 0,
        "quality_floor": "B",
    },
    "retest": {
        "difficulty_range": [0.2, 0.6],
        "max_per_kp": 1,
        "exclude_recent_days": 0,
        "quality_floor": "B",
    },
    "diagnosis": {
        "difficulty_range": [0.1, 0.9],
        "max_per_kp": 5,
        "exclude_recent_days": 0,
        "quality_floor": "C",
    },
}

#: Read-only Core mirror of ``attempt_events`` (never used for writes, never on
#: ``Base.metadata``): planning only needs "when was this question last
#: answered". Same pattern as the platform/evaluation read mirrors — no import
#: of another module's internals.
ATTEMPT_EVENTS_READ = Table(
    "attempt_events",
    MetaData(),
    Column("attempt_id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True), nullable=False),
    Column("user_id", Uuid(as_uuid=True), nullable=False),
    Column("question_id", Uuid(as_uuid=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

PrereqGapFn = Callable[..., Awaitable[float | None]]
PrereqGapsFn = Callable[..., Awaitable[Mapping[UUID, float | None]]]
CooldownLookupFn = Callable[
    [RequestContext, tuple[UUID, ...]], Awaitable[Mapping[UUID, datetime]]
]
ExamDaysLookupFn = Callable[
    [RequestContext, datetime], Awaitable[float | None]
]


def as_utc(value: datetime) -> datetime:
    """Normalize to UTC-aware; a naive value is treated as already UTC."""

    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _coerce_datetime(value: object) -> datetime | None:
    """Accept ``datetime`` / ISO-8601 text from candidate metadata."""

    if isinstance(value, datetime):
        return as_utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            return as_utc(datetime.fromisoformat(text))
        except ValueError:
            return None
    return None


def _coerce_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return None
    return None


def grade_rank(value: object) -> int | None:
    """Numeric rank of a quality grade, or ``None`` when it is unknown."""

    if not isinstance(value, str):
        return None
    return GRADE_RANK.get(value.strip().upper())


async def attempt_cooldown_lookup(
    db: Any,
    ctx: RequestContext,
    question_ids: tuple[UUID, ...],
) -> dict[UUID, datetime]:
    """Return ``{question_id: last_answer_at}`` for this space+user (read-only).

    Uses the Core mirror above: only ``SELECT`` is issued, the ``attempts``
    module stays the single writer of ``attempt_events``.
    """

    ids = tuple(question_ids)
    if not ids or ctx.user_id is None or ctx.space_id is None:
        return {}
    table = ATTEMPT_EVENTS_READ
    statement = (
        select(table.c.question_id, func.max(table.c.created_at))
        .where(
            table.c.space_id == ctx.space_id,
            table.c.user_id == ctx.user_id,
            table.c.question_id.in_(ids),
        )
        .group_by(table.c.question_id)
    )
    try:
        async with db.session() as session:
            rows = (await session.execute(statement)).all()
    except Exception:  # noqa: BLE001 - a read miss must not break selection
        return {}
    result: dict[UUID, datetime] = {}
    for question_id, created_at in rows:
        when = _coerce_datetime(created_at)
        if question_id is None or when is None:
            continue
        result[question_id] = when
    return result


class AqseQuestionSelector(QuestionSelector):
    """Deterministic two-stage selector over an already authorized candidate set."""

    def __init__(
        self,
        *,
        config: Any,
        prereq_gap: PrereqGapFn | None = None,
        knowledge_states: Any | None = None,
        cooldown_lookup: CooldownLookupFn | None = None,
        exam_days_lookup: ExamDaysLookupFn | None = None,
        clock: Callable[[], datetime] | None = None,
        calibration_enabled: bool = False,
    ) -> None:
        self._config = config
        self._prereq_gap = prereq_gap
        self._knowledge_states = knowledge_states
        self._cooldown_lookup = cooldown_lookup
        self._exam_days_lookup = exam_days_lookup
        self._clock = clock
        self._calibration_enabled = bool(calibration_enabled)

    # ------------------------------------------------------------------ config
    def aqse_config(self, ctx: RequestContext) -> dict[str, Any]:
        """Return the effective ``aqse`` section (never mutated)."""

        section = self._config.get(ctx.space_id, "aqse")
        return section if isinstance(section, dict) else {}

    def active_stage(self, ctx: RequestContext) -> str | None:
        """Read the active stage from the request context first, else config."""

        value = getattr(ctx, "active_stage_tag", None)
        if isinstance(value, str) and value:
            return value
        raw = self._config.get(ctx.space_id, "stage_tag")
        if isinstance(raw, str) and raw:
            return raw
        if isinstance(raw, dict):
            inner = raw.get("stage_tag")
            if isinstance(inner, str) and inner:
                return inner
        return None

    def now(self) -> datetime:
        return as_utc(self._clock()) if self._clock is not None else datetime.now(UTC)

    def _effective_difficulty(self, candidate: QuestionCandidate) -> float:
        """Return the difficulty used by the existing bounds and ranking.

        Wave 2-E mapping assumption: ``statistical_difficulty`` stores the IRT
        logit ``b`` and is monotonic in difficulty (larger = harder). The agreed
        proxy is ``p = 1 / (1 + exp(-b))``; it is **not** interpreted as a
        correct-rate probability here, only as a 0..1 value so the existing
        ``difficulty_range`` / ``difficulty_fit`` code can be reused unchanged.
        ``|b| > 6`` or a non-finite value is treated as a bad calibration and
        falls back to the manual ``difficulty``. When the flag is off this
        method returns the manual value verbatim (legacy behaviour).
        """

        manual = float(candidate.difficulty)
        if not self._calibration_enabled:
            return manual
        raw = candidate.statistical_difficulty
        if raw is None:
            return manual
        try:
            b = float(raw)
        except (TypeError, ValueError):
            return manual
        if not math.isfinite(b) or abs(b) > 6:
            return manual
        return max(0.0, min(1.0, 1.0 / (1.0 + math.exp(-b))))

    def task_profile(self, cfg: Mapping[str, Any], task_type: str) -> dict[str, Any]:
        """Effective profile for ``task_type`` (built-in defaults ← config)."""

        profile = dict(DEFAULT_TASK_PROFILES.get(task_type, {}))
        raw = cfg.get("task_profiles")
        if isinstance(raw, Mapping):
            configured = raw.get(task_type)
            if isinstance(configured, Mapping):
                for key in (
                    "difficulty_range",
                    "max_per_kp",
                    "exclude_recent_days",
                    "quality_floor",
                ):
                    if configured.get(key) is not None:
                        profile[key] = configured[key]
        return profile

    def _configured_range(self, value: object, source: str) -> tuple[float, float]:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            try:
                return float(value[0]), float(value[1])
            except (TypeError, ValueError) as exc:
                raise ValidationFailed(
                    "invalid_aqse_config",
                    f"{source} 非法：{value!r}",
                ) from exc
        raise ValidationFailed(
            "invalid_aqse_config",
            f"{source} 必须是 [low, high]：{value!r}",
        )

    def _difficulty_bounds(
        self,
        cfg: dict[str, Any],
        limits: SelectionLimits,
        profile: Mapping[str, Any] | None = None,
    ) -> tuple[float, float]:
        """Global bounds ∩ request bounds ∩ task-profile bounds (narrow only)."""

        configured = cfg.get("difficulty_range")
        if isinstance(configured, (list, tuple)) and len(configured) == 2:
            cfg_low, cfg_high = self._configured_range(
                configured, "aqse.difficulty_range"
            )
        else:
            cfg_low, cfg_high = 0.0, 1.0
        low = max(0.0, float(limits.difficulty_range[0]), cfg_low)
        high = min(1.0, float(limits.difficulty_range[1]), cfg_high)
        if profile is not None and profile.get("difficulty_range") is not None:
            p_low, p_high = self._configured_range(
                profile["difficulty_range"], "aqse.task_profiles.difficulty_range"
            )
            low = max(low, p_low)
            high = min(high, p_high)
        return low, high

    # -------------------------------------------------------------- hard filter
    async def _mastery_gaps(
        self,
        ctx: RequestContext,
        candidates: list[QuestionCandidate],
        cfg: dict[str, Any],
    ) -> dict[UUID, float]:
        """Per-KP ``1 - mastery``; unknown knowledge points score as uncertain."""

        if self._knowledge_states is None or ctx.user_id is None:
            return {}
        point_ids = {
            point_id
            for candidate in candidates
            for point_id in candidate.knowledge_point_ids
        }
        if not point_ids:
            return {}
        try:
            states = await self._knowledge_states.list_states(
                ctx,
                ctx.user_id,
                knowledge_point_ids=tuple(sorted(point_ids, key=str)),
            )
        except Exception:  # noqa: BLE001 - selection must not fail on a read miss
            return {}
        gaps: dict[UUID, float] = {}
        for state in states:
            point_id = getattr(state, "knowledge_point_id", None)
            mastery = getattr(state, "mastery_prob", None)
            if point_id is None or mastery is None:
                continue
            gaps[point_id] = 1.0 - float(mastery)
        return gaps

    def _candidate_mastery_gap(
        self,
        candidate: QuestionCandidate,
        gaps: dict[UUID, float],
    ) -> float:
        if not candidate.knowledge_point_ids:
            return 0.5
        values: list[float] = []
        for point_id in candidate.knowledge_point_ids:
            values.append(gaps.get(point_id, 0.5))
        return sum(values) / len(values)

    async def _candidate_prereq_gap(
        self,
        ctx: RequestContext,
        knowledge_point_ids: tuple[UUID, ...],
        cache: dict[UUID, float],
    ) -> float:
        """Worst prerequisite gap for the candidate (0.0 = ready).

        ``cache`` is pre-filled by :meth:`_prefetch_prereq_gaps` with the whole
        candidate set; a point that is still missing falls back to the single
        ``SchedulerKernel.prereq_gap`` contract call (unchanged semantics).
        """

        lookup = self._prereq_gap
        worst = 0.0
        for point_id in knowledge_point_ids:
            if point_id not in cache:
                if lookup is None or ctx.user_id is None:
                    cache[point_id] = 0.0
                else:
                    gap = await lookup(
                        ctx,
                        user_id=ctx.user_id,
                        knowledge_point_id=point_id,
                    )
                    cache[point_id] = 0.0 if gap is None else float(gap)
            worst = max(worst, cache[point_id])
        return worst

    async def _prefetch_prereq_gaps(
        self,
        ctx: RequestContext,
        candidates: list[QuestionCandidate],
    ) -> dict[UUID, float]:
        """Resolve the prerequisite gap of the whole candidate set once.

        ``SchedulerKernel.prereq_gap`` stays the single implementation of the
        collapsed-prerequisite rule; when the injected callable is the
        scheduler's bound method it also exposes the batch form
        ``prereq_gaps``, which walks the graph once for the set instead of once
        per knowledge point (SQL stays flat as the candidate count grows).
        Any other callable — a test double, an alternative kernel — keeps the
        lazy per-point path in :meth:`_candidate_prereq_gap`.
        """

        lookup = self._prereq_gap
        if lookup is None or ctx.user_id is None:
            return {}
        batch: PrereqGapsFn | None = getattr(
            getattr(lookup, "__self__", None), "prereq_gaps", None
        )
        if batch is None:
            return {}
        point_ids = tuple(
            dict.fromkeys(
                point_id
                for candidate in candidates
                for point_id in candidate.knowledge_point_ids
            )
        )
        if not point_ids:
            return {}
        resolved = await batch(
            ctx, user_id=ctx.user_id, knowledge_point_ids=point_ids
        )
        return {
            point_id: 0.0 if gap is None else float(gap)
            for point_id, gap in (resolved or {}).items()
        }

    @staticmethod
    def _is_cooling(metadata: dict[str, Any], cooldown_rounds: int) -> bool:
        if not metadata:
            return False
        remaining = metadata.get("cooldown_rounds_remaining")
        if isinstance(remaining, (int, float)) and remaining > 0:
            return True
        if cooldown_rounds > 0:
            seen_rounds = metadata.get("last_seen_rounds_ago")
            if isinstance(seen_rounds, (int, float)) and seen_rounds < cooldown_rounds:
                return True
        return False

    # -------------------------------------------------------------- cooldown
    def _metadata_last_attempt(
        self,
        candidate: QuestionCandidate,
        now: datetime,
    ) -> tuple[datetime | None, bool]:
        """Return ``(last_attempt_at, explicitly_provided)`` from metadata."""

        metadata = candidate.metadata or {}
        for key in ("last_attempt_at", "last_answered_at"):
            parsed = _coerce_datetime(metadata.get(key))
            if parsed is not None:
                return parsed, True
        days_ago = _coerce_float(metadata.get("last_attempt_days_ago"))
        if days_ago is not None:
            return now - timedelta(days=days_ago), True
        return None, False

    async def _last_attempts(
        self,
        ctx: RequestContext,
        candidates: list[QuestionCandidate],
        *,
        needed: bool,
        now: datetime,
    ) -> dict[UUID, datetime]:
        """Batch-resolve "last answered at" for the candidates that need it."""

        if not needed or self._cooldown_lookup is None:
            return {}
        missing = tuple(
            candidate.question_id
            for candidate in candidates
            if not self._metadata_last_attempt(candidate, now)[1]
        )
        if not missing:
            return {}
        try:
            found = await self._cooldown_lookup(ctx, missing)
        except Exception:  # noqa: BLE001 - selection must not fail on a read miss
            return {}
        resolved: dict[UUID, datetime] = {}
        for question_id, when in (found or {}).items():
            parsed = _coerce_datetime(when)
            if parsed is not None:
                resolved[question_id] = parsed
        return resolved

    # ------------------------------------------------------------------ exam
    async def _days_to_exam(
        self,
        ctx: RequestContext,
        extra: Mapping[str, Any],
        cfg: Mapping[str, Any],
        now: datetime,
    ) -> float | None:
        """Days until the nearest exam: request extra first, else the lookup."""

        raw = _coerce_float(extra.get("days_to_exam"))
        if raw is not None:
            return raw
        exam_date = extra.get("exam_date")
        if isinstance(exam_date, date) and not isinstance(exam_date, datetime):
            return float((exam_date - now.date()).days)
        parsed = _coerce_datetime(exam_date)
        if parsed is not None:
            return _days_between(now, parsed)
        if self._exam_days_lookup is not None:
            try:
                looked_up = await self._exam_days_lookup(ctx, now)
            except Exception:  # noqa: BLE001 - a read miss must not break selection
                return None
            return _coerce_float(looked_up)
        return None

    @staticmethod
    def _exam_relevance(
        candidate: QuestionCandidate,
        extra: Mapping[str, Any],
        cfg: Mapping[str, Any],
    ) -> float:
        metadata = candidate.metadata or {}
        explicit = _coerce_float(metadata.get("exam_relevance"))
        if explicit is not None:
            return max(0.0, min(1.0, explicit))
        scope = extra.get("exam_knowledge_point_ids")
        if isinstance(scope, (list, tuple, set, frozenset)) and scope:
            wanted = {str(item) for item in scope}
            if wanted & {str(item) for item in candidate.knowledge_point_ids}:
                return 1.0
            factor = _coerce_float(cfg.get("exam_off_scope_factor"))
            if factor is None:
                factor = DEFAULT_OFF_SCOPE_EXAM_FACTOR
            return max(0.0, min(1.0, factor))
        return 1.0

    @staticmethod
    def _overdue_days(
        candidate: QuestionCandidate,
        now: datetime,
    ) -> float:
        metadata = candidate.metadata or {}
        explicit = _coerce_float(metadata.get("overdue_days"))
        if explicit is not None:
            return max(0.0, explicit)
        for key in ("due_at", "next_review_at"):
            due = _coerce_datetime(metadata.get(key))
            if due is not None:
                return max(0.0, (now - due).total_seconds() / 86400.0)
        return 0.0

    @staticmethod
    def _pool_diversity(
        candidates: list[QuestionCandidate],
    ) -> dict[UUID, float]:
        """Per-candidate diversity from knowledge-point coverage of the pool."""

        counts: dict[UUID, int] = {}
        for candidate in candidates:
            for point_id in sorted(set(candidate.knowledge_point_ids), key=str):
                counts[point_id] = counts.get(point_id, 0) + 1
        pool_size = len(candidates)
        result: dict[UUID, float] = {}
        for candidate in candidates:
            if not candidate.knowledge_point_ids:
                result[candidate.question_id] = 1.0
                continue
            occurrences = max(
                counts.get(point_id, 1) for point_id in candidate.knowledge_point_ids
            )
            result[candidate.question_id] = diversity_score(
                occurrences, pool_size=pool_size
            )
        return result

    # --------------------------------------------------------------- contract
    async def select(
        self,
        ctx: RequestContext,
        candidates: list[QuestionCandidate],
        *,
        limits: SelectionLimits,
    ) -> list[SelectedQuestion]:
        """Return at most ``limits.count`` ranked questions from ``candidates``."""

        if limits.count <= 0 or not candidates:
            return []
        cfg = self.aqse_config(ctx)
        active_stage = self.active_stage(ctx)
        extra = limits.extra or {}
        task_type = str(extra.get("task_type") or "").strip().lower()
        formal_types = tuple(
            str(item)
            for item in (cfg.get("formal_task_types") or DEFAULT_FORMAL_TASK_TYPES)
        )
        is_formal = task_type in formal_types
        allowed_grades = tuple(
            str(item).upper()
            for item in (
                getattr(ctx, "allowed_quality_grades", None)
                or cfg.get("formal_quality_grades")
                or DEFAULT_FORMAL_QUALITY_GRADES
            )
        )
        profile = self.task_profile(cfg, task_type)
        low, high = self._difficulty_bounds(cfg, limits, profile)
        if high < low:
            return []
        max_per_point = limits.max_per_knowledge_point
        if max_per_point is None:
            max_per_point = int(
                cfg.get("max_per_knowledge_point", DEFAULT_MAX_PER_KNOWLEDGE_POINT)
            )
        max_per_point = max(1, int(max_per_point))
        profile_max = _coerce_float(profile.get("max_per_kp"))
        if profile_max is not None:
            max_per_point = max(1, min(max_per_point, int(profile_max)))
        quality_floor = grade_rank(profile.get("quality_floor"))
        cooldown_rounds = int(cfg.get("cooldown_rounds", 0) or 0)
        cooldown_days = _coerce_float(cfg.get("cooldown_days")) or 0.0
        recent_days = max(0.0, cooldown_days)
        profile_recent = _coerce_float(profile.get("exclude_recent_days"))
        if profile_recent is not None:
            recent_days = max(recent_days, profile_recent)
        weights = normalize_weights(cfg.get("weights"))
        reference_seconds = float(
            cfg.get("cost_reference_seconds", DEFAULT_COST_REFERENCE_SECONDS)
        )
        default_seconds = float(cfg.get("default_item_seconds", DEFAULT_ITEM_SECONDS))
        prereq_reference_gap = float(
            cfg.get("prereq_reference_gap", DEFAULT_PREREQ_REFERENCE_GAP)
        )
        urgency_days = float(
            cfg.get("review_urgency_days", DEFAULT_REVIEW_URGENCY_DAYS)
        )
        exam_horizon_days = float(
            cfg.get("exam_horizon_days", DEFAULT_EXAM_HORIZON_DAYS)
        )
        now = self.now()
        gaps = await self._mastery_gaps(ctx, candidates, cfg)
        last_attempts = await self._last_attempts(
            ctx, candidates, needed=recent_days > 0, now=now
        )
        days_to_exam = (
            await self._days_to_exam(ctx, extra, cfg, now)
            if weights.get("exam_proximity", 0.0) > 0
            else None
        )
        # Stage 1a: every rule except the prerequisite gate (unchanged order).
        difficulty_by_id = {
            candidate.question_id: self._effective_difficulty(candidate)
            for candidate in candidates
        }
        pre_survivors: list[QuestionCandidate] = []
        for candidate in candidates:
            if candidate.question_id in limits.exclude_question_ids:
                continue
            if (
                limits.require_stage_match
                and active_stage
                and candidate.stage_tag
                and candidate.stage_tag != active_stage
            ):
                continue
            grade = (candidate.quality_grade or "").strip().upper()
            if is_formal and grade not in allowed_grades:
                continue
            if quality_floor is not None:
                rank = grade_rank(grade)
                # Unknown grades are not a profile-floor violation: formal
                # tasks already reject them above.
                if rank is not None and rank < quality_floor:
                    continue
            if not (low <= difficulty_by_id[candidate.question_id] <= high):
                continue
            if self._is_cooling(candidate.metadata or {}, cooldown_rounds):
                continue
            if recent_days > 0:
                last_seen, explicit = self._metadata_last_attempt(candidate, now)
                if not explicit:
                    last_seen = last_attempts.get(candidate.question_id)
                if last_seen is not None:
                    age_days = (now - last_seen).total_seconds() / 86400.0
                    if age_days < recent_days:
                        continue
            pre_survivors.append(candidate)

        # Stage 1b: prerequisite closure for the whole filtered set in one
        # lookup (same candidates the per-point check used to visit, and only
        # those, so a graph error surfaces for exactly the same candidate).
        prereq_cache = await self._prefetch_prereq_gaps(ctx, pre_survivors)
        survivors: list[QuestionCandidate] = []
        for candidate in pre_survivors:
            if await self._candidate_prereq_gap(
                ctx, candidate.knowledge_point_ids, prereq_cache
            ) > 0:
                continue
            survivors.append(candidate)

        diversity_by_id = self._pool_diversity(survivors)
        scored: list[tuple[float, str, QuestionCandidate, str, dict[str, float]]] = []
        for candidate in survivors:
            metadata = candidate.metadata or {}
            try:
                seen = int(metadata.get("seen_count", 0) or 0)
            except (TypeError, ValueError):
                seen = 0
            try:
                seconds = float(metadata.get("estimated_seconds", default_seconds))
            except (TypeError, ValueError):
                seconds = default_seconds
            readiness = _coerce_float(metadata.get("prereq_readiness"))
            if readiness is not None:
                # A caller-supplied readiness is equivalent to this gap.
                prereq_gap = (1.0 - max(0.0, min(1.0, readiness))) * (
                    prereq_reference_gap
                )
            else:
                prereq_gap = 0.0  # every survivor already passed the prereq gate
            result = score_question(
                question_id=candidate.question_id,
                mastery_gap=self._candidate_mastery_gap(candidate, gaps),
                difficulty=difficulty_by_id[candidate.question_id],
                low=low,
                high=high,
                seen_count=seen,
                seconds=seconds,
                weights=weights,
                reference_seconds=reference_seconds,
                prereq_gap=prereq_gap,
                overdue_days=self._overdue_days(candidate, now),
                diversity=diversity_by_id.get(candidate.question_id, 1.0),
                days_to_exam=days_to_exam,
                exam_relevance=self._exam_relevance(candidate, extra, cfg),
                prereq_reference_gap=prereq_reference_gap,
                review_urgency_days=urgency_days,
                exam_horizon_days=exam_horizon_days,
            )
            scored.append(
                (
                    -result.score,
                    str(candidate.question_id),
                    candidate,
                    result.reason,
                    result.components,
                )
            )
        scored.sort(key=lambda item: (item[0], item[1]))

        selected: list[SelectedQuestion] = []
        per_point: dict[UUID, int] = {}
        for negative_score, _order, candidate, reason, components in scored:
            if len(selected) >= limits.count:
                break
            if candidate.knowledge_point_ids:
                if any(
                    per_point.get(point_id, 0) >= max_per_point
                    for point_id in candidate.knowledge_point_ids
                ):
                    continue
            selected.append(
                SelectedQuestion(
                    question_id=candidate.question_id,
                    score=-negative_score,
                    reason=reason,
                    metadata={
                        "components": components,
                        "quality_grade": candidate.quality_grade,
                        "stage_tag": candidate.stage_tag,
                        "difficulty": difficulty_by_id[candidate.question_id],
                        "task_profile": task_type or None,
                    },
                )
            )
            for point_id in candidate.knowledge_point_ids:
                per_point[point_id] = per_point.get(point_id, 0) + 1
        return selected


def _days_between(now: datetime, target: datetime) -> float:
    return (as_utc(target) - as_utc(now)).total_seconds() / 86400.0


__all__ = [
    "AqseQuestionSelector",
    "attempt_cooldown_lookup",
    "DEFAULT_TASK_PROFILES",
    "DEFAULT_FORMAL_TASK_TYPES",
    "DEFAULT_FORMAL_QUALITY_GRADES",
    "DEFAULT_MAX_PER_KNOWLEDGE_POINT",
    "grade_rank",
]