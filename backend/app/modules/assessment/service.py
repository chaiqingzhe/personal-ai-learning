"""``assessment`` 私有实现：确定性选题、自动判分、证据入账与报告生成。

选题口径（项目书 3.2 / 16）：正式测评**只接受 A/B 级题**。C 级（含 ``None`` /
空串 / 未知取值）在选题前被 :func:`eligible_candidates` **硬过滤**掉——不是
排到末尾，而是直接不参与选题；候选里一道 A/B 都没有 → ``422
no_eligible_questions``（``details.reason="quality_grade"``），过滤后不足额 →
``422 insufficient_questions``，绝不静默降级用 C 级题凑数。A/B 之间仍按
:func:`select_questions` 的「A 先于 B、再按题目 id」确定性排序。

判分口径（V1 最小可用，全部是**规则**，不做统计校准）：

* **客观题**（``choice`` / ``fill`` / ``judge`` / ``simple_calc`` 及其常见别名）
  —— 从题目 ``answer``（JSON object）里取标准值，与学员作答做**归一化字符串
  比对**：NFKC、去首尾空白、大小写不敏感、压缩连续空白；两边都能解析为数字时
  按数值比较（``1`` == ``1.0``）。命中即 ``is_correct=True``，否则 ``False``。
* **主观题**（其余 ``question_type``，例如 ``subjective`` / ``essay`` / ``proof``）
  —— 不自动判分，``is_correct=None`` 并计入报告的 ``pending_review_count``；
  该题不写证据（``is_correct`` 未定，写证据会污染 Beta 后验）。
* **未作答** —— ``is_correct=None``，计入 ``unanswered_count``。

证据口径：交卷时对**已判分的客观题**逐题写 kernel ``EvidenceEventStore``：

* ``capability`` → ``E1``（独立作答，权重 1.00）；
* ``mock_exam`` → ``E4``（延迟/整卷复测口径，权重 0.90）。

``client_attempt_id`` 由 ``uuid5("assessment:{id}:{question_id}")`` 确定性生成，
因此「写证据成功但事务失败 → 重试」不会重复入账（Store 幂等返回）。

事务顺序刻意是「先证据、后落库」：证据是学习状态的事实来源，不能因为报告写库
失败而丢失；写库失败时测评回到 ``active``，重试即可（证据侧幂等）。读快照与
写证据分成两个短事务，避免 SQLite 读事务占住写锁（与 diagnosis 同款处理）。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.context import ModuleContext
from app.kernel.contracts.config import ConfigRegistryProtocol
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.evidence import (
    AttemptEventIn,
    EvidenceEventStore,
    EvidenceType,
    HintLevel,
)
from app.kernel.db.database import Database
from app.kernel.grading import (
    GradingResult,
    GradingSource,
    resolve_grading,
)
from app.kernel.errors import (
    AppError,
    Conflict,
    Forbidden,
    NotFound,
    ServiceNotFound,
    Unauthorized,
    ValidationFailed,
)
from app.modules.assessment import models
from app.modules.assessment.contracts import (
    AssessmentItemView,
    AssessmentReportView,
    AssessmentService,
    AssessmentView,
    CapabilityRadarView,
    CreateAssessmentCommand,
    KnowledgeChangeView,
)
from app.modules.identity.contracts import IdentityService
from app.modules.knowledge.contracts import KnowledgeGraphService
from app.modules.questions.contracts import QuestionBankService, QuestionInfo

logger = logging.getLogger(__name__)

#: 每种测评固定题量（P1-5 / P2-4 的最小口径）。
QUESTION_COUNT: Mapping[str, int] = MappingProxyType(
    {"capability": 10, "mock_exam": 20}
)
#: 模拟套卷默认时限（分钟）；能力测评默认不限时。
DEFAULT_MOCK_TIME_LIMIT_MINUTES = 90
#: 单题分值（V1 等权；快照进 ``assessments.config.per_item_score``）。
PER_ITEM_SCORE = 1.0
#: 允许的时限范围（分钟）。
MIN_TIME_LIMIT_MINUTES = 1
MAX_TIME_LIMIT_MINUTES = 600
#: 一次选题最多扫描多少候选（questions 契约内部上限 500）。
MAX_CANDIDATES = 500
#: 列表单次最多返回多少条。
MAX_LIST_LIMIT = 200
#: 客观题优先等级（A 先于 B）；其余等级排最后。
GRADE_PRIORITY: tuple[str, ...] = ("A", "B")
#: 正式测评的**资格门槛**（项目书 3.2 / 16）：只允许 A/B 级题；C 级（含
#: ``None``/空串/未知取值）一律不得进入正式测评。这是硬过滤，不是排序。
ELIGIBLE_GRADES: frozenset[str] = frozenset(GRADE_PRIORITY)
#: 选题算法标识（写进 ``config.selection``，便于复现）。
SELECTION_ALGORITHM = "deterministic_grade_then_id"
#: 证据类型按测评来源：能力测评 = E1 独立作答；模拟套卷 = E4 整卷复测。
EVIDENCE_TYPE_BY_KIND: Mapping[str, EvidenceType] = MappingProxyType(
    {"capability": EvidenceType.E1, "mock_exam": EvidenceType.E4}
)
#: 薄弱点阈值（能力维度正确率低于该值即列入报告）。
WEAK_POINT_THRESHOLD = 0.6
#: 默认学科（题目按学段选题时未指定学科）。
DEFAULT_SUBJECT = "general"

#: 可自动判分的题型（小写）。
OBJECTIVE_SINGLE: frozenset[str] = frozenset(
    {"choice", "single_choice", "single", "single_select", "单选"}
)
OBJECTIVE_FILL: frozenset[str] = frozenset(
    {"fill", "fill_blank", "blank", "填空"}
)
OBJECTIVE_JUDGE: frozenset[str] = frozenset(
    {"judge", "true_false", "truefalse", "判断"}
)
OBJECTIVE_CALC: frozenset[str] = frozenset(
    {"simple_calc", "calc", "calculation"}
)
OBJECTIVE_TYPES: frozenset[str] = (
    OBJECTIVE_SINGLE | OBJECTIVE_FILL | OBJECTIVE_JUDGE | OBJECTIVE_CALC
)
#: 题目 ``answer`` JSON 里可能承载标准值的键（按优先级）。
ANSWER_KEYS: tuple[str, ...] = ("value", "answer", "option", "correct", "text", "key")


# ---------------------------------------------------------------------------
# 时间 / 序列化小工具
# ---------------------------------------------------------------------------
def utcnow() -> datetime:
    """当前 UTC 时间（带时区）。"""

    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    """把可能的 naive datetime 归一为 UTC aware。"""

    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _jsonable(value: Any) -> Any:
    """递归转成 JSONB 可存的基本类型。"""

    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return as_utc(value).isoformat()
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _round(value: float) -> float:
    return round(float(value), 6)


# ---------------------------------------------------------------------------
# 纯函数：选题
# ---------------------------------------------------------------------------
def grade_rank(grade: str | None) -> int:
    """A=0、B=1、其余=2；用于「A/B 级优先」的确定性排序。"""

    text = (grade or "").strip().upper()
    try:
        return GRADE_PRIORITY.index(text)
    except ValueError:
        return len(GRADE_PRIORITY)


def _candidate_key(info: QuestionInfo) -> tuple[int, str]:
    return (grade_rank(info.quality_grade), str(info.question_id))


def is_eligible_grade(grade: str | None) -> bool:
    """该 ``quality_grade`` 是否可用于**正式测评**（只认 A/B）。

    归一规则与 :func:`grade_rank` 一致（去首尾空白 + 大写）。``None``、空串
    以及任何未知取值都不是 A/B，按 C 级对待并排除——宁可报错也不放低质量题
    进正式测评。
    """

    return (grade or "").strip().upper() in ELIGIBLE_GRADES


def eligible_candidates(
    candidates: Sequence[QuestionInfo],
) -> list[QuestionInfo]:
    """硬过滤掉 A/B 以外的候选（C / None / 未知等级）。

    与 :func:`select_questions` 的「A/B 级优先」有本质区别：

    * **资格门槛（本函数）** —— 不属于 A/B 的题**直接消失**，不会以任何顺序
      补位；过滤后不足额就报 422。
    * **优先排序（``select_questions``）** —— 只影响顺序；同一候选池里 A 排
      在 B 前面，B 排在其余等级前面（后者在正式测评里已不可能出现）。

    顺序保持入参顺序，便于调用方复现与断言。
    """

    return [info for info in candidates if is_eligible_grade(info.quality_grade)]


def select_questions(
    candidates: Sequence[QuestionInfo],
    *,
    count: int,
    group_ids: Sequence[UUID] = (),
) -> list[QuestionInfo]:
    """确定性选题：先按 A/B 级、再按题目 id 排序；多维度时轮转覆盖。

    * ``group_ids`` 为空 —— 全局排序取前 ``count`` 道；
    * ``group_ids`` 多于一个 —— 按知识点轮转，每轮各取一道，保证雷达图每个维度
      都有样本；不足额时再按全局顺序补齐。

    同一个候选池 + 同一组知识点 ⇒ 同一结果（无随机、无时间依赖）。
    """

    if count <= 0:
        return []
    ordered = sorted(candidates, key=_candidate_key)
    if len(group_ids) <= 1:
        return ordered[:count]

    wanted = list(dict.fromkeys(group_ids))
    buckets: dict[UUID, list[QuestionInfo]] = {
        node_id: [
            info for info in ordered if node_id in set(info.knowledge_point_ids)
        ]
        for node_id in sorted(wanted, key=str)
    }
    chosen: list[QuestionInfo] = []
    seen: set[UUID] = set()
    while len(chosen) < count and any(buckets[node_id] for node_id in buckets):
        for node_id in buckets:
            if len(chosen) >= count:
                break
            bucket = buckets[node_id]
            while bucket and bucket[0].question_id in seen:
                bucket.pop(0)
            if not bucket:
                continue
            info = bucket.pop(0)
            chosen.append(info)
            seen.add(info.question_id)
    for info in ordered:
        if len(chosen) >= count:
            break
        if info.question_id in seen:
            continue
        chosen.append(info)
        seen.add(info.question_id)
    return chosen[:count]


# ---------------------------------------------------------------------------
# 纯函数：判分
# ---------------------------------------------------------------------------
def extract_answer_value(payload: Any) -> Any:
    """从题目/作答 JSON 中取出可比较的值。

    题目 ``answer`` 是 JSON object（``{"value": 2}`` / ``{"option": "A"}``）；
    学员提交可能是裸字符串。这里统一成标量（或列表）再比较。
    """

    if isinstance(payload, Mapping):
        for key in ANSWER_KEYS:
            if key in payload and payload[key] is not None:
                return payload[key]
        if len(payload) == 1:
            return next(iter(payload.values()))
        return None
    return payload


def normalise_scalar(value: Any) -> str:
    """归一化标量：NFKC、casefold、压缩空白；数字按 ``:g`` 输出。"""

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return f"{float(value):g}"
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return str(value).strip().casefold()
    text = unicodedata.normalize("NFKC", str(value))
    return " ".join(text.strip().casefold().split())


def _as_sequence(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def answers_equal(expected: Any, submitted: Any) -> bool:
    """归一化比较；空值一律判错（空答案不应算对）。"""

    if expected is None or submitted is None:
        return False
    if isinstance(expected, (list, tuple, set, frozenset)) or isinstance(
        submitted, (list, tuple, set, frozenset)
    ):
        left = {normalise_scalar(item) for item in _as_sequence(expected)}
        right = {normalise_scalar(item) for item in _as_sequence(submitted)}
        left.discard("")
        right.discard("")
        return bool(left) and left == right
    left, right = normalise_scalar(expected), normalise_scalar(submitted)
    if not left or not right:
        return False
    if left == right:
        return True
    # 数值等价：``1`` == ``1.0`` == ``1.00``（只在两边都能解析为有限浮点时生效）。
    left_number, right_number = _as_number(left), _as_number(right)
    return (
        left_number is not None
        and right_number is not None
        and left_number == right_number
    )


def _as_number(text: str) -> float | None:
    """可解析为有限数字时返回 float，否则 ``None``（纯函数、无异常）。"""

    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def grade_answer(
    question_type: str | None,
    expected_answer: Any,
    submitted: Any,
) -> bool | None:
    """返回 ``True``/``False``；主观题返回 ``None``（待人工复核）。"""

    qtype = (question_type or "").strip().casefold()
    if qtype not in OBJECTIVE_TYPES:
        return None
    return answers_equal(
        extract_answer_value(expected_answer),
        extract_answer_value(submitted),
    )


# ---------------------------------------------------------------------------
# 纯函数：能力维度聚合
# ---------------------------------------------------------------------------
def capability_level(score: float) -> str:
    """V1 规则分档（阈值写死并注明 provisional，不做统计校准）。

    ``<0.40`` unmastered / ``<0.60`` preliminary / ``<0.85`` basic /
    ``>=0.85`` proficient。刻意不给 ``transfer``：10~20 题的样本无法证明迁移。
    """

    if score < 0.40:
        return "unmastered"
    if score < 0.60:
        return "preliminary"
    if score < 0.85:
        return "basic"
    return "proficient"


def capability_uncertainty(correct: int, total: int) -> float:
    """Beta(0.5, 0.5)（Jeffreys 先验）后验标准差，作为「有多不确定」的展示值。"""

    if total <= 0:
        return 0.0
    successes = float(correct)
    failures = float(total - correct)
    alpha = successes + 0.5
    beta = failures + 0.5
    denom = (alpha + beta) ** 2 * (alpha + beta + 1.0)
    return math.sqrt(alpha * beta / denom)


def _knowledge_points(info: QuestionInfo | None) -> tuple[UUID, ...]:
    if info is None:
        return ()
    return tuple(dict.fromkeys(info.knowledge_point_ids))


# ---------------------------------------------------------------------------
# 服务实现
# ---------------------------------------------------------------------------
class SqlAssessmentService(AssessmentService):
    """SQLAlchemy 实现；进程内单例，依赖在请求时从 ``ModuleContext`` 惰性解析。"""

    def __init__(
        self,
        db: Database,
        *,
        config: ConfigRegistryProtocol,
        module_ctx: ModuleContext | None = None,
        identity: IdentityService | None = None,
        questions: QuestionBankService | None = None,
        knowledge: KnowledgeGraphService | None = None,
        evidence: EvidenceEventStore | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._module_ctx = module_ctx
        self._identity = identity
        self._questions = questions
        self._knowledge = knowledge
        self._evidence = evidence
        self._clock = clock or utcnow

    # -- 依赖解析 -----------------------------------------------------------
    def _require_identity(self) -> IdentityService:
        if self._identity is None:
            if self._module_ctx is None:
                raise ServiceNotFound(
                    "identity_service_unavailable",
                    "assessment 需要 IdentityService 校验成员身份",
                )
            self._identity = self._module_ctx.get_service(IdentityService)
        return self._identity

    def _require_questions(self) -> QuestionBankService:
        if self._questions is None:
            if self._module_ctx is None:
                raise ServiceNotFound(
                    "question_service_unavailable",
                    "assessment 需要 QuestionBankService 选题/取题",
                )
            self._questions = self._module_ctx.get_service(QuestionBankService)
        return self._questions

    def _require_knowledge(self) -> KnowledgeGraphService | None:
        """知识图谱是可选增强：缺模块/未实现时返回 ``None``，不阻断创建。"""

        if self._knowledge is not None:
            return self._knowledge
        if self._module_ctx is None:
            return None
        try:
            self._knowledge = self._module_ctx.get_service(KnowledgeGraphService)
        except ServiceNotFound:
            return None
        return self._knowledge

    def _require_evidence(self) -> EvidenceEventStore:
        if self._evidence is None:
            if self._module_ctx is None:
                raise ServiceNotFound(
                    "evidence_store_unavailable",
                    "assessment 需要 EvidenceEventStore 写入作答证据",
                )
            self._evidence = self._module_ctx.get_service(EvidenceEventStore)
        return self._evidence

    def _now(self) -> datetime:
        return as_utc(self._clock())

    # -- 学段 / 学科 --------------------------------------------------------
    async def _current_stage(self, ctx: RequestContext) -> str:
        """学段以 identity 的 space 为准，``ConfigRegistry.stage_tag`` 兜底。"""

        if ctx.space_id is not None:
            try:
                space = await self._require_identity().get_space(ctx, ctx.space_id)
            except (NotFound, Forbidden, Unauthorized, NotImplementedError):
                space = None
            tag = getattr(space, "stage_tag", None) if space is not None else None
            if isinstance(tag, str) and tag and tag != "mixed":
                return tag
        section = self._config.get(ctx.space_id, "stage_tag", None)
        tag = section.get("stage_tag") if isinstance(section, Mapping) else section
        if isinstance(tag, str) and tag and tag != "mixed":
            return tag
        raise ValidationFailed(
            "stage_context_required",
            "当前请求缺少可用的学段上下文（space 的 stage_tag）",
        )

    async def _subject_knowledge_points(
        self,
        ctx: RequestContext,
        stage_tag: str,
        subject: str,
    ) -> tuple[UUID, ...]:
        """把「学段 + 学科」翻译成知识点集合（用于 mock_exam 的学科圈题）。"""

        if not subject or subject == DEFAULT_SUBJECT:
            return ()
        graph = self._require_knowledge()
        if graph is None:
            return ()
        try:
            node_ids = await graph.node_ids_for_stage(
                ctx, stage_tag, subject=subject
            )
        except (AppError, NotImplementedError, ValueError):
            logger.warning(
                "assessment 取学科知识点失败，退化为按学段选题 subject=%s",
                subject,
                exc_info=True,
            )
            return ()
        return tuple(dict.fromkeys(node_ids or ()))

    # -- 读模型 -------------------------------------------------------------
    @staticmethod
    def _item_view(
        item: models.AssessmentItem,
        info: QuestionInfo | None,
    ) -> AssessmentItemView:
        return AssessmentItemView(
            item_id=item.id,
            question_id=item.question_id,
            order=int(item.order),
            score=float(item.score),
            is_correct=item.is_correct,
            answer=item.answer,
            duration_ms=item.duration_ms,
            stem=info.stem if info is not None else None,
            question_type=info.question_type if info is not None else None,
        )

    def _view(
        self,
        row: models.Assessment,
        items: Sequence[models.AssessmentItem],
        previews: Mapping[UUID, QuestionInfo],
    ) -> AssessmentView:
        return AssessmentView(
            assessment_id=row.id,
            space_id=row.space_id,
            user_id=row.user_id,
            kind=row.kind,
            title=row.title,
            stage_tag=row.stage_tag,
            subject=row.subject,
            status=row.status,
            config=dict(row.config or {}),
            score=float(row.score) if row.score is not None else None,
            started_at=as_utc(row.started_at) if row.started_at else None,
            submitted_at=as_utc(row.submitted_at) if row.submitted_at else None,
            graded_at=as_utc(row.graded_at) if row.graded_at else None,
            created_at=as_utc(row.created_at),
            updated_at=as_utc(row.updated_at),
            items=tuple(
                self._item_view(item, previews.get(item.question_id))
                for item in items
            ),
        )

    # -- 读写辅助 -----------------------------------------------------------
    @staticmethod
    def _require_user(ctx: RequestContext) -> UUID:
        if ctx.user_id is None:
            raise Unauthorized("user_required", "该接口需要登录用户")
        return ctx.user_id

    @staticmethod
    def _require_space(ctx: RequestContext) -> UUID:
        if ctx.space_id is None:
            raise Unauthorized("space_required", "该接口需要 space 上下文")
        return ctx.space_id

    async def _get_owned(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        assessment_id: UUID,
    ) -> models.Assessment:
        """按 id 取测评并校验归属。

        跨 space：内容一律不返回（``403 assessment_space_mismatch``）；
        同 space 但非本人：``403 assessment_forbidden``；不存在：``404``。
        """

        row = await session.get(models.Assessment, assessment_id)
        if row is None:
            raise NotFound(
                "assessment_not_found",
                "测评不存在",
                details={"assessment_id": str(assessment_id)},
            )
        if row.space_id != ctx.space_id:
            raise Forbidden(
                "assessment_space_mismatch",
                "测评不属于当前 space",
                details={"assessment_id": str(assessment_id)},
            )
        if row.user_id != ctx.user_id:
            raise Forbidden(
                "assessment_forbidden",
                "只能访问本人的测评",
                details={"assessment_id": str(assessment_id)},
            )
        return row

    @staticmethod
    async def _load_items(
        session: AsyncSession,
        assessment_id: UUID,
    ) -> list[models.AssessmentItem]:
        rows = (
            await session.execute(
                select(models.AssessmentItem)
                .where(models.AssessmentItem.assessment_id == assessment_id)
                .order_by(
                    models.AssessmentItem.order,
                    models.AssessmentItem.id,
                )
            )
        ).scalars().all()
        return list(rows)

    async def _question_previews(
        self,
        ctx: RequestContext,
        question_ids: Sequence[UUID],
    ) -> dict[UUID, QuestionInfo]:
        """批量取题干/题型预览；题目已归档/越界时跳过（不影响历史测评）。"""

        questions = self._require_questions()
        previews: dict[UUID, QuestionInfo] = {}
        for question_id in dict.fromkeys(question_ids):
            try:
                previews[question_id] = await questions.get_question_for_attempt(
                    ctx, question_id
                )
            except AppError:
                continue
            except NotImplementedError:  # pragma: no cover - 契约桩
                continue
        return previews

    @staticmethod
    def _deadline(config: Mapping[str, Any]) -> datetime | None:
        raw = config.get("deadline_at")
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            return as_utc(datetime.fromisoformat(raw.strip()))
        except ValueError:
            return None

    def _expired(self, config: Mapping[str, Any], now: datetime) -> bool:
        deadline = self._deadline(config)
        return deadline is not None and now > deadline

    # -- 创建 ---------------------------------------------------------------
    async def create(
        self,
        ctx: RequestContext,
        command: CreateAssessmentCommand,
    ) -> AssessmentView:
        user_id = self._require_user(ctx)
        space_id = self._require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)

        kind = (command.kind or "").strip().casefold()
        if kind not in QUESTION_COUNT:
            raise ValidationFailed(
                "invalid_assessment_kind",
                f"不支持的测评类型：{command.kind!r}",
                details={"allowed": sorted(QUESTION_COUNT)},
            )
        stage_tag = await self._current_stage(ctx)
        subject = (command.subject or "").strip() or DEFAULT_SUBJECT
        knowledge_points = tuple(dict.fromkeys(command.knowledge_point_ids))

        time_limit = command.time_limit_minutes
        if time_limit is None and kind == "mock_exam":
            time_limit = DEFAULT_MOCK_TIME_LIMIT_MINUTES
        if time_limit is not None and not (
            MIN_TIME_LIMIT_MINUTES <= int(time_limit) <= MAX_TIME_LIMIT_MINUTES
        ):
            raise ValidationFailed(
                "invalid_time_limit",
                f"时限必须在 {MIN_TIME_LIMIT_MINUTES}~{MAX_TIME_LIMIT_MINUTES} 分钟之间",
                details={"time_limit_minutes": time_limit},
            )

        filter_ids = knowledge_points
        filter_source = "request" if knowledge_points else "none"
        if kind == "mock_exam" and not filter_ids:
            graph_ids = await self._subject_knowledge_points(
                ctx, stage_tag, subject
            )
            if graph_ids:
                filter_ids = graph_ids
                filter_source = "knowledge_graph"

        count = QUESTION_COUNT[kind]
        candidates = await self._require_questions().list_candidates(
            ctx,
            stage_tag=stage_tag,
            knowledge_point_ids=tuple(filter_ids),
            limit=MAX_CANDIDATES,
        )
        if not candidates:
            raise ValidationFailed(
                "empty_question_bank",
                "当前学段/学科没有可用题目，无法生成测评",
                details={
                    "kind": kind,
                    "stage_tag": stage_tag,
                    "subject": subject,
                    "knowledge_point_ids": [str(item) for item in filter_ids],
                },
            )
        # 正式测评的资格门槛：先硬过滤 A/B 级题，再谈「选几道」。
        # 过滤发生在选题之前，因此 C 级题既不会被选中，也不会在不足额时补位。
        eligible = eligible_candidates(candidates)
        if not eligible:
            raise ValidationFailed(
                "no_eligible_questions",
                "当前学段/学科没有 A/B 级题目，不能生成正式测评（C 级题不进正式测评）",
                details={
                    "reason": "quality_grade",
                    "required_grades": sorted(ELIGIBLE_GRADES),
                    "candidate_pool": len(candidates),
                    "kind": kind,
                    "stage_tag": stage_tag,
                    "subject": subject,
                    "knowledge_point_ids": [str(item) for item in filter_ids],
                },
            )
        selected = select_questions(
            eligible,
            count=count,
            group_ids=tuple(filter_ids),
        )
        if len(selected) < count:
            raise ValidationFailed(
                "insufficient_questions",
                f"{kind} 需要 {count} 道 A/B 级题，当前可用 {len(selected)} 道",
                details={
                    "required": count,
                    "available": len(selected),
                    "candidate_pool": len(candidates),
                    "eligible_pool": len(eligible),
                    "required_grades": sorted(ELIGIBLE_GRADES),
                },
            )

        title = (command.title or "").strip()[:200] or (
            "能力测评" if kind == "capability" else "模拟套卷"
        )
        assessment_id = uuid4()
        config: dict[str, Any] = {
            "question_ids": [str(info.question_id) for info in selected],
            "question_versions": {
                str(info.question_id): int(info.version) for info in selected
            },
            "knowledge_point_ids": [str(item) for item in filter_ids],
            "subject_filter": filter_source,
            "selection": {
                "algorithm": SELECTION_ALGORITHM,
                "grade_priority": list(GRADE_PRIORITY),
                # 资格门槛（硬过滤）与优先排序分别记录，便于复现「为什么是这几道」。
                "eligible_grades": sorted(ELIGIBLE_GRADES),
                "candidate_pool": len(candidates),
                "eligible_pool": len(eligible),
                "required": count,
            },
            "per_item_score": PER_ITEM_SCORE,
            "total_score": _round(PER_ITEM_SCORE * count),
            "time_limit_minutes": int(time_limit) if time_limit is not None else None,
        }
        row = models.Assessment(
            id=assessment_id,
            space_id=space_id,
            user_id=user_id,
            kind=kind,
            title=title,
            stage_tag=stage_tag,
            subject=subject,
            status="draft",
            config=config,
        )
        items = [
            models.AssessmentItem(
                id=uuid4(),
                assessment_id=assessment_id,
                question_id=info.question_id,
                order=index + 1,
                score=PER_ITEM_SCORE,
            )
            for index, info in enumerate(selected)
        ]
        async with self._db.session() as session:
            session.add(row)
            session.add_all(items)
            await session.flush()
            # 拉回 server_default 时间戳，避免提交后访问 detached 属性。
            await session.refresh(row)
        previews = {info.question_id: info for info in selected}
        logger.info(
            "assessment 已创建 kind=%s id=%s user=%s questions=%s",
            kind,
            assessment_id,
            user_id,
            len(items),
        )
        return self._view(row, items, previews)

    # -- 列表 / 详情 --------------------------------------------------------
    async def list_assessments(
        self,
        ctx: RequestContext,
        *,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AssessmentView], int]:
        user_id = self._require_user(ctx)
        space_id = self._require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)

        if kind is not None and kind not in QUESTION_COUNT:
            raise ValidationFailed(
                "invalid_assessment_kind",
                f"不支持的测评类型：{kind!r}",
                details={"allowed": sorted(QUESTION_COUNT)},
            )
        if status is not None and status not in models.ASSESSMENT_STATUSES:
            raise ValidationFailed(
                "invalid_assessment_status",
                f"不支持的测评状态：{status!r}",
                details={"allowed": list(models.ASSESSMENT_STATUSES)},
            )
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
        skipped = max(0, int(offset))
        clauses: list[Any] = [
            models.Assessment.space_id == space_id,
            models.Assessment.user_id == user_id,
        ]
        if kind is not None:
            clauses.append(models.Assessment.kind == kind)
        if status is not None:
            clauses.append(models.Assessment.status == status)
        async with self._db.session() as session:
            total = (
                await session.execute(
                    select(func.count())
                    .select_from(models.Assessment)
                    .where(*clauses)
                )
            ).scalar_one()
            rows = (
                await session.execute(
                    select(models.Assessment)
                    .where(*clauses)
                    .order_by(
                        models.Assessment.created_at.desc(),
                        models.Assessment.id,
                    )
                    .limit(MAX_CANDIDATES)
                )
            ).scalars().all()
        page = rows[skipped : skipped + bounded]
        return [self._view(row, (), {}) for row in page], int(total)

    async def get(
        self, ctx: RequestContext, assessment_id: UUID
    ) -> AssessmentView:
        self._require_user(ctx)
        space_id = self._require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, assessment_id)
            items = await self._load_items(session, assessment_id)
        previews = await self._question_previews(
            ctx, [item.question_id for item in items]
        )
        return self._view(row, items, previews)

    # -- 开始 ---------------------------------------------------------------
    async def start(
        self, ctx: RequestContext, assessment_id: UUID
    ) -> AssessmentView:
        self._require_user(ctx)
        space_id = self._require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)
        now = self._now()
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, assessment_id)
            if row.status in ("submitted", "graded"):
                raise Conflict(
                    "assessment_already_submitted",
                    "测评已交卷，不能重新开始",
                    details={"status": row.status},
                )
            if row.status == "draft":
                config = dict(row.config or {})
                row.status = "active"
                row.started_at = now
                minutes = config.get("time_limit_minutes")
                if isinstance(minutes, int) and minutes > 0:
                    config["deadline_at"] = (
                        now + timedelta(minutes=minutes)
                    ).isoformat()
                    row.config = config
                await session.flush()
                # ``updated_at`` 是 server onupdate：flush 后必须在本 session 内
                # 刷新，否则 session 关闭后再读会 DetachedInstanceError。
                await session.refresh(row)
            items = await self._load_items(session, assessment_id)
        previews = await self._question_previews(
            ctx, [item.question_id for item in items]
        )
        return self._view(row, items, previews)

    # -- 作答 ---------------------------------------------------------------
    async def answer(
        self,
        ctx: RequestContext,
        assessment_id: UUID,
        *,
        question_id: UUID,
        answer: Any,
        duration_ms: int | None = None,
    ) -> AssessmentView:
        self._require_user(ctx)
        space_id = self._require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)
        if answer is None:
            raise ValidationFailed("answer_required", "作答内容不能为空")
        if duration_ms is not None and duration_ms < 0:
            raise ValidationFailed("invalid_duration", "duration_ms 不能为负数")

        now = self._now()
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, assessment_id)
            if row.status == "draft":
                raise Conflict(
                    "assessment_not_started",
                    "测评尚未开始，请先调用 start",
                    details={"status": row.status},
                )
            if row.status in ("submitted", "graded"):
                raise Conflict(
                    "assessment_already_submitted",
                    "测评已交卷，不能继续作答",
                    details={"status": row.status},
                )
            if self._expired(dict(row.config or {}), now):
                raise Conflict(
                    "assessment_time_limit_exceeded",
                    "测评已超过时限，不能再作答",
                    details={"deadline_at": (row.config or {}).get("deadline_at")},
                )
            item = (
                await session.execute(
                    select(models.AssessmentItem).where(
                        models.AssessmentItem.assessment_id == assessment_id,
                        models.AssessmentItem.question_id == question_id,
                    )
                )
            ).scalars().first()
            if item is None:
                raise NotFound(
                    "assessment_item_not_found",
                    "该题不属于本次测评",
                    details={"question_id": str(question_id)},
                )
            item.answer = _jsonable(answer)
            item.duration_ms = int(duration_ms) if duration_ms is not None else None
            # 判分统一在交卷时进行：作答阶段不回传正确性，避免中途泄题。
            item.is_correct = None
            await session.flush()
            await session.refresh(row)
            items = await self._load_items(session, assessment_id)
        previews = await self._question_previews(
            ctx, [row_item.question_id for row_item in items]
        )
        return self._view(row, items, previews)

    # -- 交卷 ---------------------------------------------------------------
    async def submit(
        self,
        ctx: RequestContext,
        assessment_id: UUID,
        *,
        force: bool = False,
    ) -> AssessmentView:
        user_id = self._require_user(ctx)
        space_id = self._require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)
        now = self._now()

        # 阶段 1：只读快照（读完立刻释放连接，避免 SQLite 读事务占写锁）。
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, assessment_id)
            status = row.status
            kind = row.kind
            config = dict(row.config or {})
            items = await self._load_items(session, assessment_id)

        previews = await self._question_previews(
            ctx, [item.question_id for item in items]
        )
        if status in ("submitted", "graded"):
            return self._view(row, items, previews)
        if status == "draft":
            raise Conflict(
                "assessment_not_started",
                "测评尚未开始，不能交卷",
                details={"status": status},
            )
        if self._expired(config, now) and not force:
            raise Conflict(
                "assessment_time_limit_exceeded",
                "测评已超过时限；如确需交卷请传 force=true",
                details={"deadline_at": config.get("deadline_at")},
            )

        # 阶段 2：共享判分契约（三态；主观题 → pending_review，不写证据）。
        verdicts: dict[UUID, GradingResult] = {}
        for item in items:
            if item.answer is None:
                continue
            info = previews.get(item.question_id)
            if info is None:
                verdicts[item.id] = GradingResult(
                    is_correct=None,
                    source=GradingSource.PENDING_REVIEW,
                    evidence_type=None,
                    evidence_weight=None,
                    independent=False,
                )
                continue
            verdicts[item.id] = resolve_grading(
                info.question_type, info.answer, item.answer
            )

        # 阶段 3：证据先入账（kernel 唯一写入口，确定性 client_attempt_id 幂等）。
        evidence_type = EVIDENCE_TYPE_BY_KIND.get(kind, EvidenceType.E1)
        evidence_written = 0
        evidence_failed = 0
        for item in items:
            verdict = verdicts.get(item.id)
            if verdict is None or verdict.pending:
                continue
            info = previews.get(item.question_id)
            if info is None:
                continue
            try:
                await self._require_evidence().record(
                    ctx,
                    AttemptEventIn(
                        space_id=space_id,
                        user_id=user_id,
                        question_id=item.question_id,
                        question_version=int(info.version),
                        evidence_type=evidence_type,
                        hint_level_used=HintLevel.L0,
                        client_attempt_id=uuid5(
                            NAMESPACE_URL,
                            f"assessment:{assessment_id}:{item.question_id}",
                        ),
                        is_correct=bool(verdict.is_correct),
                        viewed_solution_before_answer=False,
                        duration_ms=item.duration_ms,
                        step_records={
                            "source": "assessment",
                            "assessment_id": str(assessment_id),
                            "kind": kind,
                            "question_type": info.question_type,
                            "grading_source": verdict.source.value,
                            "auto_graded": verdict.source
                            is GradingSource.OBJECTIVE_AUTO,
                        },
                    ),
                )
                evidence_written += 1
            except AppError:
                evidence_failed += 1
                logger.warning(
                    "assessment 写证据失败 id=%s question=%s",
                    assessment_id,
                    item.question_id,
                    exc_info=True,
                )

        # 阶段 4：落判分、报告与 account 级能力结果。
        async with self._db.session() as session:
            row = await session.get(models.Assessment, assessment_id)
            if row is None or row.user_id != user_id:
                raise NotFound(
                    "assessment_not_found",
                    "测评不存在",
                    details={"assessment_id": str(assessment_id)},
                )
            items = await self._load_items(session, assessment_id)
            for item in items:
                if item.answer is None:
                    item.is_correct = None
                else:
                    verdict_row = verdicts.get(item.id)
                    item.is_correct = (
                        None if verdict_row is None else verdict_row.is_correct
                    )

            aggregation = self._aggregate(items, previews)
            previous = await self._previous_capability_scores(
                session,
                user_id=user_id,
                capability_ids=aggregation["capability_ids"],
            )
            report = self._build_report(
                assessment_id=assessment_id,
                kind=kind,
                status="submitted" if aggregation["pending_review"] else "graded",
                aggregation=aggregation,
                previous=previous,
                expired=self._expired(config, now),
                generated_at=now,
                per_item_score=float(config.get("per_item_score") or PER_ITEM_SCORE),
                question_count=len(items),
            )
            row.score = report["total_score"]
            row.report = report
            row.status = report["status"]
            row.submitted_at = now
            row.graded_at = None if report["pending_review_count"] else now
            for point in report["capability_radar"]:
                session.add(
                    models.CapabilityResult(
                        id=uuid4(),
                        user_id=user_id,
                        capability_id=UUID(point["capability_id"]),
                        score=float(point["score"]),
                        level=point["level"],
                        uncertainty=float(point["uncertainty"]),
                        source_assessment_id=assessment_id,
                    )
                )
            await session.flush()
            await session.refresh(row)

        logger.info(
            "assessment 已判分 id=%s status=%s graded=%s pending=%s evidence=%s "
            "failed=%s",
            assessment_id,
            report["status"],
            report["graded_count"],
            report["pending_review_count"],
            evidence_written,
            evidence_failed,
        )
        return self._view(row, items, previews)

    # -- 报告 ---------------------------------------------------------------
    async def report(
        self, ctx: RequestContext, assessment_id: UUID
    ) -> AssessmentReportView:
        self._require_user(ctx)
        space_id = self._require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, assessment_id)
        if not isinstance(row.report, Mapping) or not row.report:
            raise Conflict(
                "assessment_report_not_ready",
                "报告尚未生成：请先交卷",
                details={"status": row.status},
            )
        return self._report_view(assessment_id, row.report)

    # -- 报告内部 -----------------------------------------------------------
    @staticmethod
    def _aggregate(
        items: Sequence[models.AssessmentItem],
        previews: Mapping[UUID, QuestionInfo],
    ) -> dict[str, Any]:
        graded = [item for item in items if item.is_correct is not None]
        pending = [
            item
            for item in items
            if item.answer is not None and item.is_correct is None
        ]
        unanswered = [item for item in items if item.answer is None]
        correct = sum(1 for item in graded if item.is_correct)
        capabilities: dict[UUID, dict[str, int]] = {}
        for item in graded:
            for node_id in _knowledge_points(previews.get(item.question_id)):
                bucket = capabilities.setdefault(
                    node_id, {"correct": 0, "total": 0}
                )
                bucket["total"] += 1
                bucket["correct"] += int(bool(item.is_correct))
        return {
            "graded": graded,
            "graded_count": len(graded),
            "correct_count": correct,
            "pending_review": len(pending),
            "unanswered": len(unanswered),
            "total_score": _round(
                sum(float(item.score) for item in graded if item.is_correct)
            ),
            "max_score": _round(sum(float(item.score) for item in items)),
            "capabilities": capabilities,
            "capability_ids": sorted(capabilities),
        }

    async def _previous_capability_scores(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        capability_ids: Sequence[UUID],
    ) -> dict[UUID, float]:
        """本次提交之前、该账号每个能力维度的最近一次得分（账号级，跨 space）。"""

        if not capability_ids:
            return {}
        rows = (
            await session.execute(
                select(
                    models.CapabilityResult.capability_id,
                    models.CapabilityResult.score,
                )
                .where(
                    models.CapabilityResult.user_id == user_id,
                    models.CapabilityResult.capability_id.in_(list(capability_ids)),
                )
                .order_by(
                    models.CapabilityResult.created_at.desc(),
                    models.CapabilityResult.id,
                )
            )
        ).all()
        previous: dict[UUID, float] = {}
        for capability_id, score in rows:
            previous.setdefault(capability_id, float(score))
        return previous

    @staticmethod
    def _build_report(
        *,
        assessment_id: UUID,
        kind: str,
        status: str,
        aggregation: Mapping[str, Any],
        previous: Mapping[UUID, float],
        expired: bool,
        generated_at: datetime,
        per_item_score: float,
        question_count: int,
    ) -> dict[str, Any]:
        graded_count = int(aggregation["graded_count"])
        correct_count = int(aggregation["correct_count"])
        accuracy = _round(correct_count / graded_count) if graded_count else None

        radar: list[dict[str, Any]] = []
        changes: list[dict[str, Any]] = []
        for capability_id, bucket in sorted(
            aggregation["capabilities"].items(), key=lambda item: str(item[0])
        ):
            total = int(bucket["total"])
            correct = int(bucket["correct"])
            score = _round(correct / total) if total else 0.0
            level = capability_level(score)
            uncertainty = _round(capability_uncertainty(correct, total))
            radar.append(
                {
                    "capability_id": str(capability_id),
                    "score": score,
                    "level": level,
                    "uncertainty": uncertainty,
                    "correct": correct,
                    "total": total,
                }
            )
            before = previous.get(capability_id)
            changes.append(
                {
                    "knowledge_point_id": str(capability_id),
                    "capability_id": str(capability_id),
                    "before_score": _round(before) if before is not None else None,
                    "after_score": score,
                    "delta": _round(score - before) if before is not None else None,
                    "correct": correct,
                    "total": total,
                    "accuracy": score,
                }
            )
        changes.sort(key=lambda row: str(row["knowledge_point_id"]))
        weak_points = sorted(
            (point for point in radar if point["score"] < WEAK_POINT_THRESHOLD),
            key=lambda point: (point["score"], str(point["capability_id"])),
        )
        return {
            "assessment_id": str(assessment_id),
            "kind": kind,
            "status": status,
            "provisional": True,
            "total_score": _round(aggregation["total_score"]),
            "max_score": _round(aggregation["max_score"]),
            "accuracy": accuracy,
            "graded_count": graded_count,
            "pending_review_count": int(aggregation["pending_review"]),
            "unanswered_count": int(aggregation["unanswered"]),
            "expired": bool(expired),
            "generated_at": as_utc(generated_at).isoformat(),
            "per_item_score": _round(per_item_score),
            "question_count": int(question_count),
            "capability_source": "question.knowledge_point_ids",
            "weak_point_threshold": WEAK_POINT_THRESHOLD,
            "knowledge_changes": changes,
            "capability_radar": radar,
            "weak_points": weak_points,
        }

    @staticmethod
    def _report_view(
        assessment_id: UUID,
        payload: Mapping[str, Any],
    ) -> AssessmentReportView:
        def parse(raw: Any) -> UUID | None:
            try:
                return UUID(str(raw))
            except (TypeError, ValueError, AttributeError):
                return None

        def timestamp() -> datetime:
            raw = payload.get("generated_at")
            if isinstance(raw, str):
                try:
                    return as_utc(datetime.fromisoformat(raw))
                except ValueError:
                    pass
            return utcnow()

        changes: list[KnowledgeChangeView] = []
        for row in payload.get("knowledge_changes") or ():
            if not isinstance(row, Mapping):
                continue
            knowledge_point_id = parse(row.get("knowledge_point_id"))
            capability_id = parse(row.get("capability_id")) or knowledge_point_id
            if knowledge_point_id is None or capability_id is None:
                continue
            changes.append(
                KnowledgeChangeView(
                    knowledge_point_id=knowledge_point_id,
                    capability_id=capability_id,
                    before_score=(
                        float(row["before_score"])
                        if row.get("before_score") is not None
                        else None
                    ),
                    after_score=float(row.get("after_score") or 0.0),
                    delta=(
                        float(row["delta"])
                        if row.get("delta") is not None
                        else None
                    ),
                    correct=int(row.get("correct") or 0),
                    total=int(row.get("total") or 0),
                    accuracy=float(row.get("accuracy") or 0.0),
                )
            )

        def radar_rows(key: str) -> list[CapabilityRadarView]:
            result: list[CapabilityRadarView] = []
            for row in payload.get(key) or ():
                if not isinstance(row, Mapping):
                    continue
                capability_id = parse(row.get("capability_id"))
                if capability_id is None:
                    continue
                result.append(
                    CapabilityRadarView(
                        capability_id=capability_id,
                        score=float(row.get("score") or 0.0),
                        level=str(row.get("level") or "unmastered"),
                        uncertainty=float(row.get("uncertainty") or 0.0),
                        correct=int(row.get("correct") or 0),
                        total=int(row.get("total") or 0),
                    )
                )
            return result

        return AssessmentReportView(
            assessment_id=assessment_id,
            kind=str(payload.get("kind") or ""),
            status=str(payload.get("status") or ""),
            provisional=bool(payload.get("provisional", True)),
            total_score=float(payload.get("total_score") or 0.0),
            max_score=float(payload.get("max_score") or 0.0),
            accuracy=(
                float(payload["accuracy"])
                if payload.get("accuracy") is not None
                else None
            ),
            graded_count=int(payload.get("graded_count") or 0),
            pending_review_count=int(payload.get("pending_review_count") or 0),
            unanswered_count=int(payload.get("unanswered_count") or 0),
            expired=bool(payload.get("expired", False)),
            generated_at=timestamp(),
            knowledge_changes=tuple(changes),
            capability_radar=tuple(radar_rows("capability_radar")),
            weak_points=tuple(radar_rows("weak_points")),
        )


# 共享判分契约的权威实现：覆盖上方同名本地定义（历史上从本模块导出），
# 保证 ``assessment.grade_answer is kernel.grading.grade_answer``，行为不变。
from app.kernel.grading import (  # noqa: E402  (intentional re-export)
    answers_equal,
    extract_answer_value,
    grade_answer,
    normalise_scalar,
)


__all__ = [
    "ANSWER_KEYS",
    "DEFAULT_MOCK_TIME_LIMIT_MINUTES",
    "DEFAULT_SUBJECT",
    "EVIDENCE_TYPE_BY_KIND",
    "GRADE_PRIORITY",
    "OBJECTIVE_TYPES",
    "PER_ITEM_SCORE",
    "QUESTION_COUNT",
    "SELECTION_ALGORITHM",
    "WEAK_POINT_THRESHOLD",
    "answers_equal",
    "as_utc",
    "capability_level",
    "capability_uncertainty",
    "extract_answer_value",
    "grade_answer",
    "grade_rank",
    "normalise_scalar",
    "select_questions",
    "SqlAssessmentService",
    "utcnow",
]