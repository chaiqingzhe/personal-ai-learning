"""题目图片资源的落盘路径、URL 与 MIME 约定。

存储布局与迁移 ``018_question_assets`` / 绑定脚本一致：

    backend/data/question_assets/<sha256[:2]>/<sha256[:12]><原扩展名>

``question_assets.storage_relpath`` 只存相对 ``question_assets`` 根目录的路径，
因此根目录可以按部署环境替换（测试用 ``APP_QUESTION_ASSET_DIR`` 指向 tmp_path）。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from uuid import UUID

#: 图片文件下载路由的前缀（与模块挂载前缀 ``/api/v1/questions`` 一致）。
ASSET_FILE_URL_PREFIX = "/api/v1/questions/assets"

#: 覆盖图片根目录的环境变量名；未设置时用 ``backend/data/question_assets``。
ASSET_ROOT_ENV = "APP_QUESTION_ASSET_DIR"

#: 扩展名 → MIME。``.jpx`` 是 JPEG 2000 的常见扩展名（qbank 解析产物）。
MIME_BY_SUFFIX: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".jpx": "image/jpx",
    ".jp2": "image/jp2",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}

DEFAULT_MIME = "application/octet-stream"


def asset_storage_root() -> Path:
    """图片根目录：``APP_QUESTION_ASSET_DIR`` 优先，否则 ``backend/data/question_assets``。"""

    override = os.environ.get(ASSET_ROOT_ENV, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    # backend/app/modules/questions/assets.py -> backend
    backend_root = Path(__file__).resolve().parents[3]
    return backend_root / "data" / "question_assets"


def asset_storage_relpath(sha256: str, suffix: str) -> str:
    """按哈希分桶的相对路径（正斜杠，跨平台可存可读）。"""

    digest = sha256.lower()
    extension = suffix.lower()
    if not extension.startswith("."):
        extension = f".{extension}"
    return f"{digest[:2]}/{digest[:12]}{extension}"


def asset_file_path(relpath: str | None) -> Path | None:
    """把 ``storage_relpath`` 解析成安全的绝对路径；非法/越界返回 ``None``。"""

    if not relpath:
        return None
    raw = relpath.replace("\\", "/").strip()
    if not raw or raw.startswith("/"):
        return None
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    root = asset_storage_root()
    candidate = root.joinpath(*parts)
    try:
        candidate.resolve().relative_to(root)
    except (OSError, ValueError):
        return None
    return candidate


def asset_file_url(asset_id: UUID) -> str:
    """图片下载 URL（相对站点根路径）。"""

    return f"{ASSET_FILE_URL_PREFIX}/{asset_id}/file"


def mime_for_suffix(suffix: str | None) -> str:
    return MIME_BY_SUFFIX.get((suffix or "").lower(), DEFAULT_MIME)


def mime_for_path(path: str | None) -> str:
    return mime_for_suffix(Path(path).suffix if path else None)


#: 题干/选项里指向「配图」的说法。刻意只用明确指图的词：``如图``/``下图``/
#: ``上图``/``图中``/``图所示``/``图 N``/``图N``/``右图``/``左图``。``图片``
#: 不算——它出现在无关语境的比例太高，误判会把正常题目标成缺图。
FIGURE_REFERENCE_RE = re.compile(
    r"(?:如图|如下图|下图|上图|右图|左图|图中|图所示|图\s*[1-9][0-9]?)"
)

#: 缺图行（``status='missing'``）的来源原因，写进 ``source_ref.reason``。
FIGURE_REFERENCE_REASON = "stem_mentions_figure"


def figure_references(text: str | None) -> list[str]:
    """返回文本里命中的「指图」说法（去重、保持出现顺序）。

    ``None``/空串返回空列表。命中的词只用于报告与排查，不改变题目内容。
    """

    if not text:
        return []
    hits: list[str] = []
    for match in FIGURE_REFERENCE_RE.finditer(text):
        value = match.group(0).strip()
        if value and value not in hits:
            hits.append(value)
    return hits


__all__ = [
    "ASSET_FILE_URL_PREFIX",
    "ASSET_ROOT_ENV",
    "DEFAULT_MIME",
    "FIGURE_REFERENCE_RE",
    "FIGURE_REFERENCE_REASON",
    "MIME_BY_SUFFIX",
    "asset_file_path",
    "asset_file_url",
    "asset_storage_relpath",
    "asset_storage_root",
    "figure_references",
    "mime_for_path",
    "mime_for_suffix",
]
