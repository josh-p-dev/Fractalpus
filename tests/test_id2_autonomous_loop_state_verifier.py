"""Behavioral tests for RSI autonomous loop-state transition & snapshot verifier."""

from __future__ import annotations

import hashlib

import pytest

from fractalpus.rsi.autonomous_loop_state import (
    SCHEMA_VERSION as STATE_SCHEMA_VERSION,
)
from fractalpus.rsi.autonomous_loop_state import (
    VALID_PHASES,
    RSILoopPhase,
    RSILoopStateV1,
    record_scar_oscillation,
)
from fractalpus.rsi.autonomous_loop_state_verifier import (
    ALLOWED_PHASE_TRANSITIONS,
    DIGEST_FIELD,
    SHA384_HEX_LEN,
    build_recovery_snapshot,
    compute_snapshot_sha384,
    is_valid_sha384_hex,
    sha384_canonical_json,
    verify_phase_transition,
    verify_recovery_snapshot,
    verify_snapshot_sequence,
    verify_snapshot_sha384,
)


def _sample_quarantine_entry(
    *,
    scar_fingerprint: str = "scar-abc",
    touched_glob: str = "fractalpus/rsi/*.py",
    at_ts: float = 1000.0,
    until_ts: float = 1900.0,
) -> dict[str, object]:
    return {
        "scar_fingerprint": scar_fingerprint,
        "touched_glob": touched_glob,
        "quarantine_count": 1,
        "backoff_seconds": 900,
        "quarantined_at_ts": at_ts,
        "quarantine_until_ts": until_ts,
        "oscillation_count_24h": 2,
    }


def _sample_state(
    *,
    generation: int = 1,
    phase: str = RSILoopPhase.OBSERVE,
    history: list[dict[str, object]] | None = None,
    quarantined_scars: dict[str, dict[str, object]] | None = None,
) -> RSILoopStateV1:
    return RSILoopStateV1(
        schema_version=STATE_SCHEMA_VERSION,
        generation=generation,
        phase=phase,
        cycle_id="cycle-01",
        updated_utc="2027-01-01T00:00:00Z",
        scar_oscillations={},
        quarantined_scars=quarantined_scars or {},
        last_transition_receipt={},
        history=history or [],
    )


def test_allowed_phase_transitions_covers_all_valid_phases() -> None:
    assert set(ALLOWED_PHASE_TRANSITIONS.keys()) == set(VALID_PHASES)
    for phase in VALID_PHASES:
        assert RSILoopPhase.QUARANTINE in ALLOWED_PHASE_TRANSITIONS[phase]
    assert RSILoopPhase.OBSERVE in ALLOWED_PHASE_TRANSITIONS[RSILoopPhase.QUARANTINE]
    assert RSILoopPhase.QUARANTINE in ALLOWED_PHASE_TRANSITIONS[RSILoopPhase.QUARANTINE]


def test_verify_phase_transition_allows_pipeline_and_quarantine() -> None:
    pipeline = [
        (RSILoopPhase.OBSERVE, RSILoopPhase.DIAGNOSE),
        (RSILoopPhase.DIAGNOSE, RSILoopPhase.DISPATCH),
        (RSILoopPhase.DISPATCH, RSILoopPhase.CI_VERIFY),
        (RSILoopPhase.CI_VERIFY, RSILoopPhase.AUTO_RELEASE),
        (RSILoopPhase.AUTO_RELEASE, RSILoopPhase.CANARY_HOTSWAP),
        (RSILoopPhase.CANARY_HOTSWAP, RSILoopPhase.DELTA_MEASURE),
        (RSILoopPhase.DELTA_MEASURE, RSILoopPhase.AUTO_RETIRE),
        (RSILoopPhase.AUTO_RETIRE, RSILoopPhase.OBSERVE),
        (RSILoopPhase.DISPATCH, RSILoopPhase.QUARANTINE),
        (RSILoopPhase.QUARANTINE, RSILoopPhase.OBSERVE),
    ]
    for gen, (src, dst) in enumerate(pipeline):
        res = verify_phase_transition(src, dst, prev_generation=gen, next_generation=gen + 1)
        assert res["ok"] is True, f"Expected {src} -> {dst} to pass: {res}"


