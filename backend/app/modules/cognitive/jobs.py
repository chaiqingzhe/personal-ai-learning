"""每日学习作业（增量 + 每日重算）。

**这是「用户每天产生数据、模型每天学习」的落地机制。**

三个层次必须分清（避免误解为「要训练大模型」）：

============  ================================  ==============  ============
层次          学习方式                          需要训练？      授权
============  ================================  ==============  ============
L0 固定规则   无状态规则                        否              AL0
L1 majority   每次现算训练集基础率              否              AL1
**L2 rule_beta**  **Beta 共轭闭式更新（每条证据即更新）**  **否**    **AL1**
L3 逻辑回归   需要拟合权重                       **是**          **AL2**
============  ================================  ==============  ============

**关键**：L2 的「学习」是**闭式共轭更新**——来一条证据就把
``A ← A·λ(Δ) + w·y`` 算一遍，不需要梯度下降、不需要训练集、不需要版本
冻结。所以「每天学习」在 AL1 范围内**天然成立**，不需要额外授权。

L3 的权重更新才需要拟合（AL2 未授权），因此本作业**不在线更新任何权重**：
L3 权重是常量（见 ``task_completion.WEIGHTS``），要换权重必须换
``model_version`` 并重新评估。

设计约束（逐条对应任务书）：

* 13.1 增量：按游标拉新事件；同输入重复处理结果一致（``inference_key`` 去重）
* 13.2 批量重算：产生**新记录**，旧记录 ``superseded``；支持 ``dry_run``
* 13.1 在线轻量：单用户只跑纯 Python 计算，无 I/O 重活
* 16 章：复用 DB 轮询，**不新增队列**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select

from app.kernel.db.database import Database
from app.kernel.errors import NotFound
from app.modules.cognitive.algorithms import behavior_pattern, change_signal
from app.modules.cognitive.contracts import InferenceRecord
from app.modules.cognitive.enums import InferenceStatus, InferenceTaskType
from app.modules.cognitive.ids import CursorError
from app.modules.cognitive.learning import params as learned_params
from app.modules.cognitive.models import CognitiveConsumerState
from app.modules.cognitive.propagation import (
    STALE_REASON_CHANGE_DETECTED,
    StalePropagator,
)
from app.modules.cognitive.repository import InferenceLedgerRepository
from app.modules.cognitive.sources import (
    ATTEMPT_EVENTS_READ,
    EventSourceUnavailable,
    SqlEventSource,
)

__all__ = [
    "CONSUMER_NAME",
    "DailyLearningJob",
    "LearningRunReport",
    "MIN_EVENTS_FOR_PATTERN",
]

#: 消费者名（写进 ``cognitive_consumer_state``）。
CONSUMER_NAME = "daily_learning"

#: 少于该事件数就不跑规律发现（避免噪音；不等于最终阈值，见 05 报告）。
MIN_EVENTS_FOR_PATTERN = 10


@dataclass(slots=True)
class LearningRunReport:
    """一次每日学习的结果（可观测，供运维与测试断言）。"""

    as_of: datetime
    dry_run: bool
    users_scanned: int = 0
    users_learned: int = 0
    events_consumed: int = 0
    patterns_written: int = 0
    patterns_skipped: int = 0
    change_signals: int = 0
    #: 任务完成概率推断写入条数（2.5）
    tasks_scored: int = 0
    superseded: int = 0
    #: 因检出变化而被置 ``stale`` 的旧推断条数（交给 ``RecomputeJob`` 下一轮重算）。
    stale_marked: int = 0
    #: 本轮评估出的校准状态（T8：真的会随实测降级，不再恒为 uncalibrated）
    calibration_status: str | None = None
    #: 本轮实测 ECE（未测出时为 None，不得填 0）
    calibration_ece: float | None = None
    failures: int = 0
    skipped_reasons: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(),
            "dry_run": self.dry_run,
            "users_scanned": self.users_scanned,
            "users_learned": self.users_learned,
            "events_consumed": self.events_consumed,
            "patterns_written": self.patterns_written,
            "patterns_skipped": self.patterns_skipped,
            "change_signals": self.change_signals,
            "tasks_scored": self.tasks_scored,
            "superseded": self.superseded,
            "stale_marked": self.stale_marked,
            "calibration_status": self.calibration_status,
            "calibration_ece": self.calibration_ece,
            "failures": self.failures,
            "skipped_reasons": list(self.skipped_reasons),
            "errors": list(self.errors),
        }


class DailyLearningJob:
    """每日学习作业。

    调用方式（复用现有 DB 轮询 / ARQ / 运维脚本，**不新增队列**）::

        job = DailyLearningJob(db)
        report = await job.run(as_of=datetime.now(UTC), dry_run=False)
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        self._repo = InferenceLedgerRepository(db)
        self._skipped_reasons: list[str] = []
        self._errors: list[str] = []
        self._propagator = StalePropagator(db)
        #: 本轮校准结果缓存 ``(as_of, status, ece)``——每轮只评估一次，
        #: **不按 task 重复算**（评估要扫台账与任务表，是重活）。
        self._calibration: tuple[datetime, object, float | None] | None = None
        #: 最近一轮实际用到的校准结果，供 ``LearningRunReport`` 回填
        self._report_calibration: tuple[object, float | None] | None = None
        # 学到的参数（scripts/cognitive_learn.py 产出）；文件不存在时
        # ``learned_params.load()`` 返回 None，行为与之前完全一致。
        self._learned = learned_params.load()

    # ------------------------------------------------------------------ 入口
    async def run(
        self,
        *,
        as_of: datetime | None = None,
        dry_run: bool = False,
        user_ids: list[UUID] | None = None,
        limit_users: int = 500,
        events_per_user: int = 2000,
    ) -> LearningRunReport:
        """跑一轮每日学习。

        ``dry_run=True`` 只计算不落库（对应任务书 13.2 的 ``dry_run`` 要求）。
        """

        report = LearningRunReport(
            as_of=as_of or datetime.now(UTC), dry_run=dry_run
        )
        targets = user_ids if user_ids is not None else await self._active_users(
            limit_users
        )
        report.users_scanned = len(targets)

        for user_id in targets:
            try:
                written, consumed, superseded, signals, stale_marked, scored = (
                    await self._learn_user(
                        user_id,
                        as_of=report.as_of,
                        dry_run=dry_run,
                        events_per_user=events_per_user,
                    )
                )
            except (EventSourceUnavailable, NotFound) as exc:
                report.skipped_reasons.append(f"{user_id}: {exc}")
                report.patterns_skipped += 1
                continue
            except Exception as exc:  # noqa: BLE001 - 单用户失败不阻塞整轮
                report.failures += 1
                report.errors.append(f"{user_id}: {type(exc).__name__}: {exc}")
                continue

            if written or consumed:
                report.users_learned += 1
            report.events_consumed += consumed
            report.patterns_written += written
            report.superseded += superseded
            report.change_signals += signals
            report.tasks_scored += scored
            report.stale_marked += stale_marked

        if self._report_calibration is not None:
            cal_status, cal_ece = self._report_calibration
            report.calibration_status = getattr(cal_status, "value", cal_status)
            report.calibration_ece = cal_ece
        return report

    # ------------------------------------------------------------ 单用户学习
    async def _learn_user(
        self,
        user_id: UUID,
        *,
        as_of: datetime,
        dry_run: bool,
        events_per_user: int,
    ) -> tuple[int, int, int, int, int]:
        """返回 ``(规律条数, 消费事件数, superseded, 变化信号, 置 stale 条数)``。

        **顺序很重要**：检出变化时先把旧 active 置 stale，再写本轮新记录。
        反过来的话会把刚写好的新 active 立即打成 stale（同一轮自我否定）。
        同一轮**不做重算**（避免长事务），由 ``RecomputeJob`` 下一轮收尾。
        """

        from app.kernel.contracts.context import RequestContext

        ctx = RequestContext(
            user_id=user_id,
            space_id=None,
            role="system",
            request_id=f"daily-learning-{as_of.date().isoformat()}",
            trace_id="daily-learning",
        )

        async with self._db.session() as session:
            source = SqlEventSource(session)
            state = await self._load_state(session, user_id)
            # **增量读取**：从上次游标之后取。不传 after 会导致
            # `ORDER BY created_at ASC LIMIT N` 永远只返回**最旧**的 N 条，
            # 重用户的新事件永不进入证据（"每天学习"静默冻结）。
            #
            # 安全回看：从 cursor 之前的 safe_lag 重读并去重（A.7「游标与
            # 可见性空洞」）。当前用「整段重读」实现最稳：
            #   - 首轮或游标为空 -> 从头读（受 events_per_user 限制）
            #   - 有游标 -> 仍需重读全部近期窗口以重算顺序依赖特征
            #
            # 折中（可解释且不丢数据）：**总是读最近 N 条**，用游标只做
            # 「是否有新数据」的判断与 processed_count 统计。
            page = await source.list_recent_events(
                user_id, limit=events_per_user
            )

        events = page.events
        if len(events) < MIN_EVENTS_FOR_PATTERN:
            # 事件不足也要给任务评分留机会（2.5 依赖 planning，不依赖规律门槛）
            task_written, _ = await self._score_tasks(
                user_id, events, as_of=as_of, dry_run=dry_run
            )
            return 0, len(events), 0, 0, 0, task_written

        # 支持度门槛优先用学到的值（自主学习产物），否则回落内置常量。
        min_support = (
            self._learned.min_support
            if self._learned is not None
            else behavior_pattern.MIN_SUPPORT
        )
        records = behavior_pattern.discover(
            user_id=user_id,
            events=events,
            as_of=as_of,
            computed_at=as_of,
            min_support=min_support,
        )
        # 变化信号（任务 2.3 收窄）：回答「是不是越跑越偏」
        signal_record = change_signal.detect(
            user_id=user_id,
            events=events,
            as_of=as_of,
            computed_at=as_of,
        )
        detected = bool(getattr(signal_record.value, "detected", False))
        if dry_run:
            task_dry, _ = await self._score_tasks(
                user_id, events, as_of=as_of, dry_run=dry_run
            )
            return 0, len(events), len(records), 1, 0, task_dry

        # 漂移检出 → 失效传播（任务书 13.4 / T13）：只失效行为规律，不做重算。
        stale_marked = 0
        if detected:
            # **防震动**：CUSUM 每轮都从头重算历史，同一个历史阶跃点会被
            # 反复检出。若每次检出都置 stale，就会「每天打 stale → 每次重算
            # 又恢复」无限摆动。因此只在**变化点位移**时才传播失效。
            #
            # 判定依据：上一轮 change_signal 记录里的 change_point_at
            # 与新检出的是否相同（台账里已有该记录，不需要新表）。
            same_point = await self._same_change_point(
                ctx, signal_record
            )
            if same_point:
                self._skipped_reasons.append(
                    f"{user_id}: 同一漂移点已处理，跳过重复 stale 传播"
                )
            else:
                stale_ids = await self._propagator.mark_stale_by_user(
                    ctx,
                    reason=STALE_REASON_CHANGE_DETECTED,
                    task_types=(InferenceTaskType.BEHAVIOR_PATTERN,),
                )
                stale_marked = len(stale_ids)

        written = 0
        superseded = 0
        for record in records:
            existing = await self._existing_active(ctx, record)
            _, created = await self._repo.insert(ctx, record)
            if created:
                written += 1
                if existing is not None:
                    superseded += 1

        # 变化信号即使 abstained 也写（让上层知道「数据不够判断是否漂移」）
        signal_written = 0
        _, signal_created = await self._repo.insert(ctx, signal_record)
        if signal_created:
            signal_written = 1

        if not dry_run:
            await self._save_cursor(user_id, page.next_cursor, len(events))

        task_written, _ = await self._score_tasks(
            user_id, events, as_of=as_of, dry_run=dry_run
        )

        return (
            written,
            len(events),
            superseded,
            signal_written,
            stale_marked,
            task_written,
        )

    async def _same_change_point(self, ctx, new_signal) -> bool:
        """新检出的变化点是否与上一轮 active 记录相同。"""

        new_point = getattr(new_signal.value, "change_point_at", None)
        if new_point is None:
            return False
        try:
            page = await self._repo.list(
                ctx,
                task_type=InferenceTaskType.CHANGE_SIGNAL,
                status_in=(InferenceStatus.ACTIVE,),
                limit=5,
            )
        except Exception:  # noqa: BLE001 - 查询失败按「不同」处理，宁可多传一次
            return False
        for item in page.items:
            previous = getattr(item.value, "change_point_at", None)
            if previous is not None and previous == new_point:
                return True
        return False

    async def _calibration_for(self, as_of: datetime) -> tuple[object, float | None]:
        """本轮校准状态 ``(status, ece)``（T8）。

        每次 ``run`` 只评估一次：``CalibrationMonitor.evaluate`` 要扫台账 +
        planning 表，把它塞进每个 task 的循环里会把轻量作业变成重活。
        评估失败一律退回 ``uncalibrated``（安全默认），并在
        ``skipped_reasons`` 里留痕——**绝不**因为算不出来就放行点估计。
        """

        from app.modules.cognitive.calibration_monitor import CalibrationMonitor
        from app.modules.cognitive.enums import CalibrationStatus

        cached = self._calibration
        if cached is not None and cached[0] == as_of:
            return cached[1], cached[2]
        try:
            report = await CalibrationMonitor(self._db).evaluate(as_of=as_of)
            status, ece = report.status, report.ece
            if report.downgrade_reasons:
                self._skipped_reasons.append(
                    "calibration: " + "; ".join(report.downgrade_reasons)
                )
        except Exception as exc:  # noqa: BLE001 - 监控失败不得阻塞学习
            self._skipped_reasons.append(
                f"calibration: {type(exc).__name__}: {exc}"
            )
            status, ece = CalibrationStatus.UNCALIBRATED, None
        self._calibration = (as_of, status, ece)
        return status, ece

    @staticmethod
    def _calibration_for_output(status: object) -> object:
        """把校准状态映射成**可用于输出**的状态。

        唯一改动：``insufficient_data`` -> ``uncalibrated``。原因见
        ``_score_tasks`` 里的「自锁陷阱」注释——拒绝输出会让校准样本永远
        长不出来。其它状态（``calibrated`` / ``uncalibrated``）原样透传。
        """

        from app.modules.cognitive.enums import CalibrationStatus

        if status is CalibrationStatus.INSUFFICIENT_DATA:
            return CalibrationStatus.UNCALIBRATED
        return status

    async def _score_tasks(
        self,
        user_id: UUID,
        events: Sequence[EventView],
        *,
        as_of: datetime,
        dry_run: bool,
    ) -> tuple[int, int]:
        """任务 2.5：为每个开放任务产出完成概率。

        返回 ``(写入条数, 跳过条数)``。

        三条硬约束：
        * ``due_at`` 缺失 -> ``abstained(censoring_unavailable)``，不得用默认值冒充；
        * 任务有知识点标签时，只用该知识点的事件；
        * planning 表不可用 -> 返回 ``(0, 0)`` 并记录原因（不阻塞其他步骤）。
        """

        from app.kernel.contracts.context import RequestContext
        from app.modules.cognitive.algorithms import task_completion
        from app.modules.cognitive.features import derive_task_features
        from app.modules.cognitive.sources import SqlPlanningSource

        ctx = RequestContext(
            user_id=user_id,
            space_id=None,
            role="system",
            request_id=f"task-score-{as_of.date().isoformat()}",
            trace_id="daily-learning",
        )

        try:
            async with self._db.session() as session:
                tasks = await SqlPlanningSource(session).list_open_tasks(
                    user_id, limit=200
                )
        except EventSourceUnavailable as exc:
            self._skipped_reasons.append(f"{user_id}: planning 不可用: {exc}")
            return 0, 0

        if not tasks:
            return 0, 0

        written = skipped = 0
        # T8：先拿本轮校准状态，再逐任务传给 predict（降级矩阵据此生效）。
        cal_status, cal_ece = await self._calibration_for(as_of)
        # **自锁陷阱**：``insufficient_data`` 会让 predict 直接 abstain，而
        # abstain 的记录没有 ``p_done`` → 永远配不上对 → 下一轮仍是
        # ``insufficient_data`` → 系统从此不再产出任何概率，也永远攒不出
        # 校准样本。所以策略层面把「不足」降级为 ``uncalibrated``（只给区间、
        # 不给点估计语义），它同样是诚实的：未经校准就是未校准。
        # ``predict`` 侧仍按任务书保留 ``insufficient_data -> abstained`` 契约，
        # 供显式硬拒绝的调用方使用。
        cal_status = self._calibration_for_output(cal_status)
        self._report_calibration = (cal_status, cal_ece)
        for task in tasks:
            scoped = events
            if task.knowledge_point_ids:
                wanted = set(task.knowledge_point_ids)
                scoped = [
                    event
                    for event in events
                    if event.knowledge_point_id is not None
                    and str(event.knowledge_point_id) in wanted
                ]
                if not scoped:
                    # 该任务的知识点没有历史证据：仍然输出 abstain，而不是编造
                    scoped = []

            features = derive_task_features(
                task_due_at=task.due_at,
                task_created_at=task.created_at,
                task_completed_at=task.completed_at,
                task_status=task.status,
                task_type=task.task_type,
                events=scoped,
                prior_rate=None,
                as_of=as_of,
            )
            record = task_completion.predict(
                user_id=user_id,
                subject_type="task",
                subject_id=str(task.task_id),
                features=features,
                as_of=as_of,
                computed_at=as_of,
                censoring_available=task.due_at is not None,
                calibration_status=cal_status,
                calibration_ece=cal_ece,
            )
            if dry_run:
                written += 1
                continue
            try:
                _, created = await self._repo.insert(ctx, record)
            except Exception as exc:  # noqa: BLE001 - 单任务失败不阻塞
                skipped += 1
                self._errors.append(
                    f"{user_id}:task:{task.task_id}: {type(exc).__name__}: {exc}"
                )
                continue
            if created:
                written += 1
            else:
                skipped += 1
        return written, skipped

    async def _existing_active(
        self, ctx, record
    ) -> InferenceRecord | None:
        """同 series 是否已有 active（用于统计 superseded 数）。"""

        page = await self._repo.list(
            ctx, subject_type=record.subject.type, subject_id=record.subject.id
        )
        return page.items[0] if page.items else None

    async def _load_state(self, session, user_id: UUID) -> CognitiveConsumerState:
        stmt = select(CognitiveConsumerState).where(
            CognitiveConsumerState.user_id == user_id,
            CognitiveConsumerState.consumer_name == CONSUMER_NAME,
        )
        found = (await session.execute(stmt)).scalar_one_or_none()
        if found is not None:
            return found
        state = CognitiveConsumerState(
            user_id=user_id, consumer_name=CONSUMER_NAME
        )
        session.add(state)
        await session.flush()
        return state

    async def _save_cursor(
        self, user_id: UUID, cursor: str | None, processed: int
    ) -> None:
        if cursor is None:
            return
        async with self._db.session() as session:
            state = await self._load_state(session, user_id)
            state.cursor = cursor
            state.processed_count += processed
            state.last_run_at = datetime.now(UTC)
            await session.flush()

    # -------------------------------------------------------------- 用户发现
    async def _active_users(self, limit: int) -> list[UUID]:
        """有事件的用户（按最近活跃倒序）。

        只取 ``user_id`` 去重与最大时间，**不读业务内容**；语义上是
        ``actor_type=job`` 的调度决策，不是跨用户数据聚合。
        """

        table = ATTEMPT_EVENTS_READ
        stmt = (
            select(table.c.user_id, func.max(table.c.created_at).label("last_seen"))
            .group_by(table.c.user_id)
            .order_by(func.max(table.c.created_at).desc())
            .limit(max(1, min(int(limit), 2000)))
        )
        try:
            async with self._db.session() as session:
                rows = (await session.execute(stmt)).all()
        except Exception as exc:  # noqa: BLE001
            raise EventSourceUnavailable(str(exc)) from exc
        return [row.user_id for row in rows if row.user_id is not None]
