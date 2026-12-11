"""独立标定服务（eval_worker）。

边界（与主 API 镜像的硬约束一一对应）：

* **模块导入期零副作用**：本包 ``__init__`` 不 import torch / py-irt /
  edmine / fsrs-optimizer，也不建数据库连接。``app.main`` 永远不会 import
  本包；主应用隔离测试会对这一点做断言。
* **只读作答、只写标定结果**：读取 ``attempt_events`` 只做 ``SELECT``；写库
  仅限 ``calibration_params`` 追加行与 ``questions.statistical_difficulty``，
  永不改人工 ``difficulty``。
* **默认降级是主路径**：开关关闭、样本不足、依赖缺失、模型失败都返回
  ``skipped`` 并在报告里写原因，不写库、不抛给调用方。

命令行入口：``python -m eval_worker --help``。
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "eval-worker-v1"
