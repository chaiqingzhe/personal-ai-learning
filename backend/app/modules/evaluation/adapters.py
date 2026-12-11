"""可选离线后端的**懒加载**适配层（pyBKT / py-irt / PyEdmine）。

三条硬约束（对应任务书与项目书 7.6 / 13.1）：

1. **导入永不失败**：可选库一律 ``importlib`` 懒加载，模块导入期不碰它们。
   没装就抛 :class:`OptionalDependencyMissing`，由 runner 把该模型降级为
   ``skipped``，报告里写清原因——绝不让「少装一个研究库」把整个评估模块
   拖挂，更不让它影响 ``create_app()``。
2. **版本不写死**：安装说明从 ``backend/requirements-eval.txt`` 的登记行
   读取（该文件是离线环境唯一权威），代码里不出现版本号。
3. **不进生产镜像**：这些库只登记在 ``requirements-eval.txt``，不在
   ``pyproject.toml``；``torch`` 永远不会被本模块引用。

**已实现的真实推理边界**（2026-12-06 起）：

* **pyBKT**：真正 ``fit``（在训练集上按技能拟合）→ ``predict``（对评估集
  逐条给出 ``correct_predictions``）。没有训练集时抛
  :class:`BackendNotReady`（``reason=pybkt_requires_train_split``），因为
  「用测试集自己训练」会前视泄漏，宁可降级为 ``skipped``。
* **py-irt / PyEdmine**：仍只做「可用性探测 + 数据格式适配」，``predict``
  恒抛 :class:`BackendNotReady`（``reason=v2_training_not_wired``）。它们
  依赖 torch 且需要题目参数标定/统一实验底座，属于 V2 离线脚本，不应在
  admin 请求里隐式训练。

许可证提醒：**只读不复制**。适配器不 vendoring 任何上游代码；各库许可证
见 :data:`BACKEND_SPECS`，首次 ``import`` 前须把 LICENSE 原文归档进
``docs/licenses/`` 并在 CI 白名单显式登记。
"""

from __future__ import annotations

import importlib
import importlib.util
import re
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping, Sequence

from app.modules.evaluation.baselines import Prediction
from app.modules.evaluation.contracts import (
    BackendNotReady,
    OptionalDependencyMissing,
)
from app.modules.evaluation.dataset import EvalRecord

#: ``backend/requirements-eval.txt``；``parents[3]`` = ``backend/``。
REQUIREMENTS_FILE = Path(__file__).resolve().parents[3] / "requirements-eval.txt"


@dataclass(frozen=True, slots=True)
class BackendSpec:
    """一个可选后端的静态描述（不含任何版本约束）。"""

    name: str
    import_name: str
    requirement: str
    license: str
    upstream: str
    data_format: str
    note: str = ""


BACKEND_SPECS: tuple[BackendSpec, ...] = (
    BackendSpec(
        name="pybkt",
        import_name="pyBKT",
        requirement="pyBKT",
        license="MIT（CAHLR 维护）",
        upstream="https://github.com/CAHLR/pyBKT",
        data_format="long_table(user_id, skill_name, correct)",
        note=(
            "项目书要求锁 pybkt>=1.5：1.4.3 与 1.5 拟合参数不一致，"
            "版本约束只写在 requirements-eval.txt，代码不写死。"
        ),
    ),
    BackendSpec(
        name="py_irt",
        import_name="py_irt",
        requirement="py-irt",
        license="MIT",
        upstream="https://github.com/nd-ball/py-irt",
        data_format="triples(user_id, item_id, correct)",
        note="1PL/2PL/4PL 变分推断；题目参数标定工具，群体样本不足时不出参数。",
    ),
    BackendSpec(
        name="pyedmine",
        import_name="pyedmine",
        requirement="PyEdmine",
        license="未核实（首次 import 前必须归档 LICENSE 原文）",
        upstream="https://github.com/bigdata-ustc/EduKTM",
        data_format="triples(user_id, item_id, score)",
        note=(
            "内部含 26 个 KT / 7 个 CDM 与 seqEnd5 / queNum5 / double cold "
            "三档口径；走 GitHub 安装，PyPI 不保证有对应 LTS。"
        ),
    ),
)

