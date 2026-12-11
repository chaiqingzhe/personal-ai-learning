"""自主学习内核（纯 Python，无 numpy / scipy / sklearn）。

**「变聪明」在本项目里只有三种合法表达**（其余一律越界）：

1. **参数从数据里学**：把硬编码的阈值（``min_support`` 等）换成在历史
   数据上按目标函数搜出来的值（``tuning.py``），过护栏才生效。
2. **概率变可信**：对输出做 Platt / isotonic 校准，让
   ``calibration_status`` 从 ``uncalibrated`` 变成 ``calibrated``
   并给出 ECE（``calibration.py``）。
3. **指标可度量**：AUC / Brier / ECE / 可靠性曲线（``metrics.py``），
   没有度量就没有「变聪明」，只有感觉。

**明确不做**（DP-6 / AL2）：

* 不训练深度知识追踪模型（pyKT 那类要 PyTorch，不在授权内）
* 不输出权威掌握度；BKT 的后验只作为**特征/校准输入**，不进 ``value``
* 不在线更新权重（权重变更＝换 ``model_version`` 并重新评估）

开源参考（只借算法，不引依赖）：

* pyBKT（CAHLR/xBKT 系）：BKT 四参数 EM —— 本包 ``bkt.py`` 的纯 Python 版
* Open Spaced Repetition / py-fsrs（MIT）：记忆力衰减的可学习参数思路
* probcal：Platt / isotonic / 分箱校准的方法清单
"""

from __future__ import annotations

__all__ = ["bkt", "calibration", "dataset", "metrics", "params", "tuning"]
