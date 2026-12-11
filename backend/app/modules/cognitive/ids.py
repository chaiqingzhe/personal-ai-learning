"""规范化哈希与不透明游标（任务书附录 A.3）。

规范化规则（写入 ``contract_fixtures`` 并有测试向量）：

1. 对象键按 Unicode 码点升序排列；
2. 不含任何多余空白（``separators=(",", ":")``）；
3. ``datetime`` 一律转 UTC 并格式化为 ``YYYY-MM-DDTHH:MM:SS.ffffffZ``；
4. ``UUID`` 转小写连字符字符串；
5. 字符串值做 ``strip()``（去首尾空白）；
6. ``None`` 保留为 JSON ``null``（不丢弃键）；
7. 数组保持原顺序（顺序有语义，不得排序）。

游标按 A.3 是**不透明字符串**（服务端编码，客户端不得解析）。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

__all__ = [
    "CanonicalJSONError",
    "CursorError",
    "canonical_json",
    "decode_change_cursor",
    "decode_event_cursor",
    "encode_change_cursor",
    "encode_event_cursor",
    "evidence_scope_hash",
    "inference_key",
    "normalize_scalar",
    "scope_hash",
    "series_key",
]


class CanonicalJSONError(ValueError):
    """输入无法规范化（含不支持的类型）。"""


class CursorError(ValueError):
    """游标格式非法（对应契约错误码 ``invalid_cursor``）。"""


def _format_datetime(value: datetime) -> str:
    """UTC ISO-8601，固定 6 位微秒并以 ``Z`` 结尾（跨平台稳定）。"""

    if value.tzinfo is None:
        raise CanonicalJSONError("datetime 必须带时区（naive datetime 不接受）")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def normalize_scalar(value: Any) -> Any:
    """把单个值转成可规范化的 JSON 基元。"""

    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, datetime):
        return _format_datetime(value)
    if isinstance(value, UUID):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, Mapping):
        return {str(key): normalize_scalar(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [normalize_scalar(item) for item in value]
    raise CanonicalJSONError(f"不支持规范化的类型：{type(value).__name__}")


def canonical_json(payload: Mapping[str, Any]) -> str:
    """返回规范化 JSON 文本（键排序、无空白、UTC 时间）。"""

    if not isinstance(payload, Mapping):
        raise CanonicalJSONError("canonical_json 只接受 Mapping")
    normalized = normalize_scalar(payload)
    try:
        return json.dumps(
            normalized,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:  # pragma: no cover - 防御
        raise CanonicalJSONError(str(exc)) from exc


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def scope_hash(scope: Mapping[str, Any]) -> str:
    """``scope_hash = sha256(规范化 JSON)``。"""

    return _sha256(canonical_json(scope))


def evidence_scope_hash(event_ids: Sequence[UUID | str]) -> str:
    """证据集哈希（A.6 ``evidence_scope_hash`` 的正确语义）。

    **必须由证据内容决定，不能只由 scope 决定。** 否则数据变化时
    ``inference_key`` 不变，新推断会被误判为「重复提交」而丢弃，
    「每天学习」就永远不会产生新记录。

    规范化：转小写字符串、去重、升序排序后拼接再哈希——因此
    **同一证据集合与顺序无关**，且只要集合变化哈希就变。
    """

    normalized = sorted({str(item).lower() for item in event_ids})
    return _sha256("｜".join(normalized))


def inference_key(
    *,
    user_id: UUID | str,
    task_type: str,
    subject: Mapping[str, Any],
    scope_hash_value: str,
    evidence_scope_hash: str,
    model_name: str,
    model_version: str,
    feature_version: str,
) -> str:
    """推断幂等键（A.6）。

    **算法版本与数据截止点不在键内**：同输入范围换算法版本产生新记录
    （旧记录 ``superseded``）；同输入范围同算法重复提交返回同一条。
    """

    parts = [
        str(user_id).lower(),
        task_type,
        canonical_json(subject),
        scope_hash_value,
        evidence_scope_hash,
        model_name,
        model_version,
        feature_version,
    ]
    return _sha256("\uFF5C".join(parts))


def series_key(
    *,
    user_id: UUID | str,
    task_type: str,
    subject: Mapping[str, Any],
    scope_hash_value: str,
) -> str:
    """同序列键：``(user_id, task_type, subject, scope)``。

    同一 ``series_key`` 同时至多一条 ``active`` 且未软删（部分唯一索引）。
    """

    parts = [
        str(user_id).lower(),
        task_type,
        canonical_json(subject),
        scope_hash_value,
    ]
    return _sha256("\uFF5C".join(parts))


def _b64encode(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _b64decode(value: str) -> str:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise CursorError("游标不是合法的 base64url 文本") from exc


def encode_event_cursor(created_at: datetime, attempt_id: UUID | str) -> str:
    """事件游标：按服务端写入顺序 ``(created_at, attempt_id)``。"""

    raw = f"e1|{_format_datetime(created_at)}|{str(attempt_id).lower()}"
    return _b64encode(raw)


def decode_event_cursor(cursor: str) -> tuple[datetime, UUID]:
    """解码事件游标；非法输入抛 :class:`CursorError`。"""

    if not isinstance(cursor, str) or not cursor.strip():
        raise CursorError("游标不能为空")
    parts = _b64decode(cursor.strip()).split("|")
    if len(parts) != 3 or parts[0] != "e1":
        raise CursorError("游标版本或结构不符")
    try:
        stamp = datetime.strptime(parts[1], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=UTC
        )
        identifier = UUID(parts[2])
    except (ValueError, TypeError) as exc:
        raise CursorError("游标内容非法") from exc
    return stamp, identifier


def encode_change_cursor(change_seq: int, change_id: UUID | str) -> str:
    """变更流游标：``(change_seq, change_id)``。"""

    if not isinstance(change_seq, int) or change_seq < 0:
        raise CursorError("change_seq 必须是非负整数")
    raw = f"c1|{change_seq}|{str(change_id).lower()}"
    return _b64encode(raw)


def decode_change_cursor(cursor: str) -> tuple[int, UUID]:
    """解码变更流游标。"""

    if not isinstance(cursor, str) or not cursor.strip():
        raise CursorError("游标不能为空")
    parts = _b64decode(cursor.strip()).split("|")
    if len(parts) != 3 or parts[0] != "c1":
        raise CursorError("游标版本或结构不符")
    try:
        seq = int(parts[1])
        identifier = UUID(parts[2])
    except (ValueError, TypeError) as exc:
        raise CursorError("游标内容非法") from exc
    if seq < 0:
        raise CursorError("change_seq 不能为负")
    return seq, identifier
