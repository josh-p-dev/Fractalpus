from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.native_cutover import blood_s0_fastpath, circuit_breaker
from fractalpus.native_cutover.circuit_breaker import (
    FATAL_ERROR_CATEGORIES,
    NON_FATAL_ERROR_CATEGORIES,
    CircuitState,
    NativeCircuitBreaker,
    suppress_native_cutover_ledger,
)


class _ManualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "disabled")
    blood_s0_fastpath.clear_fastpath_caches()


def test_closed_open_half_open_closed_recovery_lifecycle(tmp_path: Path) -> None:
    clock = _ManualClock(1000.0)
    cb = NativeCircuitBreaker(
        tmp_path / "breaker.json",
        failure_threshold=2,
        cooldown_seconds=60.0,
        clock=clock,
    )
    target = "blood_s0.skip_dirs"

    with suppress_native_cutover_ledger():
        assert cb.allow_native(target) is True
        st = cb.record_failure(target, "boom-1", error_category="execution")
        assert st.state == CircuitState.CLOSED
        assert st.failure_count == 1
        assert cb.allow_native(target) is True

        st = cb.record_failure(target, "boom-2", error_category="timeout")
        assert st.state == CircuitState.OPEN
        assert st.failure_count == 2
        assert st.opened_at_epoch == 1000.0
        assert cb.last_engine == "python_fallback"
        assert len(cb.last_receipt_sha256) == 64

        # Still inside cooldown window -> blocked.
        clock.advance(59.9)
        assert cb.allow_native(target) is False

        # Cooldown elapsed -> transitions OPEN -> HALF_OPEN and acquires single probe.
        clock.advance(0.2)
        assert cb.allow_native(target) is True
        half_state = cb.get_state(target)
        assert half_state.state == CircuitState.HALF_OPEN
        assert half_state.probe_in_flight is True

        # Concurrent second caller blocked while probe is in flight.
        assert cb.allow_native(target) is False

        # Probe succeeds -> transitions HALF_OPEN -> CLOSED.
        recovered = cb.record_success(target)
        assert recovered.state == CircuitState.CLOSED
        assert recovered.failure_count == 0
        assert recovered.opened_at_epoch is None
        assert recovered.probe_in_flight is False
        assert recovered.last_success_epoch == clock.now
        assert cb.allow_native(target) is True


def test_half_open_probe_failure_retrips_to_open(tmp_path: Path) -> None:
    clock = _ManualClock(2000.0)
    cb = NativeCircuitBreaker(
        tmp_path / "breaker.json",
        failure_threshold=1,
        cooldown_seconds=30.0,
        clock=clock,
    )
    target = "blood_s0.hygiene_fast"

    with suppress_native_cutover_ledger():
        st = cb.record_failure(target, "crash-1", error_category="crash")
        assert st.state == CircuitState.OPEN

        clock.advance(31.0)
        assert cb.allow_native(target) is True
        assert cb.get_state(target).state == CircuitState.HALF_OPEN

        retripped = cb.record_failure(target, "probe-failed", error_category="infra_error")
        assert retripped.state == CircuitState.OPEN
        assert retripped.probe_in_flight is False
        assert retripped.opened_at_epoch == clock.now
        assert cb.allow_native(target) is False


@pytest.mark.parametrize("category", sorted(NON_FATAL_ERROR_CATEGORIES))
def test_non_fatal_categories_do_not_trip_breaker(tmp_path: Path, category: str) -> None:
    clock = _ManualClock(3000.0)
    cb = NativeCircuitBreaker(
        tmp_path / "breaker.json",
        failure_threshold=1,
        cooldown_seconds=30.0,
        clock=clock,
    )
    target = f"nonfatal.{category}"

    with suppress_native_cutover_ledger():
        st = cb.record_failure(target, f"ignored-{category}", error_category=category)
        assert st.state == CircuitState.CLOSED
        assert st.failure_count == 0
        assert cb.allow_native(target) is True


@pytest.mark.parametrize("category", sorted(FATAL_ERROR_CATEGORIES))
def test_fatal_categories_trip_breaker(tmp_path: Path, category: str) -> None:
    clock = _ManualClock(4000.0)
    cb = NativeCircuitBreaker(
        tmp_path / "breaker.json",
        failure_threshold=1,
        cooldown_seconds=30.0,
        clock=clock,
    )
    target = f"fatal.{category}"

    with suppress_native_cutover_ledger():
        st = cb.record_failure(target, f"fatal-{category}", error_category=category)
        assert st.state == CircuitState.OPEN
        assert st.failure_count == 1
        assert cb.allow_native(target) is False


