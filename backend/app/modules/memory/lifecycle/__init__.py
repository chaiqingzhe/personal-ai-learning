"""记忆生命周期（阶段 4）：状态机 / 软删恢复 / 源删除传播 / 作业台账。

DP-4 未确认：只做软删、日志与 ``dry_run``，不执行任何物理清理。
"""

from __future__ import annotations

from .api import router
from .jobs import (
    CleanupPlan,
    enqueue,
    run_cleanup,
    run_cleanup_dry_run,
)
from .propagation import SourceDeletionResult, propagate_source_deletion
from .service import MemoryLifecycleService
from .states import DEFAULT_RETENTION_DAYS

__all__ = [
    "CleanupPlan",
    "DEFAULT_RETENTION_DAYS",
    "MemoryLifecycleService",
    "SourceDeletionResult",
    "enqueue",
    "propagate_source_deletion",
    "router",
    "run_cleanup",
    "run_cleanup_dry_run",
]
