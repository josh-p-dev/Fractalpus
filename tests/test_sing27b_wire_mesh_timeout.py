"""Adversarial falsification tests for SING-27B (#9822): wire_mesh native timeout & breaker."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.octopus_mesh import wire_mesh
from fractalpus.octopus_mesh.wire_mesh import (
    dispatch_wire_frame,
    get_wire_mesh_native_circuit_state,
    invoke_wire_mesh_native,
    reset_wire_mesh_native_circuit,
    roundtrip_wire_frame,
)


@pytest.fixture(autouse=True)
def _clean_breaker_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_wire_mesh_native_circuit()
    for var in (
        "FRACTALPUS_WIRE_MESH_DISABLE_NATIVE",
        "FRACTALPUS_DISABLE_NATIVE_BLOOD",
        "FRACTALPUS_WIRE_MESH_USE_NATIVE",
        "FRACTALPUS_WIRE_MESH_NATIVE_TIMEOUT_S",
        "FRACTALPUS_WIRE_MESH_NATIVE_COOLDOWN_S",
        "FRACTALPUS_WIRE_MESH_NATIVE_FAILURE_THRESHOLD",
        "FRACTALPUS_WIRE_MESH_NATIVE_BIN",
        "FRACTALPUS_NATIVE_BIN",
    ):
        monkeypatch.delenv(var, raising=False)


def _fake_binary(tmp_path: Path) -> Path:
    exe = tmp_path / "fractalpus-native-fake.exe"
    exe.write_bytes(b"fake")
    return exe


def _sample_event() -> dict[str, Any]:
    return {
        "msg_type": "MESH_SYNC",
        "entity_id": "mesh:sing27b",
        "state_delta": {"status": "ok", "seq": 1},
    }


def test_timeout_triggers_clean_python_fallback_with_honest_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe = _fake_binary(tmp_path)
    monkeypatch.setenv("FRACTALPUS_WIRE_MESH_NATIVE_BIN", str(exe))

    calls = 0

    def _timeout_run(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout", 1.0))

    monkeypatch.setattr(wire_mesh.subprocess, "run", _timeout_run)

    res = dispatch_wire_frame(
        _sample_event(),
        repo_root=None,
        use_native=True,
        native_timeout_s=0.25,
        native_cooldown_s=30.0,
    )

    assert calls == 1
    assert res["ok"] is True
    assert res["roundtrip_verified"] is True
    assert res["wire_frame"]
    assert res["decoded"] is not None
    assert "fleet_bridge_result" in res
    assert "gh_bridge_result" in res
    assert "escalation_receipt" in res
    assert "routing_receipt" in res
    assert "organs_invoked" in res
    assert "ledger_events" in res
    assert "errors" in res

    tel = res["native_telemetry"]
    assert tel["used_native"] is False
    assert tel["fallback_reason"] == "timeout"
    assert tel["circuit_state"] == "closed"
    assert tel["consecutive_timeouts"] == 1
    assert tel["short_circuited"] is False
    assert tel["latency_ms"] >= 0.0


def test_repeated_timeouts_trip_breaker_and_short_circuit_without_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe = _fake_binary(tmp_path)
    monkeypatch.setenv("FRACTALPUS_WIRE_MESH_NATIVE_BIN", str(exe))

    calls = 0

    def _timeout_run(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout", 1.0))

    monkeypatch.setattr(wire_mesh.subprocess, "run", _timeout_run)

    # First two timeouts trip the default threshold (2) -> open.
    r1 = invoke_wire_mesh_native(["fwp3-validate", "!FWP3|a"], timeout_s=0.2, cooldown_s=60.0)
    r2 = invoke_wire_mesh_native(["fwp3-validate", "!FWP3|b"], timeout_s=0.2, cooldown_s=60.0)

    assert calls == 2
    assert r1["native_telemetry"]["circuit_state"] == "closed"
    assert r2["native_telemetry"]["circuit_state"] == "open"
    assert r2["native_telemetry"]["consecutive_timeouts"] == 2
    assert r2["native_telemetry"]["cooldown_remaining_s"] > 0.0

    # Subsequent calls MUST short-circuit immediately with ZERO subprocess invocations.
    t0 = time.perf_counter()
    for _ in range(5):
        r_open = roundtrip_wire_frame(
            _sample_event(),
            repo_root=None,
            use_native=True,
            native_cooldown_s=60.0,
        )
        assert r_open["ok"] is True
        assert r_open["roundtrip_verified"] is True
        tel = r_open["native_telemetry"]
        assert tel["used_native"] is False
        assert tel["fallback_reason"] == "circuit_open"
        assert tel["circuit_state"] == "open"
        assert tel["short_circuited"] is True
        assert tel["cooldown_remaining_s"] > 0.0
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert calls == 2
    assert elapsed_ms < 250.0

    snap = get_wire_mesh_native_circuit_state(cooldown_s=60.0)
    assert snap["circuit_state"] == "open"
    assert snap["total_native_calls"] == 2
    assert snap["total_short_circuits"] == 5


def test_cooldown_half_open_probe_closes_on_healthy_native_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe = _fake_binary(tmp_path)
    monkeypatch.setenv("FRACTALPUS_WIRE_MESH_NATIVE_BIN", str(exe))

    clock_val = 1000.0
    monkeypatch.setattr(wire_mesh.time, "monotonic", lambda: clock_val)

    should_succeed = False
    calls = 0

    def _run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        if not should_succeed:
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=1.0)
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps({"valid": True}).encode("utf-8"),
            stderr=b"",
        )

    monkeypatch.setattr(wire_mesh.subprocess, "run", _run)

    # Trip breaker open at t=1000.0 with cooldown=10.0.
    invoke_wire_mesh_native(["fwp3-validate", "f1"], failure_threshold=2, cooldown_s=10.0)
    invoke_wire_mesh_native(["fwp3-validate", "f2"], failure_threshold=2, cooldown_s=10.0)
    assert calls == 2
    assert get_wire_mesh_native_circuit_state(cooldown_s=10.0)["circuit_state"] == "open"

    # Still within cooldown -> short-circuit.
    clock_val = 1009.0
    mid = invoke_wire_mesh_native(["fwp3-validate", "f3"], failure_threshold=2, cooldown_s=10.0)
    assert calls == 2
    assert mid["native_telemetry"]["fallback_reason"] == "circuit_open"
    assert mid["native_telemetry"]["cooldown_remaining_s"] == pytest.approx(1.0)

    # Advance past cooldown -> breaker reports half_open and probes once.
    clock_val = 1010.5
    assert get_wire_mesh_native_circuit_state(cooldown_s=10.0)["circuit_state"] == "half_open"

    should_succeed = True
    recovered = invoke_wire_mesh_native(
        ["fwp3-validate", "f4"],
        failure_threshold=2,
        cooldown_s=10.0,
    )
    assert calls == 3
    assert recovered["ok"] is True
    assert recovered["used_native"] is True
    assert recovered["value"] == {"valid": True}
    tel = recovered["native_telemetry"]
    assert tel["used_native"] is True
    assert tel["circuit_state"] == "closed"
    assert tel["fallback_reason"] is None
    assert tel["consecutive_timeouts"] == 0
    assert tel["cooldown_remaining_s"] == 0.0


def test_half_open_probe_failure_reopens_breaker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe = _fake_binary(tmp_path)
    monkeypatch.setenv("FRACTALPUS_WIRE_MESH_NATIVE_BIN", str(exe))

    clock_val = 500.0
    monkeypatch.setattr(wire_mesh.time, "monotonic", lambda: clock_val)

    def _timeout(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=1.0)

    monkeypatch.setattr(wire_mesh.subprocess, "run", _timeout)

    invoke_wire_mesh_native(["fwp3-validate", "a"], failure_threshold=1, cooldown_s=5.0)
    assert get_wire_mesh_native_circuit_state(cooldown_s=5.0)["circuit_state"] == "open"

    # Past cooldown -> half-open probe fails -> immediately re-opens for another 5s.
    clock_val = 506.0
    probe = invoke_wire_mesh_native(["fwp3-validate", "b"], failure_threshold=1, cooldown_s=5.0)
    assert probe["used_native"] is False
    assert probe["native_telemetry"]["fallback_reason"] == "timeout"
    assert probe["native_telemetry"]["circuit_state"] == "open"
    assert probe["native_telemetry"]["cooldown_remaining_s"] == pytest.approx(5.0)


@pytest.mark.parametrize(
    ("stdout_bytes", "returncode", "expected_reason"),
    [
        (b"{not-json", 0, "malformed_output"),
        (b'{"score": NaN}', 0, "malformed_output"),
        (b'{"score": Infinity}', 0, "malformed_output"),
        (b'["array-not-object"]', 0, "malformed_output"),
        (b"", 0, "malformed_output"),
        (b"\xff\xfe\xfd", 0, "invalid_utf8"),
        (b'{"valid": false}', 1, "nonzero_exit"),
    ],
)
def test_bad_native_outputs_fail_closed_with_honest_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout_bytes: bytes,
    returncode: int,
    expected_reason: str,
) -> None:
    exe = _fake_binary(tmp_path)
    monkeypatch.setenv("FRACTALPUS_WIRE_MESH_NATIVE_BIN", str(exe))

    monkeypatch.setattr(
        wire_mesh.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=args[0],
            returncode=returncode,
            stdout=stdout_bytes,
            stderr=b"",
        ),
    )

    res = invoke_wire_mesh_native(["fwp3-validate", "!FWP3|bad"])
    assert res["ok"] is False
    assert res["used_native"] is False
    assert res["value"] is None
    assert res["native_telemetry"]["used_native"] is False
    assert res["native_telemetry"]["fallback_reason"] == expected_reason


def test_os_error_and_missing_binary_fail_closed_honestly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Missing binary.
    monkeypatch.setattr(wire_mesh.shutil, "which", lambda _name: None)
    missing = invoke_wire_mesh_native(
        ["fwp3-validate", "!FWP3|missing"],
        binary_path=tmp_path / "does-not-exist.exe",
    )
    assert missing["ok"] is False
    assert missing["used_native"] is False
    assert missing["native_telemetry"]["fallback_reason"] == "binary_missing"
    assert missing["native_telemetry"]["circuit_state"] == "closed"

    # OS error.
    exe = _fake_binary(tmp_path)
    monkeypatch.setenv("FRACTALPUS_WIRE_MESH_NATIVE_BIN", str(exe))

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise OSError("permission denied")

    monkeypatch.setattr(wire_mesh.subprocess, "run", _boom)
    os_err = invoke_wire_mesh_native(["fwp3-validate", "!FWP3|oserr"])
    assert os_err["ok"] is False
    assert os_err["used_native"] is False
    assert os_err["native_telemetry"]["fallback_reason"] == "os_error"


def test_env_opt_out_skips_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_WIRE_MESH_DISABLE_NATIVE", "1")
    called = False

    def _never(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("subprocess.run must not be called when opted out")

    monkeypatch.setattr(wire_mesh.subprocess, "run", _never)

    res = invoke_wire_mesh_native(["fwp3-validate", "!FWP3|optout"])
    assert called is False
    assert res["ok"] is False
    assert res["native_telemetry"]["fallback_reason"] == "env_opt_out"


def test_repo_root_none_writes_zero_files_on_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    exe = _fake_binary(tmp_path)
    monkeypatch.setenv("FRACTALPUS_WIRE_MESH_NATIVE_BIN", str(exe))

    def _timeout(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=0.1)

    monkeypatch.setattr(wire_mesh.subprocess, "run", _timeout)

    for _ in range(3):
        res = dispatch_wire_frame(
            _sample_event(),
            repo_root=None,
            use_native=True,
            native_timeout_s=0.1,
        )
        assert res["ok"] is True
        assert res["roundtrip_verified"] is True

    assert not (tmp_path / ".ops").exists()


def test_open_circuit_is_thread_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe = _fake_binary(tmp_path)
    monkeypatch.setenv("FRACTALPUS_WIRE_MESH_NATIVE_BIN", str(exe))

    def _timeout(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=0.1)

    monkeypatch.setattr(wire_mesh.subprocess, "run", _timeout)

    invoke_wire_mesh_native(["fwp3-validate", "1"], failure_threshold=1, cooldown_s=60.0)
    results: list[dict[str, Any]] = []
    lock = threading.Lock()

    def _worker() -> None:
        out = invoke_wire_mesh_native(["fwp3-validate", "w"], failure_threshold=1, cooldown_s=60.0)
        with lock:
            results.append(out)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(results) == 8
    assert all(r["native_telemetry"]["fallback_reason"] == "circuit_open" for r in results)
    assert all(r["native_telemetry"]["short_circuited"] is True for r in results)


def test_no_invented_caps_or_eta_or_bucket_a_leaks() -> None:
    source_path = Path(wire_mesh.__file__)
    text = source_path.read_text(encoding="utf-8")
    for banned in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_", "ETA:"):
        assert banned not in text, f"Forbidden token {banned!r} found in wire_mesh.py"
