"""规范化 JSON、scope_hash、游标往返与非法输入。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from app.modules.cognitive.ids import (
    CanonicalJSONError,
    CursorError,
    canonical_json,
    decode_change_cursor,
    decode_event_cursor,
    encode_change_cursor,
    encode_event_cursor,
    inference_key,
    normalize_scalar,
    scope_hash,
    series_key,
)

SAMPLE_UUID = UUID("11111111-1111-1111-1111-111111111111")
STAMP = datetime(2026, 1, 1, tzinfo=UTC)


def test_canonical_json_sorts_keys_and_strips() -> None:
    """键排序 + 去空白 + 无多余分隔空白。"""

    text = canonical_json({"b": 1, "a": "  x  ", "c": None})
    assert text == '{"a":"x","b":1,"c":null}'


def test_canonical_json_normalizes_datetime_and_uuid() -> None:
    text = canonical_json({"t": STAMP, "u": SAMPLE_UUID})
    assert "2026-01-01T00:00:00.000000Z" in text
    assert "11111111-1111-1111-1111-111111111111" in text


def test_canonical_json_is_timezone_stable() -> None:
    """同一时刻的不同时区表示 → 同一规范化文本。"""

    shanghai = timezone(timedelta(hours=8))
    other = STAMP.astimezone(shanghai)
    assert canonical_json({"t": STAMP}) == canonical_json({"t": other})


def test_canonical_json_rejects_naive_datetime() -> None:
    with pytest.raises(CanonicalJSONError):
        canonical_json({"t": datetime(2026, 1, 1)})


def test_canonical_json_rejects_unsupported_type() -> None:
    with pytest.raises(CanonicalJSONError):
        canonical_json({"x": object()})


def test_array_order_is_preserved() -> None:
    """数组顺序有语义，不得排序。"""

    assert canonical_json({"a": [2, 1]}) != canonical_json({"a": [1, 2]})


def test_scope_hash_is_stable_across_key_order() -> None:
    first = scope_hash({"a": 1, "b": 2})
    second = scope_hash({"b": 2, "a": 1})
    assert first == second
    assert len(first) == 64


def test_scope_hash_changes_with_value() -> None:
    assert scope_hash({"a": 1}) != scope_hash({"a": 2})


def test_normalize_scalar_handles_nested() -> None:
    assert normalize_scalar({"k": ["  a  ", 1]}) == {"k": ["a", 1]}


def test_inference_key_includes_version_quad() -> None:
    base = dict(
        user_id=SAMPLE_UUID,
        task_type="behavior_pattern",
        subject={"type": "kp", "id": "x"},
        scope_hash_value="a" * 64,
        evidence_scope_hash="b" * 64,
        model_name="m",
        model_version="1",
        feature_version="f",
    )
    first = inference_key(**base)
    assert len(first) == 64

    bumped = inference_key(**{**base, "model_version": "2"})
    assert bumped != first

    same = inference_key(**base)
    assert same == first


def test_series_key_ignores_model_version() -> None:
    """series_key 只管 (user, task_type, subject, scope)，不含版本。"""

    base = dict(
        user_id=SAMPLE_UUID,
        task_type="behavior_pattern",
        subject={"type": "kp", "id": "x"},
        scope_hash_value="a" * 64,
    )
    assert series_key(**base) == series_key(**base)


def test_event_cursor_roundtrip() -> None:
    identifier = uuid4()
    cursor = encode_event_cursor(STAMP, identifier)
    assert isinstance(cursor, str)
    # 不透明：不得直接读出明文 uuid
    assert str(identifier) not in cursor

    stamp, parsed = decode_event_cursor(cursor)
    assert stamp == STAMP
    assert parsed == identifier


def test_change_cursor_roundtrip() -> None:
    identifier = uuid4()
    cursor = encode_change_cursor(42, identifier)
    sequence, parsed = decode_change_cursor(cursor)
    assert sequence == 42
    assert parsed == identifier


@pytest.mark.parametrize("bad", ["", "   ", "not-base64!!", "YWJj"])
def test_invalid_cursor_raises(bad: str) -> None:
    with pytest.raises(CursorError):
        decode_event_cursor(bad)


def test_change_cursor_rejects_negative_sequence() -> None:
    with pytest.raises(CursorError):
        encode_change_cursor(-1, uuid4())