def test_blood_s0_fastpath_fallback_telemetry_and_cache_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_paths = ["src/app.py", "node_modules/pkg/index.js", ".git/config"]

    res_disabled = blood_s0_fastpath.filter_paths_batch(
        sample_paths,
        prefer_native=False,
    )
    assert res_disabled["backend"] == "python"
    assert res_disabled["fallback_reason"] == "prefer_native_disabled"
    assert res_disabled["native_available"] is False
    assert isinstance(res_disabled["elapsed_ms"], float)
    assert res_disabled["kept"] == ["src/app.py"]
    assert res_disabled["skipped_count"] == 2

    res_small = blood_s0_fastpath.filter_paths_batch(
        sample_paths,
        prefer_native=True,
        force_native=False,
    )
    assert res_small["backend"] == "python"
    assert res_small["fallback_reason"] == "below_min_batch"
    assert res_small["native_available"] is False

    monkeypatch.setattr(blood_s0_fastpath, "_resolve_native_bin", lambda **_: None)
    res_missing = blood_s0_fastpath.filter_paths_batch(
        sample_paths,
        prefer_native=True,
        force_native=True,
    )
    assert res_missing["backend"] == "python"
    assert res_missing["fallback_reason"] == "native_unavailable"
    assert res_missing["native_available"] is False

    # Simulate native binary present but failing to execute -> records native_exec_error.
    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_text("", encoding="utf-8")
    monkeypatch.setattr(blood_s0_fastpath, "_resolve_native_bin", lambda **_: fake_bin)

    def _raise_os_error(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("cannot exec")

    monkeypatch.setattr(blood_s0_fastpath, "run_hidden", _raise_os_error)
    res_err = blood_s0_fastpath.filter_paths_batch(
        sample_paths,
        prefer_native=True,
        force_native=True,
    )
    assert res_err["backend"] == "python"
    assert res_err["native_available"] is True
    assert res_err["fallback_reason"] == "native_exec_error"

    # After clearing caches, a working native mock succeeds and reports native telemetry.
    blood_s0_fastpath.clear_fastpath_caches()

    def _fake_ok(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[str(fake_bin), "skip-dirs", "--json"],
            returncode=0,
            stdout=json.dumps({"kept": ["src/app.py"], "skipped_count": 2}),
            stderr="",
        )

    monkeypatch.setattr(blood_s0_fastpath, "run_hidden", _fake_ok)
    res_native = blood_s0_fastpath.filter_paths_batch(
        sample_paths,
        prefer_native=True,
        force_native=True,
    )
    assert res_native["backend"] == "native"
    assert res_native["native_available"] is True
    assert res_native["fallback_reason"] is None
    assert isinstance(res_native["elapsed_ms"], float)

    # Hygiene fastpath telemetry on unavailable native binary.
    monkeypatch.setattr(blood_s0_fastpath, "_resolve_native_bin", lambda **_: None)
    hyg = blood_s0_fastpath.scan_diff_batch_fast(
        [{"path": "src/ok.py", "content": "x = 1\n"}],
        prefer_native=True,
    )
    assert hyg["ok"] is True
    assert hyg["backend"] == "python"
    assert hyg["fallback_reason"] == "native_unavailable"
    assert hyg["native_available"] is False
    assert isinstance(hyg["elapsed_ms"], float)


def test_no_invented_caps_or_raw_popup_subprocesses() -> None:
    forbidden_cap_tokens = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_")
    for mod in (circuit_breaker, blood_s0_fastpath):
        source = Path(mod.__file__).read_text(encoding="utf-8")
        for token in forbidden_cap_tokens:
            assert token not in source, f"Found forbidden cap token {token!r} in {mod.__file__}"

    cb_src = Path(circuit_breaker.__file__).read_text(encoding="utf-8")
    fp_src = Path(blood_s0_fastpath.__file__).read_text(encoding="utf-8")
    assert "windows_silent_subprocess_kwargs" in cb_src
    assert "run_hidden(" in fp_src
