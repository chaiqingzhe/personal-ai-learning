"""模型注册表（全部适配器都是轻量类，import 它们不会加载重型依赖）。"""

from __future__ import annotations

from typing import Any

from eval_worker.models.base import CalibrationBackend, module_available
from eval_worker.models.builtin_1pl import Builtin1PLBackend
from eval_worker.models.edmine import PyEdmineBackend
from eval_worker.models.fsrs import FsrsOptimizerBackend
from eval_worker.models.py_irt import PyIrtBackend

BACKENDS: dict[str, type[CalibrationBackend]] = {
    "py-irt": PyIrtBackend,
    "py-edmine": PyEdmineBackend,
    "fsrs": FsrsOptimizerBackend,
    "builtin-1pl": Builtin1PLBackend,
}


def backend_for(name: str) -> CalibrationBackend:
    try:
        factory = BACKENDS[name]
    except KeyError as exc:
        raise KeyError(
            f"未知标定后端 {name!r}；可选：{', '.join(BACKENDS)}"
        ) from exc
    return factory()


def describe_backends() -> list[dict[str, Any]]:
    """``--check-backends`` 的数据源；不 import 重型模块。"""

    descriptions: list[dict[str, Any]] = []
    for name, factory in BACKENDS.items():
        descriptions.append(
            {
                "name": name,
                "model_version": factory.model_version,
                "scale": factory.scale,
                "requirement": factory.requirement,
                "available": factory.available(),
                "heavy_modules": {
                    "torch": module_available("torch"),
                    "py_irt": module_available("py_irt"),
                    "edmine": module_available("edmine"),
                    "fsrs_optimizer": module_available("fsrs_optimizer"),
                },
            }
        )
    return descriptions


__all__ = ["BACKENDS", "backend_for", "describe_backends"]
