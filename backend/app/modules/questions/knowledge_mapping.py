"""题干 ↔ 知识点批量映射（Wave 2-E 学习脊柱）。

导入题库时 ``questions.knowledge_point_ids`` 可能为空；本模块提供一条
**小批量、显式、可审计** 的映射路径：

* 计划文件（JSON）按稳定键（``source_ref.import_key`` 或题目 id）逐题给出
  ``node_codes``；没有计划项的题会显式标记 ``unmapped``，绝不按关键词猜测；
* 节点按 ``stage_tag`` / ``subject`` / ``graph_version`` 解析，公共题只能命中
  公共节点，空间题只能命中本空间课程节点或公共节点——不跨空间串数据；
* 重复执行同一计划是幂等的（``unchanged``），不会重复追加知识点；
* ``revert`` 只撤销本计划写入且当前未被人工改动的映射，恢复写入前的值；
* 审计信息写在 ``questions.source_ref["knowledge_mapping"]``，不改变题目版本
  （映射是标注，不是内容变更；避免批量回填制造版本噪音）。

本模块不读写 ``calibration_params``，也不参与选题打分。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import UUID

from sqlalchemy import and_, func, or_, select

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import ValidationFailed
from app.modules.knowledge.contracts import KnowledgeGraphService, KnowledgeNodeInfo
from app.modules.questions.models import Question

#: 一次计划最多处理的题目数；默认 200，避免误操作把 19 万题全表扫写。
MAX_MAPPING_TARGETS = 5000
DEFAULT_MAPPING_LIMIT = 200

MAPPING_AUDIT_KEY = "knowledge_mapping"


@dataclass(frozen=True, slots=True)
class KnowledgeMappingEntry:
    """一题的显式映射结果；``node_codes`` 为空表示明确未映射。"""

    node_codes: tuple[str, ...] = ()
    note: str | None = None


@dataclass(frozen=True, slots=True)
class KnowledgeMappingPlan:
    """一批映射计划。

    ``source`` 记录来源（例如 ``internal-seed:middle-math-linear-function-v1``），
    必须显式填写，用于撤销时只回滚本来源写过的行。
    """

    source: str
    entries: Mapping[str, KnowledgeMappingEntry]
    stage_tag: str | None = None
    subject: str | None = None
    graph_version: str | None = None
    question_ids: tuple[UUID, ...] = ()
    import_batch: str | None = None
    import_keys: tuple[str, ...] = ()
    limit: int = DEFAULT_MAPPING_LIMIT


@dataclass(slots=True)
class KnowledgeMappingItem:
    question_id: UUID
    import_key: str | None
    status: str
    node_codes: tuple[str, ...] = ()
    reason: str | None = None


@dataclass(slots=True)
class KnowledgeMappingReport:
    plan_source: str
    stage_tag: str | None
    subject: str | None
    dry_run: bool
    reverted: bool
    scanned: int = 0
    mapped: int = 0
    unchanged: int = 0
    unmapped: int = 0
    skipped: int = 0
    reverted_count: int = 0
    items: list[KnowledgeMappingItem] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "plan_source": self.plan_source,
            "stage_tag": self.stage_tag,
            "subject": self.subject,
            "dry_run": self.dry_run,
            "reverted": self.reverted,
            "counts": {
                "scanned": self.scanned,
                "mapped": self.mapped,
                "unchanged": self.unchanged,
                "unmapped": self.unmapped,
                "skipped": self.skipped,
                "reverted": self.reverted_count,
            },
            "items": [
                {
                    "question_id": str(item.question_id),
                    "import_key": item.import_key,
                    "status": item.status,
                    "node_codes": list(item.node_codes),
                    "reason": item.reason,
                }
                for item in self.items
            ],
        }


# --------------------------------------------------------------------- plan IO
def parse_mapping_plan(payload: Mapping[str, Any] | str) -> KnowledgeMappingPlan:
    """Validate a plan payload. Unknown keys and empty codes are rejected."""

    raw: Any = payload
    if isinstance(payload, str):
        try:
            raw = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ValidationFailed(
                code="invalid_mapping_plan",
                message=f"映射计划不是合法 JSON：{exc}",
            ) from exc
    if not isinstance(raw, Mapping):
        raise ValidationFailed(
            code="invalid_mapping_plan", message="映射计划必须是 JSON object"
        )

    source = raw.get("source")
    if not isinstance(source, str) or not source.strip():
        raise ValidationFailed(
            code="invalid_mapping_plan", message="映射计划必须提供非空 source"
        )

    raw_entries = raw.get("entries", {})
    if not isinstance(raw_entries, Mapping):
        raise ValidationFailed(
            code="invalid_mapping_plan", message="entries 必须是 object"
        )
    entries: dict[str, KnowledgeMappingEntry] = {}
    for key, value in raw_entries.items():
        if not isinstance(key, str) or not key.strip():
            raise ValidationFailed(
                code="invalid_mapping_plan", message="entries 的键必须是非空字符串"
            )
        entries[key] = _parse_entry(key, value)

    targets = raw.get("targets", {})
    if targets is None:
        targets = {}
    if not isinstance(targets, Mapping):
        raise ValidationFailed(
            code="invalid_mapping_plan", message="targets 必须是 object"
        )

    question_ids = _parse_uuid_list(targets.get("question_ids"))
    import_keys = _parse_str_list(targets.get("import_keys"), field="import_keys")
    import_batch = targets.get("import_batch")
    if import_batch is not None and (
        not isinstance(import_batch, str) or not import_batch.strip()
    ):
        raise ValidationFailed(
            code="invalid_mapping_plan", message="targets.import_batch 必须是非空字符串"
        )

    limit = raw.get("limit", DEFAULT_MAPPING_LIMIT)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValidationFailed(
            code="invalid_mapping_plan", message="limit 必须是正整数"
        )

    return KnowledgeMappingPlan(
        source=source.strip(),
        entries=entries,
        stage_tag=_optional_str(raw.get("stage_tag")),
        subject=_optional_str(raw.get("subject")),
        graph_version=_optional_str(raw.get("graph_version")),
        question_ids=question_ids,
        import_batch=import_batch.strip() if isinstance(import_batch, str) else None,
        import_keys=import_keys,
        limit=min(int(limit), MAX_MAPPING_TARGETS),
    )


def load_mapping_plan(path: str | Path) -> KnowledgeMappingPlan:
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationFailed(
            code="mapping_plan_not_found",
            message=f"无法读取映射计划：{file_path}",
        ) from exc
    return parse_mapping_plan(text)


def _parse_entry(key: str, value: Any) -> KnowledgeMappingEntry:
    if isinstance(value, (list, tuple)):
        codes = _parse_str_list(value, field=f"entries[{key!r}]")
        return KnowledgeMappingEntry(node_codes=codes)
    if isinstance(value, Mapping):
        unknown = set(value) - {"node_codes", "note"}
        if unknown:
            raise ValidationFailed(
                code="invalid_mapping_plan",
                message=f"entries[{key!r}] 含未知字段：{sorted(unknown)}",
            )
        codes = _parse_str_list(
            value.get("node_codes", []), field=f"entries[{key!r}].node_codes"
        )
        note = value.get("note")
        if note is not None and not isinstance(note, str):
            raise ValidationFailed(
                code="invalid_mapping_plan",
                message=f"entries[{key!r}].note 必须是字符串",
            )
        return KnowledgeMappingEntry(node_codes=codes, note=note)
    raise ValidationFailed(
        code="invalid_mapping_plan",
        message=f"entries[{key!r}] 必须是 node_codes 数组或 object",
    )


def _parse_str_list(value: Any, *, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValidationFailed(
            code="invalid_mapping_plan", message=f"{field} 必须是字符串数组"
        )
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValidationFailed(
                code="invalid_mapping_plan",
                message=f"{field} 只能包含非空字符串",
            )
        code = item.strip()
        if code not in result:
            result.append(code)
    return tuple(result)


def _parse_uuid_list(value: Any) -> tuple[UUID, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValidationFailed(
            code="invalid_mapping_plan", message="targets.question_ids 必须是数组"
        )
    result: list[UUID] = []
    for item in value:
        try:
            parsed = item if isinstance(item, UUID) else UUID(str(item))
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(
                code="invalid_mapping_plan",
                message=f"targets.question_ids 含非法 UUID：{item!r}",
            ) from exc
        if parsed not in result:
            result.append(parsed)
    return tuple(result)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationFailed(
            code="invalid_mapping_plan", message="stage_tag/subject/graph_version 必须是字符串"
        )
    text = value.strip()
    return text or None


# ------------------------------------------------------------------ mapper
class QuestionKnowledgeMapper:
    """Apply/revert an explicit mapping plan against ``questions`` rows."""

    def __init__(self, db: Any, knowledge: KnowledgeGraphService) -> None:
        self._db = db
        self._knowledge = knowledge

    async def apply(
        self,
        ctx: RequestContext,
        plan: KnowledgeMappingPlan | Mapping[str, Any] | str,
        *,
        dry_run: bool = False,
        revert: bool = False,
        overwrite: bool = False,
    ) -> KnowledgeMappingReport:
        resolved = (
            plan if isinstance(plan, KnowledgeMappingPlan) else parse_mapping_plan(plan)
        )
        _validate_targets(resolved)

        report = KnowledgeMappingReport(
            plan_source=resolved.source,
            stage_tag=resolved.stage_tag,
            subject=resolved.subject,
            dry_run=dry_run,
            reverted=revert,
        )
        # 节点索引按 (stage, subject, 可见域) 缓存；公共题与空间题分开，
        # 避免把某空间的课程节点映射到公共题上。
        indexes: dict[tuple[str, str, str], dict[str, list[KnowledgeNodeInfo]]] = {}

        async with self._db.session() as session:
            rows = await self._load_targets(session, ctx, resolved)
            report.scanned = len(rows)
            for row in rows:
                import_key = _import_key(row)
                if revert:
                    self._revert_one(row, resolved.source, report)
                    continue
                item = await self._apply_one(
                    row,
                    import_key,
                    resolved,
                    ctx,
                    indexes,
                    overwrite=overwrite,
                )
                report.items.append(item)
                if item.status == "mapped":
                    report.mapped += 1
                elif item.status == "unchanged":
                    report.unchanged += 1
                elif item.status == "unmapped":
                    report.unmapped += 1
                else:
                    report.skipped += 1
            if dry_run:
                await session.rollback()
        return report

    async def _load_targets(
        self,
        session: Any,
        ctx: RequestContext,
        plan: KnowledgeMappingPlan,
    ) -> Sequence[Question]:
        conditions: list[Any] = [Question.status != "archived"]
        if ctx.space_id is None:
            conditions.append(Question.scope == "public")
        else:
            conditions.append(
                or_(
                    Question.scope == "public",
                    and_(
                        Question.scope == "space",
                        Question.space_id == ctx.space_id,
                    ),
                )
            )
        if plan.stage_tag:
            conditions.append(Question.stage_tag == plan.stage_tag)
        if plan.subject:
            conditions.append(func.lower(Question.subject) == plan.subject.lower())
        if plan.question_ids:
            conditions.append(Question.id.in_(plan.question_ids))
        key_expr = Question.source_ref["import_key"].as_string()
        if plan.import_batch:
            prefix = f"{plan.import_batch}:"
            conditions.append(
                func.substr(key_expr, 1, len(prefix)) == prefix
            )
        if plan.import_keys:
            conditions.append(key_expr.in_(plan.import_keys))
        statement = (
            select(Question)
            .where(*conditions)
            .order_by(Question.created_at.asc(), Question.id.asc())
            .limit(plan.limit)
        )
        return (await session.scalars(statement)).all()

    async def _apply_one(
        self,
        row: Question,
        import_key: str | None,
        plan: KnowledgeMappingPlan,
        ctx: RequestContext,
        indexes: dict[tuple[str, str, str], dict[str, list[KnowledgeNodeInfo]]],
        *,
        overwrite: bool,
    ) -> KnowledgeMappingItem:
        entry = _entry_for(row, import_key, plan)
        if entry is None:
            self._mark_unmapped(row, plan, "not_in_plan")
            return KnowledgeMappingItem(
                question_id=row.id,
                import_key=import_key,
                status="unmapped",
                reason="not_in_plan",
            )

        current = [str(item) for item in (row.knowledge_point_ids or [])]
        if not entry.node_codes:
            if current:
                return KnowledgeMappingItem(
                    question_id=row.id,
                    import_key=import_key,
                    status="skipped",
                    reason="existing_mapping_preserved",
                )
            self._mark_unmapped(row, plan, "no_node_code")
            return KnowledgeMappingItem(
                question_id=row.id,
                import_key=import_key,
                status="unmapped",
                reason="no_node_code",
            )

        stage_tag = plan.stage_tag or row.stage_tag
        subject = plan.subject or row.subject
        if stage_tag != row.stage_tag:
            self._mark_unmapped(row, plan, "stage_mismatch")
            return KnowledgeMappingItem(
                question_id=row.id,
                import_key=import_key,
                status="unmapped",
                node_codes=entry.node_codes,
                reason="stage_mismatch",
            )
        if subject.lower() != row.subject.lower():
            self._mark_unmapped(row, plan, "subject_mismatch")
            return KnowledgeMappingItem(
                question_id=row.id,
                import_key=import_key,
                status="unmapped",
                node_codes=entry.node_codes,
                reason="subject_mismatch",
            )

        namespace = _namespace(ctx, row)
        cache_key = (stage_tag, subject, namespace)
        index = indexes.get(cache_key)
        if index is None:
            index = await self._build_node_index(
                ctx,
                row,
                stage_tag=stage_tag,
                subject=subject,
                graph_version=plan.graph_version,
            )
            indexes[cache_key] = index

        missing = [code for code in entry.node_codes if code not in index]
        if missing:
            self._mark_unmapped(row, plan, "knowledge_node_not_found", missing)
            return KnowledgeMappingItem(
                question_id=row.id,
                import_key=import_key,
                status="unmapped",
                node_codes=entry.node_codes,
                reason="knowledge_node_not_found",
            )

        target: list[str] = []
        resolved_codes: list[str] = []
        for code in entry.node_codes:
            candidates = index[code]
            if len(candidates) > 1:
                # 同 code 多版本/多作用域：没有显式 graph_version 时不猜。
                self._mark_unmapped(row, plan, "knowledge_code_ambiguous", [code])
                return KnowledgeMappingItem(
                    question_id=row.id,
                    import_key=import_key,
                    status="unmapped",
                    node_codes=entry.node_codes,
                    reason="knowledge_code_ambiguous",
                )
            node_id = str(candidates[0].node_id)
            if node_id not in target:
                target.append(node_id)
                resolved_codes.append(code)

        if current == target:
            audit = _audit(row)
            if not (
                audit
                and audit.get("status") == "mapped"
                and audit.get("source") == plan.source
                and [str(item) for item in audit.get("node_ids") or []] == target
            ):
                self._record_audit(
                    row,
                    status="mapped",
                    plan=plan,
                    node_codes=tuple(resolved_codes),
                    node_ids=target,
                    previous=current,
                )
            return KnowledgeMappingItem(
                question_id=row.id,
                import_key=import_key,
                status="unchanged",
                node_codes=tuple(resolved_codes),
            )

        if current and not overwrite:
            return KnowledgeMappingItem(
                question_id=row.id,
                import_key=import_key,
                status="skipped",
                node_codes=tuple(resolved_codes),
                reason="existing_mapping_preserved",
            )

        self._record_audit(
            row,
            status="mapped",
            plan=plan,
            node_codes=tuple(resolved_codes),
            node_ids=target,
            previous=current,
        )
        row.knowledge_point_ids = target
        return KnowledgeMappingItem(
            question_id=row.id,
            import_key=import_key,
            status="mapped",
            node_codes=tuple(resolved_codes),
        )

    async def _build_node_index(
        self,
        ctx: RequestContext,
        row: Question,
        *,
        stage_tag: str,
        subject: str,
        graph_version: str | None,
    ) -> dict[str, list[KnowledgeNodeInfo]]:
        lookup_ctx = ctx if row.scope == "space" else _replace_space(ctx, None)
        node_ids = await self._knowledge.node_ids_for_stage(
            lookup_ctx,
            stage_tag,
            subject=subject,
            graph_version=graph_version,
        )
        index: dict[str, list[KnowledgeNodeInfo]] = {}
        for node_id in node_ids:
            info = await self._knowledge.get_node(lookup_ctx, node_id)
            if not _node_allowed(row, info):
                continue
            if info.stage_tag != stage_tag or info.subject.lower() != subject.lower():
                continue
            index.setdefault(info.code, []).append(info)
        return index

    def _revert_one(
        self,
        row: Question,
        source: str,
        report: KnowledgeMappingReport,
    ) -> None:
        import_key = _import_key(row)
        audit = _audit(row)
        if not audit or audit.get("status") != "mapped" or audit.get("source") != source:
            report.skipped += 1
            report.items.append(
                KnowledgeMappingItem(
                    question_id=row.id,
                    import_key=import_key,
                    status="skipped",
                    reason="nothing_to_revert",
                )
            )
            return
        mapped_ids = [str(item) for item in audit.get("node_ids") or []]
        current = [str(item) for item in (row.knowledge_point_ids or [])]
        if current != mapped_ids:
            report.skipped += 1
            report.items.append(
                KnowledgeMappingItem(
                    question_id=row.id,
                    import_key=import_key,
                    status="skipped",
                    reason="modified_since_mapping",
                )
            )
            return
        previous = [str(item) for item in audit.get("previous") or []]
        row.knowledge_point_ids = previous
        updated = dict(audit)
        updated["status"] = "reverted"
        updated["reverted_at"] = _now_iso()
        _write_audit(row, updated)
        report.reverted_count += 1
        report.items.append(
            KnowledgeMappingItem(
                question_id=row.id,
                import_key=import_key,
                status="reverted",
            )
        )

    @staticmethod
    def _mark_unmapped(
        row: Question,
        plan: KnowledgeMappingPlan,
        reason: str,
        missing_codes: Sequence[str] | None = None,
    ) -> None:
        if row.knowledge_point_ids:
            return
        payload: dict[str, Any] = {
            "status": "unmapped",
            "reason": reason,
            "source": plan.source,
            "at": _now_iso(),
        }
        if plan.stage_tag:
            payload["stage_tag"] = plan.stage_tag
        if plan.subject:
            payload["subject"] = plan.subject
        if plan.graph_version:
            payload["graph_version"] = plan.graph_version
        if missing_codes:
            payload["missing_codes"] = list(missing_codes)
        _write_audit(row, payload)

    @staticmethod
    def _record_audit(
        row: Question,
        *,
        status: str,
        plan: KnowledgeMappingPlan,
        node_codes: tuple[str, ...],
        node_ids: Sequence[str],
        previous: Sequence[str],
    ) -> None:
        payload: dict[str, Any] = {
            "status": status,
            "source": plan.source,
            "node_codes": list(node_codes),
            "node_ids": list(node_ids),
            "previous": list(previous),
            "mapped_at": _now_iso(),
        }
        if plan.stage_tag:
            payload["stage_tag"] = plan.stage_tag
        if plan.subject:
            payload["subject"] = plan.subject
        if plan.graph_version:
            payload["graph_version"] = plan.graph_version
        _write_audit(row, payload)


# -------------------------------------------------------------------- helpers
def _validate_targets(plan: KnowledgeMappingPlan) -> None:
    if not (plan.question_ids or plan.import_batch or plan.import_keys):
        raise ValidationFailed(
            code="mapping_target_required",
            message="映射计划必须指定 targets.question_ids / import_batch / import_keys，拒绝全表扫描",
        )


def _entry_for(
    row: Question,
    import_key: str | None,
    plan: KnowledgeMappingPlan,
) -> KnowledgeMappingEntry | None:
    if import_key and import_key in plan.entries:
        return plan.entries[import_key]
    return plan.entries.get(str(row.id))


def _import_key(row: Question) -> str | None:
    source_ref = row.source_ref if isinstance(row.source_ref, dict) else {}
    value = source_ref.get("import_key")
    return value if isinstance(value, str) and value else None


def _audit(row: Question) -> dict[str, Any] | None:
    source_ref = row.source_ref if isinstance(row.source_ref, dict) else {}
    value = source_ref.get(MAPPING_AUDIT_KEY)
    return value if isinstance(value, dict) else None


def _write_audit(row: Question, payload: dict[str, Any]) -> None:
    source_ref = dict(row.source_ref) if isinstance(row.source_ref, dict) else {}
    source_ref[MAPPING_AUDIT_KEY] = payload
    row.source_ref = source_ref


def _namespace(ctx: RequestContext, row: Question) -> str:
    if row.scope == "space":
        return f"space:{row.space_id}"
    return f"public:{ctx.space_id or ''}"


def _node_allowed(row: Question, info: KnowledgeNodeInfo) -> bool:
    if row.scope == "public":
        return info.scope == "public"
    if row.scope == "space":
        return info.scope == "public" or (
            info.scope == "course" and info.space_id == row.space_id
        )
    return False


def _replace_space(ctx: RequestContext, space_id: UUID | None) -> RequestContext:
    return RequestContext(
        user_id=ctx.user_id,
        space_id=space_id,
        role=ctx.role,
        request_id=ctx.request_id,
        trace_id=ctx.trace_id,
    )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


__all__ = [
    "DEFAULT_MAPPING_LIMIT",
    "MAPPING_AUDIT_KEY",
    "MAX_MAPPING_TARGETS",
    "KnowledgeMappingEntry",
    "KnowledgeMappingItem",
    "KnowledgeMappingPlan",
    "KnowledgeMappingReport",
    "QuestionKnowledgeMapper",
    "load_mapping_plan",
    "parse_mapping_plan",
]
