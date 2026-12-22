"""Regression tests for Astra Pass-1 audit fixes on closed_loop_org_benchmark (#1347)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import closed_loop_org_benchmark as bench


def _valid_scar(scar_id: str = "0123456789abcdef", paths: list[str] | str | None = None) -> dict:
    return {
        "id": scar_id,
        "source_pr": "#1347",
        "verdict": "FAIL",
        "severity": "P1",
        "title": "Sample scar",
        "counterexample": "Sample counterexample",
        "expected_behavior": "Fail closed.",
        "category": "org_bus_rotation",
        "affected_paths": ["scripts/closed_loop_org_benchmark.py"] if paths is None else paths,
        "status": "open",
    }


def test_load_astra_scar_eval_pack_rejects_duplicate_ids(tmp_path: Path) -> None:
    pack = tmp_path / "pack.json"
    dup_id = "abcdef0123456789"
    pack.write_text(json.dumps([_valid_scar(dup_id), _valid_scar(dup_id)]), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate scar id"):
        bench.load_astra_scar_eval_pack(pack)


def test_load_astra_scar_eval_pack_rejects_string_affected_paths(tmp_path: Path) -> None:
    pack = tmp_path / "pack.json"
    pack.write_text(json.dumps([_valid_scar(paths="scripts/closed_loop_org_benchmark.py")]), encoding="utf-8")
    with pytest.raises(ValueError, match="must be a list"):
        bench.load_astra_scar_eval_pack(pack)


@pytest.mark.parametrize("bad_path", ["../outside.py", "/etc/passwd", "C:\\Windows\\system32\\cmd.exe"])
def test_load_astra_scar_eval_pack_rejects_unsafe_paths(tmp_path: Path, bad_path: str) -> None:
    pack = tmp_path / "pack.json"
    pack.write_text(json.dumps([_valid_scar(paths=[bad_path])]), encoding="utf-8")
    with pytest.raises(ValueError, match="non-repo-relative path|unsafe or non-relative path"):
        bench.load_astra_scar_eval_pack(pack)


def test_run_single_fails_on_explicit_missing_scar_pack(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    with pytest.raises(FileNotFoundError):
        bench._run_single(
            bench.REPO_ROOT,
            waves=1,
            budget_cap_usd=10.0,
            model_label="gemini-helium-low",
            scar_pack_path=missing,
        )


def test_render_markdown_uses_dynamic_scar_count() -> None:
    payload = {
        "mode": "head_to_head_comparison",
        "timestamp_utc": "2026-12-22T00:00:00Z",
        "model_label": "gemini-helium-low",
        "waves": 1,
        "budget_cap_usd": 10.0,
        "honesty_note": "unit_verified",
        "base": {
            "git_ref": "v2.11.0 (abc)",
            "overall_status": "PASSED",
            "verified_objectives": 6,
            "total_objectives": 6,
            "wall_clock_ms": 10.0,
            "cost_usd": 0.1,
            "quality_per_dollar_final": 1.0,
            "monotonic_compounding": True,
            "human_interventions": 0,
            "fault_injection_recovery": "5/5",
            "scar_replay": {"score": "1/4", "checks": []},
            "astra_scar_pack": {"score": "2/5", "total_scars": 5},
            "honesty_label": "unit_verified",
        },
        "head": {
            "git_ref": "HEAD (def)",
            "overall_status": "PASSED",
            "verified_objectives": 6,
            "total_objectives": 6,
            "wall_clock_ms": 10.0,
            "cost_usd": 0.1,
            "quality_per_dollar_final": 1.0,
            "monotonic_compounding": True,
            "human_interventions": 0,
            "fault_injection_recovery": "5/5",
            "scar_replay": {"score": "4/4", "checks": []},
            "astra_scar_pack": {"score": "4/5", "total_scars": 5, "open_count": 5, "by_severity": {"P1": 5}},
            "honesty_label": "unit_verified",
        },
        "deltas": {
            "verified_objectives": 0,
            "wall_clock_ms": 0.0,
            "cost_usd": 0.0,
            "quality_per_dollar_final": 0.0,
            "fault_injection_passed": 0,
            "scar_replay_passed": 3,
            "astra_scar_paths_present": 2,
        },
        "regressions": [],
    }
    md = bench.render_markdown(payload)
    assert "Astra Scar Eval Pack (5 Scars)" in md
    assert "Astra Scar Eval Pack (33 Scars)" not in md
