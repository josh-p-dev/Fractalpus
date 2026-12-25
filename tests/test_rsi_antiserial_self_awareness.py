"""Anti-serial RSI self-awareness tests for rsi_propose.py and org_vitals.py.

Covers:
1. Pathological serial L1 wave fixtures (serial coordinator churn, hollow 1->1->1
   chain, sequential launch stagger, L3 solo builder) plus healthy parallel and
   sniper escape-hatch fixtures.
2. Exact rsi_propose.py contracts: MAST-TOPO-SERIAL throughput-first ranking,
   wall_sec_wasted weighting, compile_wave_guards provenance, backward-compatible
   compile_code_guards & get_compiled_guards_vitals, <50ms deterministic wave
   guards, quarantine/expiry skipping, harvest_friction_runs, build_wave_plan,
   render_markdown_brief, and CLI --run-wave-guards --wave-file.
3. Exact org_vitals.py L2-A integration contract: check_topology_parallelism,
   report["checks"]["topology_parallelism"], alarm codes, banner formatting,
   HUMAN_INTERVENTION_LEDGER entry, and cold Day-1 empty external repo hygiene.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_vitals  # noqa: E402
import rsi_propose  # noqa: E402

RSI_PROPOSE_SCRIPT = SCRIPTS_DIR / "rsi_propose.py"
FIXED_NOW_UTC = "2026-06-01T00:00:00Z"


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _make_isolated_env(home_dir: Path, *, strip_jev_key: bool = True) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    if strip_jev_key:
        env.pop("JEV_API_KEY", None)
    return env


def _healthy_parallel_wave() -> dict[str, Any]:
    """Healthy fan-out wave: L1 -> 2 L2s -> 2 L3s each, tight launch spread."""
    records = [
        {
            "slot": "l1_domain_lead",
            "role": "l1",
            "level": "L1",
            "conversation_id": "cid-l1-ok",
            "child_count": 2,
            "steps": 14,
            "launch_utc": "2026-06-01T10:00:00Z",
            "status": "completed",
        },
        {
            "slot": "l2_feature_a",
            "role": "l2",
            "level": "L2",
            "conversation_id": "cid-l2-a",
            "parent_cid": "cid-l1-ok",
            "child_count": 2,
            "steps": 12,
            "launch_utc": "2026-06-01T10:00:10Z",
            "status": "completed",
        },
        {
            "slot": "l2_feature_b",
            "role": "l2",
            "level": "L2",
            "conversation_id": "cid-l2-b",
            "parent_cid": "cid-l1-ok",
            "child_count": 2,
            "steps": 10,
            "launch_utc": "2026-06-01T10:00:12Z",
            "status": "completed",
        },
        {
            "slot": "l3_worker_a1",
            "role": "l3",
            "level": "L3",
            "conversation_id": "cid-l3-a1",
            "parent_cid": "cid-l2-a",
            "l3_subagents_count": 2,
            "touched_files": ["a.py", "b.py", "c.py"],
            "steps": 18,
            "launch_utc": "2026-06-01T10:00:20Z",
            "status": "completed",
        },
        {
            "slot": "l3_worker_a2",
            "role": "l3",
            "level": "L3",
            "conversation_id": "cid-l3-a2",
            "parent_cid": "cid-l2-a",
            "l3_subagents_count": 2,
            "touched_files": ["d.py", "e.py", "f.py"],
            "steps": 16,
            "launch_utc": "2026-06-01T10:00:22Z",
            "status": "completed",
        },
        {
            "slot": "l3_worker_b1",
            "role": "l3",
            "level": "L3",
            "conversation_id": "cid-l3-b1",
            "parent_cid": "cid-l2-b",
            "l3_subagents_count": 1,
            "touched_files": ["g.py", "h.py"],
            "steps": 15,
            "launch_utc": "2026-06-01T10:00:25Z",
            "status": "completed",
        },
        {
            "slot": "l3_worker_b2",
            "role": "l3",
            "level": "L3",
            "conversation_id": "cid-l3-b2",
            "parent_cid": "cid-l2-b",
            "l3_subagents_count": 2,
            "touched_files": ["i.py", "j.py", "k.py"],
            "steps": 14,
            "launch_utc": "2026-06-01T10:00:28Z",
            "status": "completed",
        },
    ]
    return {
        "wave_id": "w_healthy_parallel",
        "records": records,
        "effective_concurrency": 3.2,
    }


def _sniper_escape_hatch_wave() -> dict[str, Any]:
    """Sniper escape hatch: single scoped lane, < 4 files, passes cleanly."""
    return {
        "wave_id": "w_sniper_clean",
        "is_sniper": True,
        "records": [
            {
                "slot": "sniper_hotfix",
                "role": "sniper",
                "level": "L3",
                "is_sniper": True,
                "conversation_id": "cid-sniper-1",
                "child_count": 0,
                "l3_subagents_count": 0,
                "touched_files": ["scripts/foo.py", "tests/test_foo.py"],
                "steps": 42,
                "launch_utc": "2026-06-01T10:00:00Z",
                "status": "completed",
            }
        ],
    }


def _pathological_serial_wave() -> dict[str, Any]:
    """Pathological wave combining all 4 MAST-TOPO-SERIAL pathologies."""
    return {
        "wave_id": "w_pathological_serial",
        "effective_concurrency": 1.05,
        "records": [
            {
                "slot": "l1_cos",
                "role": "chief_of_staff",
                "level": "L1",
                "conversation_id": "cid-l1-bad",
                "child_count": 1,
                "l2_count": 1,
                "steps": 55,
                "launch_utc": "2026-06-01T10:00:00Z",
                "status": "completed",
            },
            {
                "slot": "l2_solo",
                "role": "l2",
                "level": "L2",
                "conversation_id": "cid-l2-solo",
                "parent_cid": "cid-l1-bad",
                "child_count": 1,
                "l3_count": 1,
                "steps": 34,
                "launch_utc": "2026-06-01T10:04:00Z",
                "status": "completed",
            },
            {
                "slot": "l3_solo_builder",
                "role": "l3",
                "level": "L3",
                "conversation_id": "cid-l3-solo",
                "parent_cid": "cid-l2-solo",
                "l3_subagents_count": 0,
                "touched_files": ["a.py", "b.py", "c.py", "d.py"],
                "steps": 40,
                "launch_utc": "2026-06-01T10:08:00Z",
                "status": "completed",
            },
        ],
    }


def _antiserial_events(ops_dir: Path) -> list[dict[str, Any]]:
    mined = rsi_propose.mine_ops_dir(ops_dir)
    return [ev for ev in mined.get("events", []) if ev.get("mast_code") == "MAST-TOPO-SERIAL"]


# ---------------------------------------------------------------------------
# 1. Pathological Serial L1 Wave Harvesting (MAST-TOPO-SERIAL)
# ---------------------------------------------------------------------------


def test_harvest_serial_coordinator_churn_l1_cos(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "shifts" / "l1_cos" / "pcp_card.json",
        {
            "slot": "L1-CoS",
            "role": "chief_of_staff",
            "level": "L1",
            "conversation_id": "cid-l1-cos",
            "steps": 55,
            "l2_count": 0,
            "child_count": 0,
            "status": "completed",
        },
    )
    events = _antiserial_events(tmp_path)
    churn = [e for e in events if str(e.get("signature", "")).startswith("serial_coordinator_churn")]
    assert len(churn) >= 1
    ev = churn[0]
    assert ev["mast_code"] == "MAST-TOPO-SERIAL"
    assert ev["category"] == "ANTI_SERIAL_BOTTLENECK"
    assert ev["severity"] == "P0"
    assert float(ev["wall_sec_wasted"]) > 0.0


def test_harvest_serial_coordinator_churn_ignores_legacy_without_child_info(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "shifts" / "legacy_l1" / "pcp_card.json",
        {
            "slot": "legacy_lane",
            "level": "L1",
            "steps": 35,
            "conversation_id": "cid-legacy",
            "status": "completed",
        },
    )
    events = _antiserial_events(tmp_path)
    churn = [e for e in events if str(e.get("signature", "")).startswith("serial_coordinator_churn")]
    assert churn == []


def test_harvest_hollow_single_child_chain_parent_cid_graph(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "shifts" / "l1" / "pcp_card.json",
        {
            "slot": "l1_lead",
            "level": "L1",
            "conversation_id": "cid-l1-h",
            "status": "completed",
        },
    )
    _write_json(
        tmp_path / "shifts" / "l2" / "pcp_card.json",
        {
            "slot": "l2_only",
            "level": "L2",
            "conversation_id": "cid-l2-h",
            "parent_cid": "cid-l1-h",
            "status": "completed",
        },
    )
    _write_json(
        tmp_path / "shifts" / "l3" / "pcp_card.json",
        {
            "slot": "l3_only",
            "level": "L3",
            "conversation_id": "cid-l3-h",
            "parent_cid": "cid-l2-h",
            "status": "completed",
        },
    )
    events = _antiserial_events(tmp_path)
    hollow = [e for e in events if e.get("signature") == "hollow_single_child_chain"]
    assert len(hollow) >= 1
    assert hollow[0]["mast_code"] == "MAST-TOPO-SERIAL"
    assert float(hollow[0]["wall_sec_wasted"]) >= 180.0


def test_harvest_hollow_single_child_chain_nested_and_explicit_flag(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "manifests" / "manifest_nested.json",
        {
            "slot": "l1_nested",
            "level": "L1",
            "chain_shape": "1->1->1",
            "children": [
                {
                    "slot": "l2_nested",
                    "level": "L2",
                    "children": [
                        {
                            "slot": "l3_nested",
                            "level": "L3",
                        }
                    ],
                }
            ],
        },
    )
    events = _antiserial_events(tmp_path)
    hollow = [e for e in events if e.get("signature") == "hollow_single_child_chain"]
    assert len(hollow) >= 1
    assert hollow[0]["mast_code"] == "MAST-TOPO-SERIAL"


def test_harvest_sequential_launch_stagger_timestamps(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "manifests" / "manifest_stagger.json",
        {
            "wave_id": "w_stagger",
            "conversations": [
                {
                    "slot": "lane_a",
                    "level": "L2",
                    "conversation_id": "cid-stagger-a",
                    "launch_utc": "2026-06-01T10:00:00Z",
                    "status": "completed",
                },
                {
                    "slot": "lane_b",
                    "level": "L2",
                    "conversation_id": "cid-stagger-b",
                    "launch_utc": "2026-06-01T10:04:00Z",
                    "status": "completed",
                },
            ],
        },
    )
    events = _antiserial_events(tmp_path)
    stagger = [e for e in events if e.get("signature") == "sequential_launch_stagger"]
    assert len(stagger) >= 1
    assert stagger[0]["mast_code"] == "MAST-TOPO-SERIAL"
    assert float(stagger[0]["wall_sec_wasted"]) == pytest.approx(240.0)


def test_harvest_l3_zero_subagent_fanout(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "shifts" / "l3_solo" / "DONE.json",
        {
            "slot": "l3_solo",
            "level": "L3",
            "status": "completed",
            "conversation_id": "cid-l3-solo",
            "deliverable_path": "out.md",
            "completed_utc": "2026-06-01T10:15:00Z",
            "l3_subagents_count": 0,
            "touched_files": ["a.py", "b.py", "c.py", "d.py"],
        },
    )
    events = _antiserial_events(tmp_path)
    solo = [e for e in events if e.get("signature") == "l3_zero_subagent_fanout"]
    assert len(solo) >= 1
    assert solo[0]["mast_code"] == "MAST-TOPO-SERIAL"
    assert float(solo[0]["wall_sec_wasted"]) == pytest.approx(180.0)


def test_harvest_healthy_parallel_wave_zero_antiserial_fp(tmp_path: Path) -> None:
    wave = _healthy_parallel_wave()
    for rec in wave["records"]:
        _write_json(tmp_path / "shifts" / rec["slot"] / "pcp_card.json", rec)
    assert _antiserial_events(tmp_path) == []


def test_harvest_sniper_escape_hatch_no_false_positive(tmp_path: Path) -> None:
    wave = _sniper_escape_hatch_wave()
    for rec in wave["records"]:
        _write_json(tmp_path / "shifts" / rec["slot"] / "pcp_card.json", rec)
    assert _antiserial_events(tmp_path) == []


# ---------------------------------------------------------------------------
# 2. Throughput-First Priority Ranking & Reports
# ---------------------------------------------------------------------------


def _build_paperwork_vs_antiserial_events() -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for i in range(20):
        events.append(
            {
                "category": "INVALID_DONE",
                "signature": "done:gh_issue_not_updated",
                "mast_code": "FM-3.2",
                "severity": "P0",
                "source": f"shift_{i}/DONE.json",
                "detail": "gh_issue_not_updated",
            }
        )
        events.append(
            {
                "category": "MISSING_METADATA",
                "signature": "missing_meta",
                "mast_code": "FM-2.4",
                "severity": "P1",
                "source": f"shift_{i}/pcp_card.json",
                "detail": "missing model metadata",
            }
        )
    events.append(
        {
            "category": "ANTI_SERIAL_BOTTLENECK",
            "signature": "serial_coordinator_churn:L1",
            "mast_code": "MAST-TOPO-SERIAL",
            "severity": "P0",
            "source": "shift_cos/pcp_card.json",
            "detail": "L1-CoS 55 serial steps with 0 children",
            "wall_sec_wasted": 250.0,
        }
    )
    return events


def test_classify_findings_ranks_antiserial_ahead_of_20x_paperwork() -> None:
    events = _build_paperwork_vs_antiserial_events()
    classified = rsi_propose.classify_findings({"events": events}, min_frequency=1)
    findings = classified["findings"]
    assert len(findings) >= 3
    assert findings[0]["mast_code"] == "MAST-TOPO-SERIAL"
    assert findings[0]["signature"] == "serial_coordinator_churn:L1"
    assert float(findings[0]["wall_sec_wasted"]) == pytest.approx(250.0)


def test_harvest_friction_runs_ranks_antiserial_first_and_emits_fields(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_wave"
    for i in range(20):
        _write_json(
            ops_dir / "shifts" / f"paper_{i}" / "DONE.json",
            {
                "slot": f"paper_{i}",
                "status": "completed",
                "conversation_id": f"cid-p-{i}",
                "deliverable_path": "x.md",
                "completed_utc": "2026-06-01T10:00:00Z",
                "gh_issue_updated": False,
            },
        )
    _write_json(
        ops_dir / "shifts" / "l1_cos" / "pcp_card.json",
        {
            "slot": "L1-CoS",
            "role": "chief_of_staff",
            "level": "L1",
            "conversation_id": "cid-cos-bad",
            "steps": 55,
            "child_count": 0,
            "status": "completed",
        },
    )
    harvest = rsi_propose.harvest_friction_runs([ops_dir], repo_root=REPO_ROOT)
    assert harvest["recurring_signatures"][0]["mast_code"] == "MAST-TOPO-SERIAL"
    assert len(harvest["compiled_wave_guards"]) == len(harvest["wave_guard_ids"])
    assert set(harvest["wave_guard_ids"]) == {
        "guard_no_coordinator_serial_churn",
        "guard_min_fanout_or_sniper",
        "guard_l3_atomic_fanout",
    }
    assert float(harvest["total_wall_sec_wasted"]) > 0.0
    assert int(harvest["anti_serial_events_count"]) >= 1


def test_wall_sec_wasted_orders_larger_antiserial_ahead_of_smaller() -> None:
    events = [
        {
            "category": "ANTI_SERIAL_BOTTLENECK",
            "signature": "l3_zero_subagent_fanout",
            "mast_code": "MAST-TOPO-SERIAL",
            "severity": "P0",
            "source": "s1",
            "detail": "small 1",
            "wall_sec_wasted": 60.0,
        },
        {
            "category": "ANTI_SERIAL_BOTTLENECK",
            "signature": "l3_zero_subagent_fanout",
            "mast_code": "MAST-TOPO-SERIAL",
            "severity": "P0",
            "source": "s2",
            "detail": "small 2",
            "wall_sec_wasted": 60.0,
        },
        {
            "category": "ANTI_SERIAL_BOTTLENECK",
            "signature": "serial_coordinator_churn:L1",
            "mast_code": "MAST-TOPO-SERIAL",
            "severity": "P0",
            "source": "s3",
            "detail": "large churn",
            "wall_sec_wasted": 600.0,
        },
    ]
    classified = rsi_propose.classify_findings({"events": events}, min_frequency=1)
    findings = classified["findings"]
    assert findings[0]["signature"] == "serial_coordinator_churn:L1"
    assert float(findings[0]["wall_sec_wasted"]) == pytest.approx(600.0)
    assert findings[1]["signature"] == "l3_zero_subagent_fanout"
    assert float(findings[1]["wall_sec_wasted"]) == pytest.approx(120.0)


def test_build_wave_plan_prioritizes_antiserial_with_wall_sec_wasted() -> None:
    events = _build_paperwork_vs_antiserial_events()
    findings = rsi_propose.classify_findings({"events": events}, min_frequency=1)["findings"]
    plan = rsi_propose.build_wave_plan(findings, source_ops_dir="synthetic", repo="owner/repo")
    epics = plan.get("epics") or []
    assert len(epics) >= 1
    first_epic = epics[0]
    assert first_epic.get("mast_code") == "MAST-TOPO-SERIAL" or "MAST-TOPO-SERIAL" in json.dumps(first_epic)
    assert "wall_sec_wasted" in json.dumps(first_epic)
    assert float(first_epic.get("wall_sec_wasted", 0.0)) == pytest.approx(250.0)


def test_render_markdown_brief_shows_mast_topo_serial_and_wall_sec_wasted() -> None:
    events = _build_paperwork_vs_antiserial_events()
    findings = rsi_propose.classify_findings({"events": events}, min_frequency=1)["findings"]
    plan = rsi_propose.build_wave_plan(findings, source_ops_dir="synthetic", repo="owner/repo")
    report = {"findings": findings, "plan": plan, "summary": {}, "artifact_stats": {}, "mast_breakdown": {}}
    md = rsi_propose.render_markdown_brief(report)
    assert "MAST-TOPO-SERIAL" in md
    assert "wall_sec_wasted" in md
    assert "250" in md


# ---------------------------------------------------------------------------
# 3. Compiled Anti-Serial Wave Guards (<50ms)
# ---------------------------------------------------------------------------


def test_compile_wave_guards_emits_all_three_with_provenance() -> None:
    guards = rsi_propose.compile_wave_guards(
        repo_root=REPO_ROOT,
        repo_scope="Fractalpus",
        now_utc=FIXED_NOW_UTC,
    )
    assert len(guards) >= 1
    ids = {g["guard_id"] for g in guards}
    assert ids == {
        "guard_no_coordinator_serial_churn",
        "guard_min_fanout_or_sniper",
        "guard_l3_atomic_fanout",
    }
    for guard in guards:
        assert guard["mast_code"] == "MAST-TOPO-SERIAL"
        assert guard["target_ast_hash"]
        assert guard["expires_utc"]
        assert guard["e_value"] == 1.0
        assert guard["quarantined"] is False
        assert guard["status"] == "active"


def test_compile_code_guards_backward_compat_and_include_wave_guards() -> None:
    default_guards = rsi_propose.compile_code_guards([], repo_root=REPO_ROOT, now_utc=FIXED_NOW_UTC)
    assert len(default_guards) == 1
    assert default_guards[0]["guard_id"] == "guard_impacted_test_coverage"

    combined = rsi_propose.compile_code_guards(
        [],
        repo_root=REPO_ROOT,
        now_utc=FIXED_NOW_UTC,
        include_wave_guards=True,
    )
    assert len(combined) >= len(default_guards)
    combined_ids = {g["guard_id"] for g in combined}
    assert combined_ids == {
        "guard_impacted_test_coverage",
        "guard_no_coordinator_serial_churn",
        "guard_min_fanout_or_sniper",
        "guard_l3_atomic_fanout",
    }


def test_get_compiled_guards_vitals_preserves_builtin_and_adds_wave_guards(tmp_path: Path) -> None:
    vitals = rsi_propose.get_compiled_guards_vitals(tmp_path, now_utc=FIXED_NOW_UTC)
    assert vitals["built_in_guards"] == ["guard_impacted_test_coverage"]
    assert vitals["wave_guards_count"] == 3
    assert set(vitals["built_in_wave_guards"]) == {
        "guard_no_coordinator_serial_churn",
        "guard_min_fanout_or_sniper",
        "guard_l3_atomic_fanout",
    }


def test_guard_no_coordinator_serial_churn_detects_and_passes() -> None:
    bad = rsi_propose.guard_no_coordinator_serial_churn(_pathological_serial_wave()["records"])
    assert bad["guard_id"] == "guard_no_coordinator_serial_churn"
    assert bad["mast_code"] == "MAST-TOPO-SERIAL"
    assert bad["passed"] is False
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert bad["elapsed_ms"] < 50.0
    assert len(bad["violations"]) >= 1

    good = rsi_propose.guard_no_coordinator_serial_churn(_healthy_parallel_wave()["records"])
    assert good["passed"] is True
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert good["elapsed_ms"] < 50.0

    sniper = rsi_propose.guard_no_coordinator_serial_churn(_sniper_escape_hatch_wave()["records"])
    assert sniper["passed"] is True
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert sniper["elapsed_ms"] < 50.0


def test_guard_min_fanout_or_sniper_detects_stagger_and_hollow_chain() -> None:
    bad = rsi_propose.guard_min_fanout_or_sniper(_pathological_serial_wave())
    assert bad["guard_id"] == "guard_min_fanout_or_sniper"
    assert bad["mast_code"] == "MAST-TOPO-SERIAL"
    assert bad["passed"] is False
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert bad["elapsed_ms"] < 50.0
    assert len(bad["violations"]) >= 1

    good = rsi_propose.guard_min_fanout_or_sniper(_healthy_parallel_wave())
    assert good["passed"] is True
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert good["elapsed_ms"] < 50.0

    sniper = rsi_propose.guard_min_fanout_or_sniper(_sniper_escape_hatch_wave())
    assert sniper["passed"] is True
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert sniper["elapsed_ms"] < 50.0


def test_guard_l3_atomic_fanout_detects_solo_l3_and_passes() -> None:
    bad = rsi_propose.guard_l3_atomic_fanout(_pathological_serial_wave()["records"])
    assert bad["guard_id"] == "guard_l3_atomic_fanout"
    assert bad["mast_code"] == "MAST-TOPO-SERIAL"
    assert bad["passed"] is False
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert bad["elapsed_ms"] < 50.0
    assert len(bad["violations"]) >= 1

    good = rsi_propose.guard_l3_atomic_fanout(_healthy_parallel_wave()["records"])
    assert good["passed"] is True
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert good["elapsed_ms"] < 50.0

    sniper = rsi_propose.guard_l3_atomic_fanout(_sniper_escape_hatch_wave()["records"])
    assert sniper["passed"] is True
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert sniper["elapsed_ms"] < 50.0


def test_run_wave_guards_pathological_vs_healthy_and_sniper() -> None:
    guards = rsi_propose.compile_wave_guards(repo_root=REPO_ROOT, now_utc=FIXED_NOW_UTC)
    t0 = time.perf_counter()
    bad = rsi_propose.run_wave_guards(_pathological_serial_wave(), guards=guards, now_utc=FIXED_NOW_UTC)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert bad["passed"] is False
    assert bad["guards_evaluated"] == 3
    assert len(bad["violations"]) >= 3
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert bad["elapsed_ms"] < 50.0
        assert elapsed_ms < 50.0

    good = rsi_propose.run_wave_guards(_healthy_parallel_wave(), guards=guards, now_utc=FIXED_NOW_UTC)
    assert good["passed"] is True
    assert good["guards_evaluated"] == 3
    assert good["violations"] == []

    sniper = rsi_propose.run_wave_guards(_sniper_escape_hatch_wave(), guards=guards, now_utc=FIXED_NOW_UTC)
    assert sniper["passed"] is True
    assert sniper["guards_evaluated"] == 3
    assert sniper["violations"] == []


def test_run_wave_guards_skips_quarantined_and_expired_guards() -> None:
    guards = rsi_propose.compile_wave_guards(repo_root=REPO_ROOT, now_utc=FIXED_NOW_UTC)
    guards[0]["quarantined"] = True
    guards[1]["expires_utc"] = "2020-01-01T00:00:00Z"

    res = rsi_propose.run_wave_guards(
        _pathological_serial_wave(),
        guards=guards,
        now_utc=FIXED_NOW_UTC,
    )
    assert res["guards_evaluated"] == 1
    assert res["guards_quarantined"] == 1
    assert res["guards_expired"] == 1
    assert res["passed"] is False


# ---------------------------------------------------------------------------
# 4. CLI --run-wave-guards --wave-file
# ---------------------------------------------------------------------------


def test_cli_run_wave_guards_healthy_exits_zero(tmp_path: Path) -> None:
    wave_file = _write_json(tmp_path / "healthy_wave.json", _healthy_parallel_wave())
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(RSI_PROPOSE_SCRIPT),
            "--run-wave-guards",
            "--wave-file",
            str(wave_file),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True


def test_cli_run_wave_guards_pathological_exits_one(tmp_path: Path) -> None:
    wave_file = _write_json(tmp_path / "pathological_wave.json", _pathological_serial_wave())
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(RSI_PROPOSE_SCRIPT),
            "--run-wave-guards",
            "--wave-file",
            str(wave_file),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 1, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["passed"] is False
    assert len(payload["violations"]) >= 1


# ---------------------------------------------------------------------------
# 5. scripts/org_vitals.py Integration Assertions (L2-A exact contract)
# ---------------------------------------------------------------------------


def test_vitals_flags_serial_coordinator_churn_and_hollow_chain(tmp_path: Path) -> None:
    """Exact detector_test target for HUMAN_INTERVENTION_LEDGER."""
    ledger_ids = {entry.get("id") for entry in org_vitals.HUMAN_INTERVENTION_LEDGER}
    assert "serial_coordinator_churn_and_waterfall_blindness" in ledger_ids

    home_dir = tmp_path / "home"
    repo_root = tmp_path / "repo"
    home_dir.mkdir(parents=True)
    _write_json(repo_root / ".ops" / "fractalpus.json", {"gear_state": {"active_gear": "cruise"}})

    shifts_dir = repo_root / ".ops" / "shifts"
    _write_json(
        shifts_dir / "l1_cos" / "pcp_card.json",
        {
            "slot": "L1-CoS",
            "role": "chief_of_staff",
            "level": "L1",
            "conversation_id": "cid-v-l1",
            "steps": 55,
            "child_count": 1,
            "l2_count": 1,
            "status": "completed",
        },
    )
    _write_json(
        shifts_dir / "l2_only" / "pcp_card.json",
        {
            "slot": "l2_only",
            "role": "l2",
            "level": "L2",
            "conversation_id": "cid-v-l2",
            "parent_cid": "cid-v-l1",
            "child_count": 1,
            "l3_count": 1,
            "steps": 18,
            "status": "completed",
        },
    )
    _write_json(
        shifts_dir / "l3_only" / "pcp_card.json",
        {
            "slot": "l3_only",
            "role": "l3",
            "level": "L3",
            "conversation_id": "cid-v-l3",
            "parent_cid": "cid-v-l2",
            "l3_subagents_count": 1,
            "touched_files": ["x.py"],
            "steps": 12,
            "status": "completed",
        },
    )

    direct_check, direct_alarms = org_vitals.check_topology_parallelism(repo_root=repo_root)
    assert isinstance(direct_check, dict)
    assert isinstance(direct_alarms, list)
    direct_codes = {a.get("code") for a in direct_alarms}
    assert "COORDINATOR_SERIAL_CHURN" in direct_codes
    assert "HOLLOW_TELEPHONE_CHAIN" in direct_codes

    with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
        report = org_vitals.run_vitals(repo_root=repo_root, fast_local_only=True)

    assert "subsystems" not in report
    assert "topology_parallelism" in report["checks"]
    alarm_codes = {a.get("code") for a in report.get("alarms", [])}
    assert "COORDINATOR_SERIAL_CHURN" in alarm_codes
    assert "HOLLOW_TELEPHONE_CHAIN" in alarm_codes

    banner = org_vitals.format_vitals_banner(report)
    assert "[ALARM] COORDINATOR_SERIAL_CHURN:" in banner
    assert "[ALARM] HOLLOW_TELEPHONE_CHAIN:" in banner


def test_vitals_flags_serial_waterfall_and_l3_solo_builder(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    repo_root = tmp_path / "repo"
    home_dir.mkdir(parents=True)
    _write_json(repo_root / ".ops" / "fractalpus.json", {"gear_state": {"active_gear": "cruise"}})

    shifts_dir = repo_root / ".ops" / "shifts"
    _write_json(
        repo_root / ".ops" / "runs" / "manifest_waterfall.json",
        {
            "wave": "w_serial_waterfall",
            "lanes": [
                {
                    "slot": "l3_solo_a",
                    "level": "L3",
                    "conversation_id": "cid-wf-1",
                    "launch_utc": "2026-06-01T10:00:00Z",
                    "completed_utc": "2026-06-01T10:04:00Z",
                },
                {
                    "slot": "l3_peer_b",
                    "level": "L3",
                    "conversation_id": "cid-wf-2",
                    "launch_utc": "2026-06-01T10:04:10Z",
                    "completed_utc": "2026-06-01T10:08:10Z",
                },
            ],
        },
    )
    _write_json(
        shifts_dir / "lane_1" / "DONE.json",
        {
            "slot": "l3_solo_a",
            "role": "l3",
            "level": "L3",
            "conversation_id": "cid-wf-1",
            "deliverable_path": "out.md",
            "completed_utc": "2026-06-01T10:04:00Z",
            "l3_subagents_count": 0,
            "touched_files": ["a.py", "b.py", "c.py", "d.py"],
            "status": "completed",
        },
    )

    with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
        report = org_vitals.run_vitals(repo_root=repo_root, fast_local_only=True)

    alarm_codes = {a.get("code") for a in report.get("alarms", [])}
    assert "SERIAL_WATERFALL_WAVE" in alarm_codes
    assert "L3_SOLO_BUILDER" in alarm_codes

    banner = org_vitals.format_vitals_banner(report)
    assert "[ALARM] SERIAL_WATERFALL_WAVE:" in banner
    assert "[ALARM] L3_SOLO_BUILDER:" in banner


def test_vitals_cold_day1_empty_external_repo_no_false_alarms(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    repo_root = tmp_path / "cold_repo"
    home_dir.mkdir(parents=True)
    _write_json(repo_root / ".ops" / "fractalpus.json", {"gear_state": {"active_gear": "cruise"}})
    _write_json(repo_root / ".ops" / "MISSION.json", {"mission": "cold-day1-test"})

    with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
        report = org_vitals.run_vitals(repo_root=repo_root, fast_local_only=True)

    assert "subsystems" not in report
    assert report.get("alarms") == []
    topo = report["checks"]["topology_parallelism"]
    assert topo["status"] == "no_opportunity"

    jev_check = report["checks"]["jev_live"]
    astra_check = report["checks"]["astra_coverage"]
    assert jev_check["status"] in {"ok", "disabled", "no_opportunity"}
    assert jev_check["required"] is False
    assert astra_check["status"] in {"ok", "disabled", "no_opportunity"}
    assert astra_check["required"] is False


# ---------------------------------------------------------------------------
# 6. Pass-1 Astra P0/P1/P2 Regression Tests
# ---------------------------------------------------------------------------


def test_vitals_foreign_sibling_ops_runs_does_not_pollute_empty_repo(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True)
    # Sibling foreign ops directory with pathological telemetry that must NOT leak.
    _write_json(
        tmp_path / "other-ops" / "runs" / "DONE.json",
        {
            "slot": "l1_foreign_coord",
            "role": "l1",
            "level": "L1",
            "conversation_id": "cid-foreign-1",
            "steps": 55,
            "child_count": 0,
            "status": "completed",
        },
    )
    repo_root = tmp_path / "empty_target_repo"
    _write_json(repo_root / ".ops" / "fractalpus.json", {"gear_state": {"active_gear": "cruise"}})
    _write_json(repo_root / ".ops" / "MISSION.json", {"mission": "empty-target-check"})

    with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
        report = org_vitals.run_vitals(repo_root=repo_root, fast_local_only=True)

    assert report.get("alarms") == []
    assert report["checks"]["topology_parallelism"]["status"] == "no_opportunity"


def test_legacy_l1_without_child_telemetry_does_not_trigger_churn(tmp_path: Path) -> None:
    # 1. Harvester path
    ops_dir = tmp_path / "ops"
    _write_json(
        ops_dir / "legacy_lane" / "DONE.json",
        {"level": "L1", "steps": 40},
    )
    events = _antiserial_events(ops_dir)
    churn_sigs = [
        e for e in events if str(e.get("signature", "")).startswith("serial_coordinator_churn")
    ]
    assert churn_sigs == []

    # 2. org_vitals topology check path
    home_dir = tmp_path / "home"
    repo_root = tmp_path / "repo"
    home_dir.mkdir(parents=True)
    _write_json(repo_root / ".ops" / "fractalpus.json", {"gear_state": {"active_gear": "cruise"}})
    _write_json(
        repo_root / ".ops" / "shifts" / "legacy_l1" / "DONE.json",
        {"level": "L1", "steps": 40},
    )
    with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
        report = org_vitals.run_vitals(repo_root=repo_root, fast_local_only=True)
    codes = {a.get("code") for a in report.get("alarms", [])}
    assert "COORDINATOR_SERIAL_CHURN" not in codes


def test_harvest_same_cid_pcp_card_and_done_deduplicated_no_dup_churn_or_stagger(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / "ops" / "wave_dedup"
    _write_json(
        ops_dir / "pcp_card.json",
        {
            "wave": "w_same_cid",
            "slot": "l1_dup_coord",
            "role": "l1",
            "level": "L1",
            "conversation_id": "cid-shared-1",
            "steps": 44,
            "child_count": 0,
            "launch_utc": "2026-06-01T10:00:00Z",
        },
    )
    _write_json(
        ops_dir / "DONE.json",
        {
            "wave": "w_same_cid",
            "slot": "l1_dup_coord",
            "role": "l1",
            "level": "L1",
            "conversation_id": "cid-shared-1",
            "steps": 46,
            "child_count": 0,
            "launch_utc": "2026-06-01T10:05:00Z",
            "status": "completed",
        },
    )

    events = _antiserial_events(tmp_path / "ops")
    churn_events = [
        e for e in events if e.get("signature") == "serial_coordinator_churn:L1"
    ]
    stagger_events = [
        e for e in events if e.get("signature") == "sequential_launch_stagger"
    ]
    assert len(churn_events) == 1
    assert stagger_events == []


def test_explicit_empty_touched_files_does_not_fallback_to_owned_files(tmp_path: Path) -> None:
    entry_empty_touched = {
        "slot": "l3_zero_touch",
        "role": "l3",
        "level": "L3",
        "conversation_id": "cid-l3-zero-touch",
        "l3_subagents_count": 0,
        "touched_files": [],
        "owned_files": ["a.py", "b.py", "c.py"],
        "status": "completed",
    }
    entry_empty_files_touched = {
        **entry_empty_touched,
        "conversation_id": "cid-l3-zero-ft",
        "files_touched": [],
    }
    entry_empty_files_touched.pop("touched_files")
    entry_owned_only = {
        "slot": "l3_owned_only",
        "role": "l3",
        "level": "L3",
        "conversation_id": "cid-l3-owned",
        "l3_subagents_count": 0,
        "owned_files": ["a.py", "b.py", "c.py"],
        "status": "completed",
    }

    assert rsi_propose._extract_touched_files_count(entry_empty_touched) == 0
    assert rsi_propose._extract_touched_files_count(entry_empty_files_touched) == 0
    assert rsi_propose._extract_touched_files_count(entry_owned_only) == 3

    res_empty = rsi_propose.guard_l3_atomic_fanout([entry_empty_touched, entry_empty_files_touched])
    assert res_empty["passed"] is True
    assert res_empty["violations"] == []

    res_owned = rsi_propose.guard_l3_atomic_fanout([entry_owned_only])
    assert res_owned["passed"] is False
    assert len(res_owned["violations"]) == 1

    ops_dir = tmp_path / "ops"
    _write_json(ops_dir / "lane_zero" / "DONE.json", entry_empty_touched)
    _write_json(ops_dir / "lane_ft" / "DONE.json", entry_empty_files_touched)
    events = _antiserial_events(ops_dir)
    fanout_events = [
        e for e in events if e.get("signature") == "l3_zero_subagent_fanout"
    ]
    assert fanout_events == []


@pytest.mark.parametrize(
    "payload",
    [
        None,  # omit --wave-file
        {},
        [],
        [{}],
        {"records": []},
        {"records": "not-a-list"},
        {"unrelated": True},
    ],
)
def test_cli_run_wave_guards_missing_or_malformed_returns_nonzero(
    tmp_path: Path,
    payload: Any,
) -> None:
    cmd = [sys.executable, "-B", str(RSI_PROPOSE_SCRIPT), "--run-wave-guards"]
    if payload is not None:
        wf = _write_json(tmp_path / "bad_wave.json", payload)
        cmd.extend(["--wave-file", str(wf)])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode != 0, f"expected non-zero for {payload!r}, got stdout={proc.stdout}"
    assert proc.stderr.strip() != ""


def test_vitals_disabled_jev_does_not_mask_topology_alarm(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    repo_root = tmp_path / "repo_jev_off"
    home_dir.mkdir(parents=True)
    _write_json(
        repo_root / ".ops" / "fractalpus.json",
        {"jev": {"enabled": False}, "gear_state": {"active_gear": "cruise"}},
    )
    _write_json(
        repo_root / ".ops" / "shifts" / "l1_churn" / "DONE.json",
        {
            "slot": "l1_churn_lead",
            "role": "l1",
            "level": "L1",
            "conversation_id": "cid-l1-jev-off",
            "steps": 48,
            "child_count": 0,
            "status": "completed",
        },
    )

    with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
        report = org_vitals.run_vitals(repo_root=repo_root, fast_local_only=True)

    assert report["checks"]["topology_parallelism"]["status"] == "alarm"
    assert report["health_state"] == "degraded"
    codes = {a.get("code") for a in report.get("alarms", [])}
    assert "COORDINATOR_SERIAL_CHURN" in codes


def test_perf_run_wave_guards_default_warm_and_topology_vitals(tmp_path: Path) -> None:
    wave = _healthy_parallel_wave()
    # Warm the provenance hash cache using the default (guards=None) call path.
    rsi_propose.run_wave_guards(wave, repo_root=REPO_ROOT)

    t0 = time.perf_counter()
    res = rsi_propose.run_wave_guards(wave, repo_root=REPO_ROOT)
    warm_wave_ms = (time.perf_counter() - t0) * 1000.0
    assert res["passed"] is True
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert warm_wave_ms < 50.0, f"default run_wave_guards took {warm_wave_ms:.2f}ms (>=50ms)"
        assert res["elapsed_ms"] < 50.0

    # Populated org_vitals.check_topology_parallelism must complete in <100ms.
    repo_root = tmp_path / "perf_repo"
    _write_json(repo_root / ".ops" / "fractalpus.json", {"gear_state": {"active_gear": "cruise"}})
    for i in range(10):
        _write_json(
            repo_root / ".ops" / "shifts" / f"lane_{i}" / "DONE.json",
            {
                "slot": f"l3_worker_{i}",
                "role": "l3",
                "level": "L3",
                "conversation_id": f"cid-perf-{i}",
                "parent_cid": "cid-perf-l2",
                "l3_subagents_count": 2,
                "touched_files": [f"f_{i}_a.py", f"f_{i}_b.py", f"f_{i}_c.py"],
                "steps": 15,
                "status": "completed",
            },
        )
    _write_json(
        repo_root / ".ops" / "runs" / "manifest_perf.json",
        {
            "wave": "w_perf",
            "lanes": [
                {
                    "slot": f"l3_worker_{i}",
                    "level": "L3",
                    "conversation_id": f"cid-perf-{i}",
                    "launch_utc": f"2026-06-01T10:00:{i:02d}Z",
                }
                for i in range(10)
            ],
        },
    )

    t1 = time.perf_counter()
    check, alarms = org_vitals.check_topology_parallelism(repo_root=repo_root)
    topo_ms = (time.perf_counter() - t1) * 1000.0
    assert isinstance(check, dict)
    assert isinstance(alarms, list)
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert topo_ms < 100.0, f"check_topology_parallelism took {topo_ms:.2f}ms (>=100ms)"
