"""Behavioral contract tests for the autonomous RSI state machine and rails."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.autopilot.subsystems import rsi_living
from fractalpus.rsi.autonomous_loop_state import (
    BACKOFF_SCHEDULE_SECONDS,
    DEFAULT_LOOP_STATE_REL_PATH,
    RSILoopPhase,
    RSILoopStateV1,
    StateGenerationConflictError,
    advance_loop_state,
    is_scar_quarantined,
    load_loop_state,
    record_scar_oscillation,
    save_loop_state_cas,
)
from fractalpus.rsi.daemon import (
    ShadowRSIDaemon,
    _load_or_create_archive,
    _save_archive_atomic,
)
from fractalpus.rsi.harvest import (
    harvest_cross_shift_friction,
    prune_expired_harvested_scars,
)
from fractalpus.rsi.lineage import MapElitesArchive3D
from fractalpus.rsi.loop import (
    MetaRSIConfig,
    MetaRSILoop,
    ShadowPRProposalPacket,
)
from fractalpus.rsi.retire import execute_verified_rule_retirement
from fractalpus.rsi.scar_compiler import compile_scars_from_findings

# ---------------------------------------------------------------------------
# (a) Scar Non-Resurrection (fractalpus/rsi/harvest.py)
# ---------------------------------------------------------------------------


def test_scar_non_resurrection_across_waves_and_reopen_on_new_digest(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # Write a single unchanged failure receipt into cognitive_traces.jsonl
    cog_path = ops_dir / "cognitive_traces.jsonl"
    original_event = {
        "ts_utc": "2026-01-01T00:00:00Z",
        "error": "TimeoutError: upstream gateway timeout",
        "error_type": "TimeoutError",
        "title": "Upstream gateway timeout",
        "path": "fractalpus/rsi/loop.py",
    }
    cog_path.write_text(json.dumps(original_event) + "\n", encoding="utf-8")

    # Wave 1: harvest creates 1 active scar with expires_after_waves=5
    h1 = harvest_cross_shift_friction(
        ops_dir,
        shift_id="shift-1",
        wave_id="wave-1",
        wave_index=1,
        expires_after_waves=5,
    )
    assert h1["active_scars_count"] == 1
    assert h1["new_signals_count"] == 1

    # Wave 6: prune past expiry (6 - 1 >= 5) -> scar pruned, digest preserved
    p6 = prune_expired_harvested_scars(ops_dir, current_wave_index=6)
    assert p6["pruned_count"] == 1
    assert p6["after_count"] == 0
    assert p6["consumed_evidence_digests_count"] >= 1

    # Waves 6, 7, 8: re-harvesting the unchanged receipt must produce 0 resurrected scars
    for wave_num in (6, 7, 8):
        h_wave = harvest_cross_shift_friction(
            ops_dir,
            shift_id="shift-1",
            wave_id=f"wave-{wave_num}",
            wave_index=wave_num,
            expires_after_waves=5,
        )
        assert h_wave["active_scars_count"] == 0
        assert h_wave["new_signals_count"] == 0

    # Wave 9: genuinely new unseen evidence digest reopens/creates a scar
    new_event = {
        "ts_utc": "2026-01-10T00:00:00Z",
        "error": "TimeoutError: upstream gateway timeout (new incident #2)",
        "error_type": "TimeoutError",
        "title": "Upstream gateway timeout",
        "path": "fractalpus/rsi/loop.py",
    }
    with cog_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(new_event) + "\n")

    h9 = harvest_cross_shift_friction(
        ops_dir,
        shift_id="shift-2",
        wave_id="wave-9",
        wave_index=9,
        expires_after_waves=5,
    )
    assert h9["active_scars_count"] == 1
    assert h9["new_signals_count"] == 1


# ---------------------------------------------------------------------------
# (b) Paired Baseline vs Candidate Policy Evaluation & Honest Effectiveness
# ---------------------------------------------------------------------------


def test_meta_rsi_loop_distinct_policy_digests_and_rejects_unapplied_candidate(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cfg = MetaRSIConfig(
        cycle_id="test-paired-policy",
        auto_merge=False,
        forge_generations=2,
        forge_population_size=2,
        no_jev=True,
    )

    baseline_policy = {"max_retries": 2, "timeout_sec": 30}
    loop = MetaRSILoop(config=cfg, baseline_policy=baseline_policy, ops_dir=ops_dir)
    mutated_candidate = {
        "candidate_id": "cand-mut-1",
        "policy": {"max_retries": 4, "timeout_sec": 30},
        "estimated_delta": 0.25,
        "diff_keys": ("max_retries",),
        "ess": 20.0,
        "clipping_rate": 0.0,
    }
    with patch.object(loop, "_apply_stopped_ebh", return_value=([mutated_candidate], [])):
        report = loop.run_cycle(
            [{"surface": "routing_events", "passed": False, "error": "retry_exhausted"}],
            observations=[0.5] * 20,
            no_jev=True,
        )
    assert report.baseline_policy_sha256
    assert report.candidate_policy_sha256
    assert report.baseline_policy_sha256 != report.candidate_policy_sha256
    assert report.policy_execution_distinct is True

    # Identical/unapplied candidate must have policy_execution_distinct=False and be rejected
    unapplied_candidate = {
        "candidate_id": "cand-same-1",
        "policy": dict(baseline_policy),
        "estimated_delta": 0.25,
        "diff_keys": (),
        "ess": 20.0,
        "clipping_rate": 0.0,
    }
    with patch.object(loop, "_apply_stopped_ebh", return_value=([unapplied_candidate], [])):
        rejected_report = loop.run_cycle(
            [{"surface": "routing_events", "passed": False, "error": "retry_exhausted"}],
            observations=[0.5] * 20,
            no_jev=True,
        )
    assert rejected_report.baseline_policy_sha256 == rejected_report.candidate_policy_sha256
    assert rejected_report.policy_execution_distinct is False
    if rejected_report.proposal_packet is not None:
        assert rejected_report.proposal_packet.status != "PROPOSED"

    # ShadowPRProposalPacket with identical digests never claims policy_execution_distinct=True
    identical_pkt = ShadowPRProposalPacket(
        proposal_id="prop-ident",
        cycle_id="c-ident",
        baseline_sha256="aaa",
        candidate_id="cand-ident",
        candidate_policy={"x": 1},
        diff_keys=(),
        expected_delta=0.1,
        scientist_verdict="CONFIRMED",
        e_value=25.0,
        symmetric_e_value=25.0,
        lane_a_pass_rate=1.0,
        lane_a_backend="test",
        lane_b_score=0.9,
        lane_b_backend="test",
        baseline_policy_sha256="same_digest",
        candidate_policy_sha256="same_digest",
        policy_execution_distinct=False,
    )
    assert identical_pkt.policy_execution_distinct is False


def test_meta_rsi_loop_never_credits_drift_rejected_as_effective(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    recorded_effects: list[dict[str, Any]] = []

    def _capture_effect(**kwargs: Any) -> dict[str, Any]:
        recorded_effects.append(dict(kwargs))
        return dict(kwargs)

    cfg = MetaRSIConfig(
        cycle_id="test-drift-alarm",
        auto_merge=False,
        forge_generations=2,
        forge_population_size=2,
        no_jev=True,
    )

    loop = MetaRSILoop(config=cfg, ops_dir=ops_dir)
    with (
        patch("fractalpus.rsi.loop._emit_rsi_decision_effect", side_effect=_capture_effect),
        patch.object(
            loop,
            "_run_lane_a",
            return_value=("AnchoredCoevolutionForge", 0.99, "killed_drift_alarm", True),
        ),
    ):
        report = loop.run_cycle(
            [{"surface": "cognitive_traces", "passed": False, "error": "boom"}],
            no_jev=True,
        )

    assert report.rollback_trigger is True or (
        report.proposal_packet is None or report.proposal_packet.status != "PROPOSED"
    )
    for eff in recorded_effects:
        assert eff.get("effective") is False


def test_compile_scars_from_findings_graveyard_only_never_effective(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    recorded_effects: list[dict[str, Any]] = []

    def _capture_effect(**kwargs: Any) -> dict[str, Any]:
        recorded_effects.append(dict(kwargs))
        return dict(kwargs)

    # Prose-only finding with no synthesizable code/AST pattern -> graveyard entry only
    findings = [
        {
            "verdict": "FAIL",
            "severity": "P1",
            "title": "Ambiguous prose finding without concrete pattern",
            "reason": "Something felt slow in general",
            "counterexample": "",
            "affected_paths": [],
        }
    ]
    with patch(
        "fractalpus.rsi.scar_compiler._emit_rsi_decision_effect",
        side_effect=_capture_effect,
    ):
        receipt = compile_scars_from_findings(
            findings,
            repo_root=tmp_path,
            source_pr="#1",
            wave_id="wave-1",
            offline=True,
            use_3gear=False,
        )

    assert receipt["promoted_count"] == 0
    assert receipt["compiled_tablets_count"] == 0
    for eff in recorded_effects:
        assert eff.get("effective") is False
        assert eff.get("state") != "effective"


# ---------------------------------------------------------------------------
# (c) Crash-Resumable RSILoopStateV1 & Generation CAS
# ---------------------------------------------------------------------------


def test_loop_state_crash_recovery_and_cas_conflict(tmp_path: Path) -> None:
    state_path = tmp_path / DEFAULT_LOOP_STATE_REL_PATH

    # Commit generation 1 (OBSERVE) and generation 2 (DIAGNOSE)
    s1 = advance_loop_state(state_path, next_phase=RSILoopPhase.OBSERVE, cycle_id="c1")
    assert s1.generation == 1
    assert s1.phase == RSILoopPhase.OBSERVE

    s2 = advance_loop_state(state_path, next_phase=RSILoopPhase.DIAGNOSE, cycle_id="c1")
    assert s2.generation == 2
    assert s2.phase == RSILoopPhase.DIAGNOSE

    # Simulate mid-transition crash during atomic write: on-disk state must remain at gen 2
    with (
        patch(
            "fractalpus.rsi.autonomous_loop_state._atomic_write_json",
            side_effect=OSError("simulated_power_loss"),
        ),
        pytest.raises(OSError, match="simulated_power_loss"),
    ):
        advance_loop_state(state_path, next_phase=RSILoopPhase.DISPATCH, cycle_id="c1")

    recovered, q_receipt = load_loop_state(state_path)
    assert q_receipt is None
    assert recovered.generation == 2
    assert recovered.phase == RSILoopPhase.DIAGNOSE

    # Stale CAS write (using s1 with generation=1 when disk is at generation=2) must fail
    with pytest.raises(StateGenerationConflictError):
        save_loop_state_cas(s1, state_path)

    # Valid CAS write at expected_generation=2 succeeds and bumps to generation=3
    s3 = save_loop_state_cas(recovered, state_path, expected_generation=2)
    assert s3.generation == 3


# ---------------------------------------------------------------------------
# (d) Anti-Pendulum Quarantine (fractalpus/rsi/autonomous_loop_state.py)
# ---------------------------------------------------------------------------


def test_anti_pendulum_quarantine_exponential_backoff() -> None:
    assert BACKOFF_SCHEDULE_SECONDS == (900, 3600, 14400)
    state = RSILoopStateV1()
    fp = "scar-flap-001"
    glob = "fractalpus/rsi/loop.py"
    base_ts = 1_700_000_000.0

    # 1st oscillation in 24h -> not quarantined yet
    r1 = record_scar_oscillation(state, scar_fingerprint=fp, touched_glob=glob, now_ts=base_ts)
    assert r1["oscillation_count_24h"] == 1
    assert r1["quarantined"] is False
    assert is_scar_quarantined(state, scar_fingerprint=fp, touched_glob=glob, now_ts=base_ts + 1) is False

    # 2nd oscillation in 24h -> QUARANTINE with 900s (15m) backoff
    r2 = record_scar_oscillation(
        state, scar_fingerprint=fp, touched_glob=glob, now_ts=base_ts + 60.0
    )
    assert r2["oscillation_count_24h"] == 2
    assert r2["quarantined"] is True
    assert r2["backoff_seconds"] == 900
    assert state.phase == RSILoopPhase.QUARANTINE
    assert is_scar_quarantined(state, scar_fingerprint=fp, touched_glob=glob, now_ts=base_ts + 500.0) is True
    assert is_scar_quarantined(state, scar_fingerprint=fp, touched_glob=glob, now_ts=base_ts + 1000.0) is False

    # 3rd oscillation -> 3600s (60m) backoff
    r3 = record_scar_oscillation(
        state, scar_fingerprint=fp, touched_glob=glob, now_ts=base_ts + 1100.0
    )
    assert r3["quarantined"] is True
    assert r3["backoff_seconds"] == 3600

    # 4th oscillation -> 14400s (4h) backoff
    r4 = record_scar_oscillation(
        state, scar_fingerprint=fp, touched_glob=glob, now_ts=base_ts + 5000.0
    )
    assert r4["quarantined"] is True
    assert r4["backoff_seconds"] == 14400


# ---------------------------------------------------------------------------
# (e) Archive & Loop State Corruption Quarantine + Persistence Failure
# ---------------------------------------------------------------------------


def test_corrupt_loop_state_and_archive_quarantined_and_persist_failure_reported(
    tmp_path: Path,
) -> None:
    # 1. Corrupt loop_state.json -> quarantined with receipt, never silently deleted
    state_path = tmp_path / DEFAULT_LOOP_STATE_REL_PATH
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{corrupt json!!!", encoding="utf-8")

    fresh_state, receipt = load_loop_state(state_path)
    assert fresh_state.generation == 0
    assert receipt is not None
    assert receipt["status"] == "quarantined"
    q_path = Path(receipt["quarantine_path"])
    assert q_path.is_file()
    assert q_path.read_text(encoding="utf-8") == "{corrupt json!!!"
    assert not state_path.exists()

    # 2. Corrupt RSI archive JSON -> quarantined to .quarantine + .receipt.json
    archive_path = tmp_path / ".ops" / "rsi" / "archive.json"
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    archive_path.write_text("NOT_JSON_ARCHIVE", encoding="utf-8")

    archive = _load_or_create_archive(MapElitesArchive3D, archive_path)
    arch_receipt = getattr(archive, "_quarantine_receipt", None)
    assert isinstance(arch_receipt, dict)
    arch_q_path = Path(arch_receipt["quarantine_path"])
    assert arch_q_path.is_file()
    assert arch_q_path.read_text(encoding="utf-8") == "NOT_JSON_ARCHIVE"
    assert Path(f"{arch_q_path}.receipt.json").is_file()

    # Verify _save_archive_atomic detects stale generation CAS mismatch
    _save_archive_atomic(archive, archive_path, expected_generation=0)
    with pytest.raises(RuntimeError, match="archive_cas_generation_mismatch"):
        _save_archive_atomic(archive, archive_path, expected_generation=0)

    # 3. Archive persistence failure sets archive_persisted=False + archive_persist_error
    daemon = ShadowRSIDaemon(repo_root=tmp_path)
    with patch(
        "fractalpus.rsi.daemon._save_archive_atomic",
        side_effect=RuntimeError("disk_full_simulated"),
    ):
        report = daemon.run_cycle(
            None,
            generations=1,
            archive_path=archive_path,
            output_dir=tmp_path / ".ops" / "rsi" / "out",
        )
    assert report.archive_persisted is False
    assert "disk_full_simulated" in report.archive_persist_error
    assert report.to_dict()["archive_persisted"] is False
    assert "disk_full_simulated" in report.to_dict()["archive_persist_error"]


# ---------------------------------------------------------------------------
# (f) Verified Rule Retirement (fractalpus/rsi/retire.py)
# ---------------------------------------------------------------------------


def test_verified_rule_retirement_fail_closed_and_pass_with_negative_control(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    doc_path = tmp_path / "docs" / "rules.md"
    doc_path.parent.mkdir(parents=True, exist_ok=True)
    original_text = (
        "# Rules\n"
        "- [RULE-42] Never use bare except. Expiry: 2025-01-01\n"
        "- [RULE-43] Keep tests deterministic.\n"
    )
    doc_path.write_text(original_text, encoding="utf-8")

    # 1. Missing canary -> fail-closed
    res_missing = execute_verified_rule_retirement(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        target_path=doc_path,
        rule_marker="[RULE-42]",
        superseding_gate="scripts/s0_bare_except_gate.py",
    )
    assert res_missing["retired"] is False
    assert res_missing["canary_verified"] is False
    assert doc_path.read_text(encoding="utf-8") == original_text

    # 2. Failing canary (gate returns exit code 0, failing to catch synthetic violation) -> fail-closed
    res_fail = execute_verified_rule_retirement(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        target_path=doc_path,
        rule_marker="[RULE-42]",
        superseding_gate="scripts/s0_bare_except_gate.py",
        canary_command=[sys.executable, "-c", "raise SystemExit(0)"],
    )
    assert res_fail["retired"] is False
    assert res_fail["canary_verified"] is False
    assert doc_path.read_text(encoding="utf-8") == original_text

    # 3. Passing negative-control canary (gate exits non-zero, catching synthetic violation) -> retires rule
    res_pass = execute_verified_rule_retirement(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        target_path=doc_path,
        rule_marker="[RULE-42]",
        superseding_gate="scripts/s0_bare_except_gate.py",
        canary_command=[sys.executable, "-c", "import sys; sys.stderr.write('caught'); raise SystemExit(1)"],
    )
    assert res_pass["retired"] is True
    assert res_pass["canary_verified"] is True
    assert res_pass["removed_count"] == 1
    updated_text = doc_path.read_text(encoding="utf-8")
    assert "[RULE-42]" not in updated_text
    assert "[RULE-43]" in updated_text


# ---------------------------------------------------------------------------
# (g) Live Jev Triage & Organ Wiring (fractalpus/autopilot/subsystems/rsi_living.py)
# ---------------------------------------------------------------------------


def test_rsi_living_tick_live_triage_default_opt_out_and_loop_state_advance(
    tmp_path: Path,
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    triage_calls: list[bool] = []

    def _spy_triage(scars: list[dict[str, Any]], *, live: bool = False) -> list[dict[str, Any]]:
        triage_calls.append(bool(live))
        return list(scars)

    with patch.object(rsi_living, "triage_scars", side_effect=_spy_triage):
        # Default when not dry_run -> live=True, and advances .ops/rsi/loop_state.json
        r_live = rsi_living.run_rsi_living_tick(tmp_path, dry_run=False)
        assert r_live["live_triage"] is True
        assert triage_calls[-1] is True
        state_path = tmp_path / DEFAULT_LOOP_STATE_REL_PATH
        assert state_path.is_file()
        loaded, q_rec = load_loop_state(state_path)
        assert q_rec is None
        assert loaded.generation >= 2
        assert loaded.phase in {RSILoopPhase.DIAGNOSE, RSILoopPhase.DISPATCH}

        # Explicit live_triage=False opt-out is honored
        r_opt_out = rsi_living.run_rsi_living_tick(tmp_path, dry_run=False, live_triage=False)
        assert r_opt_out["live_triage"] is False
        assert triage_calls[-1] is False

        # dry_run=True defaults live_triage to False
        r_dry = rsi_living.run_rsi_living_tick(tmp_path, dry_run=True)
        assert r_dry["live_triage"] is False
        assert triage_calls[-1] is False
