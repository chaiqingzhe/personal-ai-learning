"""V1 认知算法包。

只包含任务书授权范围内的两个算法：

* :mod:`task_completion` —— 任务完成概率（2.5）
* :mod:`behavior_pattern` —— 行为规律发现（2.1）

两者都是纯 Python、无第三方数值库、无 I/O，输入特征包，输出
``InferenceRecordCreate``（由仓储层持久化）。
"""

from __future__ import annotations

from app.modules.cognitive.algorithms import behavior_pattern, task_completion

__all__ = ["behavior_pattern", "task_completion"]
