"""Behavioral tests for BH-6C (#9491) live Native S0 cutover for `doctor --fast`."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.native_cutover.blood_s0_fastpath import run_doctor_fast_s0
from fractalpus.native_cutover.cutover_resolver_cell import (
    clear_resolver_caches,
    resolve_verified_ops_native_binary,
)


def _bin_name() -> str:
    return "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stage_ops_native(tmp_path: Path, payload: bytes, *, write_sums: bool = True, sums_digest: str | None = None) -> tuple[Path, str]:
    ops_native = tmp_path / ".ops" / "native"
    ops_native.mkdir(parents=True, exist_ok=True)
    bpath = ops_native / _bin_name()
    bpath.write_bytes(payload)
    digest = _sha256_bytes(payload)
    if write_sums:
        recorded = digest if sums_digest is None else sums_digest
        (ops_native / "fractalpus-native-SHA256SUMS.txt").write_text(
            f"{recorded}  {bpath.name}\n",
            encoding="utf-8",
        )
    return bpath, digest


def test_verified_native_doctor_fast_executes_under_15ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_resolver_caches()
    bpath, digest = _stage_ops_native(tmp_path, b"valid-native-binary-payload")
    calls: list[list[str]] = []

    def fake_run_hidden(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout=json.dumps({"ok": True, "mode": "native_s0", "checks": 4}),
            stderr="",
        )

    monkeypatch.setattr(
        "fractalpus.native_cutover.blood_s0_fastpath.run_hidden",
        fake_run_hidden,
    )

    ver = resolve_verified_ops_native_binary(repo_root=tmp_path)
    assert ver["verified"] is True
    assert ver["tampered"] is False
    assert ver["actual_sha256"] == digest
    assert ver["reason"] == "ok"

    receipt = run_doctor_fast_s0(repo_root=tmp_path)
    assert receipt["ok"] is True
    assert receipt["backend"] == "native"
    assert receipt["native_verified"] is True
    assert receipt["tampered"] is False
    assert receipt["sha256"] == digest
    assert receipt["fallback_reason"] is None
    assert receipt["binary_path"] == str(bpath)
    assert receipt["payload"]["mode"] == "native_s0"
    assert receipt["elapsed_ms"] < 15.0
    assert calls == [[str(bpath), "doctor", "--fast", "--json"]]


def test_missing_binary_falls_back_cleanly_to_python(tmp_path: Path) -> None:
    clear_resolver_caches()
    fallback_called = False

    def py_fallback() -> dict[str, Any]:
        nonlocal fallback_called
        fallback_called = True
        return {"ok": True, "mode": "python_doctor"}

    receipt = run_doctor_fast_s0(repo_root=tmp_path, python_fallback_fn=py_fallback)
    assert fallback_called is True
    assert receipt["ok"] is True
    assert receipt["backend"] == "python_fallback"
    assert receipt["native_verified"] is False
    assert receipt["tampered"] is False
    assert receipt["sha256"] is None
    assert receipt["fallback_reason"] == "binary_absent"
    assert receipt["payload"] == {"ok": True, "mode": "python_doctor"}


def test_tampered_binary_never_executes_and_falls_back_to_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_resolver_caches()
    bad_digest = _sha256_bytes(b"original-trusted-binary")
    _stage_ops_native(tmp_path, b"tampered-binary-bytes", sums_digest=bad_digest)

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Tampered native binary must never be executed")

    monkeypatch.setattr(
        "fractalpus.native_cutover.blood_s0_fastpath.run_hidden",
        fail_if_called,
    )

    receipt = run_doctor_fast_s0(repo_root=tmp_path)
    assert receipt["ok"] is True
    assert receipt["backend"] == "python_fallback"
    assert receipt["native_verified"] is False
    assert receipt["tampered"] is True
    assert receipt["sha256"] is None
    assert receipt["fallback_reason"] == "sha256_mismatch"


def test_missing_checksums_falls_back_without_executing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_resolver_caches()
    _stage_ops_native(tmp_path, b"unverified-binary", write_sums=False)

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Unverified native binary must never be executed")

    monkeypatch.setattr(
        "fractalpus.native_cutover.blood_s0_fastpath.run_hidden",
        fail_if_called,
    )

    receipt = run_doctor_fast_s0(repo_root=tmp_path)
    assert receipt["backend"] == "python_fallback"
    assert receipt["native_verified"] is False
    assert receipt["fallback_reason"] == "checksum_missing"


@pytest.mark.parametrize(
    ("exc_or_proc", "expected_reason"),
    [
        (
            subprocess.TimeoutExpired(cmd="native", timeout=0.015),
            "native_timeout",
        ),
        (
            subprocess.CompletedProcess(args=["n"], returncode=2, stdout="", stderr="boom"),
            "native_nonzero_exit",
        ),
        (
            subprocess.CompletedProcess(args=["n"], returncode=0, stdout="not-json", stderr=""),
            "native_malformed_json",
        ),
    ],
)
def test_native_runtime_failures_fall_back_honestly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_or_proc: Exception | subprocess.CompletedProcess[str],
    expected_reason: str,
) -> None:
    clear_resolver_caches()
    _stage_ops_native(tmp_path, b"runtime-failure-binary")

    def fake_run_hidden(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if isinstance(exc_or_proc, Exception):
            raise exc_or_proc
        return exc_or_proc

    monkeypatch.setattr(
        "fractalpus.native_cutover.blood_s0_fastpath.run_hidden",
        fake_run_hidden,
    )

    receipt = run_doctor_fast_s0(repo_root=tmp_path)
    assert receipt["ok"] is True
    assert receipt["backend"] == "python_fallback"
    assert receipt["native_verified"] is False
    assert receipt["fallback_reason"] == expected_reason


def test_prefer_native_disabled_returns_honest_fallback(tmp_path: Path) -> None:
    clear_resolver_caches()
    receipt = run_doctor_fast_s0(repo_root=tmp_path, prefer_native=False)
    assert receipt["backend"] == "python_fallback"
    assert receipt["native_verified"] is False
    assert receipt["fallback_reason"] == "prefer_native_disabled"
