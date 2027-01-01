"""Behavioral & adversarial tests for BR-2 Belief Supersession Reconciler (#8213)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.consolidation.belief_supersession_reconciler import (
    SupersessionCycleError,
    SupersessionResolution,
    reconcile_contradiction_pairs,
)


def test_supersession_resolution_prefers_higher_verification_tier(tmp_path: Path) -> None:
    ledger = tmp_path / "belief_supersession_ledger.json"
    pair = (
        {
            "belief_id": "b-unit",
            "text": "Cap workers at 2",
            "verification_tier": "unit_verified",
            "timestamp": "2027-01-01T10:00:00Z",
            "human_authority": True,
        },
        {
            "belief_id": "b-live",
            "text": "Scale workers dynamically without arbitrary caps",
            "verification_tier": "live_verified",
            "timestamp": "2027-01-01T08:00:00Z",
            "human_authority": False,
        },
    )

    results = reconcile_contradiction_pairs([pair], ledger, resolved_utc="2027-01-01T12:00:00Z")
    assert len(results) == 1
    res = results[0]
    assert isinstance(res, SupersessionResolution)
    assert res.winner_id == "b-live"
    assert res.superseded_id == "b-unit"
    assert res.needs_human_review is False
    assert "live_verified>unit_verified" in res.reason

    data = json.loads(ledger.read_text(encoding="utf-8"))
    # Older belief is NOT silently deleted; provenance is preserved.
    assert "b-unit" in data["beliefs"]
    assert "b-live" in data["beliefs"]
    assert data["beliefs"]["b-unit"]["superseded_by"] == "b-live"
    assert data["resolutions"][0]["superseded_by"] == "b-live"
    assert data["resolutions"][0]["needs_human_review"] is False


def test_explicit_human_authority_breaks_same_tier_tie(tmp_path: Path) -> None:
    ledger = tmp_path / "belief_supersession_ledger.json"
    pair = {
        "candidate": {
            "belief_id": "b-auto",
            "text": "Auto-merge unverified PRs",
            "verification_tier": "unit_verified",
            "timestamp": "2027-01-01T11:00:00Z",
            "human_authority": False,
        },
        "existing": {
            "belief_id": "b-human",
            "text": "Require green CI before merge",
            "verification_tier": "unit_verified",
            "timestamp": "2027-01-01T09:00:00Z",
            "human_authority": True,
        },
    }

    results = reconcile_contradiction_pairs([pair], ledger)
    assert len(results) == 1
    assert results[0].winner_id == "b-human"
    assert results[0].superseded_id == "b-auto"
    assert results[0].needs_human_review is False
    assert results[0].reason == "explicit_human_authority"


def test_recency_breaks_same_tier_non_human_tie(tmp_path: Path) -> None:
    ledger = tmp_path / "belief_supersession_ledger.json"
    pair = (
        {
            "belief_id": "b-old",
            "verification_tier": "unit_verified",
            "timestamp": "2027-01-01T01:00:00Z",
        },
        {
            "belief_id": "b-new",
            "verification_tier": "unit_verified",
            "timestamp": "2027-01-01T02:00:00Z",
        },
    )

    results = reconcile_contradiction_pairs([pair], ledger)
    assert results[0].winner_id == "b-new"
    assert results[0].superseded_id == "b-old"
    assert results[0].needs_human_review is False


def test_tie_conflicting_human_timestamps_escalates_human_review(tmp_path: Path) -> None:
    ledger = tmp_path / "belief_supersession_ledger.json"
    pair = (
        {
            "belief_id": "b-human-a",
            "text": "Use strategy A",
            "verification_tier": "live_verified",
            "timestamp": "2027-01-01T08:00:00Z",
            "human_authority": True,
        },
        {
            "belief_id": "b-human-b",
            "text": "Use strategy B",
            "verification_tier": "live_verified",
            "timestamp": "2027-01-01T09:00:00Z",
            "human_authority": True,
        },
    )

    results = reconcile_contradiction_pairs([pair], ledger)
    assert len(results) == 1
    res = results[0]
    assert res.needs_human_review is True
    assert res.reason == "tie_conflicting_human_timestamps"

    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert "superseded_by" not in data["beliefs"]["b-human-a"]
    assert "superseded_by" not in data["beliefs"]["b-human-b"]
    assert data["resolutions"][0]["needs_human_review"] is True
    assert data["resolutions"][0]["superseded_by"] is None


def test_adversarial_cyclic_supersession_rejected_without_corrupting_ledger(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "belief_supersession_ledger.json"

    # First edge: A superseded by B (A -> B)
    reconcile_contradiction_pairs(
        [
            (
                {"belief_id": "A", "verification_tier": "unverified"},
                {"belief_id": "B", "verification_tier": "unit_verified"},
            )
        ],
        ledger,
    )
    snapshot_before = ledger.read_text(encoding="utf-8")

    # Second edge attempts B superseded by A (B -> A), forming cycle A -> B -> A
    with pytest.raises(SupersessionCycleError):
        reconcile_contradiction_pairs(
            [
                (
                    {"belief_id": "B", "verification_tier": "unit_verified"},
                    {"belief_id": "A", "verification_tier": "live_verified"},
                )
            ],
            ledger,
        )

    # Ledger file must remain completely intact and uncorrupted.
    assert ledger.read_text(encoding="utf-8") == snapshot_before
    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert len(data["resolutions"]) == 1
    assert data["beliefs"]["A"]["superseded_by"] == "B"


def test_self_loop_rejected_without_writing_ledger(tmp_path: Path) -> None:
    ledger = tmp_path / "belief_supersession_ledger.json"
    with pytest.raises(SupersessionCycleError):
        reconcile_contradiction_pairs(
            [
                (
                    {"belief_id": "same-id", "verification_tier": "unverified"},
                    {"belief_id": "same-id", "verification_tier": "live_verified"},
                )
            ],
            ledger,
        )
    assert not ledger.exists()


def test_live_entrypoint_wires_belief_supersession_reconciler(tmp_path: Path) -> None:
    """Invoke live CLI/command entrypoint surface and verify ledger reconciliation."""
    import fractalpus.commands  # noqa: F401
    from fractalpus.consolidation.contradiction_detector import detect_contradictions

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "beliefs.md").write_text(
        "- Always cap parallel workers at 2 to limit concurrency.\n",
        encoding="utf-8",
    )

    report = detect_contradictions(
        ["Never cap parallel workers; allow unlimited concurrency."],
        repo_root=tmp_path,
        mode="offline",
        dry_run=False,
        record_supersessions=True,
        include_philosophy_audit=False,
    )
    assert "supersession_ledger" in report.belief_engine
    ledger_info = report.belief_engine["supersession_ledger"]
    assert ledger_info["enabled"] is True
    assert ledger_info["ledger_path"].endswith("belief_supersession_ledger.json")

