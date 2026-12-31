"""Anti-Goodhart capability effectiveness attribution & canonical join tests."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.effective_work import compute_canonical_effectiveness_join
from fractalpus.rsi.wave_scorecard import _compute_organ_effectiveness_kpi
from fractalpus.smartscripts.ledger_bridge import summarize_capability_ledger
from fractalpus.vitals.scoreboard_publisher import _scan_capability_ledger


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def test_a3_1_scoreboard_rejects_orphan_effective_events(tmp_path: Path) -> None:
    """1 live invocation for cap_A + 2 orphan effective events for cap_B/cap_C -> 0.0, never 2.0."""
    ops_dir = tmp_path / ".ops"
    rows = [
        {
            "capability_id": "cap_A",
            "execution_id": "exec-1",
            "state": "invoked",
            "provenance": {"source": "live_execution"},
            "timestamp_utc": "2026-12-31T00:00:01Z",
        },
        {
            "capability_id": "cap_B",
            "execution_id": "exec-orphan-b",
            "state": "effective",
            "provenance": {"source": "live_execution"},
            "detail": {"decision_effect_state": "EFFECTIVE", "consumer_verified": True},
            "timestamp_utc": "2026-12-31T00:00:02Z",
        },
        {
            "capability_id": "cap_C",
            "execution_id": "exec-orphan-c",
            "state": "effective",
            "provenance": {"source": "live_execution"},
            "detail": {"decision_effect_state": "EFFECTIVE", "consumer_verified": True},
            "timestamp_utc": "2026-12-31T00:00:03Z",
        },
    ]
    _write_jsonl(ops_dir / "capability_ledger.jsonl", rows)

    result = _scan_capability_ledger(ops_dir)
    assert result["effective_count"] == 0
    assert result["distinct_effective"] == 0
    assert result["effective_ratio"] == 0.0
    assert result["orphan_effective_rejected"] == 2


def test_a3_2_wave_scorecard_rejects_missing_wave_and_blocked_invocation_only() -> None:
    """Requested wave_id must reject missing-wave rows and blocked=True on invocation-only rows."""
    rows = [
        {
            "organ": "gate_guard",
            "execution_id": "exec-missing-wave",
            "state": "invoked",
            "blocked": True,
            "provenance": {"source": "live_execution"},
        },
        {
            "organ": "gate_guard",
            "wave_id": "wave-requested",
            "execution_id": "exec-blocked-only",
            "state": "invoked",
            "blocked": True,
            "provenance": {"source": "live_execution"},
        },
    ]

    result = _compute_organ_effectiveness_kpi(rows, wave_id="wave-requested")
    assert result["organ_effective_ratio"] in (None, 0.0)
    assert result["organ_effective_ratio"] != 1.0


def test_canonical_join_matched_vs_unverified() -> None:
    """Matched (execution_id, capability_id) live invocation + verified effect yields 1.0."""
    matched_rows = [
        {
            "capability_id": "cap_match",
            "execution_id": "exec-100",
            "state": "invoked",
            "provenance": {"source": "live_execution"},
        },
        {
            "capability_id": "cap_match",
            "execution_id": "exec-100",
            "state": "effective",
            "provenance": {"source": "live_execution"},
            "detail": {"decision_effect_state": "EFFECTIVE", "consumer_verified": True},
        },
    ]
    matched = compute_canonical_effectiveness_join(matched_rows)
    assert matched["invoked_count"] == 1
    assert matched["effective_count"] == 1
    assert matched["effective_ratio"] == 1.0

    unverified_rows = [
        {
            "capability_id": "cap_unv",
            "execution_id": "exec-200",
            "state": "invoked",
            "provenance": {"source": "live_execution"},
        },
        {
            "capability_id": "cap_unv",
            "execution_id": "exec-200",
            "state": "effective",
            "unverified_effective": True,
            "provenance": {"source": "live_execution"},
        },
        {
            "capability_id": "cap_dry",
            "execution_id": "exec-201",
            "state": "effective",
            "dry_run": True,
            "provenance": {"source": "live_execution"},
        },
    ]
    unverified = compute_canonical_effectiveness_join(unverified_rows)
    assert unverified["effective_count"] == 0
    assert unverified["effective_ratio"] == 0.0


def test_ledger_bridge_per_skill_invoked_invariant(tmp_path: Path) -> None:
    """sum(per_skill.invoked) == counts.invoked including legacy smartscript & comms.envelope."""
    ops_dir = tmp_path / ".ops"
    rows = [
        {
            "capability_id": "smartscript",
            "execution_id": "s-1",
            "state": "invoked",
            "provenance": {"source": "live_execution"},
        },
        {
            "capability_id": "comms.envelope",
            "execution_id": "c-1",
            "state": "invoked",
            "provenance": {"source": "live_execution"},
        },
        {
            "capability_id": "real_skill",
            "execution_id": "r-1",
            "state": "invoked",
            "provenance": {"source": "live_execution"},
        },
    ]
    _write_jsonl(ops_dir / "capability_ledger.jsonl", rows)

    summary = summarize_capability_ledger(tmp_path)
    total_per_skill = sum(b["invoked"] for b in summary["per_skill"].values())
    assert total_per_skill == summary["counts"]["invoked"]


def test_noop_suppressed_and_rev62_pillar4_unrealized_potential() -> None:
    """noop rows are suppressed; invoked == 0 is NEVER autophagy_due."""
    rows = [
        {
            "capability_id": "session_hook",
            "execution_id": "h-1",
            "state": "invoked",
            "outcome": "noop",
            "provenance": {"source": "live_execution"},
        },
        {
            "capability_id": "dormant_organ",
            "execution_id": "d-1",
            "state": "discovered",
            "provenance": {"source": "live_execution"},
        },
    ]
    join = compute_canonical_effectiveness_join(rows)
    assert join["noop_suppressed"] >= 1
    assert join["invoked_count"] == 0

    kpi = _compute_organ_effectiveness_kpi(rows)
    assert "dormant_organ" not in kpi["autophagy_due"]
    assert "dormant_organ" in kpi["unrealized_potential"]


def test_live_repo_summarize_smoke() -> None:
    """Live repo smoke test: summarize_capability_ledger('.') preserves invoked sum invariant."""
    repo_root = Path(__file__).resolve().parents[1]
    summary = summarize_capability_ledger(repo_root)
    total_per_skill = sum(b["invoked"] for b in summary["per_skill"].values())
    assert total_per_skill == summary["counts"]["invoked"]
