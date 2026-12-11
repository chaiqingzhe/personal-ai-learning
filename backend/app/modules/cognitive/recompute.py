"""批量重算：stale → 重算 → 新 active → 旧记录 superseded（任务书 13.2 / T13）。

闭环的第二段::

    StalePropagator 置 stale
        → RecomputeJob.run()
            扫 stale → 按 (user, task_type, subject) 分组
            → 重算（behavior_pattern.discover / change_signal.detect）
            → 写新记录（active）
            → 旧 stale 记录显式置 superseded（走 repo.transition，留状态事件）

**为什么必须显式 supersede**：``repo.insert()`` 只会把同序列的旧 ``active``
置 superseded；旧记录此时是 ``stale``，不满足 ``_supersede_active`` 的
``status == 'active'`` 条件，因此不会自动被顶掉。不显式迁移就会留下
「一条 stale + 一条 active」的僵尸态。

**事务边界（如实说明）**：仓储的每个公开方法自带独立 session/事务，公开 API
拼不出一个跨调用的「用户级事务」。因此「insert + supersede」按**成对重试**
实现（``MAX_ATTEMPTS``）：``insert`` 是幂等的，重试时第二次必然
``created=False`` 并返回同一条新记录，所以重试只补做 ``supersede``。若重试
耗尽（真正的 DB 故障），**不撤销已插入的新记录**——``inference_key`` 唯一
约束把软删行也算在内，撤销后同键重插会永久冲突（死胡同）；保留新 active、
旧记录保持 ``stale`` 并在下一轮幂等收尾。旧记录 ``recompute_state`` 标
``failed`` 供运维发现。**任何情况下都不物理删除记录**，状态事件全部留痕。

**失败语义**：重算失败 → 旧记录保持 stale、计入 ``failed``、不删任何记录；
单用户失败不阻塞整轮；``dry_run=True`` 只统计不写库。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Conflict, NotFound
from app.modules.cognitive.algorithms import behavior_pattern, change_signal
from app.modules.cognitive.contracts import InferenceRecord, InferenceRecordCreate
from app.modules.cognitive.enums import (
    InferenceStatus,
    InferenceTaskType,
    RecomputeState,
)
from app.modules.cognitive.models import InferenceLedger
from app.modules.cognitive.repository import InferenceLedgerRepository
from app.modules.cognitive.features import EventView
from app.modules.cognitive.sources import EventSourceUnavailable, SqlEventSource

__all__ = [
    "MAX_ATTEMPTS",
    "RECOMPUTE_VERSION",
    "SUPERSEDE_REASON",
    "RecomputeJob",
    "RecomputeReport",
]

#: 重算器版本；写进状态事件原因，便于审计「哪一版重算器算的」。
RECOMPUTE_VERSION = "recompute-v1"

#: 单组 insert/transition 的最大尝试次数（只对瞬时 DB 错误重试）。
MAX_ATTEMPTS = 3

#: 旧记录被新记录顶掉时的状态原因。
SUPERSEDE_REASON = "superseded_by_recompute"

#: 重算确认「证据与版本均未变」时恢复 active 的状态原因。
RESTORE_REASON = "recompute_no_change"

#: 跳过原因（写进 ``status_reason`` / 报告，便于排查）。
SKIP_UNSUPPORTED = "task_type_not_recomputable"
SKIP_NO_CANDIDATE = "no_current_candidate"
SKIP_UNCHANGED = "evidence_unchanged"

#: V1 可重算的任务类型（``TASK_COMPLETION_PROBABILITY`` 拿不到 planning 的
#: ``due_at``，明确不重算，计入 skipped）。
_RECOMPUTABLE: frozenset[str] = frozenset(
    {
        InferenceTaskType.BEHAVIOR_PATTERN.value,
        InferenceTaskType.CHANGE_SIGNAL.value,
    }
)

#: 允许「同 family（task_type + subject_type）但换了 subject_id」替代旧记录的类型。
#: 行为规律每个维度只留一条极值，重算后极值可能换档 → 旧的必须失效。
_FAMILY_FALLBACK: frozenset[str] = frozenset(
    {InferenceTaskType.BEHAVIOR_PATTERN.value}
)

#: ``repository.list`` 的单页硬上限。
_PAGE_EVENTS_MAX = 2000


@dataclass(slots=True)
class RecomputeReport:
    """一轮批量重算的结果（可观测，供运维与测试断言）。"""

    as_of: datetime
    dry_run: bool
    scanned: int = 0
    recomputed: int = 0
    superseded: int = 0
    #: 重算确认「证据与版本均未变」而恢复为 active 的条数。
    #: （A.6 的 inference_key 不含 as_of，同输入重算必然命中同一 key，
    #:   此时无法产生新记录，只能恢复原结论。）
    restored: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(),
            "dry_run": self.dry_run,
            "version": RECOMPUTE_VERSION,
            "scanned": self.scanned,
            "recomputed": self.recomputed,
            "superseded": self.superseded,
            "restored": self.restored,
            "skipped": self.skipped,
            "failed": self.failed,
            "errors": list(self.errors),
        }


@dataclass(frozen=True, slots=True)
class _StaleRow:
    """一条待重算的 stale 记录（只取分组需要的列）。"""

    inference_id: UUID
    task_type: str
    subject_type: str
    subject_id: str
    series_key: str
    inference_key: str


class RecomputeJob:
    """批量重算作业。

    调用方式（复用现有 DB 轮询 / ARQ / 运维脚本，**不新增队列**）::

        job = RecomputeJob(db)
        report = await job.run(as_of=datetime.now(UTC))
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        self._repo = InferenceLedgerRepository(db)
        #: 上一轮 ``_recompute_user`` 的错误（``run`` 逐用户清空并汇总）。
        self._errors: list[str] = []

    # ------------------------------------------------------------------ 入口
    async def run(
        self,
        *,
        as_of: datetime | None = None,
        dry_run: bool = False,
        limit_users: int = 200,
        events_per_user: int = 2000,
    ) -> RecomputeReport:
        """扫所有 stale 推断 → 按 (user, task_type, subject) 分组 → 重算。"""

        moment = _as_utc(as_of or datetime.now(UTC))
        report = RecomputeReport(as_of=moment, dry_run=dry_run)

        targets = await self._stale_users(limit_users)
        report.scanned = sum(count for _, count in targets)
        if not targets:
            return report

        for user_id, stale_n in targets:
            self._errors.clear()
            try:
                recomputed, superseded, restored, skipped, failed = (
                    await self._recompute_user(
                        user_id,
                        as_of=moment,
                        dry_run=dry_run,
                        events_per_user=events_per_user,
                    )
                )
            except EventSourceUnavailable as exc:
                # 事件来源不可用：整用户跳过（不改状态，不删记录）
                report.skipped += stale_n
                report.errors.append(f"{user_id}: event_source_unavailable: {exc}")
                continue
            except NotFound:
                report.skipped += stale_n
                report.errors.append(f"{user_id}: inference_not_found")
                continue
            except Exception as exc:  # noqa: BLE001 - 单用户失败不阻塞整轮
                report.failed += stale_n
                report.errors.append(
                    f"{user_id}: {type(exc).__name__}: {exc}"
                )
                continue
            finally:
                report.errors.extend(self._errors)

            report.recomputed += recomputed
            report.superseded += superseded
            report.restored += restored
            report.skipped += skipped
            report.failed += failed

        return report

    # -------------------------------------------------------------- 扫描发现
    async def _stale_users(self, limit_users: int) -> list[tuple[UUID, int]]:
        """有 stale 推断的用户及其条数（按最早记录排序，保证可复现）。"""

        stmt = (
            select(
                InferenceLedger.user_id,
                func.count().label("stale_n"),
            )
            .where(
                InferenceLedger.status == InferenceStatus.STALE.value,
                InferenceLedger.deleted_at.is_(None),
            )
            .group_by(InferenceLedger.user_id)
            .order_by(func.min(InferenceLedger.created_at).asc())
            .limit(max(1, min(int(limit_users), 2000)))
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).all()
        return [(row.user_id, int(row.stale_n)) for row in rows if row.user_id]

    async def _stale_rows(self, user_id: UUID) -> list[_StaleRow]:
        """该用户的全部 stale 记录（未软删）。"""

        stmt = (
            select(InferenceLedger)
            .where(
                InferenceLedger.user_id == user_id,
                InferenceLedger.status == InferenceStatus.STALE.value,
                InferenceLedger.deleted_at.is_(None),
            )
            .order_by(InferenceLedger.created_at.asc())
        )
        async with self._db.session() as session:
            rows = list((await session.execute(stmt)).scalars().all())
        return [
            _StaleRow(
                inference_id=row.inference_id,
                task_type=row.task_type,
                subject_type=row.subject_type,
                subject_id=row.subject_id,
                series_key=row.series_key,
                inference_key=row.inference_key,
            )
            for row in rows
        ]

    # ------------------------------------------------------------ 单用户重算
    async def _recompute_user(
        self,
        user_id: UUID,
        *,
        as_of: datetime,
        dry_run: bool,
        events_per_user: int,
    ) -> tuple[int, int, int, int, int]:
        """返回 ``(recomputed, superseded, restored, skipped, failed)``。"""

        ctx = _ctx(user_id, as_of)
        rows = await self._stale_rows(user_id)
        if not rows:
            return 0, 0, 0, 0, 0

        supported = [row for row in rows if row.task_type in _RECOMPUTABLE]
        skipped = len(rows) - len(supported)
        if not supported:
            return 0, 0, 0, skipped, 0

        events = await self._load_events(user_id, events_per_user)
        if not events:
            return 0, 0, 0, skipped + len(supported), 0

        by_series, by_family = self._candidates(user_id, events, as_of)

        recomputed = superseded = restored = failed = 0
        for row in supported:
            candidate = by_series.get(row.series_key)
            replacement = candidate
            if replacement is None and row.task_type in _FAMILY_FALLBACK:
                # 同维度换了极值档：旧记录没有同序列替代，但结论已失效
                replacement = by_family.get((row.task_type, row.subject_type))
            if replacement is None:
                skipped += 1
                continue

            if dry_run:
                if candidate is not None and (
                    candidate.inference_key == row.inference_key
                ):
                    # 同键 → 证据未变，真跑会恢复 active 而不是 supersede
                    restored += 1
                else:
                    if candidate is not None:
                        recomputed += 1
                    superseded += 1
                continue

            created = False
            if candidate is not None:
                try:
                    record, created = await self._insert(ctx, candidate)
                except Exception as exc:  # noqa: BLE001 - 单条失败继续下一条
                    failed += 1
                    self._errors.append(
                        f"{user_id}:{row.task_type}:{row.subject_id}: "
                        f"insert {type(exc).__name__}: {exc}"
                    )
                    await self._mark_failed(ctx, row.inference_id, exc)
                    continue
                if record.inference_id == row.inference_id:
                    # 证据集与版本均未变 → 幂等键撞上旧 stale 自己。
                    # A.6 的 inference_key 不含 as_of，所以「同输入重算」必然
                    # 命中同一 key，无法产生新记录。此时重算的语义是
                    # **确认原结论仍然成立**，因此恢复 active（stale->active
                    # 已在 enums 中放行，理由见该处注释）。
                    try:
                        await self._restore_active(ctx, row.inference_id)
                        restored += 1
                    except (Conflict, NotFound):
                        skipped += 1
                    except Exception as exc:  # noqa: BLE001
                        failed += 1
                        self._errors.append(
                            f"{user_id}:{row.task_type}:{row.subject_id}: "
                            f"restore {type(exc).__name__}: {exc}"
                        )
                    continue
                if created or record.status == InferenceStatus.ACTIVE.value:
                    recomputed += 1

            try:
                await self._supersede(ctx, row.inference_id)
            except (Conflict, NotFound) as exc:
                # 并发下状态已变/已软删：不是失败，跳过（旧记录不再由本轮负责）
                self._errors.append(
                    f"{user_id}:{row.task_type}:{row.subject_id}: "
                    f"supersede {type(exc).__name__}: {exc}"
                )
                skipped += 1
                continue
            except Exception as exc:  # noqa: BLE001 - 新记录保留，下一轮收尾
                failed += 1
                self._errors.append(
                    f"{user_id}:{row.task_type}:{row.subject_id}: "
                    f"supersede {type(exc).__name__}: {exc}"
                )
                await self._mark_failed(ctx, row.inference_id, exc)
                continue

            superseded += 1

        return recomputed, superseded, restored, skipped, failed

    # ------------------------------------------------------------ 候选与写入
    def _candidates(
        self, user_id: UUID, events: Sequence[EventView], as_of: datetime
    ) -> tuple[
        dict[str, InferenceRecordCreate],
        dict[tuple[str, str], InferenceRecordCreate],
    ]:
        """按 task_type 分派重算，返回 ``(按 series, 按 family)`` 两张索引。

        family = ``(task_type, subject_type)``，只用于行为规律的「极值换档」。
        单个算法抛错不影响另一类（错误进 ``self._errors``，对应记录计 skipped）。
        """

        by_series: dict[str, InferenceRecordCreate] = {}
        by_family: dict[tuple[str, str], InferenceRecordCreate] = {}
        producers: tuple[
            tuple[InferenceTaskType, Callable[[], tuple[InferenceRecordCreate, ...]]],
            ...,
        ] = (
            (
                InferenceTaskType.BEHAVIOR_PATTERN,
                lambda: behavior_pattern.discover(
                    user_id=user_id,
                    events=events,
                    as_of=as_of,
                    computed_at=as_of,
                ),
            ),
            (
                InferenceTaskType.CHANGE_SIGNAL,
                lambda: (
                    change_signal.detect(
                        user_id=user_id,
                        events=events,
                        as_of=as_of,
                        computed_at=as_of,
                    ),
                ),
            ),
        )
        for task_type, produce in producers:
            try:
                records = produce()
            except Exception as exc:  # noqa: BLE001 - 单类算法失败不阻塞另一类
                self._errors.append(
                    f"{user_id}:{task_type.value}: compute "
                    f"{type(exc).__name__}: {exc}"
                )
                continue
            for record in records:
                by_series.setdefault(record.series_key, record)
                by_family.setdefault(
                    (record.task_type.value, record.subject.type), record
                )
        return by_series, by_family

    async def _insert(
        self, ctx: RequestContext, record: InferenceRecordCreate
    ) -> tuple[InferenceRecord, bool]:
        """幂等插入（瞬时 DB 错误重试 ``MAX_ATTEMPTS`` 次）。"""

        last: Exception | None = None
        for _ in range(MAX_ATTEMPTS):
            try:
                return await self._repo.insert(ctx, record)
            except OperationalError as exc:  # 瞬时故障，重试
                last = exc
            except Conflict as exc:  # 并发 idempotency 冲突，重试后通常会命中
                last = exc
        assert last is not None  # pragma: no cover - 循环至少执行一次
        raise last

    async def _restore_active(
        self, ctx: RequestContext, inference_id: UUID
    ) -> None:
        """stale -> active：重算确认证据未变，原结论仍成立。"""

        await self._repo.transition(
            ctx,
            inference_id,
            to_status=InferenceStatus.ACTIVE,
                reason=RESTORE_REASON,
            actor_type="system",
        )

    async def _supersede(self, ctx: RequestContext, inference_id: UUID) -> None:
        """旧 stale 记录 → superseded（走 ``repo.transition``，写状态事件）。"""

        last: Exception | None = None
        for _ in range(MAX_ATTEMPTS):
            try:
                await self._repo.transition(
                    ctx,
                    inference_id,
                    to_status=InferenceStatus.SUPERSEDED,
                    reason=SUPERSEDE_REASON,
                    actor_type="system",
                )
                return
            except OperationalError as exc:  # 瞬时故障，重试
                last = exc
        assert last is not None  # pragma: no cover
        raise last

    async def _load_events(
        self, user_id: UUID, events_per_user: int
    ) -> tuple[EventView, ...]:
        """只读拉取该用户事件（复用临时事件门面）。"""

        limit = max(1, min(int(events_per_user), _PAGE_EVENTS_MAX))
        async with self._db.session() as session:
            page = await SqlEventSource(session).list_events(user_id, limit=limit)
        return page.events

    async def _mark_failed(
        self, ctx: RequestContext, inference_id: UUID, exc: BaseException
    ) -> None:
        """把重算失败标在旧记录上（``recompute_state``，与 status 正交）。"""

        reason = f"{RECOMPUTE_VERSION}:{type(exc).__name__}:{exc}"[:250]
        try:
            await self._repo.set_recompute(
                ctx,
                inference_id,
                state=RecomputeState.FAILED,
                reason=reason,
            )
        except (Conflict, NotFound, OperationalError):
            return


def _ctx(user_id: UUID, as_of: datetime) -> RequestContext:
    """作业身份（``role=system``）；身份只来自这里，不来自外部入参。"""

    return RequestContext(
        user_id=user_id,
        space_id=None,
        role="system",
        request_id=f"recompute-{as_of.date().isoformat()}",
        trace_id="cognitive-recompute",
    )


def _as_utc(value: datetime) -> datetime:
    """一律换算为 aware UTC（naive 按 UTC 解释）。"""

    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
