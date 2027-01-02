"""Adversarial strangler verification for SING-39C (#10011): scripts/rsi_metrics.py."""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from scripts import rsi_metrics

REPO_ROOT = Path(__file__).resolve().parent.parent
FACADE_PATH = REPO_ROOT / "scripts" / "rsi_metrics.py"
CELLS_DIR = REPO_ROOT / "scripts" / "rsi_metrics_cells"

_LOCAL_PATH_RE = re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _build_synthetic_ops_fixture(ops_dir: Path) -> None:
    """Create a realistic mixed pass/fail/MAST .ops/ ledger across root, wave1, and wave2."""
    c_root = "10000000-0000-0000-0000-000000000001"
    c_w1_l1 = "10000000-0000-0000-0000-000000000010"
    c_w1_ok = "10000000-0000-0000-0000-000000000011"
    c_w1_fail = "10000000-0000-0000-0000-000000000012"
    c_w2_ok = "20000000-0000-0000-0000-000000000021"
    c_w2_ok2 = "20000000-0000-0000-0000-000000000022"
    c_w2_ver = "20000000-0000-0000-0000-000000000023"

    _write_json(
        ops_dir / "shifts" / "registry.json",
        {
            "conversations": [
                {
                    "conversation_id": c_root,
                    "level": "L0",
                    "role": "coordinator",
                    "slot": "l0-root",
                    "model": "fixture-neon-medium",
                    "wave": "root",
                    "launch_utc": "2027-01-01T00:00:00Z",
                },
                {
                    "conversation_id": c_w1_l1,
                    "parent_conversation_id": c_root,
                    "level": "L1",
                    "role": "coordinator",
                    "slot": "w1-l1",
                    "model": "fixture-neon-medium",
                    "wave": "wave1",
                    "launch_utc": "2027-01-01T01:00:00Z",
                },
                {
                    "conversation_id": c_w1_ok,
                    "parent_conversation_id": c_w1_l1,
                    "level": "L3",
                    "role": "builder",
                    "slot": "w1-builder-a",
                    "model": "fixture-helium-medium",
                    "wave": "wave1",
                    "launch_utc": "2027-01-01T01:01:00Z",
                },
                {
                    "conversation_id": c_w1_fail,
                    "parent_conversation_id": c_w1_l1,
                    "level": "L3",
                    "role": "builder",
                    "slot": "w1-builder-b",
                    "model": "fixture-helium-medium",
                    "wave": "wave1",
                    "launch_utc": "2027-01-01T01:02:00Z",
                },
                {
                    "conversation_id": c_w2_ok,
                    "parent_conversation_id": c_root,
                    "level": "L3",
                    "role": "builder",
                    "slot": "w2-builder-a",
                    "model": "fixture-helium-medium",
                    "wave": "wave2",
                    "launch_utc": "2027-01-01T02:00:00Z",
                },
                {
                    "conversation_id": c_w2_ok2,
                    "parent_conversation_id": c_root,
                    "level": "L3",
                    "role": "builder",
                    "slot": "w2-builder-b",
                    "model": "fixture-helium-medium",
                    "wave": "wave2",
                    "launch_utc": "2027-01-01T02:00:30Z",
                },
                {
                    "conversation_id": c_w2_ver,
                    "parent_conversation_id": c_root,
                    "level": "L3",
                    "role": "verifier",
                    "slot": "w2-verifier",
                    "model": "fixture-helium-low",
                    "wave": "wave2",
                    "launch_utc": "2027-01-01T02:01:00Z",
                },
            ],
        },
    )

    _write_json(
        ops_dir / "wave1" / "w1-builder-a" / "DONE.json",
        {
            "conversation_id": c_w1_ok,
            "parent_conversation_id": c_w1_l1,
            "status": "completed",
            "completed_utc": "2027-01-01T01:06:00Z",
            "steps": 24,
            "compactions": 0,
            "cost_usd": 0.12,
            "tokens": 12000,
            "gh_issue_updated": True,
            "ci_caught": True,
            "issue_ids": [101],
            "l3_subagents_count": 1,
            "independent_verifier_used": True,
        },
    )
    _write_json(
        ops_dir / "wave1" / "w1-builder-b" / "DONE.json",
        {
            "conversation_id": c_w1_fail,
            "parent_conversation_id": c_w1_l1,
            "status": "failed",
            "completed_utc": "2027-01-01T01:09:00Z",
            "steps": 45,
            "compactions": 3,
            "cost_usd": 0.25,
            "tokens": 25000,
            "ci_failed": True,
            "ci_caught": False,
            "gh_issue_updated": False,
            "mast_failure_buckets": {"FM-2.1": 1},
            "issue_ids": [102],
        },
    )
    _write_json(
        ops_dir / "wave1" / "w1-l1" / "SHIFT_HANDOFF.json",
        {
            "conversation_id": c_w1_l1,
            "parent_conversation_id": c_root,
            "handoff_utc": "2027-01-01T01:12:00Z",
            "trigger_level": "yellow",
            "trigger_reasons": ["steps=82 >= 80"],
            "compactions": 1,
        },
    )

    for cid, slot, issue_id, done_ts in (
        (c_w2_ok, "w2-builder-a", 201, "2027-01-01T02:04:00Z"),
        (c_w2_ok2, "w2-builder-b", 202, "2027-01-01T02:05:00Z"),
        (c_w2_ver, "w2-verifier", 203, "2027-01-01T02:05:30Z"),
    ):
        _write_json(
            ops_dir / "wave2" / slot / "DONE.json",
            {
                "conversation_id": cid,
                "parent_conversation_id": c_root,
                "status": "completed",
                "completed_utc": done_ts,
                "steps": 18,
                "compactions": 0,
                "cost_usd": 0.08,
                "tokens": 8000,
                "gh_issue_updated": True,
                "issue_ids": [issue_id],
                "independent_verifier_used": True,
            },
        )


