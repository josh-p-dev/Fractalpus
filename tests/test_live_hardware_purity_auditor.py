"""Behavioral tests for Live Hardware-Input Purity Auditor & CLI command."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus import commands as fractalpus_commands
from fractalpus.commands.gh_purity_audit_cmd import (
    COMMAND_SPEC,
    cmd_gh_purity_audit,
    register_parser,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.purity_auditor import (
    audit_capture_bundle,
    seal_receipt_chain,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_capture_pair(
    directory: Path,
    pre_bytes: bytes = b"pre-frame-bytes-0001",
    post_bytes: bytes = b"post-frame-bytes-9999",
) -> tuple[str, str, str, str]:
    directory.mkdir(parents=True, exist_ok=True)
    pre_path = directory / "pre.png"
    post_path = directory / "post.png"
    pre_path.write_bytes(pre_bytes)
    post_path.write_bytes(post_bytes)
    return (
        pre_path.name,
        post_path.name,
        _sha256_bytes(pre_bytes),
        _sha256_bytes(post_bytes),
    )


def _make_pure_entry(
    capture_dir: Path,
    *,
    backend: str = "sendinput",
    action: str = "mouse_move",
    pixel_delta: float = 128.5,
    trajectory: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pre_name, post_name, pre_sha, post_sha = _make_capture_pair(capture_dir)
    if trajectory is None:
        trajectory = [
            {"x": 100, "y": 100, "t_ms": 0},
            {"x": 140, "y": 120, "t_ms": 16},
            {"x": 190, "y": 150, "t_ms": 32},
        ]
    entry: dict[str, Any] = {
        "hardware_input_events": [
            {"kind": action, "backend": backend, "x": 190, "y": 150, "t_ms": 32}
        ],
        "cursor_trajectory": trajectory,
        "pixel_delta": pixel_delta,
        "pre_capture_path": pre_name,
        "post_capture_path": post_name,
        "pre_capture_sha256": pre_sha,
        "post_capture_sha256": post_sha,
        "shortcut_bypass_detected": False,
    }
    if extra:
        entry.update(extra)
    return entry


def _write_json_bundle(directory: Path, entries: list[dict[str, Any]], seal: bool = True) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    payload = seal_receipt_chain(entries) if seal else entries
    bundle_file = directory / "receipts.json"
    bundle_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return bundle_file


@pytest.mark.parametrize("backend", ["sendinput", "uinput", "xtest", "cgevent", "evdev"])
def test_pure_hardware_bundle_passes(tmp_path: Path, backend: str) -> None:
    bundle_dir = tmp_path / f"pure_{backend}"
    entry = _make_pure_entry(bundle_dir, backend=backend)
    _write_json_bundle(bundle_dir, [entry])

    report = audit_capture_bundle(bundle_dir, strict=True)

    assert report.ok is True
    assert report.exit_code == 0
    assert report.entries_audited == 1
    assert report.hardware_event_count == 1
    assert report.trajectory_points_checked == 3
    assert report.chain_verified is True
    assert report.shortcut_bypass_detected is False
    assert report.violations == ()
    assert report.reasons == ()


@pytest.mark.parametrize(
    "bypass_text",
    [
        "bpy",
        "blender --background",
        "fluidsynth",
        "Runtime.evaluate",
        "urllib",
        "WM_SETTEXT",
        "reaper -renderproject",
        "osc_bypass",
    ],
)
def test_banned_shortcut_bypasses_fail_closed(tmp_path: Path, bypass_text: str) -> None:
    bundle_dir = tmp_path / "shortcut_bypass"
    entry = _make_pure_entry(bundle_dir, extra={"notes": f"used {bypass_text} helper"})
    _write_json_bundle(bundle_dir, [entry])

    report = audit_capture_bundle(bundle_dir)

    assert report.ok is False
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert report.shortcut_bypass_detected is True
    assert report.violations


def test_hollow_zero_pixel_delta_fails_closed(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "zero_delta"
    entry = _make_pure_entry(bundle_dir, pixel_delta=0)
    _write_json_bundle(bundle_dir, [entry])

    report = audit_capture_bundle(bundle_dir)

    assert report.ok is False
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert report.violations


def test_identical_capture_frames_fail_closed(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "identical_frames"
    entry = _make_pure_entry(bundle_dir)
    same_bytes = b"identical-frame-payload"
    pre_name, post_name, pre_sha, post_sha = _make_capture_pair(
        bundle_dir, pre_bytes=same_bytes, post_bytes=same_bytes
    )
    entry["pre_capture_path"] = pre_name
    entry["post_capture_path"] = post_name
    entry["pre_capture_sha256"] = pre_sha
    entry["post_capture_sha256"] = post_sha
    _write_json_bundle(bundle_dir, [entry])

    report = audit_capture_bundle(bundle_dir)

    assert report.ok is False
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert "IDENTICAL_CAPTURE_FRAMES" in report.violations


def test_broken_tampered_and_reordered_chain_fail_closed(tmp_path: Path) -> None:
    # Tampered payload after sealing
    tampered_dir = tmp_path / "tampered_chain"
    entries = [
        _make_pure_entry(tampered_dir, pixel_delta=42.0),
        _make_pure_entry(tampered_dir, pixel_delta=84.0),
    ]
    sealed = seal_receipt_chain(entries)
    sealed[0]["pixel_delta"] = 99.0
    (tampered_dir / "receipts.json").write_text(json.dumps(sealed), encoding="utf-8")

    tampered_report = audit_capture_bundle(tampered_dir)
    assert tampered_report.ok is False
    assert tampered_report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert tampered_report.chain_verified is False
    assert "TAMPERED_RECEIPT_HASH" in tampered_report.violations

    # Reordered sealed entries
    reordered_dir = tmp_path / "reordered_chain"
    reordered_entries = [
        _make_pure_entry(reordered_dir, pixel_delta=10.0),
        _make_pure_entry(reordered_dir, pixel_delta=20.0),
    ]
    reordered_sealed = list(reversed(seal_receipt_chain(reordered_entries)))
    (reordered_dir / "receipts.json").write_text(json.dumps(reordered_sealed), encoding="utf-8")

    reordered_report = audit_capture_bundle(reordered_dir)
    assert reordered_report.ok is False
    assert reordered_report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert reordered_report.chain_verified is False
    assert "BROKEN_HASH_CHAIN" in reordered_report.violations


def test_discontinuous_and_non_monotonic_trajectory_fail_closed(tmp_path: Path) -> None:
    # Teleport jump > 350px
    jump_dir = tmp_path / "jump_traj"
    jump_entry = _make_pure_entry(
        jump_dir,
        trajectory=[
            {"x": 0, "y": 0, "t_ms": 0},
            {"x": 500, "y": 0, "t_ms": 50},
        ],
    )
    _write_json_bundle(jump_dir, [jump_entry])

    jump_report = audit_capture_bundle(jump_dir)
    assert jump_report.ok is False
    assert jump_report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert "DISCONTINUOUS_TRAJECTORY" in jump_report.violations

    # Non-monotonic timestamps
    time_dir = tmp_path / "non_monotonic_traj"
    time_entry = _make_pure_entry(
        time_dir,
        trajectory=[
            {"x": 100, "y": 100, "t_ms": 50},
            {"x": 150, "y": 100, "t_ms": 40},
        ],
    )
    _write_json_bundle(time_dir, [time_entry])

    time_report = audit_capture_bundle(time_dir)
    assert time_report.ok is False
    assert time_report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert "NON_MONOTONIC_TRAJECTORY_TIME" in time_report.violations


def test_strict_mode_requires_trajectory_for_pointer_actions(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "missing_traj_strict"
    entry = _make_pure_entry(bundle_dir, trajectory=[])
    entry["hardware_input_events"] = [{"kind": "mouse_click", "backend": "sendinput"}]
    _write_json_bundle(bundle_dir, [entry])

    non_strict = audit_capture_bundle(bundle_dir, strict=False)
    assert non_strict.ok is True

    strict_report = audit_capture_bundle(bundle_dir, strict=True)
    assert strict_report.ok is False
    assert strict_report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert "MISSING_CURSOR_TRAJECTORY" in strict_report.violations


@pytest.mark.parametrize("bad_backend", ["synthetic", "mock", "cdp"])
def test_synthetic_mock_cdp_backend_fails_closed(tmp_path: Path, bad_backend: str) -> None:
    bundle_dir = tmp_path / f"bad_backend_{bad_backend}"
    entry = _make_pure_entry(bundle_dir, backend=bad_backend)
    _write_json_bundle(bundle_dir, [entry])

    report = audit_capture_bundle(bundle_dir)

    assert report.ok is False
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert "INVALID_HARDWARE_BACKEND" in report.violations


def test_cli_register_parser_and_cmd_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert COMMAND_SPEC.name == "gh-purity-audit"
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    # Passing bundle -> exit 0
    pure_dir = tmp_path / "cli_pure"
    _write_json_bundle(pure_dir, [_make_pure_entry(pure_dir)])
    args_ok = parser.parse_args(["gh-purity-audit", "--path", str(pure_dir), "--strict"])
    rc_ok = cmd_gh_purity_audit(args_ok)
    out_ok = capsys.readouterr()
    assert rc_ok == 0
    assert "OK entries=1" in out_ok.out

    # Failing bundle with --json -> exit 3 and JSON payload
    bad_dir = tmp_path / "cli_bad"
    _write_json_bundle(bad_dir, [_make_pure_entry(bad_dir, backend="mock")])
    args_bad = parser.parse_args(["gh-purity-audit", "--path", str(bad_dir), "--json"])
    rc_bad = cmd_gh_purity_audit(args_bad)
    out_bad = capsys.readouterr()
    assert rc_bad == INPUT_PURITY_EXIT_CODE == 3
    data = json.loads(out_bad.out)
    assert data["ok"] is False
    assert data["exit_code"] == 3
    assert "INVALID_HARDWARE_BACKEND" in data["violations"]


def test_live_commands_discovery_and_dispatch_gh_purity_audit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    discovered = fractalpus_commands.discover_commands()
    assert "gh-purity-audit" in discovered
    assert discovered["gh-purity-audit"].name == "gh-purity-audit"

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    registered = fractalpus_commands.register_all_commands(subparsers)
    assert "gh-purity-audit" in registered

    # Pure bundle via live command registry -> exit 0
    pure_dir = tmp_path / "live_pure"
    _write_json_bundle(pure_dir, [_make_pure_entry(pure_dir)])
    args_ok = parser.parse_args(["gh-purity-audit", "--path", str(pure_dir), "--json"])
    rc_ok = args_ok.func(args_ok)
    out_ok = capsys.readouterr()
    assert rc_ok == 0
    data_ok = json.loads(out_ok.out)
    assert data_ok["ok"] is True
    assert data_ok["exit_code"] == 0
    assert data_ok["entries_audited"] == 1

    # Impure bundle via live command registry -> exit 3
    bad_dir = tmp_path / "live_bad"
    _write_json_bundle(bad_dir, [_make_pure_entry(bad_dir, backend="mock")])
    args_bad = parser.parse_args(["gh-purity-audit", "--path", str(bad_dir), "--json"])
    rc_bad = args_bad.func(args_bad)
    out_bad = capsys.readouterr()
    assert rc_bad == INPUT_PURITY_EXIT_CODE == 3
    data_bad = json.loads(out_bad.out)
    assert data_bad["ok"] is False
    assert data_bad["exit_code"] == 3
    assert "INVALID_HARDWARE_BACKEND" in data_bad["violations"]
