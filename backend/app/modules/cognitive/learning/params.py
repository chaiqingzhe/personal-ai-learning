"""学到的参数（离线学习产物，随代码走、可审计、可回滚）。

**为什么用 JSON 文件而不是新表**：``models.py`` / ``alembic`` 是本模块的
冻结件（另有 4 张表已定契约），新增表要改迁移与跨模块契约；而学习产物
只有 4~6 个标量，用「随代码提交的 JSON + 版本 + 指纹」更轻，且天然可审计
（谁改的、什么时候学的、指标多少都在 diff 里）。

**边界保护**：读入时一律 :meth:`LearnedParams.clamped`，任何越界值都会被
夹回合法区间——即使 JSON 被手改成垃圾，模型也不会输出荒谬参数。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

__all__ = [
    "DEFAULT_MIN_SUPPORT",
    "LEARNED_VERSION",
    "PARAMS_PATH",
    "learning_allowed",
    "LearnedParams",
    "load",
    "save",
]

LEARNED_VERSION = "learned-v1"

#: 默认支持度门槛（与 ``behavior_pattern.MIN_SUPPORT`` 对齐）。
DEFAULT_MIN_SUPPORT = 5

#: 学习产物落盘位置（随仓库提交）。
PARAMS_PATH = Path(__file__).with_name("learned_params.json")


@dataclass(frozen=True, slots=True)
class LearnedParams:
    """一次学习产物的全部可注入参数与依据。"""

    BOUNDS: ClassVar[dict[str, tuple[int, int]]] = {"min_support": (2, 50)}
    MIN_BRIER_GAIN: ClassVar[float] = 1e-4

    version: str = LEARNED_VERSION
    trained_at: str | None = None
    #: 行为规律的支持度门槛（唯一可直接注入 ``discover(min_support=...)`` 的参数）。
    min_support: int = DEFAULT_MIN_SUPPORT
    #: 校准器（``CalibrationChoice.as_dict()``）。
    calibration: dict[str, object] | None = None
    #: BKT 四参数（仅作基线与特征，不进 ``value``）。
    bkt: dict[str, object] | None = None
    #: 学习时的评估指标（Brier / AUC / ECE / 样本数）。
    metrics: dict[str, float] = field(default_factory=dict)
    n_pairs: int = 0
    #: 是否通过了「严格更优」护栏；False 表示这次学习没带来改进。
    accepted: bool = False
    notes: tuple[str, ...] = ()

    # ------------------------------------------------------------ 规范化
    def clamped(self) -> LearnedParams:
        low, high = self.BOUNDS["min_support"]
        value = self.min_support
        if not isinstance(value, int):
            try:
                value = int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                value = DEFAULT_MIN_SUPPORT
        return replace(self, min_support=max(low, min(high, value)))

    def as_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "trained_at": self.trained_at,
            "min_support": self.min_support,
            "calibration": self.calibration,
            "bkt": self.bkt,
            "metrics": dict(self.metrics),
            "n_pairs": self.n_pairs,
            "accepted": self.accepted,
            "notes": list(self.notes),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> LearnedParams:
        raw_metrics = payload.get("metrics")
        metrics: dict[str, float] = {}
        if isinstance(raw_metrics, dict):
            for key, value in raw_metrics.items():
                try:
                    metrics[str(key)] = float(value)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
        raw_notes = payload.get("notes")
        notes = tuple(str(item) for item in raw_notes) if isinstance(raw_notes, list) else ()
        return cls(
            version=str(payload.get("version") or LEARNED_VERSION),
            trained_at=(
                str(payload["trained_at"]) if payload.get("trained_at") else None
            ),
            min_support=int(payload.get("min_support") or DEFAULT_MIN_SUPPORT),  # type: ignore[arg-type]
            calibration=(
                dict(payload["calibration"])  # type: ignore[arg-type]
                if isinstance(payload.get("calibration"), dict)
                else None
            ),
            bkt=(
                dict(payload["bkt"])  # type: ignore[arg-type]
                if isinstance(payload.get("bkt"), dict)
                else None
            ),
            metrics=metrics,
            n_pairs=int(payload.get("n_pairs") or 0),  # type: ignore[arg-type]
            accepted=bool(payload.get("accepted", False)),
            notes=notes,
        ).clamped()

    # -------------------------------------------------------------- 指纹
    def fingerprint(self) -> str:
        """内容指纹（不含 ``trained_at``，便于「同参数不同时间」判同）。"""

        payload = self.as_dict()
        payload.pop("trained_at", None)
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    def to_calibration_choice(self):
        """还原成 ``CalibrationChoice``（延迟 import，避免循环依赖）。"""

        if not self.calibration:
            return None
        from app.modules.cognitive.learning.calibration import CalibrationChoice

        return CalibrationChoice.from_dict(self.calibration)

    def to_bkt_params(self):
        """还原成 ``BKTParams``；没有学习产物时返回 ``None``。"""

        if not self.bkt:
            return None
        from app.modules.cognitive.learning.bkt import BKTParams

        return BKTParams.from_dict(self.bkt)


def learning_allowed() -> bool:
    """AL2 闸门：未授权时一律不加载学习产物。

    任务书 1.2 明确 AL2 需项目负责人明确确认；未确认前不得让任何拟合结果
    生效。这里做 **fail-closed**：读取失败、配置缺失都视为「未授权」。
    """

    try:
        from app.kernel.config.settings import Settings

        return bool(Settings().cognitive_learning_enabled)
    except Exception:  # noqa: BLE001 - 配置异常一律按未授权处理
        return False


def load(path: Path | None = None) -> LearnedParams | None:
    """读取学习产物；文件不存在、损坏、或 AL2 未授权都返回 ``None``。

    返回 ``None`` 时调用方回落到内置常量，行为与「从未学习过」一致。
    """

    if not learning_allowed():
        return None

    target = path or PARAMS_PATH
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return LearnedParams.from_dict(payload)
    except (TypeError, ValueError):
        return None


def save(params: LearnedParams, path: Path | None = None) -> Path:
    """原子写入（先写临时文件再 rename），并回读校验。"""

    target = path or PARAMS_PATH
    payload = params.clamped().as_dict()
    payload["trained_at"] = params.trained_at or datetime.now(UTC).isoformat()
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"

    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=".learned_params-", suffix=".json", dir=str(target.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)

    reloaded = load(target)
    if reloaded is None:
        raise RuntimeError(f"学习产物写入后无法回读：{target}")
    return target
