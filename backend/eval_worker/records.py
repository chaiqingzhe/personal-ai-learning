"""标定输入/输出的纯数据对象（不依赖 SQLAlchemy，方便单测）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    """一条**已判分、独立**的作答（已按数据口径过滤）。"""

    attempt_id: str
    space_id: str | None
    user_id: str
    question_id: str
    correct: bool
    created_at: datetime
    email: str | None = None

    @property
    def label(self) -> int:
        return 1 if self.correct else 0


@dataclass(frozen=True, slots=True)
class QuestionRecord:
    """待标定题目的当前快照（只读人工/统计难度，绝不回写人工难度）。"""

    question_id: str
    scope: str
    space_id: str | None
    status: str
    manual_difficulty: float | None
    statistical_difficulty: float | None


@dataclass(frozen=True, slots=True)
class LoadResult:
    attempts: tuple[AttemptRecord, ...]
    questions: Mapping[str, QuestionRecord] = field(default_factory=dict)
    truncated: bool = False
    rows_seen: int = 0
    excluded_test_accounts: int = 0
    excluded_user_ids: int = 0

    def for_question(self, question_id: str) -> tuple[AttemptRecord, ...]:
        return tuple(item for item in self.attempts if item.question_id == question_id)

    @property
    def question_stats(self) -> dict[str, tuple[int, int]]:
        """question_id → (作答条数, 不同账号数)。"""

        counts: dict[str, list[Any]] = {}
        for item in self.attempts:
            bucket = counts.setdefault(item.question_id, [0, set()])
            bucket[0] += 1
            bucket[1].add(item.user_id)
        return {
            question_id: (int(values[0]), len(values[1]))
            for question_id, values in counts.items()
        }


__all__ = ["AttemptRecord", "LoadResult", "QuestionRecord"]
