"""A1 离线校验与断点提交的测试（不连 DB / 不联网）。"""

from __future__ import annotations

import hashlib
import json
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from app.modules.questions import resource_package as rp

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "a1_package"
MANIFEST = FIXTURE / "manifest.json"
BACKEND_ROOT = Path(__file__).resolve().parents[2]
CLI = BACKEND_ROOT / "scripts" / "validate_learning_resources.py"


def _run(out: Path, **kwargs) -> rp.RunResult:
    return rp.validate_package(FIXTURE, MANIFEST, out, **kwargs)


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    return {
        str(path.relative_to(root)): (
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in root.rglob("*.json")
    }


def _traces(report: dict) -> dict[tuple[str, int], str]:
    mapping: dict[tuple[str, int], str] = {}
    for entry in report["quarantine_ledger"] + report["duplicates_ledger"]:
        mapping[(entry["file"], entry["index"])] = entry["trace_id"]
    for asset in report["accepted_assets"]:
        mapping[(asset["source_file"], asset["source_index"])] = asset["trace_id"]
    return mapping


def test_fixture_counts_ledgers_and_trace_stability(tmp_path: Path) -> None:
    first = _run(tmp_path / "out1")
    assert first.input_ok is True
    assert first.report["counts"] == {
        "input": 11,
        "accepted": 3,
        "quarantined": 6,
        "duplicate": 2,
        "unmapped": 1,
    }
    reasons = {entry["reason_code"] for entry in first.report["quarantine_ledger"]}
    assert reasons == {
        "answer_missing",
        "answer_not_in_options",
        "source_unverified",
        "rights_scope_missing",
        "pii_detected",
        "stage_tag_mismatch",
    }
    duplicate_reasons = {
        entry["reason_code"] for entry in first.report["duplicates_ledger"]
    }
    assert duplicate_reasons == {"identity_duplicate", "fingerprint_duplicate"}
    assert len(first.report["accepted_assets"]) == 3
    assert all(item["status"] == "ok" for item in first.report["files_checksums"])

    # 契约字段 & 资源引用字段演示
    first_asset = next(
        asset for asset in first.report["accepted_assets"]
        if asset["source_file"] == "middle/a_valid.json" and asset["source_index"] == 0
    )
    pdf_asset = next(
        asset for asset in first.report["accepted_assets"]
        if asset["source_file"] == "college/d_college.json" and asset["source_index"] == 0
    )
    assert pdf_asset["resource_id"] == "CMMLU|2024-05|cmmlu:accounting:demo:1"
    assert pdf_asset["locator"] == {"page": 12, "heading": None, "bbox": None, "precision": "page"}
    assert pdf_asset["resource_ref"]["oversize"] is True
    assert pdf_asset["review_status"] == "candidate"
    assert pdf_asset["rights_scope"] == "CC-BY-NC-4.0"
    assert pdf_asset["knowledge_point_id"] == "22222222-2222-2222-2222-222222222222"

    unmapped = [
        asset for asset in first.report["accepted_assets"] if asset["unmapped"]
    ]
    assert len(unmapped) == 1
    assert unmapped[0]["source_index"] == 0

    # trace_id = sha1(file#index#identity) 前 16 位，可独立复算且两次运行一致
    expected = hashlib.sha1(
        b"middle/a_valid.json#0#CJEval|2024-06|cjeval:math:demo:1"
    ).hexdigest()[:16]
    assert first_asset["trace_id"] == expected
    second = _run(tmp_path / "out2")
    assert _traces(first.report) == _traces(second.report)

    # PII 只记规则名，不回写原文
    report_text = first.report_path.read_text(encoding="utf-8")
    assert "13800138000" not in report_text
    pii_entries = [
        entry for entry in first.report["quarantine_ledger"]
        if entry["reason_code"] == "pii_detected"
    ]
    assert pii_entries[0]["detail"] == {"rules": ["PHONE"]}

    saved = json.loads(first.report_path.read_text(encoding="utf-8"))
    assert saved["snapshot_id"] == "snap-a1-fixture-2026-12-08"
    assert saved["counts"] == first.report["counts"]
    assert first.assets_path.read_text(encoding="utf-8").count("\n") == 3


def test_tmp_path_synthetic_package_counts(tmp_path: Path) -> None:
    """在 tmp_path 里复制合成包重跑，计数与 trace_id 仍稳定。"""

    package = tmp_path / "pkg"
    shutil.copytree(FIXTURE, package)
    manifest = package / "manifest.json"
    first = rp.validate_package(package, manifest, tmp_path / "out-a")
    second = rp.validate_package(package, manifest, tmp_path / "out-b")
    assert first.report["counts"] == second.report["counts"] == {
        "input": 11,
        "accepted": 3,
        "quarantined": 6,
        "duplicate": 2,
        "unmapped": 1,
    }
    assert _traces(first.report) == _traces(second.report)


def test_originals_are_read_only(tmp_path: Path) -> None:
    before = _snapshot(FIXTURE)
    _run(tmp_path / "out")
    assert _snapshot(FIXTURE) == before


def test_progress_resume_does_not_double_count(tmp_path: Path) -> None:
    out = tmp_path / "out"
    progress = tmp_path / "progress.json"
    partial = _run(out, limit=2, progress_path=progress)
    assert partial.report["counts"]["input"] == 4  # college 2 + a_valid 2
    assert progress.is_file()
    assert not (tmp_path / "progress.json.tmp").exists()

    resumed = _run(out, progress_path=progress)
    assert resumed.input_ok is True
    assert resumed.report["counts"] == {
        "input": 11,
        "accepted": 3,
        "quarantined": 6,
        "duplicate": 2,
        "unmapped": 1,
    }
    # 已完成文件被跳过：再次空跑计数不变
    again = _run(out, progress_path=progress)
    assert again.report["counts"] == resumed.report["counts"]


def test_limit_only_reads_first_files(tmp_path: Path) -> None:
    result = _run(tmp_path / "out", limit=1)
    assert [item["path"] for item in result.report["files_checksums"]] == [
        "college/d_college.json"
    ]
    assert result.report["counts"]["input"] == 2
    assert result.report["counts"]["accepted"] == 1
    assert result.report["counts"]["quarantined"] == 1


def test_manifest_checksum_mismatch_is_input_error(tmp_path: Path) -> None:
    package = tmp_path / "package"
    shutil.copytree(FIXTURE, package)
    manifest_path = package / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["path"] == "college/d_college.json":
            entry["sha256"] = "0" * 64
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )

    result = rp.validate_package(package, manifest_path, tmp_path / "out")
    assert result.input_ok is False
    statuses = {
        item["path"]: item["status"] for item in result.report["files_checksums"]
    }
    assert statuses["college/d_college.json"] == "checksum_mismatch"