def test_facade_and_cell_loc_ceilings() -> None:
    assert FACADE_PATH.is_file()
    assert CELLS_DIR.is_dir()

    facade_loc = len(FACADE_PATH.read_text(encoding="utf-8").splitlines())
    assert facade_loc < 450, f"facade must be < 450 LOC, got {facade_loc}"

    cell_files = sorted(CELLS_DIR.glob("*.py"))
    assert len(cell_files) >= 6, f"expected cohesive cell split, got {len(cell_files)} files"
    for cell in cell_files:
        loc = len(cell.read_text(encoding="utf-8").splitlines())
        assert loc < 700, f"{cell.name} must be < 700 LOC, got {loc}"


def test_all_cells_importable_without_circular_imports() -> None:
    cell_files = sorted(p for p in CELLS_DIR.glob("*.py") if p.name != "__init__.py")
    assert cell_files

    for cell in cell_files:
        mod_name = f"scripts.rsi_metrics_cells.{cell.stem}"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", f"import {mod_name}; assert {mod_name}.__file__"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"failed importing {mod_name}: {proc.stderr}"


def test_organ_wiring_no_orphaned_cells() -> None:
    facade_src = FACADE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(facade_src)
    wired_cells: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("scripts.rsi_metrics_cells."):
            wired_cells.add(node.module.rsplit(".", 1)[-1])

    actual_cells = {p.stem for p in CELLS_DIR.glob("*.py") if p.name != "__init__.py"}
    orphans = actual_cells - wired_cells
    assert not orphans, f"unreferenced cell modules in scripts/rsi_metrics_cells/: {sorted(orphans)}"


def test_public_api_identity_reexports() -> None:
    from scripts.rsi_metrics_cells import (
        recommendations,
        report,
        scanner,
        transcripts,
    )

    assert rsi_metrics.build_report is report.build_report
    assert rsi_metrics.scan_ops_dir is scanner.scan_ops_dir
    assert rsi_metrics.compute_efficiency_metrics is transcripts.compute_efficiency_metrics
    assert rsi_metrics.build_role_scorecards is recommendations.build_role_scorecards
    assert rsi_metrics.recommend_role_overrides is recommendations.recommend_role_overrides


def test_build_report_synthetic_ops_fixture(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir(parents=True)
    _build_synthetic_ops_fixture(ops_dir)

    report = rsi_metrics.build_report(ops_dir, min_samples=3, brain_dir=brain_dir)
    assert report["schema_version"] == "1.0"
    assert report["discovery"]["unique_conversations"] == 7
    assert report["discovery"]["done_files_scanned"] == 5
    assert report["discovery"]["handoff_files_scanned"] == 1

    overall = report["overall"]
    assert overall["conversations_total"] == 7
    assert overall["completed_done_count"] == 4
    assert overall["sum_wave_wall_clock_seconds"] is not None
    assert overall["sum_wave_wall_clock_seconds"] > 0

    mast = report["mast_failure_buckets"]
    assert mast.get("FM-2.1", 0) >= 1
    assert mast.get("FM-1.3", 0) >= 1
    assert mast.get("FM-3.2", 0) >= 1

    assert "wave1" in report["waves"] and "wave2" in report["waves"]
    assert len(report["waves"]) == 2
    assert len(report["wave_deltas"]) == 1
    assert report["wave_deltas"][0]["from_wave"] == "wave1"
    assert report["wave_deltas"][0]["to_wave"] == "wave2"

    scorecards = report["role_scorecards"]
    assert "builder" in scorecards
    assert scorecards["builder"]["sample_size"] == 4
    assert scorecards["builder"]["cost_usd"]["total"] is not None
    assert scorecards["builder"]["cost_usd"]["total"] > 0
    assert scorecards["builder"]["success_rate"] == 0.75

    # Deterministic re-run check (excluding generated_utc).
    report2 = rsi_metrics.build_report(ops_dir, min_samples=3, brain_dir=brain_dir)
    report.pop("generated_utc")
    report2.pop("generated_utc")
    assert report == report2


def test_cli_help_json_markdown_and_summary_parity(tmp_path: Path) -> None:
    help_proc = subprocess.run(
        [sys.executable, "-B", str(FACADE_PATH), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    for flag in ("--ops-dir", "--json", "--markdown", "--format", "--summary", "--min-samples", "--out"):
        assert flag in help_proc.stdout

    ops_dir = tmp_path / ".ops"
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir(parents=True)
    _build_synthetic_ops_fixture(ops_dir)

    json_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(FACADE_PATH),
            "--ops-dir",
            str(ops_dir),
            "--brain-dir",
            str(brain_dir),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert json_proc.returncode == 0, json_proc.stderr
    parsed = json.loads(json_proc.stdout)
    assert parsed["discovery"]["unique_conversations"] == 7
    assert "wave1" in parsed["waves"] and "wave2" in parsed["waves"]
    assert len(parsed["waves"]) == 2
    assert parsed["mast_failure_buckets"].get("FM-2.1", 0) >= 1

    sum_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(FACADE_PATH),
            "--ops-dir",
            str(ops_dir),
            "--brain-dir",
            str(brain_dir),
            "--summary",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert sum_proc.returncode == 0, sum_proc.stderr
    assert "unique_conversations" in sum_proc.stdout


def test_zero_machine_local_paths_in_decomposed_modules() -> None:
    targets = [FACADE_PATH, *sorted(CELLS_DIR.glob("*.py"))]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert not _LOCAL_PATH_RE.search(text), f"machine-local path found in {path.name}"
