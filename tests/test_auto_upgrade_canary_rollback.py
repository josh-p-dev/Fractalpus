"""Behavioral tests for auto-upgrade SHA-256 verification, 5-point canary,
automatic rollback, stale MCP PID recycling, legacy skill pruning, active-shift
gating, channel normalization, and CLI parser contracts (#4430).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells import upgrade_cell
from fractalpus.upgrade_cells import canary_rollback, downstream_auto_upgrade


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stage_release_artifacts(tmp_path: Path) -> tuple[dict[str, Path], str]:
    """Create real wheel, native Blood binary, and Ghost Hands zip artifacts on disk."""
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)

    wheel_path = dist_dir / "fractalpus-2.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr("fractalpus/__init__.py", '__version__ = "2.0.0"\n')

    native_path = dist_dir / "fractalpus-native.exe"
    native_path.write_bytes(b"MZ-fake-native-blood-binary-v2.0.0")

    ghost_path = dist_dir / "ghost-hands-windows.zip"
    with zipfile.ZipFile(ghost_path, "w") as zf:
        zf.writestr("ghost-hands.exe", b"MZ-fake-ghost-hands-v2.0.0")

    artifacts = {
        wheel_path.name: wheel_path,
        native_path.name: native_path,
        ghost_path.name: ghost_path,
    }
    sums_lines = [
        f"{_sha256_file(path)}  {name}" for name, path in artifacts.items()
    ]
    sums_text = "\n".join(sums_lines) + "\n"
    (dist_dir / "SHA256SUMS.txt").write_text(sums_text, encoding="utf-8")
    return artifacts, sums_text


def _create_live_install(tmp_path: Path) -> Path:
    live_dir = tmp_path / "live_install"
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "marker.txt").write_text("v1.0.0-good", encoding="utf-8")
    (live_dir / "version.txt").write_text("1.0.0\n", encoding="utf-8")

    cul_dir = live_dir / "skills" / "cul"
    cul_dir.mkdir(parents=True, exist_ok=True)
    (cul_dir / "SKILL.md").write_text("# Legacy cul skill\n", encoding="utf-8")

    keep_dir = live_dir / "skills" / "keep"
    keep_dir.mkdir(parents=True, exist_ok=True)
    (keep_dir / "SKILL.md").write_text("# Active keep skill\n", encoding="utf-8")
    return live_dir


def _all_green_probes() -> dict[str, Any]:
    return {
        "doctor": lambda: {"ok": True, "detail": "doctor green"},
        "cli_version": lambda: {"ok": True, "version": "2.0.0"},
        "mcp_handshake": lambda: {"ok": True, "detail": "handshake ok"},
        "hook_dry_run": lambda: {"ok": True, "detail": "hook ok"},
        "bus_status": lambda: {"ok": True, "detail": "bus ok"},
    }


def _write_active_shift(repo_root: Path, shift_id: str = "shift-active-1") -> Path:
    shifts_dir = repo_root / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    shift_file = shifts_dir / f"{shift_id}.json"
    shift_file.write_text(
        json.dumps({"id": shift_id, "status": "active", "owner": "l1-test"}),
        encoding="utf-8",
    )
    return shift_file


def test_clean_upgrade_sha256_canary_mcp_recycle_skill_prune(tmp_path: Path) -> None:
    """End-to-end clean upgrade drill covering SHA-256, 5/5 canary, MCP recycle,
    legacy skill pruning, and active-shift gate behavior.
    """
    artifacts, sums_text = _stage_release_artifacts(tmp_path)
    verify_result = canary_rollback.verify_release_artifacts(artifacts, sums_text)
    assert verify_result["ok"] is True
    assert verify_result["sha256_mismatch"] is False
    assert len(verify_result["verified_artifacts"]) == 3
    assert verify_result["failed_artifacts"] == []

    live_dir = _create_live_install(tmp_path)
    backup_dir = tmp_path / "backup_v1"
    receipt_path = tmp_path / "receipts" / "upgrade_receipt.json"

    def _apply_v2() -> dict[str, Any]:
        (live_dir / "marker.txt").write_text("v2.0.0-good", encoding="utf-8")
        (live_dir / "version.txt").write_text("2.0.0\n", encoding="utf-8")
        return {"ok": True, "applied_version": "2.0.0"}

    result = canary_rollback.apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=_apply_v2,
        backup_dir=backup_dir,
        probes=_all_green_probes(),
        prior_version="1.0.0",
        target_version="2.0.0",
        receipt_path=receipt_path,
        rollback_on_failure=True,
    )
    assert result["ok"] is True
    assert result["status"] == "upgraded"
    assert result["canary_ok"] is True
    assert result["canary_score"] == "5/5"
    assert result["failed_probes"] == []
    assert result["rolled_back"] is False
    assert result["installed_version"] == "2.0.0"
    assert result["exit_code"] == 0
    assert (live_dir / "marker.txt").read_text(encoding="utf-8") == "v2.0.0-good"

    assert receipt_path.is_file()
    disk_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_receipt["ok"] is True
    assert disk_receipt["canary_score"] == "5/5"
    assert disk_receipt["rolled_back"] is False

    # Stale MCP PID recycling: recycle ONLY the stale exact numeric PID.
    killed_pids: list[int] = []
    fake_procs = [
        {
            "pid": 41001,
            "command_line": "fractalpus.exe mcp serve",
            "started_utc": "2026-01-01T00:00:00Z",
        },
        {
            "pid": 41002,
            "command_line": "fractalpus.exe mcp serve",
            "started_utc": "2026-12-29T23:59:00Z",
        },
        {
            "pid": 41003,
            "command_line": "python.exe unrelated_worker.py",
            "started_utc": "2026-01-01T00:00:00Z",
        },
    ]

    def _fake_killer(pid: int) -> bool:
        killed_pids.append(pid)
        return True

    recycle_result = canary_rollback.recycle_stale_mcp_before_swap(
        activated_utc="2026-06-01T00:00:00Z",
        process_lister=lambda: fake_procs,
        process_killer=_fake_killer,
        dry_run=False,
    )
    assert recycle_result["ok"] is True
    assert 41001 in recycle_result["recycled_pids"]
    assert 41002 not in recycle_result["recycled_pids"]
    assert 41003 not in recycle_result["recycled_pids"]
    assert killed_pids == [41001]

    # Legacy skill pruning: remove skills/cul, preserve skills/keep, reject traversal.
    prune_result = canary_rollback.prune_legacy_skills(
        live_dir,
        legacy_skills=("cul", "../keep"),
        dry_run=False,
    )
    assert "cul" in prune_result["pruned"]
    assert not (live_dir / "skills" / "cul").exists()
    assert (live_dir / "skills" / "keep" / "SKILL.md").is_file()
    assert prune_result["errors"]

    # Active shift gate + downstream_auto_upgrade integration.
    repo_root = tmp_path / "downstream_repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    _write_active_shift(repo_root, "shift-active-1")
    user_state = tmp_path / "user_state"
    downstream_auto_upgrade.save_auto_upgrade_config(
        enabled=True,
        channel="stable",
        repo_root=repo_root,
        defer_on_active_shifts=True,
    )

    gate_deferred = canary_rollback.evaluate_active_shift_gate(
        repo_root, force_while_active=False
    )
    assert gate_deferred["deferred"] is True
    assert gate_deferred["status"] == "deferred_active_shifts"
    assert gate_deferred["forced_while_active"] is False
    assert gate_deferred["active_shifts"] == 1

    deferred_run = downstream_auto_upgrade.run_downstream_auto_upgrade(
        repo_root=repo_root,
        state_dir=user_state,
        force_while_active=False,
        installed_version="1.0.0",
        fetch_fn=lambda **_kw: {
            "status": "update_available",
            "tag": "v2.0.0",
            "version": "2.0.0",
        },
        upgrade_runner=lambda **_kw: {"ok": True, "version": "2.0.0"},
    )
    assert deferred_run.get("status") == "deferred_active_shifts"
    assert deferred_run["active_shifts"] == 1

    gate_forced = canary_rollback.evaluate_active_shift_gate(
        repo_root, force_while_active=True
    )
    assert gate_forced["deferred"] is False
    assert gate_forced["status"] == "forced_while_active"
    assert gate_forced["forced_while_active"] is True

    forced_run = downstream_auto_upgrade.run_downstream_auto_upgrade(
        repo_root=repo_root,
        state_dir=user_state,
        force_while_active=True,
        installed_version="1.0.0",
        fetch_fn=lambda **_kw: {
            "status": "update_available",
            "tag": "v2.0.0",
            "version": "2.0.0",
        },
        upgrade_runner=lambda **_kw: {"ok": True, "version": "2.0.0"},
    )
    assert forced_run.get("forced_while_active") is True
    assert forced_run.get("active_shifts") == 1


def test_canary_failure_triggers_automatic_rollback(tmp_path: Path) -> None:
    """Fault-injecting a single canary probe triggers atomic rollback to v1.0.0."""
    live_dir = _create_live_install(tmp_path)
    backup_dir = tmp_path / "backup_v1"
    receipt_path = tmp_path / "receipts" / "rollback_receipt.json"

    def _apply_broken_v2() -> dict[str, Any]:
        (live_dir / "marker.txt").write_text("v2.0.0-broken", encoding="utf-8")
        (live_dir / "version.txt").write_text("2.0.0\n", encoding="utf-8")
        (live_dir / "v2_only_stray.txt").write_text("should-disappear", encoding="utf-8")
        return {"ok": True, "applied_version": "2.0.0"}

    probes = _all_green_probes()
    probes["mcp_handshake"] = lambda: {"ok": False, "error": "handshake_timeout"}

    result = canary_rollback.apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=_apply_broken_v2,
        backup_dir=backup_dir,
        probes=probes,
        prior_version="1.0.0",
        target_version="2.0.0",
        receipt_path=receipt_path,
        rollback_on_failure=True,
    )
    assert result["ok"] is False
    assert result["status"] == "rolled_back"
    assert result["canary_ok"] is False
    assert result["canary_score"] == "4/5"
    assert result["failed_probes"] == ["mcp_handshake"]
    assert result["rolled_back"] is True
    assert result["rollback_ok"] is True
    assert result["restored_version"] == "1.0.0"
    assert result["exit_code"] == 1

    # Verify disk state is genuinely restored to v1.0.0 and stray v2 file is removed.
    assert (live_dir / "marker.txt").read_text(encoding="utf-8") == "v1.0.0-good"
    assert (live_dir / "version.txt").read_text(encoding="utf-8").strip() == "1.0.0"
    assert not (live_dir / "v2_only_stray.txt").exists()

    assert receipt_path.is_file()
    disk_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_receipt["ok"] is False
    assert disk_receipt["status"] == "rolled_back"
    assert disk_receipt["failed_probes"] == ["mcp_handshake"]
    assert disk_receipt["rolled_back"] is True


def test_sha256_mismatch_rejects_before_mutation(tmp_path: Path) -> None:
    """Tampered wheel, tampered native binary, or missing checksum rejects before mutation."""
    artifacts, sums_text = _stage_release_artifacts(tmp_path)
    live_dir = _create_live_install(tmp_path)
    marker = live_dir / "marker.txt"
    before_bytes = marker.read_bytes()
    before_mtime = marker.stat().st_mtime_ns

    # 1. Tamper wheel bytes.
    wheel_path = artifacts["fractalpus-2.0.0-py3-none-any.whl"]
    orig_wheel = wheel_path.read_bytes()
    wheel_path.write_bytes(orig_wheel[:-1] + bytes([orig_wheel[-1] ^ 0xFF]))
    res_wheel = canary_rollback.verify_release_artifacts(artifacts, sums_text)
    assert res_wheel["ok"] is False
    assert res_wheel["sha256_mismatch"] is True
    assert any("fractalpus-2.0.0-py3-none-any.whl" in str(a) for a in res_wheel["failed_artifacts"])
    wheel_path.write_bytes(orig_wheel)

    # 2. Tamper native Blood binary.
    native_path = artifacts["fractalpus-native.exe"]
    orig_native = native_path.read_bytes()
    native_path.write_bytes(orig_native + b"X")
    res_native = canary_rollback.verify_release_artifacts(artifacts, sums_text)
    assert res_native["ok"] is False
    assert res_native["sha256_mismatch"] is True
    assert any("fractalpus-native.exe" in str(a) for a in res_native["failed_artifacts"])
    native_path.write_bytes(orig_native)

    # 3. Missing checksum entry.
    partial_sums = "\n".join(
        line for line in sums_text.splitlines() if "ghost-hands-windows.zip" not in line
    )
    res_missing = canary_rollback.verify_release_artifacts(artifacts, partial_sums)
    assert res_missing["ok"] is False
    assert res_missing["sha256_mismatch"] is True
    assert any("ghost-hands-windows.zip" in str(a) for a in res_missing["failed_artifacts"])

    # Live install remains completely untouched.
    assert marker.read_bytes() == before_bytes
    assert marker.stat().st_mtime_ns == before_mtime


def test_channel_normalization_and_strict_opt_in(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Default enabled=False blocks auto-upgrade; stable/local-main/latest/main are preserved."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    user_state = tmp_path / "user_state"
    monkeypatch.setattr(
        downstream_auto_upgrade,
        "default_user_config_path",
        lambda: user_state / "config.json",
    )

    # Default config is strictly opt-in (enabled=False).
    default_res = downstream_auto_upgrade.run_downstream_auto_upgrade(
        repo_root=repo_root,
        state_dir=user_state,
    )
    assert default_res.get("status") == "skipped"

    for channel in ("stable", "local-main", "latest", "main"):
        downstream_auto_upgrade.save_auto_upgrade_config(
            enabled=True,
            channel=channel,
            repo_root=repo_root,
        )
        cfg = downstream_auto_upgrade.resolve_auto_upgrade_config(repo_root=repo_root)
        assert cfg["channel"] == channel
        assert cfg["enabled"] is True


def test_upgrade_cli_parser_force_while_active_flag() -> None:
    """CLI parser exposes --force-while-active on `fractalpus upgrade`."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    upgrade_cell.register_parser(subparsers)
    args = parser.parse_args(["upgrade", "--force-while-active", "--json"])
    assert args.force_while_active is True
    assert args.json is True