def test_verify_phase_transition_rejects_illegal_and_unknown_phases() -> None:
    illegal = verify_phase_transition(RSILoopPhase.OBSERVE, RSILoopPhase.AUTO_RETIRE)
    assert illegal["ok"] is False
    assert "illegal_phase_transition" in illegal["error_codes"]

    q_skip = verify_phase_transition(RSILoopPhase.QUARANTINE, RSILoopPhase.AUTO_RELEASE)
    assert q_skip["ok"] is False
    assert "illegal_phase_transition" in q_skip["error_codes"]

    bad_from = verify_phase_transition("NOPE", RSILoopPhase.OBSERVE)
    assert bad_from["ok"] is False
    assert "unknown_from_phase" in bad_from["error_codes"]

    bad_to = verify_phase_transition(RSILoopPhase.OBSERVE, 123)
    assert bad_to["ok"] is False
    assert "unknown_to_phase" in bad_to["error_codes"]


@pytest.mark.parametrize(
    ("prev_gen", "next_gen", "expected_code"),
    [
        (2, 2, "generation_regression"),
        (3, 1, "generation_regression"),
        (-1, 1, "invalid_generation"),
        (False, 1, "invalid_generation"),
        (1, True, "invalid_generation"),
        ("1", 2, "invalid_generation"),
    ],
)
def test_verify_phase_transition_rejects_generation_regressions(
    prev_gen: object, next_gen: object, expected_code: str
) -> None:
    res = verify_phase_transition(
        RSILoopPhase.OBSERVE,
        RSILoopPhase.DIAGNOSE,
        prev_generation=prev_gen,
        next_generation=next_gen,
    )
    assert res["ok"] is False
    assert expected_code in res["error_codes"]


def test_sha384_length_derived_dynamically_and_tamper_detection() -> None:
    assert SHA384_HEX_LEN == hashlib.sha384().digest_size * 2

    state = _sample_state(generation=1, phase=RSILoopPhase.DIAGNOSE)
    snap = state.to_recovery_snapshot()
    assert snap[DIGEST_FIELD] == compute_snapshot_sha384(snap)
    assert is_valid_sha384_hex(snap[DIGEST_FIELD])
    assert verify_snapshot_sha384(snap)["ok"] is True

    # Key order invariance
    reordered = {k: snap[k] for k in reversed(list(snap.keys()))}
    assert verify_snapshot_sha384(reordered)["ok"] is True
    assert sha384_canonical_json({"b": 2, "a": 1}) == sha384_canonical_json({"a": 1, "b": 2})

    # Tampered payload
    tampered = dict(snap)
    tampered["cycle_id"] = "cycle-tampered"
    res_tampered = verify_snapshot_sha384(tampered)
    assert res_tampered["ok"] is False
    assert res_tampered["error_code"] == "digest_mismatch"

    # Uppercase digest rejected
    upper = dict(snap)
    upper[DIGEST_FIELD] = str(snap[DIGEST_FIELD]).upper()
    assert verify_snapshot_sha384(upper)["error_code"] == "uppercase_digest"

    # Truncated digest rejected
    trunc = dict(snap)
    trunc[DIGEST_FIELD] = str(snap[DIGEST_FIELD])[:-4]
    assert verify_snapshot_sha384(trunc)["error_code"] == "invalid_digest_length"

    # Non-hex digest rejected
    non_hex = dict(snap)
    non_hex[DIGEST_FIELD] = "z" * SHA384_HEX_LEN
    assert verify_snapshot_sha384(non_hex)["error_code"] == "malformed_digest"

    # Non-string digest rejected
    non_str = dict(snap)
    non_str[DIGEST_FIELD] = 12345
    assert verify_snapshot_sha384(non_str)["error_code"] == "non_string_digest"

    # Missing digest rejected
    missing = {k: v for k, v in snap.items() if k != DIGEST_FIELD}
    assert verify_snapshot_sha384(missing)["error_code"] == "missing_digest"


