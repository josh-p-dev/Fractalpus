"""Behavioral tests for the live release-over-release compounding scorecard (#4727)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from fractalpus.telemetry import (
    collect_compounding_scorecard,
    format_compounding_scorecard,
)

UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
HEX_CID_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b")


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(rec) for rec in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_aggregation_and_before_after_deltas(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_dir = repo / ".git"
    tags_dir = git_dir / "refs" / "tags"
    tags_dir.mkdir(parents=True)
    (tags_dir / "v1.0.0").write_text("0" * 40 + "\n", encoding="utf-8")
    (tags_dir / "v1.2.0").write_text("1" * 40 + "\n", encoding="utf-8")

    # Worktrees: one active, one stale.
    active_wt = tmp_path / "active-wt"
    active_wt.mkdir()
    wt_active_meta = git_dir / "worktrees" / "active-wt"
    wt_active_meta.mkdir(parents=True)
    (wt_active_meta / "gitdir").write_text(str(active_wt / ".git"), encoding="utf-8")
    (active_wt / ".git").write_text(f"gitdir: {wt_active_meta}\n", encoding="utf-8")

    wt_stale_meta = git_dir / "worktrees" / "stale-wt"
    wt_stale_meta.mkdir(parents=True)
    (wt_stale_meta / "gitdir").write_text(str(tmp_path / "deleted-wt" / ".git"), encoding="utf-8")

    ops = repo / ".ops"
    _write_jsonl(
        ops / "autopilot" / "ticks.jsonl",
        [
            {"tick_latency_ms": 200.0},
            {"tick_latency_ms": 120.0},
        ],
    )
    _write_jsonl(
        ops / "telemetry" / "hygiene.jsonl",
        [
            {"stale_worktrees": 4},
        ],
    )
    _write_jsonl(
        ops / "smartscripts" / "ledger.jsonl",
        [
            {"hits": 3, "total": 10},
            {"hits": 8, "total": 10},
        ],
    )
    _write_jsonl(
        ops / "cost" / "cascade.jsonl",
        [
            {"roi_pct": 20.0, "savings_usd": 1.25, "s0_blood": 1, "s1_jev": 2},
            {"roi_pct": 65.0, "savings_usd": 4.50, "s2_embedded": 3, "s2_swarm": 1},
        ],
    )
    _write_jsonl(
        ops / "organ_activations" / "activations.jsonl",
        [
            {"activated_count": 2},
            {"activated_count": 5},
        ],
    )
    _write_jsonl(
        ops / "desktop_proofs" / "proofs.jsonl",
        [
            {"pass_rate_pct": 50.0},
            {"pass_rate_pct": 100.0},
        ],
    )

    report = collect_compounding_scorecard(repo_root=repo)
    assert report["releases"] == {"count": 2, "latest": "v1.2.0", "previous": "v1.0.0"}

    metrics = report["metrics"]
    assert metrics["autopilot_tick_latency"]["before"] == 200.0
    assert metrics["autopilot_tick_latency"]["after"] == 120.0
    assert metrics["autopilot_tick_latency"]["delta"] == -80.0

    assert metrics["smartscript_hit_rate"]["before"] == 30.0
    assert metrics["smartscript_hit_rate"]["after"] == 80.0
    assert metrics["smartscript_hit_rate"]["delta"] == 50.0

    assert metrics["four_system_cost_roi"]["before"] == 20.0
    assert metrics["four_system_cost_roi"]["after"] == 65.0
    assert metrics["four_system_cost_roi"]["delta"] == 45.0
    assert metrics["four_system_cost_roi"]["savings_usd"] == 4.5
    assert metrics["four_system_cost_roi"]["breakdown"] == {
        "s0_blood": 1,
        "s1_jev": 2,
        "s2_embedded": 3,
        "s2_swarm": 1,
    }

    assert metrics["worktree_hygiene"]["active"] == 1
    assert metrics["worktree_hygiene"]["stale"] == 1
    assert metrics["worktree_hygiene"]["before"] == 4
    assert metrics["worktree_hygiene"]["delta"] == -3.0

    assert metrics["organ_activations"]["before"] == 2
    assert metrics["organ_activations"]["after"] == 5
    assert metrics["organ_activations"]["delta"] == 3.0

    assert metrics["live_desktop_proof_pass_rate"]["before"] == 50.0
    assert metrics["live_desktop_proof_pass_rate"]["after"] == 100.0
    assert metrics["live_desktop_proof_pass_rate"]["delta"] == 50.0

    assert report["evidence_summary"]["counts"] == {
        "live_verified": 6,
        "unit_verified": 0,
        "unmeasured": 0,
    }


def test_honest_evidence_levels_empty_and_mixed(tmp_path: Path) -> None:
    empty_repo = tmp_path / "empty"
    empty_repo.mkdir()

    empty_report = collect_compounding_scorecard(repo_root=empty_repo)
    assert empty_report["evidence_summary"]["counts"] == {
        "live_verified": 0,
        "unit_verified": 0,
        "unmeasured": 6,
    }
    for metric in empty_report["metrics"].values():
        assert metric["evidence_level"] == "unmeasured"
        assert metric["current"] is None
        assert metric["delta"] is None

    mixed_repo = tmp_path / "mixed"
    ops = mixed_repo / ".ops"
    _write_json(ops / "cost" / "breakdown.json", {"s0_blood": 2, "s1_jev": 1})
    _write_json(ops / "organ_activations" / "marker.json", {"note": "present"})
    _write_json(ops / "smartscripts" / "ledger.json", {"hits": 4, "total": 5})

    mixed_report = collect_compounding_scorecard(repo_root=mixed_repo)
    metrics = mixed_report["metrics"]
    assert metrics["smartscript_hit_rate"]["evidence_level"] == "live_verified"
    assert metrics["four_system_cost_roi"]["evidence_level"] == "unit_verified"
    assert metrics["organ_activations"]["evidence_level"] == "unit_verified"
    assert metrics["autopilot_tick_latency"]["evidence_level"] == "unmeasured"
    assert metrics["worktree_hygiene"]["evidence_level"] == "unmeasured"
    assert metrics["live_desktop_proof_pass_rate"]["evidence_level"] == "unmeasured"
    assert mixed_report["evidence_summary"]["counts"] == {
        "live_verified": 1,
        "unit_verified": 2,
        "unmeasured": 3,
    }


def test_plain_english_output_has_no_uuid_or_cid_soup() -> None:
    report = {
        "releases": {
            "count": 2,
            "latest": "v2.0.0 123e4567-e89b-12d3-a456-426614174000",
            "previous": "v1.9.0 " + "a" * 32,
        },
        "elapsed_ms": 12.3,
        "metrics": {
            "autopilot_tick_latency": {
                "evidence_level": "live_verified",
                "current": 120.0,
                "before": 200.0,
                "after": 120.0,
                "delta": -80.0,
                "unit": "ms",
            },
            "smartscript_hit_rate": {
                "evidence_level": "live_verified",
                "current": 80.0,
                "before": 30.0,
                "after": 80.0,
                "delta": 50.0,
                "unit": "%",
            },
            "four_system_cost_roi": {
                "evidence_level": "unmeasured",
                "current": None,
                "before": None,
                "after": None,
                "delta": None,
                "unit": "%",
            },
            "worktree_hygiene": {
                "evidence_level": "live_verified",
                "current": 1,
                "active": 2,
                "stale": 1,
                "before": 4,
                "after": 1,
                "delta": -3.0,
                "unit": "stale",
            },
            "organ_activations": {
                "evidence_level": "unit_verified",
                "current": 3,
                "before": None,
                "after": 3,
                "delta": None,
                "unit": "organs",
            },
            "live_desktop_proof_pass_rate": {
                "evidence_level": "unmeasured",
                "current": None,
                "before": None,
                "after": None,
                "delta": None,
                "unit": "%",
            },
        },
        "evidence_summary": {
            "counts": {"live_verified": 3, "unit_verified": 1, "unmeasured": 2},
        },
    }

    text = format_compounding_scorecard(report)
    assert UUID_RE.search(text) is None
    assert HEX_CID_RE.search(text) is None
    assert "before 200.0 -> after 120.0 (delta -80.0 ms)" in text
    assert "before 30.0 -> after 80.0 (delta +50.0 %)" in text
    assert "unmeasured (no receipts yet)" in text
    assert "[live_verified]" in text
    assert "[unit_verified]" in text
    assert "[unmeasured]" in text


def test_cli_discovery_and_live_repo_execution() -> None:
    repo_root = Path(r"D:\Fractalpus")
    if not repo_root.is_dir():
        repo_root = Path(__file__).resolve().parents[1]

    wt_root = Path(__file__).resolve().parents[1]
    json_proc = subprocess.run(
        [sys.executable, "-m", "scripts.fractalpus_cli", "scorecard", "--repo", str(repo_root), "--json"],
        cwd=str(wt_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert json_proc.returncode == 0, json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert "releases" in payload
    assert "metrics" in payload
    assert "evidence_summary" in payload
    assert payload["elapsed_ms"] < 500.0

    text_proc = subprocess.run(
        [sys.executable, "-m", "scripts.fractalpus_cli", "scorecard", "--repo", str(repo_root)],
        cwd=str(wt_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert text_proc.returncode == 0, text_proc.stderr
    assert "Release-Over-Release Compounding Scorecard" in text_proc.stdout
    assert UUID_RE.search(text_proc.stdout) is None
    assert HEX_CID_RE.search(text_proc.stdout) is None