def test_validate_needs_no_network_and_no_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*args, **kwargs):
        raise AssertionError("validate 期间不应触网")

    monkeypatch.setattr(socket, "socket", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    monkeypatch.delenv("PAL_TOKEN", raising=False)
    monkeypatch.delenv("PAL_PASSWORD", raising=False)
    result = _run(tmp_path / "out")
    assert result.input_ok is True
    assert result.report["counts"]["input"] == 11


class _FakeCaller:
    """第 2 批（index=1）第一次调用返回 500，其余成功。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail_once = {"00001"}

    def __call__(self, method, url, payload, headers, **kwargs):
        self.calls.append((payload["idempotency_key"], payload))
        batch_index = payload["idempotency_key"].rsplit(":", 1)[-1]
        if batch_index in self.fail_once:
            self.fail_once.discard(batch_index)
            return 500, {"detail": "simulated failure"}
        return 200, {
            "created": len(payload["items"]),
            "duplicate": 0,
            "failed": 0,
            "items": [],
        }


def test_submit_retries_only_failed_batches(tmp_path: Path) -> None:
    result = _run(tmp_path / "out")
    caller = _FakeCaller()
    progress = tmp_path / "submit-progress.json"

    first = rp.submit_assets(
        result.assets_path,
        base_url="http://fake/api/v1",
        token="t",
        caller=caller,
        batch_size=1,
        progress_path=progress,
    )
    assert first["batches"] == 3
    assert first["failed_batches"] == 1
    assert len(caller.calls) == 3
    assert all(key.startswith("a1:") for key, _ in caller.calls)

    second = rp.submit_assets(
        result.assets_path,
        base_url="http://fake/api/v1",
        token="t",
        caller=caller,
        batch_size=1,
        progress_path=progress,
    )
    assert second["failed_batches"] == 0
    assert second["created"] == 3
    attempted = [key.rsplit(":", 1)[-1] for key, _ in caller.calls]
    assert attempted == ["00000", "00001", "00002", "00001"]

    # 每条题目都带自身 idempotency_key；成功提交的题目键不重复
    submitted: list[str] = []
    for batch_index in range(3):
        successful = [
            payload
            for key, payload in caller.calls
            if key.endswith(f"{batch_index:05d}") and payload["items"]
        ]
        assert successful
        # 第 1 批有失败+成功两次尝试，取最后一次
        submitted.extend(
            item["idempotency_key"] for item in successful[-1]["items"]
        )
    assert sorted(submitted) == [
        "cjeval:math:demo:1",
        "cjeval:math:demo:2",
        "cmmlu:accounting:demo:1",
    ]

    stored = json.loads(progress.read_text(encoding="utf-8"))
    assert all(state["status"] == "done" for state in stored["batches"].values())


def _rights_payload() -> dict:
    return {
        "sources": {
            "CJEval": {
                "source_verified": True,
                "rights_scope": "public-benchmark",
                "license": "public benchmark",
                "upstream_version": "2024-06",
            },
            "CMMLU": {
                "source_verified": True,
                "rights_scope": "CC-BY-NC-4.0",
                "license": "CC-BY-NC-4.0",
                "upstream_version": "2024-05",
            },
            "NoRights": {
                "source_verified": True,
                "rights_scope": "",
                "upstream_version": "v1",
            },
        }
    }


def test_snapshot_manifest_can_be_validated(tmp_path: Path) -> None:
    manifest = tmp_path / "snapshot.json"
    snapshot = rp.build_snapshot(FIXTURE, manifest)
    assert (snapshot.files, snapshot.items, snapshot.sources) == (4, 11, 4)
    assert snapshot.stage_counts == {"middle": 9, "college": 2}
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert all(source["source_verified"] is False for source in saved["sources"])
    assert all(source["rights_scope"] == "" for source in saved["sources"])
    assert all(
        source["inferred_from"] == "idempotency_key_prefix"
        for source in saved["sources"]
    )

    run = rp.validate_package(FIXTURE, manifest, tmp_path / "out")
    assert run.input_ok is True
    assert run.report["counts"] == {
        "input": 11,
        "accepted": 0,
        "quarantined": 11,
        "duplicate": 0,
        "unmapped": 0,
    }
    assert {
        entry["reason_code"] for entry in run.report["quarantine_ledger"]
    } == {
        "answer_missing",
        "answer_not_in_options",
        "source_unverified",
        "stage_tag_mismatch",
    }


def test_snapshot_rights_enables_accepted_assets(tmp_path: Path) -> None:
    rights = tmp_path / "rights.json"
    rights.write_text(
        json.dumps(_rights_payload(), ensure_ascii=False), encoding="utf-8"
    )
    manifest = tmp_path / "snapshot.json"
    rp.build_snapshot(FIXTURE, manifest, rights_path=rights)
    run = rp.validate_package(FIXTURE, manifest, tmp_path / "out")
    assert run.report["counts"] == {
        "input": 11,
        "accepted": 3,
        "quarantined": 6,
        "duplicate": 2,
        "unmapped": 1,
    }
    assert len(run.report["accepted_assets"]) == 3
    assert all(asset["rights_scope"] for asset in run.report["accepted_assets"])
    assert {
        entry["reason_code"] for entry in run.report["quarantine_ledger"]
    } == {
        "answer_missing",
        "answer_not_in_options",
        "source_unverified",
        "rights_scope_missing",
        "pii_detected",
        "stage_tag_mismatch",
    }


def test_snapshot_detects_tampered_file(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    shutil.copytree(FIXTURE, package)
    manifest = tmp_path / "snapshot.json"
    rp.build_snapshot(package, manifest)
    target = package / "middle" / "a_valid.json"
    target.write_bytes(target.read_bytes() + b"\n")

    run = rp.validate_package(package, manifest, tmp_path / "out")
    assert run.input_ok is False
    statuses = {
        item["path"]: item["status"] for item in run.report["files_checksums"]
    }
    assert statuses["middle/a_valid.json"] == "checksum_mismatch"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _rights_for(source_id: str) -> dict:
    return {
        "sources": {
            source_id: {
                "source_verified": True,
                "rights_scope": "test-only",
                "upstream_version": "v1",
            }
        }
    }


def _choice_item(
    key: str, stem: str, answer: dict, options: list[str] | None = None
) -> dict:
    labels = options or ["A", "B", "C", "D"]
    return {
        "idempotency_key": key,
        "scope": "public",
        "stage_tag": "middle",
        "subject": "math",
        "question_type": "choice",
        "stem": stem,
        "options": [{"key": label, "text": label} for label in labels],
        "answer": answer,
        "solution_steps": [],
        "knowledge_point_ids": [],
        "status": "pending",
        "source": "import",
        "source_ref": {"dataset": "Demo"},
    }


def test_multi_select_composite_answer_passes(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    item = _choice_item(
        "demo:multi:1",
        "复合答案题：下列哪些选项正确？",
        {"value": "AC", "values": ["A", "C"], "multiple": True},
    )
    _write_json(package / "middle" / "items.json", {"items": [item]})
    rights = tmp_path / "rights.json"
    _write_json(rights, _rights_for("demo"))
    manifest = tmp_path / "snapshot.json"
    rp.build_snapshot(package, manifest, rights_path=rights)

    run = rp.validate_package(package, manifest, tmp_path / "out")
    assert run.report["counts"] == {
        "input": 1,
        "accepted": 1,
        "quarantined": 0,
        "duplicate": 0,
        "unmapped": 1,
    }
    assert run.report["accepted_assets"][0]["idempotency_key"].endswith(
        "demo:multi:1"
    )


def test_wrong_multi_select_answer_still_quarantined(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    item = _choice_item(
        "demo:multi:2",
        "缺选项的多选题：下列哪些选项正确？",
        {"value": "AD", "values": ["A", "D"], "multiple": True},
        options=["A", "B", "C"],
    )
    _write_json(package / "middle" / "items.json", {"items": [item]})
    manifest = tmp_path / "snapshot.json"
    rp.build_snapshot(package, manifest)

    run = rp.validate_package(package, manifest, tmp_path / "out")
    assert run.report["counts"]["accepted"] == 0
    assert run.report["counts"]["quarantined"] == 1
    entry = run.report["quarantine_ledger"][0]
    assert entry["reason_code"] == "answer_not_in_options"
    assert entry["detail"]["multiple"] is True
    assert entry["detail"]["unknown_answers"] == ["D"]


def test_snapshot_splits_same_source_by_stage(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    _write_json(
        package / "middle" / "items.json",
        {
            "items": [
                _choice_item(
                    "shared:demo:1", "同学段来源题一", {"value": "A"}
                )
            ]
        },
    )
    college_item = _choice_item(
        "shared:demo:2", "同学段来源题二", {"value": "B"}
    )
    college_item["stage_tag"] = "college"
    _write_json(
        package / "college" / "items.json", {"items": [college_item]}
    )
    rights = tmp_path / "rights.json"
    _write_json(rights, _rights_for("shared"))
    manifest = tmp_path / "snapshot.json"
    snapshot = rp.build_snapshot(package, manifest, rights_path=rights)
    assert snapshot.sources == 2
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    shared = [
        source for source in saved["sources"] if source["source_id"] == "shared"
    ]
    assert {source["stage_tag"] for source in shared} == {"middle", "college"}

    run = rp.validate_package(package, manifest, tmp_path / "out")
    assert run.report["counts"] == {
        "input": 2,
        "accepted": 2,
        "quarantined": 0,
        "duplicate": 0,
        "unmapped": 2,
    }
    assert all(
        asset["source_match"] == "stage"
        for asset in run.report["accepted_assets"]
    )


def test_cli_end_to_end_subprocess(tmp_path: Path) -> None:
    snapshot_path = tmp_path / "cli-snapshot.json"
    snap = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "snapshot",
            "--package",
            str(FIXTURE),
            "--out",
            str(snapshot_path),
        ],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert snap.returncode == 0, snap.stderr
    assert "files=4 items=11 sources=4" in snap.stdout
    assert snapshot_path.is_file()

    out = tmp_path / "cli-out"
    completed = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "validate",
            "--package",
            str(FIXTURE),
            "--manifest",
            str(MANIFEST),
            "--out",
            str(out),
            "--limit",
            "10",
        ],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert "input=11 accepted=3 quarantined=6 duplicate=2 unmapped=1" in completed.stdout
    assert (out / "report.json").is_file()

    package = tmp_path / "package"
    shutil.copytree(FIXTURE, package)
    manifest_path = package / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][1]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    broken = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "validate",
            "--package",
            str(package),
            "--manifest",
            str(manifest_path),
            "--out",
            str(tmp_path / "broken-out"),
        ],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert broken.returncode == 2
    assert "输入文件不可用" in broken.stderr

    missing = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "validate",
            "--package",
            str(FIXTURE),
            "--manifest",
            str(tmp_path / "missing-manifest.json"),
            "--out",
            str(tmp_path / "missing-out"),
        ],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert missing.returncode == 2
