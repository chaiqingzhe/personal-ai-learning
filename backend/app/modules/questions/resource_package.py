"""A1 离线资源包校验器（纯 Python，无 DB / 网络 / 应用配置依赖）。

职责
----
把「学习资源包」当作一个可冻结的输入快照：解析 manifest、核对文件校验和、
逐题校验字段/答案/学段/来源身份/许可范围/PII，产出可追踪的
``report.json``、隔离台账、重复台账与 accepted 资产（``accepted_items.jsonl``）。
本模块 import 时不连接数据库、不联网、不读取 ``app.kernel.config``；校验过程
只**惰性**导入 ``app.adapters.pii.scrubber``（正则规则）与
``app.modules.questions.validators``（选择题规则），二者都无 DB/网络依赖。

口径（写入 docs/A1-资源接入契约.md，改动需同步）
------------------------------------------------
* 来源身份 = ``source_id + source_version + original_id``；题内 ``source_ref``
  提供优先，缺失字段回落到 manifest ``upstream_version`` 与
  ``idempotency_key``。无法构造则隔离 ``source_identity_unresolved``。
* 内容指纹 = 规范化 ``stem + options + answer`` 的 sha256；**不含
  solution_steps**（解析措辞差异大，纳入会把同题误判成不同题）。options 保持
  原始顺序；规范化 = NFKC + casefold + 空白折叠。
* PII 检测口径 = 共享 scrubber 的 ``EMAIL / PHONE / ID_CARD`` 三类 + 本模块补充
  的 ``QQ / WECHAT`` 正则；不含学校/班级/姓名（避免把正常校名语料误隔离）。
  命中即隔离，默认不自动脱敏。
* ``knowledge_point_ids`` 为空只计入 ``unmapped``（仅统计 accepted 资产），不隔离。
* 重复 = 同包内 identity 重复或指纹重复，保留首条（按文件路径排序 + 文件内
  index），其余进 ``duplicates_ledger``。

进度/断点
----------
``progress`` 文件按文件记录 done/failed 与每文件计数，原子写；每个文件的明细
落在 ``<out>/_shards/<sha1(rel)[:16]>.json``，重跑时按排序顺序加载已完成
shard 重建去重状态，因此计数不会翻倍，重复判定保持确定性。输入原件只读。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "ACCEPTED_ITEMS_FILENAME",
    "Manifest",
    "ManifestError",
    "ManifestFile",
    "ManifestSource",
    "RunResult",
    "STAGES",
    "SnapshotError",
    "SnapshotResult",
    "SubmitError",
    "build_snapshot",
    "content_fingerprint",
    "load_assets",
    "parse_manifest",
    "sha256_file",
    "stage_from_path",
    "submit_assets",
    "validate_package",
]

STAGES = ("middle", "college")
ACCEPTED_ITEMS_FILENAME = "accepted_items.jsonl"
REPORT_FILENAME = "report.json"

#: 目录/路径中的学段别名（只认目录段，不认文件名，避免「大学英语.json」误判）。
STAGE_ALIASES = {
    "middle": "middle",
    "初中": "middle",
    "college": "college",
    "大学": "college",
    "高校": "college",
    "university": "college",
}

# ------------------------------------------------------------- 隔离原因码
REASON_ITEM_NOT_OBJECT = "item_not_object"
REASON_STEM_EMPTY = "stem_empty"
REASON_ANSWER_MISSING = "answer_missing"
REASON_OPTIONS_INVALID = "options_invalid"
REASON_ANSWER_MULTIPLE = "answer_multiple"
REASON_ANSWER_NOT_IN_OPTIONS = "answer_not_in_options"
REASON_ANSWER_DUPLICATE = "answer_duplicate"
REASON_SOURCE_IDENTITY_UNRESOLVED = "source_identity_unresolved"
REASON_SOURCE_NOT_IN_MANIFEST = "source_not_in_manifest"
REASON_STAGE_TAG_INVALID = "stage_tag_invalid"
REASON_STAGE_TAG_MISMATCH = "stage_tag_mismatch"
REASON_SOURCE_UNVERIFIED = "source_unverified"
REASON_RIGHTS_SCOPE_MISSING = "rights_scope_missing"
REASON_PII_DETECTED = "pii_detected"

DUPLICATE_IDENTITY = "identity_duplicate"
DUPLICATE_FINGERPRINT = "fingerprint_duplicate"

#: 校验器失败原因 → 隔离原因码。刻意不映射 ``ambiguous_options``：现有校验器
#: 的“数值等价”启发式会把右端同为 0 的方程选项误判为歧义（如 ``1/x + 2 = 0``
#: 与 ``4x = 0``），A1 只要求“选项与 answer.value 一致”，不做该启发式。
_CHOICE_REASON_MAP = {
    "options_missing": REASON_OPTIONS_INVALID,
    "too_many_options": REASON_OPTIONS_INVALID,
    "option_label_missing": REASON_OPTIONS_INVALID,
    "duplicate_option_label": REASON_OPTIONS_INVALID,
    "answer_missing": REASON_ANSWER_MISSING,
    "multiple_answers": REASON_ANSWER_MULTIPLE,
    "answer_not_in_options": REASON_ANSWER_NOT_IN_OPTIONS,
    "duplicate_answers": REASON_ANSWER_DUPLICATE,
}

# --------------------------------------------------------------- PII 规则
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<![0-9])1[3-9][0-9]{9}(?![0-9])")
_ID_CARD_RE = re.compile(r"(?<![0-9])[0-9]{17}[0-9Xx](?![0-9])")
_QQ_RE = re.compile(r"(?:QQ|扣扣)\s*(?:号|号码)?\s*[:：]?\s*[1-9][0-9]{4,11}", re.IGNORECASE)
_WECHAT_RE = re.compile(
    r"(?:微信|WeChat|wechat|VX|vx|WX|wx)\s*(?:号|号码)?\s*[:：]?\s*"
    r"[A-Za-z][-_A-Za-z0-9]{5,19}"
)
#: 共享 scrubber 里与 A1 口径一致的三类（其余学校/班级/姓名不纳入）。
_SHARED_PII_KEYS = ("EMAIL", "PHONE", "ID_CARD")

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_PAYLOAD_KEYS = (
    "scope",
    "subject",
    "question_type",
    "stem",
    "options",
    "answer",
    "solution_steps",
    "error_taxonomy",
    "knowledge_point_ids",
    "difficulty",
    "source_ref",
    "quality_evidence",
)


class ManifestError(ValueError):
    """manifest 缺失或结构非法（CLI 退出码 2）。"""


class SubmitError(ValueError):
    """accepted 资产或 submit 参数不可用（CLI 退出码 2）。"""


class SnapshotError(ValueError):
    """快照输入或 rights 声明不可用（CLI 退出码 2）。"""


# ================================================================= manifest
@dataclass(frozen=True, slots=True)
class ManifestSource:
    source_id: str
    source_verified: bool
    rights_scope: str
    license: str
    upstream_version: str
    stage_tag: str
    subject: str | None = None
    grade: str | None = None
    edition: str | None = None
    chapter: str | None = None
    dataset: str | None = None

    def matches(self, token: str) -> bool:
        needle = token.strip().casefold()
        return bool(needle) and needle in {
            self.source_id.casefold(),
            (self.dataset or "").casefold(),
        }


@dataclass(frozen=True, slots=True)
class ManifestFile:
    path: str
    sha256: str


@dataclass(frozen=True, slots=True)
class Manifest:
    package_version: str
    snapshot_id: str
    sources: tuple[ManifestSource, ...]
    files: tuple[ManifestFile, ...]
    sha256: str


@dataclass(slots=True)
class RunResult:
    report: dict[str, Any]
    input_ok: bool
    report_path: Path
    assets_path: Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _parse_source(raw: Any, index: int) -> ManifestSource:
    if not isinstance(raw, Mapping):
        raise ManifestError(f"sources[{index}] 必须是对象")
    source_id = _text(raw.get("source_id"))
    if not source_id:
        raise ManifestError(f"sources[{index}].source_id 不能为空")
    stage_tag = _text(raw.get("stage_tag"))
    if stage_tag not in STAGES:
        raise ManifestError(
            f"sources[{index}].stage_tag 必须是 {'/'.join(STAGES)}，收到 {stage_tag!r}"
        )
    upstream_version = _text(raw.get("upstream_version"))
    if not upstream_version:
        raise ManifestError(f"sources[{index}].upstream_version 不能为空（来源身份需要）")
    verified = raw.get("source_verified")
    return ManifestSource(
        source_id=source_id,
        source_verified=verified is True,
        rights_scope=_text(raw.get("rights_scope")),
        license=_text(raw.get("license")),
        upstream_version=upstream_version,
        stage_tag=stage_tag,
        subject=_text(raw.get("subject")) or None,
        grade=_text(raw.get("grade")) or None,
        edition=_text(raw.get("edition")) or None,
        chapter=_text(raw.get("chapter")) or None,
        dataset=_text(raw.get("dataset")) or None,
    )


def _parse_file(raw: Any, index: int) -> ManifestFile:
    if not isinstance(raw, Mapping):
        raise ManifestError(f"files[{index}] 必须是对象")
    rel = _text(raw.get("path")).replace("\\", "/")
    if not rel:
        raise ManifestError(f"files[{index}].path 不能为空")
    parts = Path(rel).parts
    if Path(rel).is_absolute() or ".." in parts:
        raise ManifestError(f"files[{index}].path 必须是包内相对路径：{rel!r}")
    checksum = _text(raw.get("sha256")).lower()
    if not _SHA256_RE.match(checksum):
        raise ManifestError(f"files[{index}].sha256 必须是 64 位十六进制：{rel!r}")
    return ManifestFile(path=rel, sha256=checksum)


def parse_manifest(manifest_path: Path) -> Manifest:
    """读取并严格校验 manifest；任何结构问题抛 :class:`ManifestError`。"""

    manifest_path = Path(manifest_path)
    if not manifest_path.is_file():
        raise ManifestError(f"manifest 不存在：{manifest_path}")
    raw_bytes = manifest_path.read_bytes()
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"manifest 不是合法 UTF-8 JSON：{exc}") from exc
    if not isinstance(raw, Mapping):
        raise ManifestError("manifest 根节点必须是对象")
    package_version = _text(raw.get("package_version"))
    snapshot_id = _text(raw.get("snapshot_id"))
    if not package_version:
        raise ManifestError("package_version 不能为空")
    if not snapshot_id:
        raise ManifestError("snapshot_id 不能为空")
    raw_sources = raw.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ManifestError("sources 必须是非空数组")
    sources = tuple(_parse_source(item, idx) for idx, item in enumerate(raw_sources))
    seen_ids: set[tuple[str, str]] = set()
    for source in sources:
        key = (source.source_id.casefold(), source.stage_tag)
        if key in seen_ids:
            raise ManifestError(
                f"source_id+stage_tag 重复：{source.source_id}/{source.stage_tag}"
            )
        seen_ids.add(key)
    raw_files = raw.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise ManifestError("files 必须是非空数组")
    files = tuple(_parse_file(item, idx) for idx, item in enumerate(raw_files))
    seen_paths: set[str] = set()
    for entry in files:
        if entry.path in seen_paths:
            raise ManifestError(f"files 路径重复：{entry.path}")
        seen_paths.add(entry.path)
    return Manifest(
        package_version=package_version,
        snapshot_id=snapshot_id,
        sources=sources,
        files=files,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def stage_from_path(rel_path: str) -> str | None:
    """从相对路径的目录段推断学段（最后一段是文件名，不参与推断）。"""

    normalized = rel_path.replace("\\", "/")
    directories = normalized.split("/")[:-1]
    for segment in directories:
        stage = STAGE_ALIASES.get(segment.strip().casefold())
        if stage:
            return stage
    return None


# ================================================================= 快照
@dataclass(slots=True)
class SnapshotResult:
    """一次全量快照的结果（manifest 已落盘并通过 :func:`parse_manifest`）。"""

    manifest_path: Path
    snapshot_id: str
    package_version: str
    files: int
    items: int
    sources: int
    stage_counts: dict[str, int]
    file_errors: dict[str, str]
    warnings: list[str]


_RIGHTS_FIELDS = (
    "source_verified",
    "rights_scope",
    "license",
    "upstream_version",
    "stage_tag",
    "subject",
    "grade",
    "edition",
    "chapter",
    "dataset",
)
_SKIP_SNAPSHOT_NAMES = {"index.json", "manifest.json"}


def _load_rights_declaration(rights_path: Path) -> dict[str, dict[str, Any]]:
    """读取人工核验声明 ``{source_id: {...}}``（也接受外层 ``{"sources": ...}``）。"""

    if not rights_path.is_file():
        raise SnapshotError(f"rights 文件不存在：{rights_path}")
    try:
        raw = json.loads(rights_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"rights 文件不是合法 UTF-8 JSON：{exc}") from exc
    if isinstance(raw, Mapping) and isinstance(raw.get("sources"), Mapping):
        raw_sources: Any = raw["sources"]
    elif isinstance(raw, Mapping):
        raw_sources = raw
    else:
        raise SnapshotError("rights 根节点必须是对象")
    declarations: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in raw_sources.items():
        source_id = _text(raw_key)
        if not source_id:
            raise SnapshotError("rights 的 source_id 不能为空")
        if not isinstance(raw_value, Mapping):
            raise SnapshotError(f"rights[{source_id}] 必须是对象")
        declarations[source_id.casefold()] = {
            field: raw_value[field]
            for field in _RIGHTS_FIELDS
            if field in raw_value
        }
    return declarations


def _apply_rights(
    source: dict[str, Any],
    override: Mapping[str, Any],
    warnings: list[str],
    *,
    allow_stage_override: bool = True,
) -> None:
    name = source["source_id"]
    for field, raw_value in override.items():
        if field == "source_verified":
            if not isinstance(raw_value, bool):
                warnings.append(f"rights[{name}].source_verified 不是布尔值，已忽略")
                continue
            source[field] = raw_value
            continue
        if field == "stage_tag":
            if not allow_stage_override:
                warnings.append(
                    f"rights[{name}].stage_tag 被忽略：同 source_id 存在多个学段，"
                    "请按 source_id+stage_tag 拆分声明"
                )
                continue
            stage = _text(raw_value)
            if stage not in STAGES:
                warnings.append(
                    f"rights[{name}].stage_tag 必须是 middle/college，已忽略"
                )
                continue
            source[field] = stage
            source["stage_source"] = "rights"
            continue
        text = _text(raw_value)
        if field == "upstream_version" and not text:
            warnings.append(f"rights[{name}].upstream_version 为空，已忽略")
            continue
        source[field] = text or None if field == "dataset" else text


def build_snapshot(
    package_dir: str | Path,
    out_manifest: str | Path,
    *,
    rights_path: str | Path | None = None,
) -> SnapshotResult:
    """扫描 ``package_dir`` 生成可冻结的 manifest（只读原件）。

    * ``source_id`` 从条目 ``idempotency_key`` 的 ``:`` 前缀推断（标注
      ``inferred_from="idempotency_key_prefix"``），默认 ``source_verified=false``、
      ``rights_scope`` 为空；
    * ``stage_tag`` 优先按目录段（初中/middle、大学/college）推断，缺失时回退到
      条目 ``stage_tag``，再回退 ``middle``（记 warning）；
    * ``--rights`` 的声明按 ``source_id``（或推断出的 ``dataset``）大小写不敏感
      覆盖默认值；未声明的来源保持未核；
    * 输出 manifest 不得写进资源包目录内。
    """

    package_root = Path(package_dir)
    if not package_root.is_dir():
        raise SnapshotError(f"package 目录不存在：{package_root}")
    out = Path(out_manifest)
    if out.resolve().is_relative_to(package_root.resolve()):
        raise SnapshotError("manifest 输出不能写入资源包目录（输入只读）")
    declarations = (
        _load_rights_declaration(Path(rights_path)) if rights_path else {}
    )

    paths = sorted(
        (
            path
            for path in package_root.rglob("*.json")
            if path.is_file() and path.name not in _SKIP_SNAPSHOT_NAMES
        ),
        key=lambda path: path.relative_to(package_root).as_posix(),
    )
    if not paths:
        raise SnapshotError(f"package 下没有可快照的 JSON 文件：{package_root}")

    entries: list[dict[str, str]] = []
    file_errors: dict[str, str] = {}
    warnings: list[str] = []
    stage_counts: Counter[str] = Counter()
    items_total = 0
    inferred: dict[tuple[str, str], dict[str, Any]] = {}

    for path in paths:
        rel = path.relative_to(package_root).as_posix()
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise SnapshotError(f"无法读取 {rel}：{exc}") from exc
        entries.append({"path": rel, "sha256": hashlib.sha256(raw).hexdigest()})
        payload: Any = None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            file_errors[rel] = "json_invalid"
        items = payload.get("items") if isinstance(payload, Mapping) else None
        if not isinstance(items, list):
            if payload is not None:
                file_errors[rel] = "items_invalid"
            items = []
        dir_stage = stage_from_path(rel)
        if dir_stage is None:
            warnings.append(f"{rel}: 无法从目录段推断学段，回退条目 stage_tag/middle")
        for item in items:
            items_total += 1
            if not isinstance(item, Mapping):
                continue
            key = _text(item.get("idempotency_key"))
            prefix = key.split(":", 1)[0].strip() if key else ""
            item_stage = _text(item.get("stage_tag"))
            stage = dir_stage or (item_stage if item_stage in STAGES else "middle")
            stage_counts[stage] += 1
            if not prefix:
                continue
            info = inferred.setdefault(
                (prefix.casefold(), stage),
                {
                    "source_id": prefix,
                    "stage_tag": stage,
                    "datasets": Counter(),
                    "basis": set(),
                },
            )
            info["basis"].add(
                "directory"
                if dir_stage
                else ("item_stage" if item_stage in STAGES else "fallback")
            )
            ref = item.get("source_ref")
            if isinstance(ref, Mapping):
                dataset = _text(ref.get("dataset"))
                if dataset:
                    info["datasets"][dataset] += 1

    if not inferred:
        warnings.append("未从 idempotency_key 推断出任何 source_id")
    sources: list[dict[str, Any]] = []
    for info in sorted(
        inferred.values(),
        key=lambda item: (item["source_id"].casefold(), item["stage_tag"]),
    ):
        datasets: Counter[str] = info["datasets"]
        basis = info["basis"]
        sources.append(
            {
                "source_id": info["source_id"],
                "dataset": datasets.most_common(1)[0][0] if datasets else None,
                "source_verified": False,
                "rights_scope": "",
                "license": "",
                "upstream_version": "unverified",
                "stage_tag": info["stage_tag"],
                "inferred_from": "idempotency_key_prefix",
                "stage_source": "directory"
                if "directory" in basis
                else ("item_stage" if "item_stage" in basis else "fallback"),
            }
        )
    if not sources:
        fallback_stage = stage_counts.most_common(1)[0][0] if stage_counts else "middle"
        sources.append(
            {
                "source_id": "unknown",
                "dataset": None,
                "source_verified": False,
                "rights_scope": "",
                "license": "",
                "upstream_version": "unverified",
                "stage_tag": fallback_stage,
                "inferred_from": "fallback_no_idempotency_key",
                "stage_source": "fallback",
            }
        )

    index: dict[str, list[dict[str, Any]]] = {}
    for source in sources:
        keys = {source["source_id"].casefold()}
        if source.get("dataset"):
            keys.add(str(source["dataset"]).casefold())
        for key in keys:
            bucket = index.setdefault(key, [])
            if source not in bucket:
                bucket.append(source)
    for key, override in declarations.items():
        targets = index.get(key)
        if not targets:
            warnings.append(f"rights 声明了未推断到的来源 {key}，已忽略")
            continue
        allow_stage_override = len(targets) == 1
        for target in targets:
            _apply_rights(
                target,
                override,
                warnings,
                allow_stage_override=allow_stage_override,
            )

    digest = hashlib.sha256(
        "\n".join(f"{entry['path']}\t{entry['sha256']}" for entry in entries).encode("utf-8")
    ).hexdigest()
    snapshot_id = f"snap-{digest[:16]}"
    package_version = "snapshot-v1"
    manifest = {
        "package_version": package_version,
        "snapshot_id": snapshot_id,
        "sources": sources,
        "files": entries,
    }
    _atomic_write_json(out, manifest)
    try:
        parse_manifest(out)
    except ManifestError as exc:  # pragma: no cover - 生成器自身缺陷时才触发
        raise SnapshotError(f"生成的 manifest 未通过自检：{exc}") from exc
    return SnapshotResult(
        manifest_path=out,
        snapshot_id=snapshot_id,
        package_version=package_version,
        files=len(entries),
        items=items_total,
        sources=len(sources),
        stage_counts=dict(stage_counts),
        file_errors=file_errors,
        warnings=warnings,
    )


# ============================================================ 文本与指纹
def _norm_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _canonical_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _canonical_value(value[key])
            for key in sorted(value, key=lambda item: str(item))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, str):
        return _norm_text(value)
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    return _norm_text(str(value))


def content_fingerprint(item: Mapping[str, Any]) -> str:
    """规范化 ``stem + options + answer`` 的 sha256（不含 solution_steps）。"""

    payload = {
        "stem": _norm_text(item.get("stem")),
        "options": _canonical_value(item.get("options")),
        "answer": _canonical_value(item.get("answer")),
    }
    blob = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _trace_id(file: str, index: int, identity: str | None) -> str:
    seed = f"{file}#{index}#{identity or '-'}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]


def _iter_scalars(value: Any) -> Iterable[str]:
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_scalars(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_scalars(item)
    elif isinstance(value, str):
        if value:
            yield value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield str(value)


def _merged_text(item: Mapping[str, Any]) -> str:
    chunks: list[str] = []
    stem = item.get("stem")
    if isinstance(stem, str):
        chunks.append(stem)
    options = item.get("options")
    if isinstance(options, Mapping):
        for option in options.values():
            chunks.extend(_iter_scalars(option))
    elif isinstance(options, (list, tuple)):
        for option in options:
            chunks.extend(_iter_scalars(option))
    chunks.extend(_iter_scalars(item.get("answer")))
    chunks.extend(_iter_scalars(item.get("solution_steps")))
    return "\n".join(chunks)


def _pii_rule_hits(text: str) -> list[str]:
    """返回命中的 PII 规则名（不返回原文/实体）。"""

    if not text:
        return []
    hits: set[str] = set()
    if _EMAIL_RE.search(text):
        hits.add("EMAIL")
    if _PHONE_RE.search(text):
        hits.add("PHONE")
    if _ID_CARD_RE.search(text):
        hits.add("ID_CARD")
    if _QQ_RE.search(text):
        hits.add("QQ")
    if _WECHAT_RE.search(text):
        hits.add("WECHAT")
    try:  # 共享规则表只取与 A1 口径一致的三类。
        from app.adapters.pii.scrubber import scrub

        for name in scrub(text).rule_names:
            if name in _SHARED_PII_KEYS:
                hits.add(name)
    except Exception:  # pragma: no cover - scrubber 不可用时最小正则已覆盖必需类别
        pass
    return sorted(hits)


def _answer_present(answer: Any) -> bool:
    if not isinstance(answer, Mapping):
        return False
    for value in answer.values():
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        if isinstance(value, (list, tuple)) and any(_answer_present_item(v) for v in value):
            return True
        if isinstance(value, Mapping) and _answer_present(value):
            return True
    return False


def _answer_present_item(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return True
    if isinstance(value, Mapping):
        return _answer_present(value)
    return False


def _choice_option_entries(options: Any) -> list[tuple[str, str]]:
    """返回 ``[(label, text), ...]``，供多选答案集合校验使用。"""

    entries: list[tuple[str, str]] = []
    if isinstance(options, Mapping):
        for key, raw in options.items():
            entries.append((str(key).strip(), _text(raw)))
        return entries
    if isinstance(options, (list, tuple)):
        for index, raw in enumerate(options):
            default = chr(ord("A") + index) if index < 26 else str(index + 1)
            if isinstance(raw, Mapping):
                label = ""
                for field in ("key", "label", "id", "code", "option"):
                    candidate = _text(raw.get(field))
                    if candidate:
                        label = candidate
                        break
                text = ""
                for field in ("text", "content", "value", "name", "title"):
                    candidate = _text(raw.get(field))
                    if candidate:
                        text = candidate
                        break
                entries.append((label or default, text))
            else:
                entries.append((default, _text(raw)))
    return entries


def _multi_choice_answer(
    item: Mapping[str, Any],
) -> tuple[bool, list[str], list[tuple[str, str]]]:
    """识别多选型答案：``multiple=true``、多元素 values、或 ``"AC"`` 复合值。

    返回 ``(是否多选型, 答案 key 列表, 选项 entry 列表)``；question_type 不改写。
    """

    entries = _choice_option_entries(item.get("options"))
    answer = item.get("answer")
    if not isinstance(answer, Mapping) or not entries:
        return False, [], entries
    multiple = answer.get("multiple") is True
    tokens: list[str] = []
    for field in ("values", "answers", "selected", "selections", "choices", "keys"):
        raw = answer.get(field)
        if isinstance(raw, (list, tuple)) and raw:
            tokens.extend(
                str(value).strip()
                for value in raw
                if isinstance(value, (str, int, float))
                and not isinstance(value, bool)
                and str(value).strip()
            )
            if tokens:
                break
        if isinstance(raw, str) and raw.strip():
            tokens.extend(
                part for part in re.split(r"[,，、;；/\s]+", raw.strip()) if part
            )
            if tokens:
                break
    if len(tokens) > 1:
        multiple = True
    raw_value = answer.get("value")
    if isinstance(raw_value, str):
        compact = re.sub(r"[,，、;；/\s]+", "", raw_value.strip())
        key_norms = {_norm_text(label) for label, _text_value in entries if label}
        if len(compact) > 1 and all(char.casefold() in key_norms for char in compact):
            multiple = True
            tokens.extend(compact)
    seen: set[str] = set()
    unique: list[str] = []
    for token in tokens:
        normalized = _norm_text(token)
        if normalized and normalized not in seen:
            seen.add(normalized)
            unique.append(token)
    return multiple, unique, entries


def _choice_failure(item: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """复用后端题型校验器；多选型答案先按集合校验，单答案仍走原校验。"""

    multiple, tokens, entries = _multi_choice_answer(item)
    if multiple and entries and tokens:
        key_map = {_norm_text(label): label for label, _text_value in entries if label}
        text_map = {
            _norm_text(text): label for label, text in entries if text
        }
        unknown: list[str] = []
        for token in tokens:
            normalized = _norm_text(token)
            if normalized not in key_map and normalized not in text_map:
                unknown.append(token)
        if not unknown:
            return None
        return REASON_ANSWER_NOT_IN_OPTIONS, {
            "multiple": True,
            "unknown_answers": unknown,
        }
    try:
        from app.modules.questions.validators import validate_question
    except Exception:  # pragma: no cover - 校验器不可用时退化为基础检查
        return None
    result = validate_question(
        {
            "question_type": item.get("question_type"),
            "stem": item.get("stem"),
            "options": item.get("options"),
            "answer": item.get("answer"),
            "solution_steps": item.get("solution_steps"),
        }
    )
    if result.passed:
        return None
    validator_reason = _text(result.details.get("reason"))
    reason_code = _CHOICE_REASON_MAP.get(validator_reason)
    if reason_code is None:
        return None
    return reason_code, {
        "validator": result.validator,
        "validator_reason": validator_reason,
    }


# ================================================================= 身份/许可
@dataclass(frozen=True, slots=True)
class _Identity:
    identity: str | None
    source: ManifestSource | None
    source_id: str
    source_version: str
    original_id: str
    reason_code: str | None
    source_match: str = "none"


def _resolve_source(
    token: str,
    manifest: Manifest,
    stage_hint: str | None = None,
) -> tuple[ManifestSource | None, str]:
    """按 token 匹配来源；优先与题目学段一致的来源。

    返回 ``(source, match_kind)``，``match_kind`` 为
    ``stage`` / ``stage_first`` / ``unique`` / ``first`` / ``none``，
    用于在 manifest 同 source_id 跨学段时记录匹配方式。
    """

    matches = [source for source in manifest.sources if source.matches(token)]
    if not matches:
        return None, "none"
    if stage_hint:
        staged = [source for source in matches if source.stage_tag == stage_hint]
        if len(staged) == 1:
            return staged[0], "stage"
        if len(staged) > 1:
            return staged[0], "stage_first"
    if len(matches) == 1:
        return matches[0], "unique"
    return matches[0], "first"


def _resolve_identity(
    item: Mapping[str, Any],
    manifest: Manifest,
    *,
    stage_hint: str | None = None,
) -> _Identity:
    raw_ref = item.get("source_ref")
    ref: Mapping[str, Any] = raw_ref if isinstance(raw_ref, Mapping) else {}
    key = _text(item.get("idempotency_key"))
    explicit_source = _text(ref.get("source_id"))
    dataset = _text(ref.get("dataset"))
    source: ManifestSource | None = None
    source_match = "none"
    for token in (explicit_source, dataset, key.split(":", 1)[0] if key else ""):
        if token:
            source, source_match = _resolve_source(token, manifest, stage_hint)
            if source is not None:
                break
    source_version = _text(ref.get("source_version"))
    original_id = _text(ref.get("original_id")) or key
    source_id = explicit_source or (source.source_id if source else dataset)
    if source is not None and not source_version:
        source_version = source.upstream_version
    if not source_id:
        source_id = key.split(":", 1)[0] if key else ""
    reason: str | None = None
    if not source_id or not source_version or not original_id:
        reason = REASON_SOURCE_IDENTITY_UNRESOLVED
        identity = None
    else:
        identity = f"{source_id}|{source_version}|{original_id}"
        if source is None:
            reason = REASON_SOURCE_NOT_IN_MANIFEST
    return _Identity(
        identity=identity,
        source=source,
        source_id=source_id,
        source_version=source_version,
        original_id=original_id,
        reason_code=reason,
        source_match=source_match,
    )


def _knowledge_points(item: Mapping[str, Any]) -> list[str]:
    raw = item.get("knowledge_point_ids")
    if not isinstance(raw, (list, tuple)):
        return []
    result: list[str] = []
    for value in raw:
        text = str(value).strip() if value is not None else ""
        if text:
            result.append(text)
    return result


# ================================================================= 单文件
def _shard_name(rel_path: str) -> str:
    return hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:16] + ".json"


def _empty_counts() -> dict[str, int]:
    return {
        "input": 0,
        "accepted": 0,
        "quarantined": 0,
        "duplicate": 0,
        "unmapped": 0,
    }


def _quarantine(
    ledger: list[dict[str, Any]],
    *,
    trace_id: str,
    file: str,
    index: int,
    reason_code: str,
    detail: Mapping[str, Any] | None = None,
) -> None:
    ledger.append(
        {
            "trace_id": trace_id,
            "file": file,
            "index": index,
            "reason_code": reason_code,
            "detail": dict(detail or {}),
        }
    )


def _accepted_asset(
    item: Mapping[str, Any],
    *,
    file: str,
    index: int,
    trace_id: str,
    identity: _Identity,
    stage_tag: str,
    fingerprint: str,
) -> dict[str, Any]:
    ref = item.get("source_ref")
    ref = ref if isinstance(ref, Mapping) else {}
    source = identity.source
    knowledge_ids = _knowledge_points(item)
    locator = ref.get("locator")
    if not isinstance(locator, Mapping):
        resource_ref = item.get("resource_ref")
        locator = (
            resource_ref.get("locator")
            if isinstance(resource_ref, Mapping) and isinstance(resource_ref.get("locator"), Mapping)
            else {"file": file, "index": index}
        )
    asset: dict[str, Any] = {
        "trace_id": trace_id,
        "resource_id": identity.identity,
        "source_id": identity.source_id,
        "source_version": identity.source_version,
        "original_id": identity.original_id,
        "idempotency_key": identity.original_id,
        "stage_tag": stage_tag,
        "subject": _text(item.get("subject")) or (source.subject if source else None) or "general",
        "grade": _text(ref.get("grade")) or (source.grade if source else None),
        "edition": _text(ref.get("edition")) or (source.edition if source else None),
        "chapter": _text(ref.get("chapter")) or (source.chapter if source else None),
        "knowledge_point_id": knowledge_ids[0] if knowledge_ids else None,
        "knowledge_point_ids": knowledge_ids,
        "locator": dict(locator),
        "review_status": "candidate",
        "rights_scope": source.rights_scope if source else "",
        "license": source.license if source else "",
        "unmapped": not knowledge_ids,
        "fingerprint": fingerprint,
        "source_match": identity.source_match,
        "source_file": file,
        "source_index": index,
    }
    resource_ref = item.get("resource_ref")
    if isinstance(resource_ref, Mapping):
        asset["resource_ref"] = dict(resource_ref)
    return asset


def _submit_payload(
    item: Mapping[str, Any],
    *,
    identity: _Identity,
    stage_tag: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key in _ALLOWED_PAYLOAD_KEYS:
        if key in item:
            payload[key] = item[key]
    payload["stage_tag"] = stage_tag
    if not _text(payload.get("subject")):
        payload["subject"] = (identity.source.subject if identity.source else None) or "general"
    if not isinstance(payload.get("answer"), Mapping):
        payload["answer"] = {}
    if not isinstance(payload.get("solution_steps"), list):
        payload["solution_steps"] = []
    if not isinstance(payload.get("knowledge_point_ids"), list):
        payload["knowledge_point_ids"] = []
    difficulty = payload.get("difficulty")
    if not isinstance(difficulty, (int, float)) or isinstance(difficulty, bool):
        payload["difficulty"] = None
    elif not 0.0 <= float(difficulty) <= 1.0:
        payload["difficulty"] = None
    scope = _text(payload.get("scope"))
    payload["scope"] = scope if scope in {"public", "space", "personal"} else "public"
    source_ref = payload.get("source_ref")
    source_ref = dict(source_ref) if isinstance(source_ref, Mapping) else {}
    source_ref.update(
        {
            "source_id": identity.source_id,
            "source_version": identity.source_version,
            "original_id": identity.original_id,
        }
    )
    payload["source_ref"] = source_ref
    payload["idempotency_key"] = identity.original_id
    payload["source"] = "import"
    status = _text(item.get("status"))
    payload["status"] = status if status in {"draft", "pending"} else "pending"
    return payload


def _process_file(
    entry: ManifestFile,
    package_root: Path,
    manifest: Manifest,
    seen_identity: dict[str, dict[str, Any]],
    seen_fingerprint: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    file = entry.path
    counts = _empty_counts()
    accepted: list[dict[str, Any]] = []
    quarantine: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    seen: list[dict[str, Any]] = []
    shard: dict[str, Any] = {
        "file": file,
        "status": "done",
        "sha256": None,
        "counts": counts,
        "accepted": accepted,
        "quarantine": quarantine,
        "duplicates": duplicates,
        "seen": seen,
    }
    target = package_root / file
    if not target.is_file():
        shard["status"] = "file_missing"
        return shard
    actual = sha256_file(target)
    shard["sha256"] = actual
    if actual != entry.sha256:
        shard["status"] = "checksum_mismatch"
        return shard
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        shard["status"] = "json_invalid"
        return shard
    if not isinstance(data, Mapping) or not isinstance(data.get("items"), list):
        shard["status"] = "items_invalid"
        return shard
    items = data["items"]
    path_stage = stage_from_path(file)
    for index, item in enumerate(items):
        counts["input"] += 1
        if not isinstance(item, Mapping):
            _quarantine(
                quarantine,
                trace_id=_trace_id(file, index, None),
                file=file,
                index=index,
                reason_code=REASON_ITEM_NOT_OBJECT,
            )
            counts["quarantined"] += 1
            continue

        item_stage_hint = _text(item.get("stage_tag"))
        identity = _resolve_identity(
            item,
            manifest,
            stage_hint=item_stage_hint if item_stage_hint in STAGES else path_stage,
        )
        trace_id = _trace_id(file, index, identity.identity)
        reason: str | None = None
        detail: dict[str, Any] | None = None

        stem = _text(item.get("stem"))
        if not stem:
            reason = REASON_STEM_EMPTY
        if reason is None and not _answer_present(item.get("answer")):
            reason = REASON_ANSWER_MISSING
            raw_answer = item.get("answer")
            detail = {
                "answer_keys": sorted(str(key) for key in raw_answer)
                if isinstance(raw_answer, Mapping)
                else []
            }
        if reason is None and _text(item.get("question_type")).casefold() == "choice":
            failure = _choice_failure(item)
            if failure is not None:
                reason, detail = failure
        if reason is None and identity.reason_code is not None:
            reason = identity.reason_code
            detail = {
                "source_id": identity.source_id,
                "source_version": identity.source_version,
                "original_id": identity.original_id,
                "known_sources": [source.source_id for source in manifest.sources],
            }

        ref = item.get("source_ref") if isinstance(item.get("source_ref"), Mapping) else {}
        item_stage = _text(item.get("stage_tag"))
        manifest_stage = identity.source.stage_tag if identity.source else None
        effective_stage = item_stage or manifest_stage or ""
        if reason is None:
            if effective_stage not in STAGES:
                reason = REASON_STAGE_TAG_INVALID
                detail = {"stage_tag": effective_stage}
            elif item_stage and manifest_stage and item_stage != manifest_stage:
                reason = REASON_STAGE_TAG_MISMATCH
                detail = {
                    "item": item_stage,
                    "manifest": manifest_stage,
                    "source_match": identity.source_match,
                }
            else:
                if path_stage and path_stage != effective_stage:
                    reason = REASON_STAGE_TAG_MISMATCH
                    detail = {
                        "item": effective_stage,
                        "path": path_stage,
                        "source_match": identity.source_match,
                    }

        if reason is None and identity.source is not None:
            if identity.source.source_verified is not True:
                reason = REASON_SOURCE_UNVERIFIED
                detail = {"source_id": identity.source.source_id}
            elif not identity.source.rights_scope:
                reason = REASON_RIGHTS_SCOPE_MISSING
                detail = {"source_id": identity.source.source_id}

        if reason is None:
            pii_rules = _pii_rule_hits(_merged_text(item))
            if pii_rules:
                reason = REASON_PII_DETECTED
                detail = {"rules": pii_rules}

        if reason is not None:
            _quarantine(
                quarantine,
                trace_id=trace_id,
                file=file,
                index=index,
                reason_code=reason,
                detail=detail,
            )
            counts["quarantined"] += 1
            continue

        fingerprint = content_fingerprint(item)
        assert identity.identity is not None  # 无身份时已按 reason 隔离
        first = seen_identity.get(identity.identity)
        if first is not None:
            duplicates.append(
                {
                    "trace_id": trace_id,
                    "file": file,
                    "index": index,
                    "reason_code": DUPLICATE_IDENTITY,
                    "detail": {
                        "first_trace_id": first["trace_id"],
                        "first_file": first["file"],
                        "first_index": first["index"],
                        "identity": identity.identity,
                    },
                }
            )
            counts["duplicate"] += 1
            continue
        first_fp = seen_fingerprint.get(fingerprint)
        if first_fp is not None:
            duplicates.append(
                {
                    "trace_id": trace_id,
                    "file": file,
                    "index": index,
                    "reason_code": DUPLICATE_FINGERPRINT,
                    "detail": {
                        "first_trace_id": first_fp["trace_id"],
                        "first_file": first_fp["file"],
                        "first_index": first_fp["index"],
                        "fingerprint": fingerprint,
                    },
                }
            )
            counts["duplicate"] += 1
            continue

        seen_identity[identity.identity] = {
            "trace_id": trace_id,
            "file": file,
            "index": index,
        }
        seen_fingerprint[fingerprint] = {
            "trace_id": trace_id,
            "file": file,
            "index": index,
        }
        asset = _accepted_asset(
            item,
            file=file,
            index=index,
            trace_id=trace_id,
            identity=identity,
            stage_tag=effective_stage,
            fingerprint=fingerprint,
        )
        accepted.append(asset)
        seen.append(
            {
                "trace_id": trace_id,
                "file": file,
                "index": index,
                "identity": identity.identity,
                "fingerprint": fingerprint,
                "payload": _submit_payload(
                    item, identity=identity, stage_tag=effective_stage
                ),
            }
        )
        counts["accepted"] += 1
        if not asset["knowledge_point_ids"]:
            counts["unmapped"] += 1
    return shard


# ================================================================= 进度/聚合
def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
    )


def _load_progress(path: Path | None, manifest: Manifest) -> dict[str, Any]:
    fresh = {
        "version": 1,
        "snapshot_id": manifest.snapshot_id,
        "manifest_sha256": manifest.sha256,
        "counts": _empty_counts(),
        "files": {},
    }
    if path is None or not path.is_file():
        return fresh
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return fresh
    if (
        not isinstance(data, Mapping)
        or data.get("manifest_sha256") != manifest.sha256
        or data.get("snapshot_id") != manifest.snapshot_id
        or not isinstance(data.get("files"), Mapping)
    ):
        return fresh
    return dict(data)


def _progress_counts(
    files: Mapping[str, Mapping[str, Any]],
) -> dict[str, int]:
    """按已完成文件累计计数（写进 progress，便于人类查看断点状态）。"""

    totals = _empty_counts()
    for state in files.values():
        if state.get("status") != "done":
            continue
        counts = state.get("counts") or {}
        for key in totals:
            totals[key] += int(counts.get(key) or 0)
    return totals


def _register_seen(shard: Mapping[str, Any], identity_map: dict[str, dict[str, Any]],
                   fingerprint_map: dict[str, dict[str, Any]]) -> None:
    for record in shard.get("seen") or []:
        identity = record.get("identity")
        fingerprint = record.get("fingerprint")
        pointer = {
            "trace_id": record.get("trace_id"),
            "file": record.get("file"),
            "index": record.get("index"),
        }
        if identity:
            identity_map.setdefault(identity, pointer)
        if fingerprint:
            fingerprint_map.setdefault(fingerprint, pointer)


def validate_package(
    package_dir: str | Path,
    manifest_path: str | Path,
    out_dir: str | Path,
    *,
    limit: int | None = None,
    progress_path: str | Path | None = None,
) -> RunResult:
    """校验资源包并写出 report / shards / accepted_items。

    只读 ``package_dir`` 与 manifest；只写 ``out_dir`` 与 ``progress_path``。
    文件级错误（缺失/校验和不符/JSON 非法）不会抛异常，而是记入
    ``files_checksums`` 并让 ``input_ok=False``（CLI 退出码 2）。
    """

    package_root = Path(package_dir)
    if not package_root.is_dir():
        raise ManifestError(f"package 目录不存在：{package_root}")
    manifest = parse_manifest(Path(manifest_path))
    out = Path(out_dir)
    shards_dir = out / "_shards"
    shards_dir.mkdir(parents=True, exist_ok=True)
    progress_file = Path(progress_path) if progress_path else None
    progress = _load_progress(progress_file, manifest)

    selected = sorted(manifest.files, key=lambda entry: entry.path)
    if limit is not None:
        selected = selected[: max(int(limit), 0)]

    identity_map: dict[str, dict[str, Any]] = {}
    fingerprint_map: dict[str, dict[str, Any]] = {}
    shard_cache: dict[str, dict[str, Any]] = {}
    files_states: dict[str, dict[str, Any]] = progress["files"]

    for entry in selected:
        state = files_states.get(entry.path)
        if state and state.get("status") == "done":
            shard_path = shards_dir / str(state.get("shard"))
            if shard_path.is_file():
                try:
                    shard = json.loads(shard_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    shard = None
                if shard is not None:
                    shard_cache[entry.path] = shard
                    _register_seen(shard, identity_map, fingerprint_map)
                    continue
            # shard 丢失 → 当作未完成重跑
        shard = _process_file(
            entry, package_root, manifest, identity_map, fingerprint_map
        )
        shard_name = _shard_name(entry.path)
        _atomic_write_json(shards_dir / shard_name, shard)
        shard_cache[entry.path] = shard
        _register_seen(shard, identity_map, fingerprint_map)
        files_states[entry.path] = {
            "status": "done" if shard["status"] == "done" else "failed",
            "error": None if shard["status"] == "done" else shard["status"],
            "shard": shard_name,
            "counts": shard["counts"],
        }
        if progress_file is not None:
            progress["counts"] = _progress_counts(files_states)
            _atomic_write_json(progress_file, progress)
    counts = _empty_counts()
    accepted_assets: list[dict[str, Any]] = []
    quarantine_ledger: list[dict[str, Any]] = []
    duplicates_ledger: list[dict[str, Any]] = []
    files_checksums: list[dict[str, Any]] = []
    input_ok = True
    for entry in selected:
        shard = shard_cache.get(entry.path)
        if shard is None:
            state = files_states.get(entry.path) or {}
            files_checksums.append(
                {
                    "path": entry.path,
                    "expected_sha256": entry.sha256,
                    "sha256": None,
                    "status": state.get("error") or "not_processed",
                }
            )
            input_ok = False
            continue
        files_checksums.append(
            {
                "path": entry.path,
                "expected_sha256": entry.sha256,
                "sha256": shard.get("sha256"),
                "status": "ok" if shard.get("status") == "done" else shard.get("status"),
            }
        )
        if shard.get("status") != "done":
            input_ok = False
            continue
        for key, value in shard["counts"].items():
            counts[key] += int(value)
        accepted_assets.extend(shard["accepted"])
        quarantine_ledger.extend(shard["quarantine"])
        duplicates_ledger.extend(shard["duplicates"])

    generated_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    report: dict[str, Any] = {
        "schema_version": 1,
        "package_version": manifest.package_version,
        "snapshot_id": manifest.snapshot_id,
        "manifest_sha256": manifest.sha256,
        "generated_at": generated_at,
        "input_ok": input_ok,
        "counts": counts,
        "accepted_assets": accepted_assets,
        "quarantine_ledger": quarantine_ledger,
        "duplicates_ledger": duplicates_ledger,
        "files_checksums": files_checksums,
    }
    report_path = out / REPORT_FILENAME
    _atomic_write_json(report_path, report)

    assets_path = out / ACCEPTED_ITEMS_FILENAME
    lines: list[str] = []
    for entry in selected:
        shard = shard_cache.get(entry.path)
        if not shard or shard.get("status") != "done":
            continue
        for record in shard.get("seen") or []:
            lines.append(
                json.dumps(
                    {
                        "trace_id": record["trace_id"],
                        "resource_id": record["identity"],
                        "item": record["payload"],
                    },
                    ensure_ascii=False,
                )
            )
    _atomic_write_text(assets_path, "\n".join(lines) + ("\n" if lines else ""))

    return RunResult(
        report=report,
        input_ok=input_ok,
        report_path=report_path,
        assets_path=assets_path,
    )


# ================================================================= submit
def load_assets(path: str | Path) -> list[dict[str, Any]]:
    """读取 validate 生成的 ``accepted_items.jsonl``。"""

    assets_path = Path(path)
    if not assets_path.is_file():
        raise SubmitError(f"accepted 资产文件不存在：{assets_path}")
    records: list[dict[str, Any]] = []
    for line_no, line in enumerate(
        assets_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SubmitError(f"资产第 {line_no} 行不是合法 JSON：{exc}") from exc
        if not isinstance(record, Mapping) or not isinstance(record.get("item"), Mapping):
            raise SubmitError(f"资产第 {line_no} 行缺少 item 对象")
        records.append(dict(record))
    return records


def urllib_caller(
    method: str,
    url: str,
    payload: Mapping[str, Any] | None,
    headers: Mapping[str, str],
    *,
    timeout: float = 60.0,
) -> tuple[int, Any]:
    """默认 HTTP caller（仅 submit 使用；validate 不触网）。"""

    import urllib.error
    import urllib.request

    data = (
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if payload is not None
        else None
    )
    request = urllib.request.Request(
        url, data=data, headers=dict(headers), method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            return response.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            body: Any = json.loads(raw)
        except json.JSONDecodeError:
            body = raw
        return exc.code, body


Caller = Callable[..., tuple[int, Any]]


def submit_assets(
    assets_path: str | Path,
    *,
    base_url: str,
    token: str = "",
    caller: Caller | None = None,
    batch_size: int = 20,
    progress_path: str | Path | None = None,
    url_path: str = "/questions/import",
    timeout: float = 60.0,
) -> dict[str, Any]:
    """把 accepted 资产按批次 POST 到 ``/questions/import``（不发布）。

    * 批次幂等键：``a1:<assets_sha256[:12]>:<batch_index:05d>``；
    * 逐条保留题目自身的 ``idempotency_key``；
    * ``progress`` 按批次记录 done/failed，重跑跳过 done、只补 failed。
    """

    assets_file = Path(assets_path)
    records = load_assets(assets_file)
    if batch_size <= 0:
        raise SubmitError("batch_size 必须大于 0")
    assets_sha = sha256_file(assets_file)
    batches = [
        records[start : start + batch_size]
        for start in range(0, len(records), batch_size)
    ]
    progress_file = Path(progress_path) if progress_path else None
    progress: dict[str, Any] = {
        "version": 1,
        "assets_sha256": assets_sha,
        "base_url": base_url,
        "batches": {},
    }
    if progress_file is not None and progress_file.is_file():
        try:
            existing = json.loads(progress_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            existing = None
        if isinstance(existing, Mapping):
            if existing.get("assets_sha256") != assets_sha:
                raise SubmitError(
                    "progress 与当前 accepted 资产不匹配（assets 已变化），请换 progress 文件或删除旧文件"
                )
            progress = dict(existing)
            progress.setdefault("batches", {})

    call = caller or urllib_caller
    url = base_url.rstrip("/") + url_path
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    state = progress["batches"]

    for index, batch in enumerate(batches):
        key = str(index)
        batch_key = f"a1:{assets_sha[:12]}:{index:05d}"
        current = state.get(key)
        if current and current.get("status") == "done":
            continue
        payload = {
            "idempotency_key": batch_key,
            "items": [record["item"] for record in batch],
        }
        try:
            status, body = call("POST", url, payload, headers, timeout=timeout)
        except TypeError:
            # 兼容只接收 4 个位置参数的 caller。
            status, body = call("POST", url, payload, headers)
        except Exception as exc:  # noqa: BLE001 - 网络/模拟失败都要落盘可续传
            state[key] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}
            if progress_file is not None:
                _atomic_write_json(progress_file, progress)
            continue
        if isinstance(body, Mapping):
            created = int(body.get("created") or 0)
            duplicate = int(body.get("duplicate") or 0)
            failed = int(body.get("failed") or 0)
        else:
            created = duplicate = 0
            failed = len(batch)
        ok = 200 <= int(status) < 300 and failed == 0
        state[key] = {
            "status": "done" if ok else "failed",
            "created": created,
            "duplicate": duplicate,
            "failed": failed,
            "error": None
            if ok
            else f"HTTP {status}: {str(body)[:300]}",
        }
        if progress_file is not None:
            _atomic_write_json(progress_file, progress)

    totals = {"created": 0, "duplicate": 0, "failed": 0}
    failed_batches = 0
    for index in range(len(batches)):
        current = state.get(str(index)) or {}
        if current.get("status") != "done":
            failed_batches += 1
        for key in totals:
            totals[key] += int(current.get(key) or 0)
    return {
        "batches": len(batches),
        "done_batches": len(batches) - failed_batches,
        "failed_batches": failed_batches,
        "created": totals["created"],
        "duplicate": totals["duplicate"],
        "failed": totals["failed"],
        "progress_path": str(progress_file) if progress_file else None,
    }
