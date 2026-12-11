"""标定模型适配层。

每个适配器都遵守同一条边界：**模块顶层只 import 标准库与本地纯 Python
模块**；torch / py-irt / edmine / fsrs-optimizer 只在 ``fit()`` 内部懒加载。
因此 ``import eval_worker``、``python -m eval_worker --check-backends`` 与
主应用隔离测试都不会把重型依赖拉进 ``sys.modules``。
"""

from __future__ import annotations

from eval_worker.models.base import (
    CalibrationBackend,
    FitFailed,
    FitOutcome,
    ItemEstimate,
    MissingDependency,
)

__all__ = [
    "CalibrationBackend",
    "FitFailed",
    "FitOutcome",
    "ItemEstimate",
    "MissingDependency",
]
