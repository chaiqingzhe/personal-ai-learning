"""摘要生成 / 重建（阶段 5B）。

同一事务内写 ``memory_derivation_run`` / ``memory_summary`` /
``memory_change_feed``；旧 active 摘要置 ``superseded``。模型是增强而非依赖：

* 无 ``LLMClient``：规则摘要，``generator_version`` 以 ``+rule`` 结尾；
* 模型抛错 / 返回非 JSON / 解析失败：规则兜底 + ``degraded=True``，不 500；
* ``force=False`` 且当前 active 的 ``input_hash`` 与本次一致：直接返回旧摘要，
  不新增任何行。

摘要不是唯一存储：不写 ``assertion_type='summary'`` 的断言。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import LLMClient, Message, TaskType
from app.kernel.db.database import Database
from app.kernel.errors import ServiceNotFound, Unauthorized, ValidationFailed
from app.modules.memory.llm import resolve_llm
from app.modules.memory.models import (
    MEMORY_TIERS,
    MemoryDerivationRun,
    MemorySummary,
)
from app.modules.memory.repository import MemoryRepository
from app.modules.memory.subject_scope import normalize_academic_subject
from app.modules.memory.summary import queries
from app.modules.memory.summary.deterministic import render_rule_summary

#: HTTP ``degraded`` 的派生口径：生成器版本以 ``+rule`` 结尾。
RULE_SUFFIX = "+rule"

#: 摘要生成任务给模型的 JSON 结构（仅约束顶层 ``content``）。
SUMMARY_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"content": {"type": "string"}},
    "required": ["content"],
    "additionalProperties": True,
}

#: 发给模型的候选事实上限（控制提示词体积）。
_MAX_PROMPT_FACTS = 200

_SYSTEM_PROMPT = (
    "你是学习记忆摘要器。只总结已确认事实，不推断、不编造、不补充事实之外"
    "的信息。输出 JSON 对象，字段 content 是一段简洁的中文摘要。"
)

__all__ = [
    "GENERATOR_PREFIX",
    "RULE_SUFFIX",
    "SUMMARY_SCHEMA",
    "MemorySummaryService",
    "RebuildResult",
    "is_degraded",
]

GENERATOR_PREFIX = "memory-summary/v1"


@dataclass(slots=True)
class RebuildResult:
    """一次 rebuild 的结果（HTTP 层据此投影响应）。"""

    summary: MemorySummary
    created: bool
    degraded: bool
    derivation_run_id: UUID | None


def is_degraded(summary: MemorySummary) -> bool:
    """``generator_version`` 以 ``+rule`` 结尾即表示模型未参与。"""

    return str(summary.generator_version).endswith(RULE_SUFFIX)


def _generator_version(*, engine: str, model_name: str | None) -> str:
    suffix = f"+llm:{model_name}" if engine == "llm" and model_name else RULE_SUFFIX
    return f"{GENERATOR_PREFIX}{suffix}"[:64]


def _truncate(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _fact_lines(candidates: list[object]) -> str:
    lines: list[str] = []
    for row in candidates[:_MAX_PROMPT_FACTS]:
        subject = getattr(row, "academic_subject", None) or "-"
        fact_type = getattr(row, "fact_type", None) or "other"
        confidence = float(getattr(row, "confidence", 0.0))
        lines.append(
            f"- [{subject}/{fact_type}] {getattr(row, 'predicate', '')}: "
            f"{getattr(row, 'content', '')} (confidence={confidence:.2f})"
        )
    return "\n".join(lines) if lines else "（无已确认事实）"


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, ServiceNotFound):
        return "llm_unavailable"
    if isinstance(exc, json.JSONDecodeError):
        return "llm_invalid_response"
    if isinstance(exc, ValueError):
        return "llm_invalid_response"
    return "llm_error"


def _parse_llm_content(raw: str) -> str:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("模型摘要必须是 JSON 对象")
    content = data.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("模型摘要缺少非空 content")
    return content.strip()


def _estimate_tokens(content: str) -> int:
    return max(1, len(content) // 4)


class MemorySummaryService:
    """摘要重建服务；``services`` 可为 ``None``（自动走规则摘要）。"""

    def __init__(self, db: Database, services: object | None = None) -> None:
        self._db = db
        self._services = services

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _require_user(ctx: RequestContext) -> UUID:
        if ctx.user_id is None:
            raise Unauthorized("user_required", "该接口需要用户身份")
        return ctx.user_id

    @staticmethod
    def _validate_request(
        *,
        scope_type: str,
        academic_subject: str | None,
        tier: str,
    ) -> tuple[str, str | None]:
        if scope_type not in ("user", "subject"):
            raise ValidationFailed(
                "validation_failed",
                "scope_type 只允许 user / subject",
                details={"scope_type": scope_type, "allowed": ["user", "subject"]},
            )
        if tier not in MEMORY_TIERS:
            raise ValidationFailed(
                "validation_failed",
                f"tier 必须是 {MEMORY_TIERS} 之一",
                details={"tier": tier, "allowed": list(MEMORY_TIERS)},
            )
        if scope_type == "user":
            return "user", None
        if academic_subject is None:
            raise ValidationFailed(
                "validation_failed",
                "scope_type=subject 必须提供 academic_subject",
                details={"reason": "academic_subject_required"},
            )
        return "subject", normalize_academic_subject(academic_subject)

    async def _render(
        self,
        ctx: RequestContext,
        *,
        candidates: list[object],
        scope_type: str,
        academic_subject: str | None,
        client: LLMClient | None,
    ) -> tuple[str, bool, str | None, str | None, str | None, str | None]:
        """返回 ``(content, degraded, model_name, model_version, error_code, error_detail)``。"""

        if client is None:
            return (
                render_rule_summary(
                    candidates,
                    scope_type=scope_type,
                    academic_subject=academic_subject,
                ),
                True,
                None,
                None,
                "llm_unavailable",
                None,
            )

        messages = [
            Message(role="system", content=_SYSTEM_PROMPT),
            Message(
                role="user",
                content=(
                    f"范围：{scope_type}"
                    f"{'/' + academic_subject if academic_subject else ''}\n"
                    "已确认事实：\n" + _fact_lines(candidates)
                ),
            ),
        ]
        try:
            response = await client.chat(
                ctx,
                messages,
                task_type=TaskType.SUMMARIZE,
                temperature=0.2,
                max_tokens=800,
                json_schema=SUMMARY_SCHEMA,
            )
            content = _parse_llm_content(response.content)
            model_name = _truncate(getattr(response, "model", None), 64)
            if not model_name:
                raise ValueError("模型响应缺少 model")
            model_version = _truncate(getattr(response, "model_version", None), 32)
            return content, False, model_name, model_version, None, None
        except Exception as exc:  # noqa: BLE001 - 模型失败只降级，不阻塞/不 500
            return (
                render_rule_summary(
                    candidates,
                    scope_type=scope_type,
                    academic_subject=academic_subject,
                ),
                True,
                None,
                None,
                _error_code(exc),
                str(exc)[:1000] or exc.__class__.__name__,
            )

    # ------------------------------------------------------------------ rebuild
    async def rebuild(
        self,
        ctx: RequestContext,
        *,
        scope_type: str,
        academic_subject: str | None = None,
        tier: str,
        force: bool = False,
    ) -> RebuildResult:
        """重建一个摘要槽位；同槽位最多 1 条 active。"""

        user_id = self._require_user(ctx)
        scope_type, subject = self._validate_request(
            scope_type=scope_type,
            academic_subject=academic_subject,
            tier=tier,
        )
        scope_key = (
            f"user:{user_id}" if scope_type == "user" else f"subject:{subject}"
        )
        client = resolve_llm(self._services)
        engine = "llm" if client is not None else "rule"

        try:
            async with self._db.session() as session:
                candidates, truncated = await queries.load_candidates(
                    session,
                    user_id,
                    scope_type=scope_type,
                    academic_subject=subject,
                )
                assertion_ids = [row.id for row in candidates]
                input_hash = queries.compute_input_hash(
                    tier=tier,
                    scope_type=scope_type,
                    scope_key=scope_key,
                    assertion_ids=assertion_ids,
                    generator_engine=engine,
                )
                active = await queries.get_active_summary(
                    session, user_id, tier=tier, scope_key=scope_key
                )
                if not force and active is not None:
                    existing_hash = await queries.get_run_input_hash(
                        session, active.derivation_run_id
                    )
                    if existing_hash == input_hash:
                        return RebuildResult(
                            summary=active,
                            created=False,
                            degraded=is_degraded(active),
                            derivation_run_id=active.derivation_run_id,
                        )

                now = datetime.now(UTC)
                (
                    content,
                    degraded,
                    model_name,
                    model_version,
                    error_code,
                    error_detail,
                ) = await self._render(
                    ctx,
                    candidates=candidates,
                    scope_type=scope_type,
                    academic_subject=subject,
                    client=client,
                )
                generator_version = _generator_version(
                    engine=engine, model_name=model_name
                )
                source_event_count = await queries.count_source_events(
                    session, user_id, assertion_ids
                )

                await session.execute(
                    update(MemorySummary)
                    .where(
                        MemorySummary.user_id == user_id,
                        MemorySummary.tier == tier,
                        MemorySummary.scope_key == scope_key,
                        MemorySummary.status == "active",
                        MemorySummary.valid_to.is_(None),
                        MemorySummary.deleted_at.is_(None),
                    )
                    .values(status="superseded", valid_to=now, updated_at=now)
                )

                run = MemoryDerivationRun(
                    user_id=user_id,
                    run_type="summary",
                    trigger_kind="user",
                    status="succeeded",
                    model_name=model_name,
                    model_version=model_version,
                    prompt_version=queries.PROMPT_VERSION,
                    algorithm_version="rule-v1" if degraded else "llm-v1",
                    input_scope={
                        "tier": tier,
                        "scope_type": scope_type,
                        "scope_key": scope_key,
                        "academic_subject": subject,
                        "source_assertion_count": len(assertion_ids),
                        "truncated": truncated,
                    },
                    input_as_of=now,
                    input_hash=input_hash,
                    produced_count=1,
                    error_code=error_code,
                    error_detail=error_detail,
                    started_at=now,
                    finished_at=now,
                )
                session.add(run)
                await session.flush()

                summary = MemorySummary(
                    user_id=user_id,
                    tier=tier,
                    scope_type=scope_type,
                    scope_key=scope_key,
                    content=content,
                    source_assertion_ids=[str(item) for item in assertion_ids],
                    source_event_count=source_event_count,
                    status="active",
                    generator_version=generator_version,
                    derivation_run_id=run.id,
                    token_count=_estimate_tokens(content),
                    valid_from=now,
                    generated_at=now,
                    recorded_at=now,
                )
                session.add(summary)
                await session.flush()

                run.output_refs = [str(summary.id)]
                repo = MemoryRepository(session, ctx)
                await repo.append_change(
                    kind="summary_rebuilt",
                    target_type="summary",
                    target_id=summary.id,
                    detail={
                        "tier": tier,
                        "scope_type": scope_type,
                        "scope_key": scope_key,
                        "generator_version": generator_version,
                        "degraded": degraded,
                    },
                )
                return RebuildResult(
                    summary=summary,
                    created=True,
                    degraded=degraded,
                    derivation_run_id=run.id,
                )
        except IntegrityError:
            # 并发重建撞 ``uq_memory_summary_active_slot``：回读已有 active。
            async with self._db.session() as session:
                active = await queries.get_active_summary(
                    session, user_id, tier=tier, scope_key=scope_key
                )
                if active is not None:
                    return RebuildResult(
                        summary=active,
                        created=False,
                        degraded=is_degraded(active),
                        derivation_run_id=active.derivation_run_id,
                    )
            raise
