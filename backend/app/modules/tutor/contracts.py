"""Public contracts of the ``tutor`` module.

Other modules may import **only** this file (``app.modules.tutor.contracts``).
The implementation lives in ``service.py`` / ``ladder.py`` / ``progress.py`` and
may change freely.

The module owns two registered services:

* ``app.kernel.contracts.llm.LLMClient`` — ``SqlLLMClient`` in ``llm_client.py``;
* :class:`TutorService` — the deterministic L0–L4 tutor (``service.py``).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from app.kernel.contracts.context import RequestContext


class Policy(str, Enum):
    """``tutor.policy`` values (project book 2.1-B experiment arms)."""

    CAPPED_L1 = "capped_L1"
    ADAPTIVE_L0L3 = "adaptive_L0L3"


class SolutionView(str, Enum):
    """``tutor.solution_view`` values, independent of ``max_hint_level``."""

    ON_REQUEST = "on_request"
    AFTER_ATTEMPT = "after_attempt"
    AFTER_HINT_LADDER = "after_hint_ladder"


class SessionStatus(str, Enum):
    ACTIVE = "active"
    CLOSED = "closed"


class ProgressReason(str, Enum):
    """The three deterministic "no progress" criteria (project book 2.1-B)."""

    SAME_ERROR_TWICE = "same_error_twice"
    NO_NEW_STEPS = "no_new_steps"
    OVER_TIME = "over_time"


class TurnRole(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class LadderAction(str, Enum):
    STAY = "stay"
    OFFER = "offer"
    ESCALATE = "escalate"
    DOWNGRADE = "downgrade"


@dataclass(frozen=True, slots=True)
class ProgressVerdict:
    """Result of one ``ProgressDetector.detect`` call (no LLM involved)."""

    no_progress: bool
    reasons: tuple[ProgressReason, ...] = ()
    streak: int = 0
    escalated: bool = False

    def reason_values(self) -> tuple[str, ...]:
        return tuple(reason.value for reason in self.reasons)


@dataclass(frozen=True, slots=True)
class TutorSessionView:
    """Read model of one tutor session."""

    session_id: UUID
    space_id: UUID
    user_id: UUID
    question_id: UUID | None
    policy: str
    solution_view: str
    max_hint_level: int
    current_hint_level: str
    paused: bool
    status: str
    no_progress_streak: int
    hint_offered: bool
    hint_declined: bool
    auto_hint: bool
    viewed_solution_before_answer: bool
    force_e3: bool
    max_hint_level_used: str
    # N1: an E3 retest should exist but planning could not create it yet; the
    # next tutor interaction retries and clears this.
    retest_pending: bool = False
    # B3 验收 3：选题原因 + 材料定位（自由提问 / 历史会话为空）。
    selection_reason: str | None = None
    material: dict[str, Any] | None = None
    # B3 验收 1：从课程节点进来时挂上的知识节点 id。
    node_id: UUID | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class TurnRecordView:
    """One persisted turn as read back by the client (B3 验收 4：恢复对话)."""

    turn_id: UUID
    turn_index: int
    role: str
    content: str
    hint_level: str | None
    degraded: bool
    created_at: datetime | None


@dataclass(frozen=True, slots=True)
class TurnInput:
    """One turn = one learner answer submission *or* one tutor interaction."""

    message: str
    step_records: list[dict[str, Any]] | None = None
    error_type: str | None = None
    duration_ms: int | None = None
    expected_duration_ms: int | None = None
    submitted: bool | None = None


@dataclass(frozen=True, slots=True)
class TutorTurnResult:
    session_id: UUID
    turn_id: UUID | None
    reply: str
    reply_source: str
    hint_level: str
    previous_hint_level: str
    progress: ProgressVerdict
    upgrade_offered: bool
    offered_level: str | None
    evidence_type: str
    e3_required: bool
    degraded: bool
    paused: bool
    force_e3: bool


@dataclass(frozen=True, slots=True)
class RubricVerdict:
    """Structured "clear understanding" rubric (project book 2.1-B)."""

    root_cause_match: bool
    path_coherent: bool
    confidence: float
    satisfied: bool
    degraded: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SolutionResult:
    session_id: UUID
    question_id: UUID | None
    available: bool
    solution: str | None
    solution_view: str
    evidence_type: str
    e3_required: bool
    retest_triggered: bool
    retest_reason: str | None


@dataclass(frozen=True, slots=True)
class RubricResult:
    session_id: UUID
    verdict: RubricVerdict
    hint_level: str
    previous_hint_level: str
    downgraded: bool


@dataclass(frozen=True, slots=True)
class ProgressReport:
    session_id: UUID
    current_hint_level: str
    no_progress_streak: int
    total_no_progress_events: int
    last_reason: str | None
    paused: bool
    status: str


@dataclass(frozen=True, slots=True)
class LLMConfigInput:
    """Space-level model preset; the front end only exposes 3 presets."""

    model_alias: str
    fallback_alias: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class LLMConfigView:
    space_id: UUID
    model_alias: str
    fallback_alias: str | None
    max_tokens: int | None
    temperature: float | None
    enabled: bool
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CostLine:
    month: str
    cost_class: str
    used_credits: float
    limit_credits: float | None
    unpriced_calls: int


@dataclass(frozen=True, slots=True)
class CostReport:
    space_id: UUID
    month: str
    lines: tuple[CostLine, ...]
    total_credits: float


@dataclass(frozen=True, slots=True)
class LLMHealth:
    gateway_reachable: bool
    gateway_models: tuple[str, ...]
    circuits: dict[str, dict[str, Any]]
    checked_at: datetime | None
    degraded: bool


@runtime_checkable
class RetestTrigger(Protocol):
    """Narrow optional capability: create a delayed retest / variant task.

    Satisfied by ``planning.LearningTaskService`` when that module is loaded.
    When it is missing the tutor degrades to publishing ``attempt.e3``.
    """

    async def create_retest_task(
        self,
        ctx: RequestContext,
        *,
        user_id: UUID,
        knowledge_point_id: UUID | None,
        due_at: datetime | None = None,
        reason: str = "E3",
    ) -> Any: ...


class TutorService(ABC):
    """Deterministic L0–L4 tutor. Only the implementation may touch its tables."""

    @abstractmethod
    async def create_session(
        self,
        ctx: RequestContext,
        *,
        question_id: UUID | None = None,
        selection_reason: str | None = None,
        material: dict[str, Any] | None = None,
        node_id: UUID | None = None,
    ) -> TutorSessionView:
        """Open a session at hint level L0 (the mandatory starting point)."""

    @abstractmethod
    async def get_session(
        self,
        ctx: RequestContext,
        session_id: UUID,
    ) -> TutorSessionView:
        """Load one session that belongs to the caller's space and user."""

    @abstractmethod
    async def list_turns(
        self,
        ctx: RequestContext,
        session_id: UUID,
        *,
        after_index: int | None = None,
    ) -> list[TurnRecordView]:
        """Read persisted turns so a refreshed page can restore the dialogue."""

    @abstractmethod
    async def respond(
        self,
        ctx: RequestContext,
        session_id: UUID,
        turn: TurnInput,
    ) -> TutorTurnResult:
        """Record one turn, run the progress detector and advance the ladder."""

    @abstractmethod
    async def accept_hint(
        self,
        ctx: RequestContext,
        session_id: UUID,
        *,
        target_level: str | None = None,
    ) -> TutorTurnResult:
        """Learner consented to an upgrade (also the only way to request L4)."""

    @abstractmethod
    async def decline_hint(
        self,
        ctx: RequestContext,
        session_id: UUID,
    ) -> TutorSessionView:
        """Learner refused a hint; the same question is never offered again."""

    @abstractmethod
    async def pause(
        self,
        ctx: RequestContext,
        session_id: UUID,
        *,
        paused: bool = True,
    ) -> TutorSessionView:
        """Pause automatic intervention (conversation may continue)."""

    @abstractmethod
    async def view_solution(
        self,
        ctx: RequestContext,
        session_id: UUID,
    ) -> SolutionResult:
        """Validate ``solution_view``; viewing marks the answer as E3."""

    @abstractmethod
    async def progress(
        self,
        ctx: RequestContext,
        session_id: UUID,
    ) -> ProgressReport:
        """Return the deterministic progress counters for one session."""

    @abstractmethod
    async def evaluate_self_explanation(
        self,
        ctx: RequestContext,
        session_id: UUID,
        self_explanation: str,
    ) -> RubricResult:
        """LLM rubric — only decides "explain now vs keep asking" at L3."""

    @abstractmethod
    async def list_monthly_cost(
        self,
        ctx: RequestContext,
        *,
        month: str | None = None,
    ) -> CostReport:
        """Monthly credit usage per cost class for the caller's space."""

    @abstractmethod
    async def update_llm_config(
        self,
        ctx: RequestContext,
        payload: LLMConfigInput,
    ) -> LLMConfigView:
        """Space admin updates the model preset (never exposes the gateway key)."""