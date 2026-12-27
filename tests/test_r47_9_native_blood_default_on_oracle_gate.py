"""R47.9 behavioral + live NativeParetoOracle tests for Blood-native default-on cutover."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.capability_discovery import _read_ledger_summary_fast
from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
)
from fractalpus.native_cutover.ledger import (
    DEFAULT_PYTHON_BASELINE_MS,
    capability_id_for,
    record_native_invocation,
    summarize_native_ledger,
)
from fractalpus.native_cutover.oracle_gate import (
    HOOKS_BUCKET_A_VECTOR_COUNT,
    BloodAutopilotParetoAdapter,
    BloodBusCommsParetoAdapter,
    BloodHooksParetoAdapter,
    CutoverGateSummary,
    OracleCutoverGate,
    TargetGateReport,
    compile_native_target,
    discover_blood_compiler,
    inspect_autopilot_formal_proofs,
)


# ---------------------------------------------------------------------------
# 1. NativeCircuitBreaker behavioral tests
# ---------------------------------------------------------------------------


def test_circuit_breaker_closed_normal_operation(tmp_path: Path) -> None:
    state_path = tmp_path / "cb_state.json"
    now = [1000.0]
    cb = NativeCircuitBreaker(
        state_path,
        failure_threshold=3,
        cooldown_seconds=60.0,
        clock=lambda: now[0],
    )

    assert cb.allow_native("hooks") is True
    cb.record_failure("hooks", "transient_timeout")
    cb.record_failure("hooks", "transient_timeout")
    mid_state = cb.get_state("hooks")
    assert mid_state.state == CircuitState.CLOSED
    assert mid_state.failure_count == 2
    assert cb.allow_native("hooks") is True

    after_ok = cb.record_success("hooks")
    assert after_ok.state == CircuitState.CLOSED
    assert after_ok.failure_count == 0
    assert after_ok.last_success_epoch == 1000.0
    assert cb.allow_native("hooks") is True


def test_circuit_breaker_threshold_trip_opens_on_third_failure(tmp_path: Path) -> None:
    state_path = tmp_path / "cb_state.json"
    now = [2000.0]
    cb = NativeCircuitBreaker(
        state_path,
        failure_threshold=3,
        cooldown_seconds=120.0,
        clock=lambda: now[0],
    )

    cb.record_failure("hooks", "err_1")
    assert cb.allow_native("hooks") is True
    cb.record_failure("hooks", "err_2")
    assert cb.allow_native("hooks") is True

    tripped = cb.record_failure("hooks", "err_3")
    assert tripped.state == CircuitState.OPEN
    assert tripped.failure_count == 3
    assert tripped.last_failure_reason == "err_3"
    assert tripped.opened_at_epoch == 2000.0
    assert tripped.immediate_open is False
    assert cb.allow_native("hooks") is False


def test_circuit_breaker_instant_tamper_and_trip_open(tmp_path: Path) -> None:
    state_path = tmp_path / "cb_state.json"
    now = [3000.0]
    cb = NativeCircuitBreaker(
        state_path,
        failure_threshold=5,
        cooldown_seconds=300.0,
        clock=lambda: now[0],
    )

    tamper = cb.record_failure("hooks", "tamper", immediate_open=True)
    assert tamper.state == CircuitState.OPEN
    assert tamper.immediate_open is True
    assert tamper.last_failure_reason == "tamper"
    assert cb.allow_native("hooks") is False

    abi = cb.trip_open("bus_comms", "abi_mismatch")
    assert abi.state == CircuitState.OPEN
    assert abi.immediate_open is True
    assert abi.last_failure_reason == "abi_mismatch"
    assert cb.allow_native("bus_comms") is False


def test_circuit_breaker_cooldown_half_open_recovery_and_reopen(tmp_path: Path) -> None:
    state_path = tmp_path / "cb_state.json"
    now = [4000.0]
    cb = NativeCircuitBreaker(
        state_path,
        failure_threshold=2,
        cooldown_seconds=30.0,
        clock=lambda: now[0],
    )

    cb.record_failure("hooks", "f1")
    cb.record_failure("hooks", "f2")
    assert cb.allow_native("hooks") is False

    # Still within cooldown
    now[0] = 4029.9
    assert cb.allow_native("hooks") is False

    # Advance past cooldown: first caller gets HALF_OPEN probe slot
    now[0] = 4030.0
    assert cb.allow_native("hooks") is True
    half = cb.get_state("hooks")
    assert half.state == CircuitState.HALF_OPEN
    assert half.probe_in_flight is True

    # Second concurrent caller is blocked while probe is in flight
    assert cb.allow_native("hooks") is False

    # Probe failure while HALF_OPEN re-opens immediately
    reopened = cb.record_failure("hooks", "probe_failed")
    assert reopened.state == CircuitState.OPEN
    assert reopened.probe_in_flight is False
    assert reopened.opened_at_epoch == 4030.0
    assert cb.allow_native("hooks") is False

    # Advance past cooldown again and recover via record_success
    now[0] = 4065.0
    assert cb.allow_native("hooks") is True
    assert cb.get_state("hooks").state == CircuitState.HALF_OPEN
    assert cb.allow_native("hooks") is False

    recovered = cb.record_success("hooks")
    assert recovered.state == CircuitState.CLOSED
    assert recovered.failure_count == 0
    assert recovered.probe_in_flight is False
    assert recovered.opened_at_epoch is None
    assert cb.allow_native("hooks") is True


@pytest.mark.parametrize(
    "bad_content",
    [
        "{not valid json",
        '["not", "an", "object"]',
        "42",
        '{"targets": "not-a-dict"}',
    ],
)
def test_circuit_breaker_corrupt_state_file_fails_closed(
    tmp_path: Path, bad_content: str
) -> None:
    state_path = tmp_path / "cb_corrupt.json"
    state_path.write_text(bad_content, encoding="utf-8")
    cb = NativeCircuitBreaker(state_path)

    assert cb.allow_native("hooks") is False
    assert cb.corrupt_state_file is True

    state = cb.get_state("hooks")
    assert state.state == CircuitState.OPEN
    assert state.last_failure_reason == "corrupt_state_file"
    assert cb.corrupt_state_file is True


def test_circuit_breaker_atomic_persistence_across_instances(tmp_path: Path) -> None:
    state_path = tmp_path / "shared_cb.json"
    now = [5000.0]

    writer = NativeCircuitBreaker(
        state_path,
        failure_threshold=2,
        cooldown_seconds=100.0,
        clock=lambda: now[0],
    )
    reader = NativeCircuitBreaker(
        state_path,
        failure_threshold=2,
        cooldown_seconds=100.0,
        clock=lambda: now[0],
    )

    writer.record_failure("hooks", "first")
    assert reader.get_state("hooks").failure_count == 1
    assert reader.allow_native("hooks") is True

    writer.record_failure("hooks", "second")
    assert reader.get_state("hooks").state == CircuitState.OPEN
    assert reader.allow_native("hooks") is False

    # No leftover temporary files from atomic replace
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".cb_")]
    assert leftovers == []


# ---------------------------------------------------------------------------
# 2. Capability ledger tests
# ---------------------------------------------------------------------------


def test_ledger_native_success_emits_invoked_and_effective(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    res = record_native_invocation(
        tmp_path,
        target="hooks",
        phase="runtime",
        used_native=True,
        elapsed_ms=4.5,
        binary_sha256="a" * 64,
        ledger_path=ledger_path,
    )

    assert res["capability_id"] == capability_id_for("hooks") == "native_blood_hooks"
    assert res["used_native"] is True
    assert len(res["events"]) == 2

    evt_invoked, evt_effective = res["events"]
    assert evt_invoked["state"] == "invoked"
    assert evt_effective["state"] == "effective"
    detail = evt_effective["detail"]
    assert detail["target"] == "hooks"
    assert detail["phase"] == "runtime"
    assert detail["native_ms"] == pytest.approx(4.5, abs=1e-3)
    assert detail["python_baseline_ms"] == pytest.approx(
        DEFAULT_PYTHON_BASELINE_MS["hooks"], abs=1e-3
    )
    assert detail["saved_ms"] == pytest.approx(
        DEFAULT_PYTHON_BASELINE_MS["hooks"] - 4.5, abs=1e-3
    )
    assert detail["binary_sha256"] == "a" * 64

    fast = _read_ledger_summary_fast(ledger_path)
    assert fast["invoked"] == 1
    assert fast["effective"] == 1

    summary = summarize_native_ledger(tmp_path, ledger_path=ledger_path)
    assert summary["invoked"] == 1
    assert summary["effective"] == 1
    assert summary["degraded"] == 0
    assert summary["total_saved_ms"] == pytest.approx(
        DEFAULT_PYTHON_BASELINE_MS["hooks"] - 4.5, abs=1e-3
    )


def test_ledger_fallback_emits_invoked_and_degraded_not_effective(
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    res = record_native_invocation(
        tmp_path,
        target="hooks",
        phase="runtime",
        used_native=False,
        elapsed_ms=55.0,
        binary_sha256="b" * 64,
        fallback_reason="circuit_open",
        ledger_path=ledger_path,
    )

    evt_invoked, evt_degraded = res["events"]
    assert evt_invoked["state"] == "invoked"
    assert evt_degraded["state"] == "degraded"
    assert evt_degraded["detail"]["fallback_reason"] == "circuit_open"
    assert evt_degraded["detail"]["saved_ms"] == 0.0

    summary = summarize_native_ledger(tmp_path, ledger_path=ledger_path)
    assert summary["invoked"] == 1
    assert summary["effective"] == 0
    assert summary["degraded"] == 1
    assert summary["total_saved_ms"] == 0.0
    assert summary["by_target"]["hooks"]["fallback_reasons"] == {"circuit_open": 1}

    fast = _read_ledger_summary_fast(ledger_path)
    assert fast["invoked"] == 1
    assert fast["effective"] == 0


def test_ledger_multi_target_aggregation(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    record_native_invocation(
        tmp_path,
        target="hooks",
        used_native=True,
        elapsed_ms=5.0,
        python_baseline_ms=60.0,
        ledger_path=ledger_path,
    )
    record_native_invocation(
        tmp_path,
        target="bus_comms",
        used_native=True,
        elapsed_ms=10.0,
        python_baseline_ms=85.0,
        ledger_path=ledger_path,
    )
    record_native_invocation(
        tmp_path,
        target="bus_comms",
        used_native=False,
        elapsed_ms=80.0,
        python_baseline_ms=85.0,
        fallback_reason="circuit_open",
        ledger_path=ledger_path,
    )
    record_native_invocation(
        tmp_path,
        target="autopilot",
        used_native=False,
        elapsed_ms=92.0,
        python_baseline_ms=90.0,
        fallback_reason="binary_missing",
        ledger_path=ledger_path,
    )

    summary = summarize_native_ledger(tmp_path, ledger_path=ledger_path)
    assert summary["invoked"] == 4
    assert summary["effective"] == 2
    assert summary["degraded"] == 2
    assert summary["total_saved_ms"] == pytest.approx(55.0 + 75.0, abs=1e-3)

    assert summary["by_target"]["hooks"]["saved_ms"] == pytest.approx(55.0, abs=1e-3)
    assert summary["by_target"]["hooks"]["fallback_reasons"] == {}
    assert summary["by_target"]["bus_comms"]["saved_ms"] == pytest.approx(
        75.0, abs=1e-3
    )
    assert summary["by_target"]["bus_comms"]["fallback_reasons"] == {
        "circuit_open": 1
    }
    assert summary["by_target"]["autopilot"]["saved_ms"] == 0.0
    assert summary["by_target"]["autopilot"]["fallback_reasons"] == {
        "binary_missing": 1
    }

    fast = _read_ledger_summary_fast(ledger_path)
    assert fast["invoked"] == 4
    assert fast["effective"] == 2


# ---------------------------------------------------------------------------
# 3. OracleCutoverGate unit / behavioral tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_key", ["BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"])
def test_discover_blood_compiler_respects_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_key: str
) -> None:
    fake_bin = tmp_path / "fake_blood_compiler.bin"
    fake_bin.write_bytes(b"fake")
    monkeypatch.delenv("BLOOD_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_BLOOD_BIN", raising=False)
    monkeypatch.setenv(env_key, str(fake_bin))

    found = discover_blood_compiler(REPO_ROOT)
    assert found is not None
    assert found.resolve() == fake_bin.resolve()


def test_hooks_adapter_loads_128_vectors_across_10_categories() -> None:
    adapter = BloodHooksParetoAdapter()
    vectors = adapter.load_vectors(REPO_ROOT)
    assert len(vectors) == HOOKS_BUCKET_A_VECTOR_COUNT == 128
    categories = {v.category for v in vectors}
    expected_categories = {
        "secret_prefixes",
        "forbidden_paths",
        "git_force_push",
        "git_no_verify_hooks",
        "git_direct_main_push",
        "recursive_deletes",
        "kill_robocopy_cul",
        "privacy_rail",
        "powershell_quoting_wrappers",
        "malformed_json_and_isolation",
    }
    assert expected_categories.issubset(categories)
    assert all(v.vector_id for v in vectors)


def test_inspect_autopilot_formal_proofs_static() -> None:
    result = inspect_autopilot_formal_proofs(REPO_ROOT, run_blood_test=False)
    assert result["ok"] is True
    assert result["proved_markers"] >= 4
    assert result["test_blocks"] >= 4
    assert result["blood_test_ran"] is False


def test_oracle_cutover_gate_evaluate_all_empty_fails_closed() -> None:
    gate = OracleCutoverGate(REPO_ROOT)
    summary = gate.evaluate_all({})
    assert isinstance(summary, CutoverGateSummary)
    assert summary.promoted is False
    assert "no_targets_provided" in summary.reasons
    assert summary.targets == {}
    assert summary.receipt_sha256


@pytest.mark.parametrize(
    ("raw_stdout", "expected_error"),
    [
        (b"{broken", "malformed_stdout"),
        (b"\xff\xfe", "invalid_utf8_stdout"),
        (b'{"decision": "allow", "x": NaN}', "malformed_stdout"),
        (b'{"decision": "yolo"}', "malformed_stdout"),
    ],
)
def test_hooks_adapter_normalize_rejects_malformed_stdout(
    tmp_path: Path, raw_stdout: bytes, expected_error: str
) -> None:
    from fractalpus.arena.native_adapters import ParityVector

    adapter = BloodHooksParetoAdapter()
    vec = ParityVector(vector_id="t", category="test", expected_decision="deny")
    outcome = adapter.normalize(0, raw_stdout, b"", vec, tmp_path)
    assert outcome.ok is False
    assert outcome.verdict == "malformed_stdout"
    assert outcome.verdict != "deny"
    assert outcome.error == expected_error


def test_hooks_adapter_normalize_accepts_valid_deny(tmp_path: Path) -> None:
    from fractalpus.arena.native_adapters import ParityVector

    adapter = BloodHooksParetoAdapter()
    vec = ParityVector(vector_id="t", category="test", expected_decision="deny")
    outcome = adapter.normalize(0, b'{"decision": "deny"}', b"", vec, tmp_path)
    assert outcome.ok is True
    assert outcome.verdict == "deny"
    assert outcome.error is None


# ---------------------------------------------------------------------------
# 3b. P0-2 domain-aware argv, P0-4 harness decision extraction, report fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("adapter_cls", "expected_domain", "expected_subcmd", "legacy_exe"),
    [
        (BloodHooksParetoAdapter, "hooks", "safety", "C:/bin/fractalpus-hooks.exe"),
        (
            BloodBusCommsParetoAdapter,
            "bus-comms",
            "status",
            "C:/bin/fractalpus-bus-comms.exe",
        ),
        (
            BloodAutopilotParetoAdapter,
            "autopilot",
            "scan",
            "C:/bin/fractalpus-autopilot.exe",
        ),
    ],
)
def test_build_candidate_cmd_domain_aware_argv(
    tmp_path: Path,
    adapter_cls: type[Any],
    expected_domain: str,
    expected_subcmd: str,
    legacy_exe: str,
) -> None:
    from fractalpus.arena.native_adapters import ParityVector

    adapter = adapter_cls()
    vec = ParityVector(vector_id="t", category="test")

    unified_cmd = adapter.build_candidate_cmd(
        "C:/bin/fractalpus-native.exe", tmp_path, vec
    )
    assert unified_cmd[0] == "C:/bin/fractalpus-native.exe"
    assert unified_cmd[1] == expected_domain
    assert unified_cmd[2] == expected_subcmd

    legacy_cmd = adapter.build_candidate_cmd(legacy_exe, tmp_path, vec)
    assert legacy_cmd[0] == legacy_exe
    assert legacy_cmd[1] == expected_subcmd
    assert expected_domain not in legacy_cmd[1:3]


@pytest.mark.parametrize(
    ("raw_stdout", "expected_decision", "expected_verdict", "expected_ok"),
    [
        (b'{"hookSpecificOutput": {"permissionDecision": "deny"}}', "deny", "deny", True),
        (b'{"permissionDecision": "deny"}', "deny", "deny", True),
        (b'{"hookSpecificOutput": {"decision": "block"}}', "deny", "deny", True),
        (
            b'{"decision": "allow", "hookSpecificOutput": {"permissionDecision": "deny"}}',
            "deny",
            "deny",
            True,
        ),
        (b'{"decision": "allow", "permissionDecision": "ask"}', "ask", "ask", True),
        (b"{}", "allow", "allow", True),
        (b"", "allow", "allow", True),
        (
            b'{"hookSpecificOutput": {"permissionDecision": "bogus"}}',
            "deny",
            "malformed_stdout",
            False,
        ),
        (b'{"permissionDecision": 123}', "deny", "malformed_stdout", False),
    ],
)
def test_hooks_adapter_normalize_p0_4_harness_decisions(
    tmp_path: Path,
    raw_stdout: bytes,
    expected_decision: str,
    expected_verdict: str,
    expected_ok: bool,
) -> None:
    from fractalpus.arena.native_adapters import ParityVector

    adapter = BloodHooksParetoAdapter()
    vec = ParityVector(vector_id="t", category="test", expected_decision=expected_decision)
    outcome = adapter.normalize(0, raw_stdout, b"", vec, tmp_path)
    assert outcome.verdict == expected_verdict
    assert outcome.ok is expected_ok


def test_target_gate_report_coverage_fields_roundtrip() -> None:
    report = TargetGateReport(
        target="hooks",
        candidate_path="fractalpus-native.exe",
        binary_sha256="a" * 64,
        verdict="REJECT",
        promoted=False,
        pareto_dominates=False,
        parity_passed=10,
        parity_total=12,
        parity_rate=10.0 / 12.0,
        parity_exact_match=False,
        python_p50_ms=40.0,
        native_p50_ms=5.0,
        speedup_p50=8.0,
        e_value=1.0,
        e_value_threshold=20.0,
        gate_decision="reject",
        receipt_sha256="b" * 64,
        reasons=("partial_vector_coverage",),
        verdict_dict={"verdict": "REJECT"},
        expected_vectors=128,
        partial_coverage=True,
        limit=12,
        passed_vectors=10,
        parity_mismatches=2,
    )
    data = report.to_dict()
    assert data["expected_vectors"] == 128
    assert data["partial_coverage"] is True
    assert data["limit"] == 12
    assert data["passed_vectors"] == 10
    assert data["parity_mismatches"] == 2

    restored = TargetGateReport.from_dict(data)
    assert restored.expected_vectors == 128
    assert restored.partial_coverage is True
    assert restored.limit == 12
    assert restored.passed_vectors == 10
    assert restored.parity_mismatches == 2

    # Backward-compatible deserialization when new fields are absent
    legacy_data = dict(data)
    for k in (
        "expected_vectors",
        "partial_coverage",
        "limit",
        "passed_vectors",
        "parity_mismatches",
    ):
        legacy_data.pop(k, None)
    legacy_restored = TargetGateReport.from_dict(legacy_data)
    assert legacy_restored.expected_vectors == 12
    assert legacy_restored.partial_coverage is False
    assert legacy_restored.limit is None
    assert legacy_restored.passed_vectors == 10
    assert legacy_restored.parity_mismatches == 2


def test_oracle_cutover_gate_rejects_partial_vector_coverage(
    compiled_native_binaries: dict[str, Path],
) -> None:
    gate = OracleCutoverGate(REPO_ROOT)
    report = gate.evaluate_target(
        "hooks",
        compiled_native_binaries["hooks"],
        limit=1,
        warmup_runs=0,
        measured_runs=1,
    )
    assert report.promoted is False
    assert "partial_vector_coverage" in report.reasons


def _synthetic_target_report(target: str, binary_sha: str) -> TargetGateReport:
    return TargetGateReport(
        target=target,
        candidate_path=f"fractalpus-{target}",
        binary_sha256=binary_sha,
        verdict="PROMOTE",
        promoted=True,
        pareto_dominates=True,
        parity_passed=4,
        parity_total=4,
        parity_rate=1.0,
        parity_exact_match=True,
        python_p50_ms=40.0,
        native_p50_ms=4.0,
        speedup_p50=10.0,
        e_value=64.0,
        e_value_threshold=20.0,
        gate_decision="promote",
        receipt_sha256=hashlib.sha256(f"{target}:verdict".encode("utf-8")).hexdigest(),
        reasons=("promoted",),
        verdict_dict={"verdict": "PROMOTE", "target": target},
    )


def test_verdict_receipt_roundtrip_tamper_and_hash_mismatch(tmp_path: Path) -> None:
    gate = OracleCutoverGate(REPO_ROOT)
    hooks_sha = "1" * 64
    bus_sha = "2" * 64
    summary = CutoverGateSummary(
        schema_version="1.0",
        release_tag="r47.9-test",
        commit_sha="deadbeef",
        evaluated_utc="2026-12-26T00:00:00.000Z",
        promoted=True,
        e_value_threshold=20.0,
        reasons=("all_targets_promoted",),
        targets={
            "hooks": _synthetic_target_report("hooks", hooks_sha),
            "bus_comms": _synthetic_target_report("bus_comms", bus_sha),
        },
        binary_hashes={"hooks": hooks_sha, "bus_comms": bus_sha},
    )

    receipt_path = tmp_path / "verdict_receipt.json"
    written = gate.write_verdict_receipt(summary, receipt_path)
    assert written == receipt_path.resolve()

    ok_res = gate.load_and_verify_verdict_receipt(
        receipt_path,
        expected_binary_hashes={"hooks": hooks_sha, "bus_comms": bus_sha},
    )
    assert ok_res["ok"] is True
    assert ok_res["promoted"] is True
    assert ok_res["receipt_sha256"] == summary.receipt_sha256

    # Wrong expected_binary_hashes fails closed
    wrong_hash_res = gate.load_and_verify_verdict_receipt(
        receipt_path,
        expected_binary_hashes={"hooks": "9" * 64, "bus_comms": bus_sha},
    )
    assert wrong_hash_res["ok"] is False
    assert wrong_hash_res["reason"].startswith("binary_hash_mismatch")

    # Tampering with JSON content fails receipt_sha256 verification
    tampered = json.loads(receipt_path.read_text(encoding="utf-8"))
    tampered["release_tag"] = "r47.9-tampered"
    tampered_path = tmp_path / "verdict_tampered.json"
    tampered_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

    tamper_res = gate.load_and_verify_verdict_receipt(tampered_path)
    assert tamper_res["ok"] is False
    assert tamper_res["reason"] == "receipt_sha256_mismatch"


# ---------------------------------------------------------------------------
# 4. REAL LIVE PAIRED NativeParetoOracle TESTS (fail loudly if Blood missing)
# ---------------------------------------------------------------------------


def _resolve_blood_compiler_or_skip(
    found: Path | None,
    *,
    require_env: str | None = None,
    path_blood: str | None = None,
) -> Path:
    raw_require = (
        os.environ.get("FRACTALPUS_REQUIRE_BLOOD", "")
        if require_env is None
        else require_env
    ).strip().lower()
    require_blood = raw_require not in ("", "0", "false", "no", "off")
    if found is None and not require_blood:
        on_path = shutil.which("blood") if path_blood is None else path_blood
        if not on_path:
            pytest.skip(
                "Blood compiler not installed in Python-only Fast gate runner "
                "(set FRACTALPUS_REQUIRE_BLOOD=1 to fail loudly)"
            )
    assert found is not None and found.is_file(), (
        "Blood compiler is required for live NativeParetoOracle tests; "
        "discover_blood_compiler(REPO_ROOT) returned None."
    )
    return found


@pytest.fixture(scope="session")
def blood_bin() -> Path:
    return _resolve_blood_compiler_or_skip(discover_blood_compiler(REPO_ROOT))


@pytest.fixture(scope="session")
def compiled_native_binaries(
    tmp_path_factory: pytest.TempPathFactory, blood_bin: Path
) -> dict[str, Path]:
    out_dir = tmp_path_factory.mktemp("r47_9_native_blood_bins")
    binaries: dict[str, Path] = {}
    for target in ("hooks", "bus_comms", "autopilot"):
        exe = compile_native_target(
            target,
            REPO_ROOT,
            out_dir,
            blood_bin=blood_bin,
        )
        assert exe.is_file(), f"Compiled binary missing for {target}: {exe}"
        binaries[target] = exe
    return binaries


@pytest.fixture(scope="session")
def live_eval_cache() -> dict[str, TargetGateReport]:
    return {}


def _get_or_eval_live_target(
    target: str,
    compiled_native_binaries: dict[str, Path],
    live_eval_cache: dict[str, TargetGateReport],
) -> TargetGateReport:
    if target not in live_eval_cache:
        gate = OracleCutoverGate(REPO_ROOT)
        live_eval_cache[target] = gate.evaluate_target(
            target,
            compiled_native_binaries[target],
        )
    return live_eval_cache[target]


def test_live_hooks_native_pareto_oracle(
    compiled_native_binaries: dict[str, Path],
    live_eval_cache: dict[str, TargetGateReport],
) -> None:
    report = _get_or_eval_live_target("hooks", compiled_native_binaries, live_eval_cache)
    print(f"HOOKS_LIVE_RESULT={json.dumps(report.to_dict(), sort_keys=True)}")

    assert report.verdict == "PROMOTE"
    assert report.promoted is True
    assert report.pareto_dominates is True
    assert report.parity_passed == 128
    assert report.parity_total == 128
    assert report.parity_exact_match is True
    assert report.e_value >= 20.0
    assert report.native_p50_ms <= BloodHooksParetoAdapter.thresholds.max_median_ms


def test_live_bus_comms_native_pareto_oracle(
    compiled_native_binaries: dict[str, Path],
    live_eval_cache: dict[str, TargetGateReport],
) -> None:
    report = _get_or_eval_live_target(
        "bus_comms", compiled_native_binaries, live_eval_cache
    )
    print(f"BUS_COMMS_LIVE_RESULT={json.dumps(report.to_dict(), sort_keys=True)}")

    assert report.verdict == "PROMOTE"
    assert report.promoted is True
    assert report.pareto_dominates is True
    assert report.parity_rate == 1.0
    assert report.parity_exact_match is True
    assert report.e_value >= 20.0


def test_live_autopilot_compile_and_proofs(
    compiled_native_binaries: dict[str, Path],
    blood_bin: Path,
) -> None:
    autopilot_exe = compiled_native_binaries["autopilot"]
    assert autopilot_exe.is_file()

    proc = subprocess.run(
        [str(autopilot_exe), "version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"autopilot version failed: {proc.stderr or proc.stdout}"

    proofs = inspect_autopilot_formal_proofs(
        REPO_ROOT, blood_bin=blood_bin, run_blood_test=False
    )
    assert proofs["ok"] is True

    summary: dict[str, Any] = {
        "exe_name": autopilot_exe.name,
        "version_rc": proc.returncode,
        "version_stdout": proc.stdout.strip(),
        "proofs": proofs,
    }
    print(f"AUTOPILOT_LIVE_RESULT={json.dumps(summary, sort_keys=True)}")


def test_live_verdict_receipt_attestation(
    tmp_path: Path,
    compiled_native_binaries: dict[str, Path],
    live_eval_cache: dict[str, TargetGateReport],
) -> None:
    hooks_report = _get_or_eval_live_target(
        "hooks", compiled_native_binaries, live_eval_cache
    )
    bus_report = _get_or_eval_live_target(
        "bus_comms", compiled_native_binaries, live_eval_cache
    )

    expected_hashes = {
        "hooks": hooks_report.binary_sha256,
        "bus_comms": bus_report.binary_sha256,
    }
    summary = CutoverGateSummary(
        schema_version="1.0",
        release_tag="r47.9-live",
        commit_sha="live",
        evaluated_utc="2026-12-26T00:00:00.000Z",
        promoted=bool(hooks_report.promoted and bus_report.promoted),
        e_value_threshold=20.0,
        reasons=("all_targets_promoted",),
        targets={"hooks": hooks_report, "bus_comms": bus_report},
        binary_hashes=expected_hashes,
    )

    gate = OracleCutoverGate(REPO_ROOT)
    receipt_path = tmp_path / "live_verdict_receipt.json"
    gate.write_verdict_receipt(summary, receipt_path)

    verified = gate.load_and_verify_verdict_receipt(
        receipt_path,
        expected_binary_hashes=expected_hashes,
    )
    assert verified["ok"] is True
    assert verified["promoted"] is True
    assert verified["receipt_sha256"] == summary.receipt_sha256
    print(f"RECEIPT_SHA256={verified['receipt_sha256']}")
