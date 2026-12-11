"""共享判分内核的符号等价兜底测试（SymPy 最后兜底，不改变既有行为）。"""

from __future__ import annotations

import pytest

from app.kernel.grading import _symbolic_equal, answers_equal, grade_answer


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("1/2", "0.5"),
        ("x^2-1", "(x-1)*(x+1)"),
        ("2+2", "4"),
        ("2x", "2*x"),
        ("sqrt(2)^2", "2"),
        ("sin(x)^2+cos(x)^2", "1"),
        ("x^2 - 2x + 1", "(x-1)^2"),
    ],
)
def test_symbolic_equivalent_is_true(left: str, right: str) -> None:
    assert _symbolic_equal(left, right) is True
    assert answers_equal(left, right) is True


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("x+1", "x+2"),
        ("1/3", "0.333"),
        ("x^2", "x^3"),
        ("sqrt(2)", "1.4"),
        ("2+2", "5"),
    ],
)
def test_symbolic_non_equivalent_is_false(left: str, right: str) -> None:
    assert _symbolic_equal(left, right) is False
    assert answers_equal(left, right) is False


@pytest.mark.parametrize(
    "payload",
    [
        "__import__('os').system('echo x')",
        "eval('2')",
        "exec('x = 1')",
        "lambda: 1",
        "x.__class__",
        "1; import os",
        "1\\n2",
        "foo(2)",
    ],
)
def test_injection_and_unknown_identifiers_are_rejected(payload: str) -> None:
    assert _symbolic_equal(payload, "2") is False
    assert answers_equal(payload, "2") is False


def test_injection_payload_is_not_executed(tmp_path) -> None:
    marker = tmp_path / "pwned.txt"
    payload = f"__import__('pathlib').Path({str(marker)!r}).write_text('x')"

    assert _symbolic_equal(payload, "0") is False
    assert not marker.exists()


def test_over_length_input_is_rejected() -> None:
    payload = "1+" * 100 + "1"

    assert len(payload) > 200
    assert _symbolic_equal(payload, "101") is False
    assert answers_equal(payload, "101") is False


def test_pathological_exponents_are_rejected() -> None:
    # 这些表达式若真送进 sympy 求值会膨胀成天文数字；白名单必须提前拒绝。
    assert _symbolic_equal("9^999999999", "4") is False
    assert _symbolic_equal("9^(9^9)", "4") is False
    assert _symbolic_equal("1e999999999", "4") is False
    assert _symbolic_equal("1e-999999999", "4") is False


def test_non_math_text_is_not_parsed() -> None:
    assert answers_equal("甲", "乙") is False
    assert answers_equal("答案", "答案2") is False
    assert answers_equal("A", "B") is False
    assert answers_equal("主观题作答", "0") is False
    assert grade_answer("subjective", {"rubric": "x"}, "x") is None


def test_existing_scalar_list_and_numeric_behavior_unchanged() -> None:
    assert answers_equal("1", "1.00") is True
    assert answers_equal(2, "2.0") is True
    assert answers_equal(" 2 ", "2") is True
    assert answers_equal("A", "a") is True
    assert answers_equal("", "") is False
    assert answers_equal(None, "2") is False

    assert answers_equal("A,C", "A,C") is True
    assert answers_equal("A,C", "A,B") is False
    assert answers_equal(["A", "B"], ["A", "B"]) is True
    assert answers_equal(["A", "B"], ["A", "B", "C"]) is False

    assert grade_answer("choice", {"value": "2"}, "2") is True
    assert grade_answer("choice", {"value": "2"}, "3") is False
    assert grade_answer("judge", {"value": "true"}, "true") is True
    assert grade_answer("unknown", {"value": "2"}, "2") is None
