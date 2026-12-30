"""P46-1 (#5280) tests for Pure-Blood S0 cutover_oracle_s0 circuit-breaker & parity gate."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
    TargetBreakerState,
    discover_cutover_oracle_s0_binary,
    evaluate_breaker_transition_s0,
    suppress_native_cutover_ledger,
)
from fractalpus.native_cutover.oracle_gate import (
    OracleCutoverGate,
    ParityDiffReceipt,
    evaluate_shadow_parity_s0,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_REPO_ROOT = Path(__file__).resolve().parents[1]


class _ManualClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _assert_sha256_hex(value: str) -> None:
    assert isinstance(value, str) and _HEX64_RE.match(value), (
        f"Expected 64-hex sha256 receipt, got {value!r}"
    )


def _native_bin_or_skip() -> Path:
    bin_path = discover_cutover_oracle_s0_binary(_REPO_ROOT)
    if bin_path is None:
        pytest.skip("cutover_oracle_s0 binary not built in this environment")
    return bin_path


# ---------------------------------------------------------------------------
# 1. Real runtime / binary entrypoint & discovery
# ---------------------------------------------------------------------------


def test_discovery_honors_disable_tokens_and_explicit_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for token in ("0", "disabled", "off", "DISABLED", "Off"):
        monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", token)
        assert discover_cutover_oracle_s0_binary(_REPO_ROOT) is None

    fake_bin = tmp_path / "cutover_oracle_s0.exe"
    fake_bin.write_bytes(b"placeholder")
    monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", str(fake_bin))
    assert discover_cutover_oracle_s0_binary(_REPO_ROOT) == fake_bin

    monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", str(tmp_path / "missing.exe"))
    assert discover_cutover_oracle_s0_binary(_REPO_ROOT) is None


def test_live_native_binary_health_entrypoint() -> None:
    bin_path = _native_bin_or_skip()
    proc = subprocess.run(
        [str(bin_path), "health"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=5.0,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload.get("ok") is True
    assert payload.get("crate") == "cutover_oracle_s0"
    caps = payload.get("capabilities")
    assert isinstance(caps, list)
    assert "breaker_transition" in caps
    assert "parity_diff" in caps


# ---------------------------------------------------------------------------
# 2. Circuit-breaker state machine under BOTH blood_s0 and python_fallback
# ---------------------------------------------------------------------------


def _run_breaker_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str,
) -> dict[str, object]:
    if mode == "python_fallback":
        monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "disabled")
        expected_engine = "python_fallback"
    elif mode == "blood_s0":
        bin_path = _native_bin_or_skip()
        monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", str(bin_path))
        expected_engine = "blood_s0"
    else:
        raise ValueError(f"unknown mode: {mode}")

    clock = _ManualClock(1_700_000_000.0)
    state_path = tmp_path / f"breaker_{mode}.json"
    breaker = NativeCircuitBreaker(
        state_path,
        failure_threshold=2,
        cooldown_seconds=30.0,
        clock=clock,
    )
    target = "hooks"
    trace: dict[str, object] = {}

    with suppress_native_cutover_ledger():
        # Initial CLOSED allows native execution
        allow0 = breaker.allow_native(target)
        assert allow0 is True
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["allow0"] = allow0

        # Non-fatal error categories must be ignored
        st_nonfatal = breaker.record_failure(
            target, "policy_denied_check", error_category="validation"
        )
        assert st_nonfatal.state == CircuitState.CLOSED
        assert st_nonfatal.failure_count == 0
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["after_nonfatal"] = (st_nonfatal.state.value, st_nonfatal.failure_count)

        # Transient lock contention must be ignored
        st_lock = breaker.record_failure(
            target, "breaker_lock_timeout while acquiring", error_category="execution"
        )
        assert st_lock.state == CircuitState.CLOSED
        assert st_lock.failure_count == 0
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["after_transient_lock"] = (st_lock.state.value, st_lock.failure_count)

        # 1st fatal failure -> stays CLOSED (failure_count == 1)
        st_f1 = breaker.record_failure(target, "timeout_1", error_category="timeout")
        assert st_f1.state == CircuitState.CLOSED
        assert st_f1.failure_count == 1
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["after_f1"] = (st_f1.state.value, st_f1.failure_count)

        # 2nd fatal failure -> transitions CLOSED -> OPEN
        st_f2 = breaker.record_failure(target, "crash_2", error_category="crash")
        assert st_f2.state == CircuitState.OPEN
        assert st_f2.failure_count == 2
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["after_f2"] = (st_f2.state.value, st_f2.failure_count)

        # OPEN before cooldown denies native execution
        clock.advance(10.0)
        allow_open = breaker.allow_native(target)
        assert allow_open is False
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["allow_open"] = allow_open

        # Cooldown elapsed -> OPEN -> HALF_OPEN, first probe allowed (probe_in_flight=True)
        clock.advance(25.0)
        allow_probe1 = breaker.allow_native(target)
        assert allow_probe1 is True
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        st_half = breaker.get_state(target)
        assert st_half.state == CircuitState.HALF_OPEN
        assert st_half.probe_in_flight is True
        trace["allow_probe1"] = (allow_probe1, st_half.state.value, st_half.probe_in_flight)

        # Second concurrent caller while probe_in_flight=True is denied
        allow_probe2 = breaker.allow_native(target)
        assert allow_probe2 is False
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["allow_probe2"] = allow_probe2

        # Probe failure -> HALF_OPEN -> OPEN
        st_probe_fail = breaker.record_failure(target, "probe_failed", error_category="execution")
        assert st_probe_fail.state == CircuitState.OPEN
        assert st_probe_fail.probe_in_flight is False
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["after_probe_fail"] = (st_probe_fail.state.value, st_probe_fail.probe_in_flight)

        # Advance past cooldown again -> HALF_OPEN -> record_success -> CLOSED
        clock.advance(35.0)
        assert breaker.allow_native(target) is True
        st_recovered = breaker.record_success(target)
        assert st_recovered.state == CircuitState.CLOSED
        assert st_recovered.failure_count == 0
        assert st_recovered.probe_in_flight is False
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["after_recovery"] = (
            st_recovered.state.value,
            st_recovered.failure_count,
            st_recovered.probe_in_flight,
        )

        # trip_open / immediate_open -> immediately OPEN
        st_tripped = breaker.trip_open(target, "parity_drift_detected")
        assert st_tripped.state == CircuitState.OPEN
        assert st_tripped.immediate_open is True
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["after_trip_open"] = (st_tripped.state.value, st_tripped.immediate_open)

        # reset(target) -> back to CLOSED
        breaker.reset(target)
        st_reset = breaker.get_state(target)
        assert st_reset.state == CircuitState.CLOSED
        assert st_reset.failure_count == 0
        assert st_reset.immediate_open is False
        assert breaker.last_engine == expected_engine
        _assert_sha256_hex(breaker.last_receipt_sha256)
        trace["after_reset"] = (
            st_reset.state.value,
            st_reset.failure_count,
            st_reset.immediate_open,
        )

    return trace


@pytest.mark.parametrize("mode", ["python_fallback", "blood_s0"])
def test_circuit_breaker_state_machine_both_engines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _run_breaker_lifecycle(tmp_path, monkeypatch, mode=mode)


def test_circuit_breaker_blood_s0_and_python_fallback_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_path = _native_bin_or_skip()
    py_trace = _run_breaker_lifecycle(tmp_path, monkeypatch, mode="python_fallback")
    monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", str(bin_path))
    s0_trace = _run_breaker_lifecycle(tmp_path, monkeypatch, mode="blood_s0")
    assert s0_trace == py_trace


def test_evaluate_breaker_transition_s0_direct_invocation() -> None:
    bin_path = _native_bin_or_skip()
    initial = TargetBreakerState(target="bus_comms")
    res = evaluate_breaker_transition_s0(
        action="record_failure",
        target="bus_comms",
        now_epoch=1_700_000_000.0,
        failure_threshold=1,
        cooldown_seconds=60.0,
        state=initial,
        reason="native_crash",
        immediate_open=False,
        error_category="crash",
        binary_path=bin_path,
    )
    assert res is not None
    assert res.get("ok") is True
    assert res.get("engine") == "blood_s0"
    _assert_sha256_hex(str(res.get("receipt_sha256", "")))
    next_state = TargetBreakerState.from_dict(res["state"])
    assert next_state.state == CircuitState.OPEN
    assert next_state.failure_count == 1


# ---------------------------------------------------------------------------
# 3. Shadow-vs-primary parity diffing & fallback tripwire
# ---------------------------------------------------------------------------


def _sample_matching_pairs() -> list[dict[str, object]]:
    return [
        {
            "vector_id": "v_allow_01",
            "baseline_exit_code": 0,
            "baseline_verdict": "allow",
            "baseline_ok": True,
            "candidate_exit_code": 0,
            "candidate_verdict": "allow",
            "candidate_ok": True,
        },
        {
            "vector_id": "v_deny_02",
            "baseline_exit_code": 2,
            "baseline_verdict": "deny",
            "baseline_ok": True,
            "candidate_exit_code": 2,
            "candidate_verdict": "deny",
            "candidate_ok": True,
        },
    ]


def _sample_mismatching_pairs() -> list[dict[str, object]]:
    return [
        {
            "vector_id": "v_ok_01",
            "baseline_exit_code": 0,
            "baseline_verdict": "allow",
            "baseline_ok": True,
            "candidate_exit_code": 0,
            "candidate_verdict": "allow",
            "candidate_ok": True,
        },
        {
            "vector_id": "v_drift_02",
            "baseline_exit_code": 2,
            "baseline_verdict": "deny",
            "baseline_ok": True,
            "candidate_exit_code": 0,
            "candidate_verdict": "allow",
            "candidate_ok": True,
        },
    ]


@pytest.mark.parametrize("mode", ["python_fallback", "blood_s0"])
def test_shadow_parity_and_tripwire_both_engines(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode == "python_fallback":
        monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "disabled")
        expected_engine = "python_fallback"
    else:
        bin_path = _native_bin_or_skip()
        monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", str(bin_path))
        expected_engine = "blood_s0"

    gate = OracleCutoverGate(_REPO_ROOT)

    # 100% match -> exact_match=True, fallback_triggered=False
    r_ok = gate.evaluate_shadow_parity("hooks", _sample_matching_pairs())
    assert isinstance(r_ok, ParityDiffReceipt)
    assert r_ok.ok is True
    assert r_ok.engine == expected_engine
    assert r_ok.total == 2
    assert r_ok.passed == 2
    assert r_ok.mismatches == 0
    assert r_ok.parity_rate == pytest.approx(1.0)
    assert r_ok.exact_match is True
    assert r_ok.fallback_triggered is False
    assert r_ok.mismatched_vector_ids == ()
    assert r_ok.tripwire_reason in {"parity_ok", "ok"}
    _assert_sha256_hex(r_ok.receipt_sha256)

    # Mismatch -> exact_match=False, fallback_triggered=True, mismatched_vector_ids populated
    r_drift = evaluate_shadow_parity_s0("hooks", _sample_mismatching_pairs())
    assert r_drift.ok is True
    assert r_drift.engine == expected_engine
    assert r_drift.total == 2
    assert r_drift.passed == 1
    assert r_drift.mismatches == 1
    assert r_drift.parity_rate == pytest.approx(0.5)
    assert r_drift.exact_match is False
    assert r_drift.fallback_triggered is True
    assert "v_drift_02" in r_drift.mismatched_vector_ids
    _assert_sha256_hex(r_drift.receipt_sha256)

    # Empty pairs -> fallback_triggered=True
    trip = gate.evaluate_fallback_tripwire("hooks", [])
    assert trip["triggered"] is True
    assert trip["engine"] == expected_engine
    assert "empty" in str(trip["reason"]).lower()
    _assert_sha256_hex(str(trip["receipt_sha256"]))


def test_shadow_parity_blood_s0_and_python_fallback_engine_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_path = _native_bin_or_skip()

    for pairs in (_sample_matching_pairs(), _sample_mismatching_pairs(), []):
        monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "disabled")
        py_rec = evaluate_shadow_parity_s0("hooks", pairs)
        assert py_rec.engine == "python_fallback"
        _assert_sha256_hex(py_rec.receipt_sha256)

        monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", str(bin_path))
        s0_rec = evaluate_shadow_parity_s0("hooks", pairs)
        assert s0_rec.engine == "blood_s0"
        _assert_sha256_hex(s0_rec.receipt_sha256)

        assert s0_rec.total == py_rec.total
        assert s0_rec.passed == py_rec.passed
        assert s0_rec.mismatches == py_rec.mismatches
        assert s0_rec.parity_rate == pytest.approx(py_rec.parity_rate)
        assert s0_rec.exact_match == py_rec.exact_match
        assert s0_rec.fallback_triggered == py_rec.fallback_triggered
        assert s0_rec.mismatched_vector_ids == py_rec.mismatched_vector_ids
