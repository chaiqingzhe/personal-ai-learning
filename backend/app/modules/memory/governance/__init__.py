"""记忆治理层（阶段 3B）：冲突/重复检测与记录。

当前只暴露 :mod:`conflicts`：字面级重复/冲突检测。裁决（winner 选择、断言状态
迁移）尚未启用，等 DP-3 确认后再补。
"""

from __future__ import annotations

from .conflicts import (
    CONFLICT_KIND_FIXED,
    CONFLICT_THRESHOLD,
    DUPLICATE_THRESHOLD,
    ConflictDetection,
    ConflictDetector,
    ConflictSignal,
    classify_pair,
)

__all__ = [
    "CONFLICT_KIND_FIXED",
    "CONFLICT_THRESHOLD",
    "DUPLICATE_THRESHOLD",
    "ConflictDetection",
    "ConflictDetector",
    "ConflictSignal",
    "classify_pair",
]
