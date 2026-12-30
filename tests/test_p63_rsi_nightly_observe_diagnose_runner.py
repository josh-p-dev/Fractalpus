"""Behavioral end-to-end tests for Nightly RSI Observe, Diagnose, and Runner stages."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi_nightly.diagnoser import (
    classify_pillar,
    compute_dedup_fingerprint,
    compute_roi_score,
    diagnose_and_propose,
    normalize_family_key,
)
from fractalpus.rsi_nightly.models import PROPOSAL_SCHEMA_VERSION, FrictionSignal
from fractalpus.rsi_nightly.observer import harvest_friction_signals
from fractalpus.rsi_nightly.runner import run_nightly_rsi_loop


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(rec) for rec in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _seed_day_shift_telemetry(repo_root: Path) -> None:
    ops = repo_root / ".ops"

    # 1. .ops/rsi/events.jsonl: friction events + healthy heartbeat that must be ignored
    _write_jsonl(
        ops / "rsi" / "events.jsonl",
        [
            {
                "event": "heartbeat",
                "status": "ok",
                "ts_utc": "2026-12-30T10:00:00Z",
                "summary": "routine healthy pulse",
            },
            {
                "event": "guard_violation",
                "mast_tag": "MAST-SPEC",
                "family_hint": "topology_guard_bypass_run-101",
                "summary": "L1 attempted direct source edit bypassing topology guard",
                "severity": "high",
                "ts_utc": "2026-12-30T10:05:00Z",
            },
            {
                "event": "rubric_drift",
                "mast_tag": "MAST-ALIGN",
                "family_hint": "prompt_rubric_misalignment",
                "summary": "Semantic rubric drift caused proxy substitution in triage",
                "severity": "medium",
                "ts_utc": "2026-12-30T10:10:00Z",
            },
        ],
    )

    # 2. .ops/receipts/ci_receipt.json + .ops/ci/nightly_fail.log
    _write_json(
        ops / "receipts" / "ci_receipt.json",
        {
            "status": "failed",
            "exit_code": 1,
            "family_hint": "pytest_flake_checkout",
            "summary": "CI receipt recorded intermittent checkout timeout",
            "ts_utc": "2026-12-30T10:15:00Z",
        },
    )
    ci_log = ops / "ci" / "nightly_fail.log"
    ci_log.parent.mkdir(parents=True, exist_ok=True)
    ci_log.write_text(
        "INFO starting verification\n"
        "FAILED tests/test_checkout.py::test_timeout - TimeoutError: exceeded 10s\n"
        "exit code 1\n",
        encoding="utf-8",
    )

    # 3. .ops/shift/SHIFT_HANDOFF.json with duplicate friction items to prove deduplication
    dup_item = {
        "mast_tag": "MAST-SPEC",
        "family_hint": "topology_guard_bypass_run-202",
        "summary": "Repeated topology guard bypass observed during shift handoff",
        "severity": "high",
        "timestamp": "2026-12-30T10:20:00Z",
    }
    _write_json(
        ops / "shift" / "SHIFT_HANDOFF.json",
        {
            "timestamp": "2026-12-30T10:20:00Z",
            "friction_items": [dup_item, dict(dup_item)],
        },
    )

    # 4. .ops/reopen_radar.jsonl with a reopened hypothesis
    _write_jsonl(
        ops / "reopen_radar.jsonl",
        [
            {
                "hypothesis_id": "hyp-watchdog-stall",
                "title": "Watchdog stall on slow worktree cleanup",
                "status": "reopened_for_trial",
                "proposed_wave_action": "Add deterministic cleanup timeout guard",
                "created_at_utc": "2026-12-30T09:00:00Z",
                "updated_at_utc": "2026-12-30T10:25:00Z",
                "tags": ["watchdog", "cleanup"],
                "affected_globs": ["fractalpus/rsi_nightly/*.py"],
            }
        ],
    )


def _init_git_repo(repo_root: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    (repo_root / "README.md").write_text("# Temp RSI Repo\n", encoding="utf-8")
    (repo_root / "tests").mkdir(exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_root), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "RSI Test Runner"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "rsi-test@example.invalid"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_root), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: initial commit"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
    )


def test_observe_harvests_all_sources_deduplicates_and_emits_verifiable_receipts(
    tmp_path: Path,
) -> None:
    _seed_day_shift_telemetry(tmp_path)

    signals, receipts = harvest_friction_signals(tmp_path, include_gh_ci=False)

    sources = {sig.source for sig in signals}
    assert {"rsi_events", "ops_receipt", "ci_failure_local", "reopen_radar"}.issubset(sources)

    # Healthy heartbeat event must not be harvested as friction
    assert all("routine healthy pulse" not in sig.summary for sig in signals)

    # Duplicate SHIFT_HANDOFF.json friction items must be collapsed to a single signal
    handoff_dups = [
        sig
        for sig in signals
        if sig.receipt_path.endswith("SHIFT_HANDOFF.json")
        and "Repeated topology guard bypass" in sig.summary
    ]
    assert len(handoff_dups) == 1

    # Every harvested signal must carry a verifiable relative receipt_path pointing to a real file
    for sig in signals:
        assert sig.receipt_path
        rel_file = sig.receipt_path.split("#", 1)[0]
        assert (tmp_path / rel_file).is_file()

    # Observer receipts must cover all local observer stages
    receipt_sources = {rec.get("source") for rec in receipts}
    assert {"rsi_events", "ops_receipts_and_ci", "reopen_radar"}.issubset(receipt_sources)


def test_diagnose_clusters_classifies_scores_roi_and_deduplicates_open_gh_items(
    tmp_path: Path,
) -> None:
    ts = "2026-12-30T11:00:00Z"
    sig_prog_a = FrictionSignal(
        source="rsi_events",
        mast_tag="MAST-SPEC",
        family_hint="topology_guard_bypass_run-101",
        receipt_path=".ops/rsi/events.jsonl#L2",
        summary="Topology guard bypassed on run 101",
        timestamp=ts,
        severity="high",
    )
    sig_prog_b = FrictionSignal(
        source="ops_receipt",
        mast_tag="MAST-SPEC",
        family_hint="topology_guard_bypass_run-202",
        receipt_path=".ops/shift/SHIFT_HANDOFF.json",
        summary="Topology guard bypassed on run 202",
        timestamp=ts,
        severity="critical",
    )
    sig_intel = FrictionSignal(
        source="rsi_events",
        mast_tag="MAST-ALIGN",
        family_hint="prompt_rubric_drift",
        receipt_path=".ops/rsi/events.jsonl#L3",
        summary="Semantic prompt rubric misalignment in triage",
        timestamp=ts,
        severity="medium",
    )
    sig_reg = FrictionSignal(
        source="ci_failure_local",
        mast_tag="ci_failure",
        family_hint="checkout_flake",
        receipt_path=".ops/ci/nightly_fail.log",
        summary="Intermittent checkout timeout in test suite",
        timestamp=ts,
        severity="low",
    )

    # Normalization collapses volatile run suffixes into the same family key
    fam_a = normalize_family_key(sig_prog_a)
    fam_b = normalize_family_key(sig_prog_b)
    assert fam_a == fam_b

    # 3-Pillar classification distinguishes program_gate, intelligence_pack, regression_test
    assert classify_pillar(fam_a, [sig_prog_a, sig_prog_b]) == "program_gate"
    assert classify_pillar(normalize_family_key(sig_intel), [sig_intel]) == "intelligence_pack"
    assert classify_pillar(normalize_family_key(sig_reg), [sig_reg]) == "regression_test"

    # ROI scoring is deterministic and strictly increases with severity and prior recurrence
    low_score = compute_roi_score([sig_reg], "regression_test", prior_recurrence=0)
    low_score_repeat = compute_roi_score([sig_reg], "regression_test", prior_recurrence=0)
    assert low_score == low_score_repeat

    high_score = compute_roi_score([sig_prog_b], "regression_test", prior_recurrence=0)
    assert high_score > low_score

    recurring_score = compute_roi_score([sig_reg], "regression_test", prior_recurrence=3)
    assert recurring_score > low_score

    # Deduplication against an open GitHub PR matching the intelligence family's fingerprint
    intel_fam = normalize_family_key(sig_intel)
    intel_fp = compute_dedup_fingerprint(intel_fam, "intelligence_pack")
    open_items = [
        {
            "kind": "pr",
            "number": 77,
            "title": f"[Nightly RSI] Prevent {intel_fam} [{intel_fp}]",
            "url": "https://github.com/example/repo/pull/77",
        }
    ]

    proposals, clustered_families, diag_receipts = diagnose_and_propose(
        [sig_prog_a, sig_prog_b, sig_intel, sig_reg],
        repo_root=tmp_path,
        open_items=open_items,
        fetch_gh_open=False,
    )

    assert clustered_families == 3
    assert diag_receipts
    by_pillar = {p.pillar_class: p for p in proposals}
    assert {"program_gate", "intelligence_pack", "regression_test"}.issubset(by_pillar.keys())

    # Concrete receipt_refs attached and clustered signals merged
    prog_prop = by_pillar["program_gate"]
    assert prog_prop.signal_count == 2
    assert set(prog_prop.receipt_refs) == {
        ".ops/rsi/events.jsonl#L2",
        ".ops/shift/SHIFT_HANDOFF.json",
    }

    # Open GH item triggers deduplicated status
    assert by_pillar["intelligence_pack"].status == "deduplicated"
    assert prog_prop.status == "proposed"
    assert proposals[0].roi_score >= proposals[-1].roi_score


def test_runner_dry_run_emits_reason_expiry_proposals_without_live_execution(
    tmp_path: Path,
) -> None:
    _seed_day_shift_telemetry(tmp_path)
    fixed_now = datetime(2026, 12, 30, 22, 0, 0, tzinfo=timezone.utc)

    result = run_nightly_rsi_loop(
        tmp_path,
        live=False,
        fetch_gh_open=False,
        now=fixed_now,
    )

    assert result.ok is True
    assert result.mode == "dry-run"
    assert result.harvested_count > 0
    assert result.proposals
    assert result.live_executions == []

    for prop in result.proposals:
        assert prop.schema_version == PROPOSAL_SCHEMA_VERSION
        assert prop.reason
        assert prop.expiry_iso.endswith("Z")
        assert prop.target_paths
        assert prop.before_after_check.get("before")
        assert prop.before_after_check.get("after")
        assert prop.before_after_check.get("verification_commands")


def test_runner_live_mode_synthesizes_verifies_cleans_worktree_and_enforces_cooldown(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _write_jsonl(
        repo / ".ops" / "rsi" / "events.jsonl",
        [
            {
                "event": "guard_violation",
                "mast_tag": "MAST-SPEC",
                "family_hint": "serialization_lock_bloat",
                "summary": "Unbounded serialization lock detected in hot path",
                "severity": "high",
                "ts_utc": "2026-12-30T12:00:00Z",
            }
        ],
    )

    t0 = datetime(2026, 12, 30, 22, 0, 0, tzinfo=timezone.utc)
    first_run = run_nightly_rsi_loop(
        repo,
        live=True,
        open_pr=False,
        fetch_gh_open=False,
        max_proposals=1,
        max_live_prs=1,
        cooldown_hours=24.0,
        now=t0,
    )

    assert first_run.ok is True
    assert first_run.mode == "live"
    assert len(first_run.live_executions) == 1

    exec_rec = first_run.live_executions[0]
    assert exec_rec["status"] == "verified_live"
    assert exec_rec["worktree_cleaned"] is True
    assert not Path(exec_rec["worktree_path"]).exists()
    assert exec_rec["verification"]["passed"] is True
    assert exec_rec["verification"]["pytest_rc"] == 0

    # Compounding RsiNightlyRoiV1 receipt appended to .ops/rsi/nightly_roi.jsonl
    ledger_path = Path(first_run.roi_ledger_path)
    assert ledger_path.is_file()
    ledger_lines = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(ledger_lines) == 1
    roi_rec = ledger_lines[0]
    assert roi_rec["schema_version"] == "RsiNightlyRoiV1"
    assert roi_rec["status"] == "verified_live"
    assert roi_rec["pytest_rc"] == 0
    assert roi_rec["expiry_iso"].endswith("Z")

    # Second run inside the 24h cooldown window must block the same family
    second_run = run_nightly_rsi_loop(
        repo,
        live=True,
        open_pr=False,
        fetch_gh_open=False,
        max_proposals=1,
        max_live_prs=1,
        cooldown_hours=24.0,
        now=t0 + timedelta(hours=1),
    )

    assert second_run.ok is True
    assert second_run.live_executions == []
    assert any(p.status == "blocked_cooldown" for p in second_run.proposals)
    assert any(
        b.get("family_key") == exec_rec["family_key"] for b in second_run.safety_blocks
    )
