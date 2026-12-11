"""Per-module wiring: resolve optional cross-module collaborators lazily.

Only contracts of other modules are imported (boundary rule), and the import is
deferred so the planning module can boot while a sibling module is still being
scaffolded. A missing collaborator degrades safely (no prereq gap, empty
candidate pool) instead of breaking startup.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

from sqlalchemy import func, select

from app.kernel.context import ModuleContext
from app.kernel.contracts.context import RequestContext
from app.modules.planning.models import ExamDate
from app.modules.planning.scheduler import (
    FixedIntervalReviewScheduler,
    PlanningScheduler,
)
from app.modules.planning.selector import (
    AqseQuestionSelector,
    attempt_cooldown_lookup,
)
from app.modules.planning.tasks import PlanningService


def resolve_contract_service(
    services: Any,
    module: str,
    attribute: str,
) -> Any | None:
    """Return the singleton registered for ``app.modules.<module>.contracts.<attr>``."""

    if services is None:
        return None
    try:
        contract_module = importlib.import_module(f"app.modules.{module}.contracts")
    except Exception:  # noqa: BLE001 - module may not exist yet
        return None
    protocol = getattr(contract_module, attribute, None)
    if protocol is None:
        return None
    try:
        return services.get(protocol, requester="planning")
    except Exception:  # noqa: BLE001 - planned degradation, not a crash
        return None


async def nearest_exam_days(
    db: Any,
    ctx: RequestContext,
    now: datetime,
) -> float | None:
    """Days until this space+user's nearest future exam (read-only, planning's own table).

    Feeds ``exam_proximity`` ranking only; a read miss degrades to ``None`` (no
    exam pressure) instead of breaking selection.
    """

    if db is None or ctx.user_id is None or ctx.space_id is None:
        return None
    statement = select(func.min(ExamDate.exam_date)).where(
        ExamDate.space_id == ctx.space_id,
        ExamDate.user_id == ctx.user_id,
        ExamDate.exam_date >= now.date(),
    )
    try:
        async with db.session() as session:
            nearest = await session.scalar(statement)
    except Exception:  # noqa: BLE001 - a read miss must not break selection
        return None
    if nearest is None:
        return None
    return float((nearest - now.date()).days)


@dataclass(frozen=True, slots=True)
class PlanningBundle:
    """Everything the HTTP layer needs; one instance per request."""

    config: Any
    database: Any
    events: Any
    scheduler: PlanningScheduler
    review: FixedIntervalReviewScheduler
    selector: AqseQuestionSelector
    service: PlanningService
    question_bank: Any | None
    identity: Any | None
    knowledge_graph: Any | None
    knowledge_states: Any | None


def build_bundle(ctx: ModuleContext) -> PlanningBundle:
    """Wire the planning collaborators from one module context."""

    services = ctx.services
    knowledge_graph = resolve_contract_service(
        services, "knowledge", "KnowledgeGraphService"
    )
    knowledge_states = resolve_contract_service(
        services, "attempts", "KnowledgeStateService"
    )
    question_bank = resolve_contract_service(
        services, "questions", "QuestionBankService"
    )
    identity = resolve_contract_service(services, "identity", "IdentityService")
    scheduler = PlanningScheduler(
        config=ctx.config,
        db=ctx.db,
        events=ctx.events,
        knowledge_graph=knowledge_graph,
        knowledge_states=knowledge_states,
    )
    review = FixedIntervalReviewScheduler(
        scheduler,
        db=ctx.db,
        events=ctx.events,
        knowledge_states=knowledge_states,
    )
    selector = AqseQuestionSelector(
        config=ctx.config,
        prereq_gap=scheduler.prereq_gap,
        knowledge_states=knowledge_states,
        # Cooldown reads attempt_events through a read-only Core mirror; the
        # attempts module stays the single writer (no cross-module import).
        cooldown_lookup=partial(attempt_cooldown_lookup, ctx.db),
        # exam_proximity ranks against planning's own exam_dates table.
        exam_days_lookup=partial(nearest_exam_days, ctx.db),
        # Wave 1 标定开关由 Settings 显式注入；关闭时选择器完全不读
        # statistical_difficulty，行为与旧路径一致。
        calibration_enabled=bool(getattr(ctx.settings, "calibration_enabled", False)),
    )
    service = PlanningService(
        db=ctx.db,
        config=ctx.config,
        events=ctx.events,
        scheduler=scheduler,
        review=review,
        knowledge_states=knowledge_states,
    )
    return PlanningBundle(
        config=ctx.config,
        database=ctx.db,
        events=ctx.events,
        scheduler=scheduler,
        review=review,
        selector=selector,
        service=service,
        question_bank=question_bank,
        identity=identity,
        knowledge_graph=knowledge_graph,
        knowledge_states=knowledge_states,
    )