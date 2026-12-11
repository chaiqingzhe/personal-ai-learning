"""Request/response schemas for ``/api/v1/platform``."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


class ConfigPutRequest(BaseModel):
    # 配置段可能是 dict（stage_profiles）也可能是标量（stage_tag="middle"），
    # 因此不能把类型钉成 dict——钉死会让 GET /platform/config/stage_tag 直接 500。
    value: Any = None
    note: str | None = Field(default=None, max_length=500)


class ConfigSectionResponse(BaseModel):
    section: str
    space_id: str | None
    value: Any = None
    registry_version: int


class ConfigPublishResponse(BaseModel):
    section: str
    space_id: str | None
    value: Any = None
    registry_version: int
    config_version_rows: int


class ConfirmationCreateRequest(BaseModel):
    # Mirrors ``platform.contracts.CONFIRMATION_KINDS``; ``parse_failure`` is the
    # ingestion-owned terminal parse failure item (7.2 L3).
    kind: Literal["question_fix", "plan_change", "parse_failure", "other"]
    payload: dict[str, Any] = Field(default_factory=dict)
    dedupe_key: str = Field(min_length=1, max_length=200)


class ConfirmationResolveRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class KillSwitchRequest(BaseModel):
    level: Literal["tool", "agent", "space", "global"]
    target: str | None = Field(default=None, max_length=200)
    enabled: bool = True


class ToolInvokeRequest(BaseModel):
    tool_name: str = Field(min_length=1, max_length=100)
    intent: str = Field(default="", max_length=500)
    args: dict[str, Any] = Field(default_factory=dict)
    agent_name: str = Field(default="manual", max_length=100)
    workflow_id: UUID = Field(default_factory=uuid4)
    node_id: str = Field(default="manual", max_length=100)
    deterministic_target_id: str = Field(default="manual", max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkflowStepRequest(BaseModel):
    """One deterministic step of a V1 workflow plan (7.8)."""

    tool_name: str = Field(min_length=1, max_length=100)
    intent: str = Field(default="", max_length=500)
    args: dict[str, Any] = Field(default_factory=dict)
    deterministic_target_id: str = Field(default="", max_length=200)


class WorkflowRunRequest(BaseModel):
    """``POST /workflows/run`` body; mirrors :class:`WorkflowPlan`.

    ``max_steps`` / ``max_wall_clock_s`` are hard-capped at 10 / 120 by the
    project book; a plan whose ``steps`` exceed ``max_steps`` is accepted and
    then terminated by the runner with ``budget_max_steps`` (the budget gate,
    not request validation, owns that decision).
    """

    workflow_id: UUID = Field(default_factory=uuid4)
    steps: list[WorkflowStepRequest] = Field(min_length=1, max_length=50)
    max_steps: int = Field(default=10, ge=1, le=10)
    max_wall_clock_s: int = Field(default=120, ge=1, le=120)
    max_cost_credits: float | None = Field(default=None, ge=0, le=1_000_000)
    agent_name: str = Field(default="workflow_runner", min_length=1, max_length=100)

    def to_plan(self, workflow_id: UUID | None = None) -> Any:
        """Build a validated :class:`WorkflowPlan` without importing it here."""

        from app.modules.platform.workflow import coerce_plan

        return coerce_plan(
            {
                "workflow_id": workflow_id or self.workflow_id,
                "steps": [step.model_dump() for step in self.steps],
                "max_steps": self.max_steps,
                "max_wall_clock_s": self.max_wall_clock_s,
                "max_cost_credits": self.max_cost_credits,
                "agent_name": self.agent_name,
            }
        )


class WorkflowResumeRequest(BaseModel):
    """``POST /workflows/{id}/resume`` body (7.8 / 14.1 pause → accept → resume).

    ``steps`` is optional on purpose:

    * when the API process still holds the paused plan (same process that ran
      it), an empty body resumes from that snapshot;
    * after a restart the snapshot is gone — the client resends the *identical*
      step list so the executor's idempotency keys line up and completed steps
      are replayed instead of re-executed.

    Everything else mirrors :class:`WorkflowRunRequest` so a resumed plan keeps
    exactly the same budget caps as the original run.
    """

    steps: list[WorkflowStepRequest] | None = Field(default=None, max_length=50)
    max_steps: int = Field(default=10, ge=1, le=10)
    max_wall_clock_s: int = Field(default=120, ge=1, le=120)
    max_cost_credits: float | None = Field(default=None, ge=0, le=1_000_000)
    agent_name: str = Field(default="workflow_runner", min_length=1, max_length=100)

    def to_plan(self, workflow_id: UUID) -> Any:
        """Build the resumed plan for ``workflow_id`` (``steps`` must be present)."""

        if not self.steps:
            raise ValueError("steps 为空")
        return WorkflowRunRequest(
            workflow_id=workflow_id,
            steps=self.steps,
            max_steps=self.max_steps,
            max_wall_clock_s=self.max_wall_clock_s,
            max_cost_credits=self.max_cost_credits,
            agent_name=self.agent_name,
        ).to_plan(workflow_id)


class PiiScrubRequest(BaseModel):
    text: str = Field(max_length=20000)


class PiiScrubResponse(BaseModel):
    text: str
    pii_found: bool
    mapping_count: int


class PiiPolicyStat(BaseModel):
    """One ``policy`` bucket of the count-only scrub audit."""

    policy: str
    count: int
    entity_count: int


class PiiStatsResponse(BaseModel):
    """``GET /pii/stats`` — aggregates only; never plaintext or the mapping."""

    space_id: str
    days: int
    since: datetime
    total_count: int
    total_entity_count: int
    by_policy: list[PiiPolicyStat] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Growth overview / report (12.3)
# ---------------------------------------------------------------------------
GrowthPeriod = Literal["day", "week", "month"]


class GrowthEvidenceSummary(BaseModel):
    """作答证据计数：窗口内总数 + 按证据类型分桶（空窗口全 0）。"""

    total: int = 0
    by_type: dict[str, int] = Field(default_factory=dict)


class GrowthMasterySummary(BaseModel):
    """账号级掌握现状：知识点个数、平均 ``mastery_prob`` 与五级分布。"""

    count: int = 0
    avg_mastery_prob: float = 0.0
    level_counts: dict[str, int] = Field(default_factory=dict)


class GrowthTasksSummary(BaseModel):
    """窗口内任务口径 + ``capacity_ledger`` 的已用分钟合计。"""

    planned: int = 0
    done: int = 0
    avg_minutes: float = 0.0
    used_minutes: int = 0


class GrowthAttemptRef(BaseModel):
    """一次可追溯的作答（报告 → 那次作答的链接锚点）。"""

    attempt_id: str
    question_id: str
    evidence_type: str
    created_at: datetime


class GrowthWeakPoint(BaseModel):
    """一个薄弱知识点（``mastery_prob < 0.4`` 且独立样本 ``>= 2``）。"""

    knowledge_point_id: str
    mastery_prob: float
    independent_sample_count: int
    mastery_level: str
    #: 该知识点的作答（本期窗口内优先，最多 5 条）——报告可点回那次作答。
    attempts: list[GrowthAttemptRef] = Field(default_factory=list)


class GrowthTopGain(BaseModel):
    """一条「进步」：当前逐点掌握度 − 同 period 上一条快照的掌握度。

    ``delta`` 恒为正（只报告提升），按 ``delta`` 降序取前 5；``mastery_prob`` 是
    当前值，``previous_mastery_prob`` 是基线快照里的值。
    """

    knowledge_point_id: str
    delta: float
    previous_mastery_prob: float
    mastery_prob: float
    mastery_level: str = ""
    independent_sample_count: int = 0
    #: 当前掌握度对应的作答（最多 5 条），用于从「进步」跳回证据。
    attempts: list[GrowthAttemptRef] = Field(default_factory=list)


class GrowthOverviewResponse(BaseModel):
    """``GET /growth/overview`` — 只读聚合，窗口为半开区间 ``[start, end)``。"""

    period: GrowthPeriod
    start: datetime
    end: datetime
    evidence: GrowthEvidenceSummary
    mastery: GrowthMasterySummary
    tasks: GrowthTasksSummary
    streak_days: int = 0
    weak_points: list[GrowthWeakPoint] = Field(default_factory=list)
    top_gains: list[GrowthTopGain] = Field(default_factory=list)
    snapshot_at: datetime


class GrowthReportResponse(GrowthOverviewResponse):
    """``GET /growth/report`` — overview 加上确定性的行动建议。"""

    suggestions: list[str] = Field(default_factory=list)