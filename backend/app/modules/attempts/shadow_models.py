"""影子预测表（A5：pyBKT 影子运行，只读旁路）。

``shadow_predictions`` 是**只追加**的预测台账：每次预测记录
``model_name`` / ``model_version`` / ``predicted_at`` / ``predicted_prob``
与同一时刻的规则基线 ``baseline_prob``；后续独立作答只回填本行的
``outcome_*`` 三列，**绝不**写 ``user_knowledge_states``、``tasks.due_at``
或任何画像/排程字段。

与 ``attempts.models`` 分文件是为了不把 A3 已验收的证据表/状态表混入
影子通道；本表无跨模块外键，SQLite ``create_all`` 与 PostgreSQL 迁移
（``009_shadow_predictions``）口径一致。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.kernel.db.base import Base


class ShadowPrediction(Base):
    """一条带版本与时间戳的影子预测（预测时只写，结果后补）。"""

    __tablename__ = "shadow_predictions"
    __table_args__ = (
        CheckConstraint(
            "predicted_prob >= 0 AND predicted_prob <= 1",
            name="predicted_prob_range",
        ),
        CheckConstraint(
            "baseline_prob >= 0 AND baseline_prob <= 1",
            name="baseline_prob_range",
        ),
        Index(
            "ix_shadow_predictions_space_model_predicted",
            "space_id",
            "model_version",
            "predicted_at",
        ),
        Index(
            "ix_shadow_predictions_user_kp_predicted",
            "user_id",
            "knowledge_point_id",
            "predicted_at",
        ),
        Index("ix_shadow_predictions_outcome", "outcome_attempt_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    space_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True
    )
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    knowledge_point_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False
    )
    question_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))

    #: 模型身份与版本锁：``pyBKT`` 口径 + 前向推理实现版本。
    model_name: Mapped[str] = mapped_column(String(32), nullable=False)
    model_version: Mapped[str] = mapped_column(String(96), nullable=False)
    feature_version: Mapped[str] = mapped_column(String(48), nullable=False)
    #: ``pybkt``（已安装）或 ``bkt_default_forward``（默认参数前向推理）。
    engine: Mapped[str] = mapped_column(String(24), nullable=False)

    predicted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    predicted_prob: Mapped[float] = mapped_column(Float, nullable=False)
    baseline_name: Mapped[str] = mapped_column(String(32), nullable=False)
    baseline_prob: Mapped[float] = mapped_column(Float, nullable=False)

    #: 预测时刻的冷启动分档依据：该用户在该考点上的第几条证据、该题历史作答数。
    user_seq_index: Mapped[int | None] = mapped_column(Integer)
    item_count: Mapped[int | None] = mapped_column(Integer)

    #: 后续**独立**作答（E1/E4/E5、未看解析、L0/L1）回填；无则不写。
    outcome_attempt_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    outcome_evidence_type: Mapped[str | None] = mapped_column(String(2))
    outcome_correct: Mapped[bool | None] = mapped_column(Boolean)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    #: 可选的实验记录关联（``strategy_experiments.id``，不加外键避免耦合）。
    experiment_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


__all__ = ["ShadowPrediction"]
