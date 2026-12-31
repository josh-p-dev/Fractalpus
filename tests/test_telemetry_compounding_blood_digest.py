"""Behavioral tests for Compounding Velocity & Blood S0 Conversion Digest."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from fractalpus.telemetry.blood_conversion_audit import summarize_blood_s0_conversion
from fractalpus.telemetry.compounding_scorecard import (
    build_compounding_blood_digest,
    format_compounding_blood_digest_markdown,
)


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_empty_repo_reports_missing_honestly(tmp_path: Path) -> None:
    digest = build_compounding_blood_digest(tmp_path)
    assert digest["schema_version"] == "1.0"
    assert digest["data_status"] == "missing"
    assert digest["velocity"]["prs_per_hour"] is None
    assert digest["velocity"]["scar_cure_velocity_per_hour"] is None
    assert digest["velocity"]["data_status"] == "missing"
    assert digest["blood_s0"]["data_status"] == "missing"
    assert digest["blood_s0"]["active_native_hit_rate"] is None
    assert "velocity.window_hours" in digest["missing_fields"]
    assert "blood_s0.crates" in digest["missing_fields"]
    assert "blood_s0.ledger" in digest["missing_fields"]

    md = format_compounding_blood_digest_markdown(digest)
    assert "unmeasured (missing)" in md
    assert "`missing`" in md
    assert "Missing fields:" in md


def test_partial_data_and_zero_window_duration(tmp_path: Path) -> None:
    crate_dir = tmp_path / "fractalpus-native" / "sample_crate"
    crate_dir.mkdir(parents=True)
    (crate_dir / "package.blood").write_text('name: "sample_crate"\n', encoding="utf-8")
    (crate_dir / "main.blood").write_text("fn main() {}\n", encoding="utf-8")

    _write_json(
        tmp_path / ".ops" / "velocity" / "run.json",
        {"prs_merged": 4, "scars_cured": 2, "window_hours": 0.0},
    )

    digest = build_compounding_blood_digest(tmp_path)
    assert digest["data_status"] == "partial"
    assert digest["velocity"]["data_status"] == "partial"
    assert digest["velocity"]["prs_per_hour"] is None
    assert digest["velocity"]["scar_cure_velocity_per_hour"] is None
    assert digest["blood_s0"]["total_crates"] == 1
    assert digest["blood_s0"]["data_status"] == "partial"
    assert "velocity.window_hours" in digest["missing_fields"]


def test_complete_data_computes_exact_rates(tmp_path: Path) -> None:
    crate_dir = tmp_path / "fractalpus-native" / "fast_gate"
    crate_dir.mkdir(parents=True)
    (crate_dir / "package.blood").write_text('name: "fast_gate"\n', encoding="utf-8")
    (crate_dir / "main.blood").write_text("fn main() {}\n", encoding="utf-8")
    bin_dir = tmp_path / "fractalpus-native" / "target" / "release"
    bin_dir.mkdir(parents=True)
    (bin_dir / "fast_gate").write_bytes(b"bin")

    _write_json(
        tmp_path / ".ops" / "velocity" / "release_window.json",
        {"prs_merged": 10, "scars_cured": 4, "window_hours": 2.0},
    )
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [
            {
                "kind": "native_blood",
                "capability_id": "native_blood.fast_gate",
                "stage": "effective",
                "used_native": True,
                "detail": {"target": "fast_gate", "native_ms": 1.2, "python_baseline_ms": 12.0},
            },
            {
                "kind": "native_blood",
                "capability_id": "native_blood.fast_gate",
                "stage": "effective",
                "used_native": True,
                "detail": {"target": "fast_gate", "native_ms": 1.0, "python_baseline_ms": 10.0},
            },
        ],
    )

    digest = build_compounding_blood_digest(tmp_path)
    assert digest["data_status"] == "complete"
    assert digest["velocity"]["prs_per_hour"] == 5.0
    assert digest["velocity"]["scar_cure_velocity_per_hour"] == 2.0
    assert digest["blood_s0"]["total_crates"] == 1
    assert digest["blood_s0"]["compiled_crates"] == 1
    assert digest["blood_s0"]["compilation_coverage_ratio"] == 1.0
    assert digest["blood_s0"]["active_native_hit_rate"] == 1.0
    assert digest["blood_s0"]["data_status"] == "complete"


def test_summarize_blood_s0_conversion_honesty_markers() -> None:
    empty_summary = summarize_blood_s0_conversion({})
    assert empty_summary["data_status"] == "missing"
    assert empty_summary["active_native_hit_rate"] is None
    assert empty_summary["compilation_coverage_ratio"] == 0.0

    partial_summary = summarize_blood_s0_conversion(
        {
            "ledger_present": False,
            "terminal_event_count": 0,
            "gate_passed": True,
            "summary": {"total_crates": 2, "compiled_crates": 1},
            "domains": {},
        }
    )
    assert partial_summary["data_status"] == "partial"
    assert partial_summary["compilation_coverage_ratio"] == 0.5
    assert partial_summary["active_native_hit_rate"] is None


def test_markdown_sanitizes_uuids_and_hex_cids() -> None:
    digest = {
        "schema_version": "1.0",
        "data_status": "partial",
        "releases": {
            "count": 2,
            "latest": "v1.2.3 12345678-1234-1234-1234-123456789abc",
            "previous": "v1.2.2 abcdef0123456789abcdef0123456789",
        },
        "velocity": {"data_status": "missing"},
        "blood_s0": {"data_status": "missing"},
        "scorecard": {"counts": {"live_verified": 0, "unit_verified": 0, "unmeasured": 8}},
        "missing_fields": ["velocity.window_hours"],
    }
    md = format_compounding_blood_digest_markdown(digest)
    assert "12345678-1234-1234-1234-123456789abc" not in md
    assert "abcdef0123456789abcdef0123456789" not in md
    assert "v1.2.3" in md
    assert "v1.2.2" in md


def test_zero_subprocess_usage_ast() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    for rel in (
        "fractalpus/telemetry/compounding_scorecard.py",
        "fractalpus/telemetry/blood_conversion_audit.py",
    ):
        source = (repo_root / rel).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "subprocess" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "subprocess"
