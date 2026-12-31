"""Behavioral hardening tests for release-train clean-room and precut hard gates."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from fractalpus.release_train import clean_room_gate, precut_hard_gate


def _write_fake_script(tmp_path: Path, body: str = "print('ok')\n") -> Path:
    script = tmp_path / "clean_room_acceptance.py"
    script.write_text(body, encoding="utf-8")
    return script


def test_clean_room_gate_rejects_empty_receipt_object(tmp_path: Path) -> None:
    script = _write_fake_script(tmp_path)
    out = tmp_path / "receipt.json"

    def runner(cmd: list[str], cwd: Path, timeout: int) -> SimpleNamespace:
        out.write_text("{}", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    result = clean_room_gate.run_clean_room_gate(
        tmp_path,
        script_path=script,
        runner=runner,
        extra_args=["--out", str(out)],
    )
    assert result.ok is False
    assert result.reason == "clean_room_receipt_failed"


def test_clean_room_gate_rejects_non_string_status(tmp_path: Path) -> None:
    script = _write_fake_script(tmp_path)
    out = tmp_path / "receipt.json"

    def runner(cmd: list[str], cwd: Path, timeout: int) -> SimpleNamespace:
        out.write_text(json.dumps({"status": True}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    result = clean_room_gate.run_clean_room_gate(
        tmp_path,
        script_path=script,
        runner=runner,
        extra_args=["--out", str(out)],
    )
    assert result.ok is False
    assert result.reason == "clean_room_receipt_failed"


def test_clean_room_gate_rejects_bool_or_none_returncode(tmp_path: Path) -> None:
    script = _write_fake_script(tmp_path)
    out = tmp_path / "receipt.json"

    for bad_rc in (False, None, "not-an-int"):
        def runner(cmd: list[str], cwd: Path, timeout: int, rc: object = bad_rc) -> SimpleNamespace:
            out.write_text(json.dumps({"ok": True}), encoding="utf-8")
            return SimpleNamespace(returncode=rc, stdout="", stderr="")

        result = clean_room_gate.run_clean_room_gate(
            tmp_path,
            script_path=script,
            runner=runner,
            extra_args=["--out", str(out)],
        )
        assert result.ok is False
        assert result.reason == "clean_room_invalid_returncode"


def test_clean_room_gate_rejects_invalid_timeout_and_empty_out(tmp_path: Path) -> None:
    script = _write_fake_script(tmp_path)
    for bad_timeout in (0, -5, False):
        result = clean_room_gate.run_clean_room_gate(
            tmp_path,
            script_path=script,
            timeout_seconds=bad_timeout,  # type: ignore[arg-type]
        )
        assert result.ok is False
        assert result.reason == "clean_room_invalid_timeout"

    empty_out_res = clean_room_gate.run_clean_room_gate(
        tmp_path,
        script_path=script,
        extra_args=["--out", "   "],
    )
    assert empty_out_res.ok is False
    assert empty_out_res.reason == "clean_room_invalid_output_path"


def test_clean_room_gate_fails_closed_on_timeout(tmp_path: Path) -> None:
    script = _write_fake_script(tmp_path)

    def runner(cmd: list[str], cwd: Path, timeout: int) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout, output="partial", stderr="timed out")

    result = clean_room_gate.run_clean_room_gate(
        tmp_path,
        script_path=script,
        runner=runner,
        timeout_seconds=5,
    )
    assert result.ok is False
    assert result.reason == "clean_room_timeout"
    assert result.returncode == -1


def test_clean_room_gate_passes_with_valid_receipt(tmp_path: Path) -> None:
    script = _write_fake_script(tmp_path)
    out = tmp_path / "receipt.json"

    def runner(cmd: list[str], cwd: Path, timeout: int) -> SimpleNamespace:
        out.write_text(json.dumps({"ok": True, "status": "passed"}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    result = clean_room_gate.run_clean_room_gate(
        tmp_path,
        script_path=script,
        runner=runner,
        extra_args=["--out", str(out)],
    )
    assert result.ok is True
    assert result.reason == "passed"
    assert result.returncode == 0


def test_precut_s0_receipt_validator_rejects_malformed_schemas() -> None:
    assert precut_hard_gate._is_valid_native_s0_receipt(
        {"ok": True, "verdict": "pass", "version_ok": True, "corrupted_count": 0}
    )
    assert not precut_hard_gate._is_valid_native_s0_receipt(
        {"ok": "true", "verdict": "pass", "version_ok": True, "corrupted_count": 0}
    )
    assert not precut_hard_gate._is_valid_native_s0_receipt(
        {"ok": True, "verdict": "maybe", "version_ok": True, "corrupted_count": 0}
    )
    assert not precut_hard_gate._is_valid_native_s0_receipt(
        {"ok": True, "verdict": "pass", "version_ok": True, "corrupted_count": False}
    )
    assert not precut_hard_gate._is_valid_native_s0_receipt({})


def test_precut_verify_s0_python_fallback_detects_nul_and_version_mismatch(tmp_path: Path) -> None:
    good = tmp_path / "good.txt"
    good.write_text("hello world\n", encoding="utf-8")
    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"abc\x00def")

    ok_res = precut_hard_gate.verify_precut_invariants_s0(
        "1.2.3",
        "1.2.3",
        [good],
        force_python_fallback=True,
    )
    assert ok_res["ok"] is True
    assert ok_res["verdict"] == "pass"
    assert ok_res["corrupted_count"] == 0

    nul_res = precut_hard_gate.verify_precut_invariants_s0(
        "1.2.3",
        "1.2.3",
        [bad],
        force_python_fallback=True,
    )
    assert nul_res["ok"] is False
    assert nul_res["verdict"] == "block"
    assert nul_res["corrupted_count"] == 1

    ver_res = precut_hard_gate.verify_precut_invariants_s0(
        "1.2.3",
        "1.2.4",
        [good],
        force_python_fallback=True,
    )
    assert ver_res["ok"] is False
    assert ver_res["version_ok"] is False


def test_precut_invalid_repo_root_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    report = precut_hard_gate.run_precut_hard_gate(missing)
    assert report.passed is False
    assert report.verdict == "block"
    assert "wheel_import_purity" in report.failed_checks
    assert "packaging_parity" in report.failed_checks
    assert "nul_byte_canary" in report.failed_checks
