"""共享判分契约（练习 / 诊断 / 测评共用；kernel 级避免跨模块内部 import）。

三态（``GradingSource``）与真实证据等级（``EvidenceType``）在这里一次定义：

* ``objective_auto`` —— 客观题服务端自动判分；按是否看解析 / 提示 / 复测 /
  变式落到 E1/E4/E5 或 E3，只有 E1/E4/E5 进入独立计数与 Beta 后验。
* ``pending_review`` —— 主观题或无法自动判定：返回 ``is_correct=None``，
  **不产出证据类型**，调用方不得写证据（写了会污染后验）。
* ``self_report`` —— 学生自评「会做」：只记低权重 E3（0.20），不进入独立
  计数；同时保留 ``self_report`` 标记以便审计与后续复测。

``grade_answer`` 在原有归一化/数值比较之上增加一层“符号等价”兜底
（``x^2-1`` == ``(x-1)*(x+1)``，仅对白名单内的数学文本生效），由该模块
权威实现并被 ``assessment.service`` 复导出，既有
``from app.modules.assessment.service import ...`` 不破坏；此前已能判对的
字符串/数值/多选题输入行为不变。
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping

from app.kernel.contracts.evidence import (
    EVIDENCE_WEIGHTS,
    HINT_LEVELS_REQUIRING_E3,
    INDEPENDENT_EVIDENCE_TYPES,
    EvidenceType,
    HintLevel,
)

# 符号等价兜底：sympy 只作为“字符串/数值都判不出相等”时的最后一步。
# 导入失败时静默降级为旧行为（sympy 是生产依赖，正常部署不会走到这里）。
try:  # pragma: no cover - 分支由部署环境决定
    from sympy import (
        Abs,
        E,
        Float,
        Integer,
        Rational,
        Symbol,
        cos,
        exp,
        log,
        pi,
        simplify,
        sin,
        sqrt,
        tan,
    )
    from sympy.parsing.sympy_parser import (
        convert_xor,
        implicit_multiplication_application,
        parse_expr,
        standard_transformations,
    )

    _SYMPY_AVAILABLE = True
except ImportError:  # pragma: no cover - 仅缺依赖的部署会命中
    _SYMPY_AVAILABLE = False

#: 可自动判分的题型（小写）。
OBJECTIVE_SINGLE: frozenset[str] = frozenset(
    {"choice", "single_choice", "single", "single_select", "单选"}
)
OBJECTIVE_FILL: frozenset[str] = frozenset(
    {"fill", "fill_blank", "blank", "填空"}
)
OBJECTIVE_JUDGE: frozenset[str] = frozenset(
    {"judge", "true_false", "truefalse", "判断"}
)
OBJECTIVE_CALC: frozenset[str] = frozenset(
    {"simple_calc", "calc", "calculation"}
)
OBJECTIVE_TYPES: frozenset[str] = (
    OBJECTIVE_SINGLE | OBJECTIVE_FILL | OBJECTIVE_JUDGE | OBJECTIVE_CALC
)
#: 题目 ``answer`` JSON 里可能承载标准值的键（按优先级）。
ANSWER_KEYS: tuple[str, ...] = ("value", "answer", "option", "correct", "text", "key")

#: 三态判分来源（写入 step_records / 响应，供审计与前端展示）。
GRADING_SOURCE_VALUES: Mapping[str, str] = MappingProxyType(
    {
        "objective_auto": "客观题服务端自动判分",
        "pending_review": "主观题或无法自动判定，待人工复核；不写证据",
        "self_report": "学生自评「会做」；仅记低权重 E3，不进入独立计数",
    }
)


class GradingSource(str, Enum):
    """一次作答的判分来源（三态）。"""

    OBJECTIVE_AUTO = "objective_auto"
    PENDING_REVIEW = "pending_review"
    SELF_REPORT = "self_report"


@dataclass(frozen=True, slots=True)
class GradingResult:
    """判分结论：三态 + 真实证据等级 + 权重/独立计数口径。"""

    is_correct: bool | None
    source: GradingSource
    evidence_type: EvidenceType | None
    evidence_weight: float | None
    independent: bool

    @property
    def pending(self) -> bool:
        return self.source is GradingSource.PENDING_REVIEW


def normalise_scalar(value: Any) -> str:
    """归一化标量：NFKC、casefold、压缩空白；数字按 ``:g`` 输出。"""

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return f"{float(value):g}"
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return str(value).strip().casefold()
    text = unicodedata.normalize("NFKC", str(value))
    return " ".join(text.strip().casefold().split())


def _as_sequence(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def answers_equal(expected: Any, submitted: Any) -> bool:
    """归一化比较；空值一律判错（空答案不应算对）。"""

    if expected is None or submitted is None:
        return False
    if isinstance(expected, (list, tuple, set, frozenset)) or isinstance(
        submitted, (list, tuple, set, frozenset)
    ):
        left = {normalise_scalar(item) for item in _as_sequence(expected)}
        right = {normalise_scalar(item) for item in _as_sequence(submitted)}
        left.discard("")
        right.discard("")
        return bool(left) and left == right
    left, right = normalise_scalar(expected), normalise_scalar(submitted)
    if not left or not right:
        return False
    if left == right:
        return True
    # 数值等价：``1`` == ``1.0`` == ``1.00``（只在两边都能解析为有限浮点时生效）。
    left_number, right_number = _as_number(left), _as_number(right)
    if (
        left_number is not None
        and right_number is not None
        and left_number == right_number
    ):
        return True
    # 最后兜底：符号等价（``x^2-1`` == ``(x-1)*(x+1)``）；前面已判对的输入
    # 不会走到这里，行为保持不变。
    return _symbolic_equal(left, right)


def _as_number(text: str) -> float | None:
    """可解析为有限数字时返回 float，否则 ``None``（纯函数、无异常）。"""

    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


# ---------------------------------------------------------------------------
# 符号等价兜底（只接受白名单内的数学文本；任何异常/可疑输入一律 False）
# ---------------------------------------------------------------------------
_SYMBOLIC_MAX_LENGTH = 200
#: 允许的字符：数字、字母、四则/乘方/括号/比较符、逗号、点、空格。
_SYMBOLIC_ALLOWED_CHARS = re.compile(r"[0-9A-Za-z+\-*/^()\[\]{}.,=<> ]+")
_SYMBOLIC_IDENTIFIER = re.compile(r"[A-Za-z]+")
#: 指数必须是短的整数字面量；超过 3 位（如 ``9^999999999``）直接放弃。
_SYMBOLIC_EXPONENT = re.compile(r"(?:\^|\*\*)\s*\(?\s*[-+]?(\d+)")
#: 科学计数法的指数同样限制（``1e999999999`` 会让 sympy/mpmath 卡死）。
_SYMBOLIC_SCIENTIFIC_EXPONENT = re.compile(r"[eE]\s*[-+]?(\d+)")
#: 右结合幂链 ``9^9^9`` 会在解析期膨胀成天文数字，直接放弃。
_SYMBOLIC_CHAINED_EXPONENT = re.compile(r"\d+\s*(?:\^|\*\*)\s*\d+\s*(?:\^|\*\*)")
_SYMBOLIC_BANNED_TOKENS = (
    "__",
    "_",
    "import",
    "eval",
    "exec",
    "lambda",
    "\\",
    "'",
    '"',
    ":",
    ";",
    "`",
)
_SYMBOLIC_MATH_MARKERS = frozenset("0123456789+-*/^()")
#: 只允许已知变量名/常量/函数名；不认识的标识符（如 ``hello``）不送解析器。
_SYMBOLIC_ALLOWED_NAMES = frozenset(
    {
        "x",
        "y",
        "z",
        "a",
        "b",
        "c",
        "n",
        "m",
        "k",
        "t",
        "pi",
        "e",
        "sin",
        "cos",
        "tan",
        "log",
        "ln",
        "exp",
        "sqrt",
        "abs",
    }
)
_SYMBOLIC_LOCALS: dict[str, Any] = {}
_SYMBOLIC_GLOBALS: dict[str, Any] = {}
_SYMBOLIC_TRANSFORMATIONS: tuple[Any, ...] = ()
if _SYMPY_AVAILABLE:  # pragma: no branch - 依赖缺失时保持空实现
    _SYMBOLIC_LOCALS = {
        "x": Symbol("x"),
        "y": Symbol("y"),
        "z": Symbol("z"),
        "a": Symbol("a"),
        "b": Symbol("b"),
        "c": Symbol("c"),
        "n": Symbol("n"),
        "m": Symbol("m"),
        "k": Symbol("k"),
        "t": Symbol("t"),
        "e": E,
        "pi": pi,
        "sin": sin,
        "cos": cos,
        "tan": tan,
        "log": log,
        "ln": log,
        "exp": exp,
        "sqrt": sqrt,
        "abs": Abs,
    }
    #: ``__builtins__`` 必须显式置空：parse_expr 内部走 ``eval``，否则会注入
    #: 真实 builtins（``__import__``/``open``/``eval`` 等）。
    _SYMBOLIC_GLOBALS = {
        "__builtins__": {},
        "Integer": Integer,
        "Float": Float,
        "Rational": Rational,
        "Symbol": Symbol,
        "sin": sin,
        "cos": cos,
        "tan": tan,
        "log": log,
        "exp": exp,
        "sqrt": sqrt,
        "Abs": Abs,
        "pi": pi,
        "E": E,
    }
    _SYMBOLIC_TRANSFORMATIONS = standard_transformations + (
        implicit_multiplication_application,
        convert_xor,
    )


def _has_nested_exponent(text: str) -> bool:
    """幂的指数里再含幂（如 ``9^(9^9)``）时返回 True。"""

    for index, char in enumerate(text):
        if char == "^":
            cursor = index + 1
        elif char == "*" and text.startswith("**", index):
            cursor = index + 2
        else:
            continue
        while cursor < len(text) and text[cursor] == " ":
            cursor += 1
        if cursor >= len(text) or text[cursor] != "(":
            continue
        depth = 0
        for position in range(cursor, len(text)):
            if text[position] == "(":
                depth += 1
            elif text[position] == ")":
                depth -= 1
                if depth == 0:
                    inner = text[cursor + 1 : position]
                    if "^" in inner or "**" in inner:
                        return True
                    break
    return False


def _looks_like_math(text: str) -> bool:
    """严格白名单校验：只有“看起来像数学表达式”的文本才送 sympy。"""

    if not text or len(text) > _SYMBOLIC_MAX_LENGTH:
        return False
    if _SYMBOLIC_ALLOWED_CHARS.fullmatch(text) is None:
        return False
    lowered = text.casefold()
    if any(token in lowered for token in _SYMBOLIC_BANNED_TOKENS):
        return False
    # 纯字母选项（A/B/C）与纯中文答案不进入符号解析。
    if not any(char in _SYMBOLIC_MATH_MARKERS for char in text):
        return False
    if any(
        token not in _SYMBOLIC_ALLOWED_NAMES
        for token in _SYMBOLIC_IDENTIFIER.findall(lowered)
    ):
        return False
    if any(len(match.group(1)) > 3 for match in _SYMBOLIC_EXPONENT.finditer(text)):
        return False
    if any(
        len(match.group(1)) > 3
        for match in _SYMBOLIC_SCIENTIFIC_EXPONENT.finditer(text)
    ):
        return False
    if _SYMBOLIC_CHAINED_EXPONENT.search(text):
        return False
    return not _has_nested_exponent(text)


def _symbolic_equal(left: str, right: str) -> bool:
    """最后兜底的符号等价判定；不改变已能判对的字符串/数值路径。"""

    if not _SYMPY_AVAILABLE:
        return False
    if not _looks_like_math(left) or not _looks_like_math(right):
        return False
    try:
        left_expr = parse_expr(
            left,
            local_dict=dict(_SYMBOLIC_LOCALS),
            global_dict=dict(_SYMBOLIC_GLOBALS),
            transformations=_SYMBOLIC_TRANSFORMATIONS,
        )
        right_expr = parse_expr(
            right,
            local_dict=dict(_SYMBOLIC_LOCALS),
            global_dict=dict(_SYMBOLIC_GLOBALS),
            transformations=_SYMBOLIC_TRANSFORMATIONS,
        )
        return bool(simplify(left_expr - right_expr) == 0) or bool(
            left_expr.equals(right_expr)
        )
    except Exception:  # noqa: BLE001 - 判分兜底绝不向调用方抛错
        return False


def extract_answer_value(payload: Any) -> Any:
    """从题目/作答 JSON 中取出可比较的值。

    题目 ``answer`` 是 JSON object（``{"value": 2}`` / ``{"option": "A"}``）；
    学员提交可能是裸字符串。这里统一成标量（或列表）再比较。
    """

    if isinstance(payload, Mapping):
        for key in ANSWER_KEYS:
            if key in payload and payload[key] is not None:
                return payload[key]
        if len(payload) == 1:
            return next(iter(payload.values()))
        return None
    return payload


def grade_answer(
    question_type: str | None,
    expected_answer: Any,
    submitted: Any,
) -> bool | None:
    """返回 ``True``/``False``；主观题返回 ``None``（待人工复核）。"""

    qtype = (question_type or "").strip().casefold()
    if qtype not in OBJECTIVE_TYPES:
        return None
    return answers_equal(
        extract_answer_value(expected_answer),
        extract_answer_value(submitted),
    )


def resolve_grading(
    question_type: str | None,
    expected_answer: Any,
    submitted: Any,
    *,
    self_report: bool = False,
    viewed_solution: bool = False,
    hint_level: HintLevel = HintLevel.L0,
    is_retest: bool = False,
    is_variant: bool = False,
) -> GradingResult:
    """把一次作答解析成三态结论 + 真实证据等级。

    * ``self_report`` 优先：学生自评「会做」记 E3（0.20），不进入独立计数；
    * 客观题按归一化比较自动判分；看解析 / L2–L4 提示强制降为 E3；
    * 复测 / 变式分别落 E4 / E5（仍属独立证据）；
    * 主观题或无法判定 → ``pending_review``，``evidence_type=None``。
    """

    if self_report:
        return GradingResult(
            is_correct=True,
            source=GradingSource.SELF_REPORT,
            evidence_type=EvidenceType.E3,
            evidence_weight=EVIDENCE_WEIGHTS[EvidenceType.E3],
            independent=False,
        )

    verdict = grade_answer(question_type, expected_answer, submitted)
    if verdict is None:
        return GradingResult(
            is_correct=None,
            source=GradingSource.PENDING_REVIEW,
            evidence_type=None,
            evidence_weight=None,
            independent=False,
        )

    if viewed_solution or hint_level in HINT_LEVELS_REQUIRING_E3:
        evidence_type = EvidenceType.E3
    elif is_variant:
        evidence_type = EvidenceType.E5
    elif is_retest:
        evidence_type = EvidenceType.E4
    else:
        evidence_type = EvidenceType.E1

    return GradingResult(
        is_correct=bool(verdict),
        source=GradingSource.OBJECTIVE_AUTO,
        evidence_type=evidence_type,
        evidence_weight=EVIDENCE_WEIGHTS[evidence_type],
        independent=evidence_type in INDEPENDENT_EVIDENCE_TYPES,
    )


__all__ = [
    "ANSWER_KEYS",
    "GRADING_SOURCE_VALUES",
    "GradingResult",
    "GradingSource",
    "OBJECTIVE_CALC",
    "OBJECTIVE_FILL",
    "OBJECTIVE_JUDGE",
    "OBJECTIVE_SINGLE",
    "OBJECTIVE_TYPES",
    "answers_equal",
    "extract_answer_value",
    "grade_answer",
    "normalise_scalar",
    "resolve_grading",
]