def test_verify_recovery_snapshot_quarantine_metadata_rules() -> None:
    # Empty quarantined_scars in QUARANTINE phase must fail
    empty_q = build_recovery_snapshot(_sample_state(generation=2, phase=RSILoopPhase.QUARANTINE))
    rep_empty = verify_recovery_snapshot(empty_q)
    assert rep_empty["ok"] is False
    assert "empty_quarantine_metadata" in rep_empty["error_codes"]

    # Real record_scar_oscillation flow produces a valid QUARANTINE snapshot
    state = _sample_state(generation=2, phase=RSILoopPhase.DISPATCH)
    record_scar_oscillation(state, scar_fingerprint="scar-1", touched_glob="a/*.py", now_ts=1000.0)
    record_scar_oscillation(state, scar_fingerprint="scar-1", touched_glob="a/*.py", now_ts=1010.0)
    assert state.phase == RSILoopPhase.QUARANTINE
    valid_q = build_recovery_snapshot(state)
    assert verify_recovery_snapshot(valid_q)["ok"] is True

    # Invalid window (until < at) must fail
    bad_window = build_recovery_snapshot(
        _sample_state(
            generation=3,
            phase=RSILoopPhase.QUARANTINE,
            quarantined_scars={"k": _sample_quarantine_entry(at_ts=2000.0, until_ts=1000.0)},
        )
    )
    rep_bad_window = verify_recovery_snapshot(bad_window)
    assert rep_bad_window["ok"] is False
    assert "invalid_quarantine_window" in rep_bad_window["error_codes"]


def test_verify_recovery_snapshot_checks_structure_and_history() -> None:
    bad_hist = build_recovery_snapshot(
        _sample_state(
            generation=1,
            phase=RSILoopPhase.DIAGNOSE,
            history=[
                {"from_phase": RSILoopPhase.OBSERVE, "to_phase": RSILoopPhase.AUTO_RETIRE},
            ],
        )
    )
    rep = verify_recovery_snapshot(bad_hist)
    assert rep["ok"] is False
    assert "illegal_phase_transition" in rep["error_codes"]

    missing_keys = {"schema_version": STATE_SCHEMA_VERSION, "phase": RSILoopPhase.OBSERVE}
    rep_missing = verify_recovery_snapshot(missing_keys)
    assert rep_missing["ok"] is False
    assert "missing_snapshot_keys" in rep_missing["error_codes"]


def test_verify_snapshot_sequence_detects_cross_snapshot_regressions() -> None:
    s1 = build_recovery_snapshot(_sample_state(generation=1, phase=RSILoopPhase.OBSERVE))
    s2 = build_recovery_snapshot(_sample_state(generation=2, phase=RSILoopPhase.DIAGNOSE))
    s3 = build_recovery_snapshot(_sample_state(generation=3, phase=RSILoopPhase.DISPATCH))
    assert verify_snapshot_sequence([s1, s2, s3])["ok"] is True

    s_bad_edge = build_recovery_snapshot(_sample_state(generation=3, phase=RSILoopPhase.AUTO_RELEASE))
    rep_edge = verify_snapshot_sequence([s1, s2, s_bad_edge])
    assert rep_edge["ok"] is False
    assert "illegal_phase_transition" in rep_edge["error_codes"]

    s_bad_gen = build_recovery_snapshot(_sample_state(generation=2, phase=RSILoopPhase.DISPATCH))
    rep_gen = verify_snapshot_sequence([s1, s2, s_bad_gen])
    assert rep_gen["ok"] is False
    assert "generation_regression" in rep_gen["error_codes"]
