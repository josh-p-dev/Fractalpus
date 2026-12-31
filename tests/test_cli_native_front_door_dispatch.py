"""Tests for front-door native CLI dispatch and live Python fallback telemetry."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.commands.domain_router import try_front_door_native_dispatch
from fractalpus.native_cutover.dispatcher import (
    FRONT_DOOR_NATIVE_COMMANDS,
    NativeHotPathDispatcher,
    compute_python_fallback_ratio,
    dispatch_front_door_cli,
    reset_front_door_telemetry,
    resolve_front_door_native_command,
)
from fractalpus.native_cutover.manifest import (
    UNIFIED_BINARY_TARGET,
    BinaryVerificationResult,
)


def _verified_result(exe_path: Path) -> BinaryVerificationResult:
    return BinaryVerificationResult(
        verified=True,
        tampered=False,
        target=UNIFIED_BINARY_TARGET,
        platform="test",
        asset_name=exe_path.name,
        binary_path=str(exe_path),
        expected_sha256="a" * 64,
        actual_sha256="a" * 64,
        reason="ok",
    )


def _missing_result() -> BinaryVerificationResult:
    return BinaryVerificationResult(
        verified=False,
        tampered=False,
        target=UNIFIED_BINARY_TARGET,
        platform=None,
        asset_name="fractalpus-native",
        binary_path=None,
        expected_sha256=None,
        actual_sha256=None,
        reason="binary_missing",
    )


@pytest.fixture(autouse=True)
def _reset_counts() -> None:
    reset_front_door_telemetry()


def test_resolve_front_door_native_command() -> None:
    assert ("bus", "status") in FRONT_DOOR_NATIVE_COMMANDS
    assert resolve_front_door_native_command(["bus", "status", "--json"]) == (
        "bus-comms",
        ["bus", "status", "--json"],
    )
    assert resolve_front_door_native_command(["bus", "directory"]) == (
        "bus-comms",
        ["bus", "directory"],
    )
    assert resolve_front_door_native_command(["status", "--short"]) == (
        "status",
        ["status", "--short"],
    )
    assert resolve_front_door_native_command(["doctor"]) == ("doctor", ["doctor"])
    assert resolve_front_door_native_command(["health"]) == ("health", ["health"])
    assert resolve_front_door_native_command(["capabilities"]) == (
        "capabilities",
        ["capabilities"],
    )
    assert resolve_front_door_native_command(["version"]) == ("version", ["version"])
    assert resolve_front_door_native_command(["board", "list"]) == (
        "board",
        ["board", "list"],
    )
    assert resolve_front_door_native_command(["unported-cmd", "--flag"]) is None
    assert resolve_front_door_native_command([]) is None


def test_dispatch_front_door_native_first_success(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_bytes(b"binary")
    ledger = tmp_path / "ledger.jsonl"

    completed = subprocess.CompletedProcess(
        args=[str(fake_bin), "status"],
        returncode=0,
        stdout='{"ok": true}\n',
        stderr="",
    )
    with (
        patch.object(
            NativeHotPathDispatcher,
            "resolve_verified_unified_binary",
            return_value=(fake_bin, _verified_result(fake_bin), "test"),
        ),
        patch("fractalpus.native_cutover.dispatcher.subprocess.run", return_value=completed),
    ):
        receipt = dispatch_front_door_cli(
            ["status"],
            repo_root=tmp_path,
            install_root=tmp_path,
            ledger_path=ledger,
        )

    assert receipt["used_native"] is True
    assert receipt["fallback_used"] is False
    assert receipt["execution_mode"] == "native"
    assert receipt["domain"] == "status"
    assert receipt["returncode"] == 0
    assert receipt["stdout"] == '{"ok": true}\n'
    assert receipt["telemetry"]["native_count"] == 1
    assert receipt["telemetry"]["fallback_count"] == 0
    assert receipt["telemetry"]["python_fallback_ratio"] == 0.0
    assert ledger.is_file()


def test_dispatch_front_door_unported_fallback(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    receipt = dispatch_front_door_cli(
        ["some-unported-cmd"],
        repo_root=tmp_path,
        ledger_path=ledger,
        fallback_fn=lambda: "py-value",
    )
    assert receipt["used_native"] is False
    assert receipt["fallback_used"] is True
    assert receipt["reason"] == "unported_command"
    assert receipt["value"] == "py-value"
    assert receipt["telemetry"]["fallback_count"] == 1
    assert receipt["telemetry"]["python_fallback_ratio"] == 1.0


def test_dispatch_front_door_env_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    receipt = dispatch_front_door_cli(
        ["status"],
        repo_root=tmp_path,
        ledger_path=ledger,
        fallback_fn=lambda: "opted-out",
    )
    assert receipt["used_native"] is False
    assert receipt["reason"] == "env_opt_out"
    assert receipt["value"] == "opted-out"


def test_dispatch_front_door_binary_unavailable_and_nonzero_fallback(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    with patch.object(
        NativeHotPathDispatcher,
        "resolve_verified_unified_binary",
        return_value=(None, _missing_result(), "none"),
    ):
        missing_receipt = dispatch_front_door_cli(
            ["doctor"],
            repo_root=tmp_path,
            ledger_path=ledger,
            fallback_fn=lambda: "no-bin",
        )
    assert missing_receipt["used_native"] is False
    assert missing_receipt["reason"].startswith("binary_unavailable:")
    assert missing_receipt["value"] == "no-bin"

    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_bytes(b"binary")
    failed = subprocess.CompletedProcess(
        args=[str(fake_bin), "doctor"],
        returncode=2,
        stdout="",
        stderr="boom",
    )
    with (
        patch.object(
            NativeHotPathDispatcher,
            "resolve_verified_unified_binary",
            return_value=(fake_bin, _verified_result(fake_bin), "test"),
        ),
        patch("fractalpus.native_cutover.dispatcher.subprocess.run", return_value=failed),
    ):
        nonzero_receipt = dispatch_front_door_cli(
            ["doctor"],
            repo_root=tmp_path,
            ledger_path=ledger,
            fallback_fn=lambda: "nonzero-fb",
        )
    assert nonzero_receipt["used_native"] is False
    assert nonzero_receipt["reason"] == "native_nonzero_exit:2"
    assert nonzero_receipt["returncode"] == 2
    assert nonzero_receipt["stderr"] == "boom"
    assert nonzero_receipt["value"] == "nonzero-fb"


def test_compute_python_fallback_ratio_sources(tmp_path: Path) -> None:
    explicit = compute_python_fallback_ratio(counts={"native": 3, "fallback": 1})
    assert explicit["source"] == "explicit_counts"
    assert explicit["native_count"] == 3
    assert explicit["fallback_count"] == 1
    assert explicit["total_count"] == 4
    assert explicit["python_fallback_ratio"] == 0.25
    assert explicit["native_ratio"] == 0.75

    ledger = tmp_path / "cap_ledger.jsonl"
    events = [
        {"kind": "native_blood", "stage": "effective", "used_native": True},
        {"kind": "native_blood", "stage": "effective", "used_native": True},
        {"kind": "native_blood", "stage": "degraded", "used_native": False},
        {"kind": "other", "stage": "effective", "used_native": True},
    ]
    ledger.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    from_ledger = compute_python_fallback_ratio(ledger)
    assert from_ledger["source"] == "ledger"
    assert from_ledger["native_count"] == 2
    assert from_ledger["fallback_count"] == 1
    assert from_ledger["total_count"] == 3
    assert round(from_ledger["python_fallback_ratio"], 4) == 0.3333

    empty_in_proc = compute_python_fallback_ratio()
    assert empty_in_proc["source"] == "in_process"
    assert empty_in_proc["total_count"] == 0
    assert empty_in_proc["python_fallback_ratio"] == 0.0


def test_try_front_door_native_dispatch_nested_route(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_bytes(b"binary")
    ledger = tmp_path / "ledger.jsonl"

    assert try_front_door_native_dispatch(["lab", "benchmark"], repo_root=tmp_path) is None

    completed = subprocess.CompletedProcess(
        args=[str(fake_bin), "bus", "status"],
        returncode=0,
        stdout='{"ok": true}\n',
        stderr="",
    )
    with (
        patch.object(
            NativeHotPathDispatcher,
            "resolve_verified_unified_binary",
            return_value=(fake_bin, _verified_result(fake_bin), "test"),
        ),
        patch(
            "fractalpus.native_cutover.dispatcher.subprocess.run", return_value=completed
        ) as mock_run,
    ):
        receipt = try_front_door_native_dispatch(
            ["ops", "bus", "status"],
            repo_root=tmp_path,
            install_root=tmp_path,
            ledger_path=ledger,
        )

    assert receipt is not None
    assert receipt["used_native"] is True
    assert receipt["domain"] == "bus-comms"
    called_cmd = mock_run.call_args[0][0]
    assert called_cmd[1:] == ["bus", "status"]
