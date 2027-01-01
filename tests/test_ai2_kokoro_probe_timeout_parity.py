"""Behavioral tests for Kokoro probe timeout parity and explicit FRACTALPUS_KOKORO_PYTHON handling."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.podcast import accelerator_discovery as ad
from fractalpus.podcast import kokoro_driver as kd


def _fake_completed(payload: dict[str, Any], returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["python"],
        returncode=returncode,
        stdout=json.dumps(payload),
        stderr=stderr,
    )


def _healthy_payload(py_path: str, *, deep: bool) -> dict[str, Any]:
    if not deep:
        return {
            "python": py_path,
            "kokoro": True,
            "soundfile": True,
            "torch": True,
            "mlx_audio": False,
            "kokoro_onnx": False,
            "probe_mode": "find_spec",
        }
    return {
        "python": py_path,
        "kokoro": True,
        "soundfile": True,
        "torch": True,
        "mlx_audio": False,
        "kokoro_onnx": False,
        "cuda_available": True,
        "cuda_verified": True,
        "device_count": 1,
        "mps_available": False,
        "mlx_available": False,
        "gpu_name": "Test GPU",
        "probe_errors": {},
        "probe_mode": "deep_import",
    }


def test_timeout_policy_parity_and_env_override() -> None:
    assert ad.DEEP_PROBE_TIMEOUT_S >= 60.0
    assert kd._DEEP_PROBE_TIMEOUT_S == ad.DEEP_PROBE_TIMEOUT_S
    assert kd._PROBE_TIMEOUT_S == ad.PROBE_TIMEOUT_S
    assert kd.resolve_probe_timeout_s is ad.resolve_probe_timeout_s

    assert ad.resolve_probe_timeout_s(deep_import=False, env={}) == ad.PROBE_TIMEOUT_S
    assert ad.resolve_probe_timeout_s(deep_import=True, env={}) == ad.DEEP_PROBE_TIMEOUT_S

    # Env override honored
    override_env = {ad.PROBE_TIMEOUT_ENV_VAR: "120.5"}
    assert ad.resolve_probe_timeout_s(deep_import=False, env=override_env) == 120.5
    assert ad.resolve_probe_timeout_s(deep_import=True, env=override_env) == 120.5

    # Explicit argument takes precedence over env override
    assert ad.resolve_probe_timeout_s(deep_import=True, timeout_s=75.0, env=override_env) == 75.0

    # Invalid/non-positive env values ignored gracefully
    for bad in ("", "not-a-number", "0", "-5", "nan", "inf"):
        bad_env = {ad.PROBE_TIMEOUT_ENV_VAR: bad}
        assert ad.resolve_probe_timeout_s(deep_import=True, env=bad_env) == ad.DEEP_PROBE_TIMEOUT_S
        assert ad.resolve_probe_timeout_s(deep_import=False, env=bad_env) == ad.PROBE_TIMEOUT_S


def test_cold_import_timeout_diagnostic_and_headroom(tmp_path: Path) -> None:
    py = tmp_path / "fake_python"
    py.write_text("#!/bin/sh\n", encoding="utf-8")

    observed_timeouts: list[float] = []

    def _timeout_probe(cand: Path, *, timeout_s: float | None = None, deep_import: bool = False) -> dict[str, Any] | None:
        observed_timeouts.append(float(timeout_s or 0.0))
        if not deep_import:
            return _healthy_payload(str(cand), deep=False)
        raise subprocess.TimeoutExpired(cmd=[str(cand)], timeout=float(timeout_s or 0.0))

    runtime = ad.discover_accelerator_runtime(
        candidates=[py],
        probe_fn=_timeout_probe,
        env={ad.PROBE_TIMEOUT_ENV_VAR: "95"},
    )
    assert runtime["available"] is False
    assert runtime["deep_probe_timeout_s"] == 95.0
    assert observed_timeouts == [95.0, 95.0]
    assert len(runtime["rejected_candidates"]) == 1
    rej = runtime["rejected_candidates"][0]
    assert rej["stage"] == "deep_import"
    assert rej["reason"] == "timeout"
    assert rej["timeout_s"] == 95.0


def test_probe_cache_reuses_receipt_and_invalidates_on_stat_or_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ad.clear_probe_cache()
    py = tmp_path / "cached_python"
    py.write_text("v1", encoding="utf-8")

    calls = 0

    def _fake_run(cmd: list[str], *, timeout: float, use_macos_env: bool = False) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return _fake_completed(_healthy_payload(str(py), deep=True))

    monkeypatch.setattr(ad, "run_probe_subprocess", _fake_run)

    first = ad.probe_python_interpreter(py, deep_import=True)
    second = ad.probe_python_interpreter(py, deep_import=True)
    assert first is not None and second is not None
    assert first["gpu_name"] == "Test GPU"
    assert calls == 1

    # Invalidate by changing file size/mtime
    py.write_text("v2-longer-content", encoding="utf-8")
    os.utime(py, (py.stat().st_atime + 2, py.stat().st_mtime + 2))
    third = ad.probe_python_interpreter(py, deep_import=True)
    assert third is not None
    assert calls == 2

    # Invalidate via clear_probe_cache()
    ad.clear_probe_cache()
    fourth = ad.probe_python_interpreter(py, deep_import=True)
    assert fourth is not None
    assert calls == 3


def test_explicit_kokoro_python_prioritized_and_validated(tmp_path: Path) -> None:
    explicit_py = tmp_path / "explicit_python"
    other_py = tmp_path / "other_python"
    explicit_py.write_text("#!/bin/sh\n", encoding="utf-8")
    other_py.write_text("#!/bin/sh\n", encoding="utf-8")

    seen: list[str] = []

    def _probe(cand: Path, *, timeout_s: float | None = None, deep_import: bool = False) -> dict[str, Any] | None:
        seen.append(str(cand))
        return _healthy_payload(str(cand), deep=deep_import)

    runtime = ad.discover_accelerator_runtime(
        candidates=[other_py],
        probe_fn=_probe,
        env={"FRACTALPUS_KOKORO_PYTHON": str(explicit_py)},
    )
    assert runtime["available"] is True
    assert runtime["python"] == str(explicit_py.resolve())
    assert runtime["explicit_python"] == str(explicit_py.resolve())
    assert runtime["explicit_python_error"] is None
    assert seen[0] == str(explicit_py.resolve())


def test_invalid_explicit_kokoro_python_fails_with_actionable_error(tmp_path: Path) -> None:
    missing_py = tmp_path / "does_not_exist_python"
    cue_path = tmp_path / "cue.json"
    cue_path.write_text(json.dumps({"chapters": []}), encoding="utf-8")
    out_dir = tmp_path / "out"

    runtime = kd.discover_kokoro_runtime(
        candidates=[],
        env={"FRACTALPUS_KOKORO_PYTHON": str(missing_py)},
    )
    assert runtime["available"] is False
    assert runtime["explicit_python"] == str(missing_py.resolve(strict=False))
    assert "does not exist" in str(runtime["explicit_python_error"])
    assert any(
        r.get("explicit_env") is True
        and r.get("env_var") == "FRACTALPUS_KOKORO_PYTHON"
        and r.get("reason") == "not_found"
        for r in runtime["rejected_candidates"]
    )

    with pytest.raises(RuntimeError) as exc_info:
        kd.run_kokoro_batch(
            cue_path,
            out_dir,
            candidates=[],
            env={"FRACTALPUS_KOKORO_PYTHON": str(missing_py)},
        )
    msg = str(exc_info.value)
    assert "FRACTALPUS_KOKORO_PYTHON" in msg
    assert "does not exist" in msg
    assert "Set FRACTALPUS_KOKORO_PYTHON" not in msg


def test_explicit_kokoro_python_timeout_in_run_kokoro_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    explicit_py = tmp_path / "slow_python"
    explicit_py.write_text("#!/bin/sh\n", encoding="utf-8")
    cue_path = tmp_path / "cue.json"
    cue_path.write_text(json.dumps({"chapters": []}), encoding="utf-8")
    out_dir = tmp_path / "out"

    def _timeout_runner(cmd: list[str], *, timeout: float, use_macos_env: bool = False) -> subprocess.CompletedProcess[str]:
        if "find_spec" in cmd[2]:
            return _fake_completed(_healthy_payload(str(explicit_py), deep=False))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

    monkeypatch.setattr(kd, "_run_subprocess", _timeout_runner)

    with pytest.raises(RuntimeError) as exc_info:
        kd.run_kokoro_batch(
            cue_path,
            out_dir,
            candidates=[],
            env={
                "FRACTALPUS_KOKORO_PYTHON": str(explicit_py),
                ad.PROBE_TIMEOUT_ENV_VAR: "70",
            },
        )
    msg = str(exc_info.value)
    assert "FRACTALPUS_KOKORO_PYTHON" in msg
    assert "timed out" in msg
    assert "70s" in msg