SPECS_BY_NAME: Mapping[str, BackendSpec] = {spec.name: spec for spec in BACKEND_SPECS}


def requirements_lines() -> tuple[str, ...]:
    """读出 ``requirements-eval.txt`` 的有效登记行（注释与空行不算）。"""

    try:
        text = REQUIREMENTS_FILE.read_text(encoding="utf-8")
    except OSError:
        return ()
    lines: list[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        lines.append(stripped)
    return tuple(lines)


def requirement_line(requirement: str) -> str | None:
    """返回该依赖在 ``requirements-eval.txt`` 里的登记行（含版本约束）。"""

    target = requirement.strip().lower().replace("_", "-")
    pattern = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
    for line in requirements_lines():
        match = pattern.match(line)
        if match is None:
            continue
        name = match.group(1).lower().replace("_", "-")
        if name == target:
            return line
    return None


def installation_hint(requirement: str) -> str:
    """安装提示：优先用登记行，其次指向文件，绝不写死版本。"""

    line = requirement_line(requirement)
    if line:
        return f"按 backend/requirements-eval.txt 安装：{line}"
    return (
        f"backend/requirements-eval.txt 中未登记 {requirement}；"
        "如需启用，请先在该文件补一行并归档上游 LICENSE"
    )


def _module_available(import_name: str) -> bool:
    try:
        return importlib.util.find_spec(import_name) is not None
    except (ImportError, AttributeError, ModuleNotFoundError, ValueError):
        # 父包缺失 / 半残安装：一律视为不可用，绝不抛给调用方。
        return False


class OptionalBackendAdapter:
    """可选后端的公共实现：探测 → 懒加载 → 数据转换（默认不训练）。"""

    SPEC: BackendSpec = BACKEND_SPECS[0]
    name = "pybkt"
    provides_interval = False
    #: ``v1_interface_only`` = 只有数据适配；``fit_predict`` = 真训练+推理。
    model_implementation = "v1_interface_only"

    def __init__(self, spec: BackendSpec | None = None) -> None:
        self.spec = spec or self.SPEC
        self.name = self.spec.name

    # -- 依赖 ------------------------------------------------------------
    @property
    def import_name(self) -> str:
        return self.spec.import_name

    def is_available(self) -> bool:
        return _module_available(self.import_name)

    def installation_hint(self) -> str:
        return installation_hint(self.spec.requirement)

    def load(self) -> ModuleType:
        """懒加载后端；不可用时抛 ``OptionalDependencyMissing``。"""

        if not self.is_available():
            raise OptionalDependencyMissing(
                self.spec.name,
                module=self.import_name,
                hint=self.installation_hint(),
            )
        try:
            return importlib.import_module(self.import_name)
        except Exception as exc:  # noqa: BLE001 - 半残安装也走降级路径
            raise OptionalDependencyMissing(
                self.spec.name,
                module=self.import_name,
                hint=self.installation_hint(),
            ) from exc

    # -- 数据适配（V1 唯一真正执行的部分） --------------------------------
    def convert(
        self,
        evaluated: Sequence[EvalRecord],
        *,
        history: Sequence[EvalRecord] = (),
        split: str | None = None,
    ) -> dict[str, Any]:
        """把 ``attempt_events`` 记录转成该后端认的输入结构（纯 Python）。

        统一先产出 ``interactions``（按时间排序的长表），再按各库格式派生
        ``rows``。``history`` 只进 ``interactions``，不重复出现在 ``rows``
        之外——调用方可以按 ``is_evaluated`` 标记自己切分。
        """

        evaluated_ids = {id(record) for record in evaluated}
        merged = sorted(
            [*history, *evaluated],
            key=lambda record: (record.created_at, record.user_id, record.order),
        )
        interactions: list[dict[str, Any]] = []
        for record in merged:
            interactions.append(
                {
                    "user_id": record.user_id,
                    "item_id": record.question_id,
                    "skill": record.knowledge_point_id or record.question_id,
                    "correct": 1 if record.is_correct else 0,
                    "order": record.order,
                    "created_at": record.created_at.isoformat(),
                    "evidence_type": record.evidence_type,
                    "is_evaluated": id(record) in evaluated_ids,
                }
            )
        return {
            "backend": self.spec.name,
            "format": self.spec.data_format,
            "interactions": interactions,
            "rows": self._rows(interactions),
            "counts": {
                "interactions": len(interactions),
                "evaluated": len(evaluated),
                "users": len({item["user_id"] for item in interactions}),
                "items": len({item["item_id"] for item in interactions}),
            },
            "split": split,
        }

    def _rows(self, interactions: Sequence[Mapping[str, Any]]) -> list[list[Any]]:
        """派生各库的行格式；子类覆盖。"""

        return [
            [item["user_id"], item["item_id"], item["correct"]]
            for item in interactions
        ]

    def predict(
        self,
        evaluated: Sequence[EvalRecord],
        *,
        history: Sequence[EvalRecord] = (),
    ) -> tuple[Prediction, ...]:
        """默认后端：依赖缺失 → ``OptionalDependencyMissing``；依赖在 → ``BackendNotReady``。"""

        self.load()
        raise BackendNotReady(self.spec.name, reason="v2_training_not_wired")

    # -- 描述 ------------------------------------------------------------
    def describe(self) -> dict[str, Any]:
        available = self.is_available()
        requirement = requirement_line(self.spec.requirement)
        return {
            "name": self.spec.name,
            "import_name": self.spec.import_name,
            "available": available,
            "status": "available" if available else "missing",
            "model_implementation": self.model_implementation,
            "data_format": self.spec.data_format,
            "license": self.spec.license,
            "upstream": self.spec.upstream,
            "requirement": requirement,
            "install_hint": installation_hint(self.spec.requirement),
            "note": self.spec.note,
        }


class PyBKTAdapter(OptionalBackendAdapter):
    """pyBKT：技能级 KT，``long_table(user_id, skill_name, correct)``。

    真实推理协议（与 :class:`ProbabilityBaseline` 对齐）：

    * ``history`` 是训练集，按 ``skill_name`` 逐技能拟合 BKT 参数；
    * ``evaluated`` 是评估集，逐条输出下一时刻「答对」的概率；
    * 没有 ``history`` 时拒绝训练（避免测试集前视泄漏），runner 记为 skipped；
    * 未在训练集出现过的技能/用户，pyBKT 自身回退到 0.5 先验，这里再兜底
      一次（NaN/缺行 → 0.5），保证预测条数与 ``evaluated`` 严格同序对齐。
    """

    SPEC = BACKEND_SPECS[0]
    model_implementation = "fit_predict"
    #: 固定种子保证同一数据集两次运行给出相同参数（报告可复现）。
    SEED = 20260101

    def _rows(self, interactions: Sequence[Mapping[str, Any]]) -> list[list[Any]]:
        return [
            [item["user_id"], item["skill"], item["correct"]]
            for item in interactions
        ]

    def predict(
        self,
        evaluated: Sequence[EvalRecord],
        *,
        history: Sequence[EvalRecord] = (),
    ) -> tuple[Prediction, ...]:
        if not evaluated:
            return ()
        if not history:
            raise BackendNotReady(
                self.spec.name, reason="pybkt_requires_train_split"
            )

        self.load()
        try:
            import pandas as pd  # noqa: PLC0415 - 可选依赖，只在真推理时导入
            from pyBKT.models import Model  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001 - 半残安装也走降级
            raise OptionalDependencyMissing(
                self.spec.name,
                module="pyBKT.models",
                hint=self.installation_hint(),
            ) from exc

        train_frame = self._frame(pd, history, split="train")
        eval_frame = self._frame(pd, evaluated, split="eval")
        try:
            model = Model(seed=self.SEED, num_fits=1, parallel=False)
            model.fit(data=train_frame)
            predicted = model.predict(data=eval_frame)
        except Exception as exc:  # noqa: BLE001 - 拟合不收敛等 → 降级而非 500
            raise BackendNotReady(
                self.spec.name,
                reason=f"pybkt_fit_failed:{type(exc).__name__}",
            ) from exc

        probabilities: dict[int, float] = {}
        # 注意：pandas 的 itertuples 会把 ``_row_id`` 改名为 ``_N``，所以这里
        # 直接按列取值，避免预测静默全部回退到 0.5。
        if "_row_id" in predicted.columns and "correct_predictions" in predicted.columns:
            for raw_id, raw_probability in zip(
                predicted["_row_id"].tolist(),
                predicted["correct_predictions"].tolist(),
            ):
                try:
                    value = float(raw_probability)
                except (TypeError, ValueError):
                    continue
                if value != value:  # NaN
                    continue
                probabilities[int(raw_id)] = min(max(value, 0.0), 1.0)

        return tuple(
            Prediction(probability=probabilities.get(index, 0.5))
            for index in range(len(evaluated))
        )

    @staticmethod
    def _frame(pd: Any, records: Sequence[EvalRecord], *, split: str) -> Any:
        """把 ``EvalRecord`` 转成 pyBKT 认的长表；``_row_id`` 用于回填顺序。"""

        return pd.DataFrame(
            [
                {
                    "user_id": record.user_id,
                    "skill_name": record.knowledge_point_id or record.question_id,
                    "correct": 1 if record.is_correct else 0,
                    "order_id": record.order,
                    "_row_id": index,
                    "_split": split,
                }
                for index, record in enumerate(records)
            ]
        )


class PyIrtAdapter(OptionalBackendAdapter):
    """py-irt：1PL/2PL/4PL 贝叶斯 IRT，``triples(user_id, item_id, correct)``。"""

    SPEC = BACKEND_SPECS[1]

    def _rows(self, interactions: Sequence[Mapping[str, Any]]) -> list[list[Any]]:
        return [
            [item["user_id"], item["item_id"], item["correct"]]
            for item in interactions
        ]


class PyEdmineAdapter(OptionalBackendAdapter):
    """PyEdmine：统一实验底座，``triples(user_id, item_id, score)``。"""

    SPEC = BACKEND_SPECS[2]

    def _rows(self, interactions: Sequence[Mapping[str, Any]]) -> list[list[Any]]:
        return [
            [item["user_id"], item["item_id"], item["correct"]]
            for item in interactions
        ]


ADAPTERS: Mapping[str, type[OptionalBackendAdapter]] = {
    "pybkt": PyBKTAdapter,
    "py_irt": PyIrtAdapter,
    "pyedmine": PyEdmineAdapter,
}


def backend_adapter(name: str) -> OptionalBackendAdapter:
    """按模型名取适配器；未知名字抛 ``KeyError``（由 runner 转成 422）。"""

    try:
        factory = ADAPTERS[name]
    except KeyError as exc:
        raise KeyError(f"未知的离线评估后端 {name!r}") from exc
    return factory()


def describe_backends() -> list[dict[str, Any]]:
    """``GET /api/v1/evaluation/baselines`` 的数据源。"""

    return [backend_adapter(name).describe() for name in ADAPTERS]


def missing_backend_reason(name: str) -> str:
    """给报告用的降级原因（不触发加载，只读文件登记行）。"""

    spec = SPECS_BY_NAME.get(name)
    if spec is None:
        return f"未知后端 {name}"
    if not _module_available(spec.import_name):
        return (
            f"缺少可选依赖 {spec.import_name}：{installation_hint(spec.requirement)}"
        )
    if name == "pybkt":
        return (
            "pyBKT 已安装；评估时会在训练集上逐技能拟合，"
            "没有训练切分则跳过（避免前视泄漏）"
        )
    return (
        f"{spec.import_name} 已安装，但只提供接口与数据适配"
        "（训练/推理属于 V2 离线脚本）"
    )


__all__ = [
    "ADAPTERS",
    "BACKEND_SPECS",
    "BackendSpec",
    "OptionalBackendAdapter",
    "PyBKTAdapter",
    "PyEdmineAdapter",
    "PyIrtAdapter",
    "REQUIREMENTS_FILE",
    "backend_adapter",
    "describe_backends",
    "installation_hint",
    "missing_backend_reason",
    "requirement_line",
    "requirements_lines",
]