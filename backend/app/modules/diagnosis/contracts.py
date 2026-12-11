"""``diagnosis`` 模块对外契约（其他模块只允许 import 本文件）。

两个服务：

* :class:`PriorSignalService` —— 第 0 层先验降级链。``attempts`` 的
  ``StateRepository`` 在新建 ``user_knowledge_states`` 行时通过
  ``prior_provider`` 回调消费它（依赖倒置：``attempts`` 不 import 本模块）。
* :class:`DiagnosisService` —— 第 1 层诊断会话（API 层与测试使用）。

``Prior(m, n0, source, confidence)`` 是**先验信号级**表示：``m`` 是 Beta 均值，
``n0`` 是等效样本数（一律封顶 10）。换算成后验参数时 ``alpha = m·n0``、
``beta = (1−m)·n0``；``uniform`` 先验按项目书 4.3.1 的 ``Beta(1,1)`` 处理。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping
from uuid import UUID

#: 先验等效样本数一律封顶 10（项目书 4.3.1 / 4.4）。
PRIOR_N0_CAP: float = 10.0

#: 兜底均匀先验：``uniform(0.5, 1)``（任务书 4.4 第 0 层）。
UNIFORM_PRIOR_MEAN: float = 0.5
UNIFORM_PRIOR_N0: float = 1.0

#: ``user_prior_signals.source`` 允许值（与 4.3.3 的 CHECK 一致）。
PRIOR_SOURCES: tuple[str, ...] = (
    "imported",
    "self_report",
    "graph_topology",
    "peer_aggregate",
    "llm_draft",
    "uniform",
)

#: 降级链顺序（4.4 第 0 层）：优先级 0 → 优先级 3 → 兜底。
PRIOR_PRIORITY: tuple[str, ...] = (
    "imported",
    "self_report",
    "graph_topology",
    "peer_aggregate",
    "llm_draft",
)

#: 各档先验的固定 ``prior_confidence``（4.4）。只用于展示/排序，不进公式。
PRIOR_CONFIDENCE: dict[str, float] = {
    "imported": 0.45,
    "self_report": 0.30,
    "graph_topology": 0.35,
    "peer_aggregate": 0.25,
    "llm_draft": 0.15,
}


@dataclass(frozen=True, slots=True)
class Prior:
    """一条先验信号换算出的 Beta 先验参数 + 溯源。

    ``m`` / ``n0`` 是算法层口径；``alpha`` / ``beta`` 是写入
    ``user_knowledge_states.prior_alpha/beta`` 的落库口径。
    """

    m: float = UNIFORM_PRIOR_MEAN
    n0: float = UNIFORM_PRIOR_N0
    source: str = "uniform"
    confidence: float | None = None
    version: str | None = None

    @property
    def effective_n0(self) -> float:
        """``n0`` 封顶 10、不为负。"""

        return min(max(float(self.n0), 0.0), PRIOR_N0_CAP)

    @property
    def alpha(self) -> float:
        # 4.3.1：无可用先验时 Beta(1,1)；uniform 信号等价于「无信息」。
        if self.source == "uniform":
            return 1.0
        return max(float(self.m) * self.effective_n0, 1e-12)

    @property
    def beta(self) -> float:
        if self.source == "uniform":
            return 1.0
        return max((1.0 - float(self.m)) * self.effective_n0, 1e-12)


UNIFORM_PRIOR = Prior()


@dataclass(frozen=True, slots=True)
class PriorSignal:
    """一档先验信号的原始输入（``user_prior_signals`` 的一行）。"""

    source: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    confidence: float | None = None
    version: str | None = None


@dataclass(frozen=True, slots=True)
class DiagnosisSessionView:
    """会话只读投影。"""

    session_id: UUID
    space_id: UUID
    user_id: UUID
    stage_tag: str
    status: str
    question_budget: int
    asked_count: int
    max_sessions: int
    started_at: datetime
    ended_at: datetime | None
    provisional: bool
    stopped_reason: str | None
    verdict: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class DiagnosisVerdictView:
    """单知识点三档结论（``level`` 不含百分比语义）。"""

    knowledge_point_id: UUID
    level: str
    mastery_estimate: float
    uncertainty: float
    is_provisional: bool
    unstable: bool = False


@dataclass(frozen=True, slots=True)
class NextQuestionView:
    """下一题投影（选题结果 + 预测通过概率）。"""

    question_id: UUID
    version: int
    stem: str
    question_type: str
    difficulty: float | None
    knowledge_point_ids: tuple[UUID, ...]
    predicted_probability: float


@dataclass(frozen=True, slots=True)
class AnswerResult:
    """一次答题后的会话快照与停诊结果。"""

    session: DiagnosisSessionView
    stopped: bool
    stop_reason: str | None
    question_id: UUID
    is_correct: bool | None
    grading_source: str = "objective_auto"


class PriorSignalService(ABC):
    """第 0 层先验提供者（``attempts.state_repository`` 的注入点）。"""

    @abstractmethod
    async def get_prior(self, user_id: UUID, knowledge_point_id: UUID) -> Prior:
        """按 ``imported → self_report → graph_topology → peer_aggregate →
        llm_draft → uniform`` 降级；无信号返回 ``uniform(0.5, 1)``。"""

    @abstractmethod
    async def record_signal(
        self,
        user_id: UUID,
        knowledge_point_id: UUID,
        *,
        source: str,
        payload: Mapping[str, Any] | None = None,
        confidence: float | None = None,
        version: str | None = None,
    ) -> None:
        """写入/覆盖一档先验信号（唯一键 user+kp+source）。"""


class DiagnosisService(ABC):
    """第 1 层节点化诊断会话。"""

    @abstractmethod
    async def create_session(
        self,
        ctx: Any,
        *,
        stage_tag: str | None = None,
    ) -> DiagnosisSessionView: ...

    @abstractmethod
    async def get_session(self, ctx: Any, session_id: UUID) -> DiagnosisSessionView: ...

    @abstractmethod
    async def answer(
        self,
        ctx: Any,
        session_id: UUID,
        *,
        question_id: UUID,
        is_correct: bool | None = None,
        submitted_answer: Any | None = None,
        duration_ms: int | None = None,
        task_id: UUID | None = None,
        tutor_session_id: UUID | None = None,
    ) -> AnswerResult: ...

    @abstractmethod
    async def stop(self, ctx: Any, session_id: UUID) -> DiagnosisSessionView: ...

    @abstractmethod
    async def verdict(
        self, ctx: Any, session_id: UUID
    ) -> tuple[DiagnosisSessionView, list[DiagnosisVerdictView]]: ...

    @abstractmethod
    async def next_question(
        self, ctx: Any, session_id: UUID
    ) -> NextQuestionView | None: ...


__all__ = [
    "AnswerResult",
    "DiagnosisService",
    "DiagnosisSessionView",
    "DiagnosisVerdictView",
    "NextQuestionView",
    "PRIOR_CONFIDENCE",
    "PRIOR_N0_CAP",
    "PRIOR_PRIORITY",
    "PRIOR_SOURCES",
    "Prior",
    "PriorSignal",
    "PriorSignalService",
    "UNIFORM_PRIOR",
    "UNIFORM_PRIOR_MEAN",
    "UNIFORM_PRIOR_N0",
]