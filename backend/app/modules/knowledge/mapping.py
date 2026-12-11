"""Explicit textbook-node → question UUID mapping (A2).

A ``knowledge_node_questions`` row links one graph node to one question UUID.
No question stem/answer is copied here: the ``questions`` module owns that table
and this module never imports it (module boundary in ``_template/README.md``).

The store reports every non-written item instead of failing silently:

* ``invalid_question_ids`` — the value was not a UUID, so nothing was stored;
* ``missing_questions`` — an optional ``question_checker`` callback said the
  UUID does not exist (the caller, e.g. the questions module, owns that lookup);
* ``missing_nodes`` — the node does not exist or belongs to another space.

Re-posting the same ``(node_id, question_id)`` is idempotent: it is counted as
``existing`` instead of creating a duplicate row.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Sequence
from uuid import UUID, uuid4

from sqlalchemy import or_, select

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import ValidationFailed
from app.modules.knowledge.models import (
    REVIEW_STATUSES,
    KnowledgeNode,
    KnowledgeNodeQuestion,
)

#: A caller-owned existence check: given question ids, return those that exist.
QuestionChecker = Callable[[Sequence[UUID]], Awaitable[set[UUID]]]


@dataclass(frozen=True, slots=True)
class QuestionLinkSpec:
    """One mapping to write; ``question_id`` may be a UUID string."""

    question_id: UUID | str
    source_ref: str | None = None
    locator: str | None = None
    review_status: str = "pending"


@dataclass(slots=True)
class LinkReport:
    """Outcome of one write; every input lands in exactly one bucket."""

    created: int = 0
    existing: int = 0
    stored_question_ids: list[UUID] = field(default_factory=list)
    invalid_question_ids: list[str] = field(default_factory=list)
    missing_questions: list[UUID] = field(default_factory=list)
    missing_nodes: list[UUID] = field(default_factory=list)


class KnowledgeNodeQuestionStore:
    """Write/read helpers for the explicit node ↔ question mapping."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert_for_node(
        self,
        ctx: RequestContext,
        node_id: UUID,
        specs: Sequence[QuestionLinkSpec],
        *,
        space_id: UUID | None = None,
        question_checker: QuestionChecker | None = None,
    ) -> LinkReport:
        """Idempotently link ``node_id`` to the given questions."""

        report = LinkReport()
        effective_space = space_id if space_id is not None else ctx.space_id
        async with self._db.session() as session:
            node = await session.get(KnowledgeNode, node_id)
            if node is None or not _node_visible(node, effective_space):
                report.missing_nodes.append(node_id)
                return report

            valid: list[QuestionLinkSpec] = []
            parsed_ids: list[UUID] = []
            for spec in specs:
                parsed = _as_uuid(spec.question_id)
                if parsed is None:
                    report.invalid_question_ids.append(str(spec.question_id))
                    continue
                if spec.review_status not in REVIEW_STATUSES:
                    raise ValidationFailed(
                        code="invalid_review_status",
                        message=f"不支持的审核状态：{spec.review_status}",
                        details={
                            "review_status": spec.review_status,
                            "allowed": list(REVIEW_STATUSES),
                        },
                    )
                if parsed in parsed_ids:
                    continue
                parsed_ids.append(parsed)
                valid.append(spec)

            if not valid:
                return report

            if question_checker is not None:
                known = set(await question_checker(parsed_ids))
                missing = [item for item in parsed_ids if item not in known]
                if missing:
                    report.missing_questions.extend(missing)
                    missing_set = set(missing)
                    valid = [
                        spec
                        for spec in valid
                        if _as_uuid(spec.question_id) not in missing_set
                    ]
                    parsed_ids = [
                        item for item in parsed_ids if item not in missing_set
                    ]
                if not valid:
                    return report

            existing_ids = set(
                (
                    await session.scalars(
                        select(KnowledgeNodeQuestion.question_id).where(
                            KnowledgeNodeQuestion.node_id == node_id,
                            KnowledgeNodeQuestion.question_id.in_(parsed_ids),
                        )
                    )
                ).all()
            )
            for spec in valid:
                question_id = _as_uuid(spec.question_id)
                if question_id is None:  # pragma: no cover - parsed above
                    continue
                if question_id in existing_ids:
                    report.existing += 1
                    report.stored_question_ids.append(question_id)
                    continue
                session.add(
                    KnowledgeNodeQuestion(
                        id=uuid4(),
                        node_id=node_id,
                        question_id=question_id,
                        space_id=node.space_id if node.scope == "course" else None,
                        source_ref=spec.source_ref,
                        locator=spec.locator,
                        review_status=spec.review_status,
                    )
                )
                report.created += 1
                report.stored_question_ids.append(question_id)
            await session.commit()
        return report

    async def questions_for_node(
        self, ctx: RequestContext, node_id: UUID
    ) -> list[UUID]:
        """Return question UUIDs mapped to ``node_id`` (space isolated)."""

        async with self._db.session() as session:
            node = await session.get(KnowledgeNode, node_id)
            if node is None or not _node_visible(node, ctx.space_id):
                return []
            statement = select(KnowledgeNodeQuestion.question_id).where(
                KnowledgeNodeQuestion.node_id == node_id
            )
            statement = _link_visible(statement, ctx.space_id)
            rows = await session.scalars(
                statement.order_by(
                    KnowledgeNodeQuestion.created_at,
                    KnowledgeNodeQuestion.id,
                )
            )
            return list(rows.all())

    async def links_for_node(
        self, ctx: RequestContext, node_id: UUID
    ) -> list[KnowledgeNodeQuestion]:
        """Return full mapping rows for ``node_id`` (space isolated)."""

        async with self._db.session() as session:
            node = await session.get(KnowledgeNode, node_id)
            if node is None or not _node_visible(node, ctx.space_id):
                return []
            statement = select(KnowledgeNodeQuestion).where(
                KnowledgeNodeQuestion.node_id == node_id
            )
            statement = _link_visible(statement, ctx.space_id)
            rows = await session.scalars(
                statement.order_by(
                    KnowledgeNodeQuestion.created_at,
                    KnowledgeNodeQuestion.id,
                )
            )
            return list(rows.all())

    async def nodes_for_question(
        self, ctx: RequestContext, question_id: UUID
    ) -> list[UUID]:
        """Return node ids mapped to ``question_id`` (space isolated)."""

        statement = (
            select(KnowledgeNodeQuestion.node_id)
            .join(KnowledgeNode, KnowledgeNode.id == KnowledgeNodeQuestion.node_id)
            .where(KnowledgeNodeQuestion.question_id == question_id)
        )
        statement = _link_visible(statement, ctx.space_id)
        statement = _node_filter(statement, ctx.space_id)
        async with self._db.session() as session:
            rows = await session.scalars(
                statement.distinct().order_by(KnowledgeNodeQuestion.node_id)
            )
            return list(rows.all())


def _as_uuid(value: UUID | str) -> UUID | None:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _node_visible(node: KnowledgeNode, space_id: UUID | None) -> bool:
    if space_id is None:
        return True
    if node.scope == "public":
        return True
    return node.space_id == space_id


def _link_visible(statement, space_id: UUID | None):
    if space_id is None:
        return statement
    return statement.where(
        or_(
            KnowledgeNodeQuestion.space_id.is_(None),
            KnowledgeNodeQuestion.space_id == space_id,
        )
    )


def _node_filter(statement, space_id: UUID | None):
    if space_id is None:
        return statement
    return statement.where(
        or_(KnowledgeNode.scope == "public", KnowledgeNode.space_id == space_id)
    )


__all__ = [
    "KnowledgeNodeQuestionStore",
    "LinkReport",
    "QuestionChecker",
    "QuestionLinkSpec",
]
