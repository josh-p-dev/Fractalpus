"""SING-15A (#9763): Pure-Blood S0 shift_card_scan_s0 wired into fractalpus-native status."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = REPO_ROOT / "fractalpus-native"
CLI_DIR = NATIVE_DIR / "cli"
SCS_DIR = NATIVE_DIR / "shift_card_scan_s0"


def _resolve_native_binary() -> Path | None:
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    exe = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    candidates = [
        CLI_DIR / "target" / "release" / exe,
        NATIVE_DIR / "target" / "release" / exe,
        CLI_DIR / "target" / "debug" / exe,
        NATIVE_DIR / "target" / "debug" / exe,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _run_native(native_bin: Path, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(native_bin), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def test_shift_card_scan_s0_registered_and_unsafe_free() -> None:
    workspace_text = (NATIVE_DIR / "workspace.blood").read_text(encoding="utf-8")
    cli_pkg_text = (CLI_DIR / "package.blood").read_text(encoding="utf-8")
    cli_health_text = (CLI_DIR / "health.blood").read_text(encoding="utf-8")
    cli_main_text = (CLI_DIR / "main.blood").read_text(encoding="utf-8")
    scs_pkg_text = (SCS_DIR / "package.blood").read_text(encoding="utf-8")
    scan_text = (SCS_DIR / "src" / "scan.blood").read_text(encoding="utf-8")

    assert '"shift_card_scan_s0"' in workspace_text
    assert 'name: "shift_card_scan_s0"' in cli_pkg_text
    assert '"shift_card_scan_s0"' in cli_health_text
    assert "scan_shift_cards_summary" in cli_main_text
    assert "shift_card_scan_s0.scan_shift_cards" in cli_health_text
    assert "allow_ffi" not in scs_pkg_text
    assert "std.Unsafe" not in scan_text
    assert "extern " not in scan_text


def test_native_status_json_missing_shifts_dir(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"title": "Missing Shifts Test", "status": "active"}),
        encoding="utf-8",
    )

    proc = _run_native(native_bin, ["status", "--json"], cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    # Preserve existing status_view.v1 fields.
    assert data["schema_version"] == "status_view.v1"
    assert "mission" in data
    assert "progress" in data
    assert "lanes" in data
    assert "blockers" in data
    assert "cost" in data
    assert "source_status" in data
    assert "bus_inbox" in data

    scs = data["shift_card_scan"]
    assert scs["ok"] is True
    assert scs["backend"] == "native_blood_s0"
    assert scs["engine"] == "shift_card_scan_s0"
    assert scs["dir_exists"] is False
    assert scs["total_scanned"] == 0
    assert scs["active_count"] == 0
    assert scs["retired_count"] == 0
    assert scs["stale_count"] == 0
    assert scs["corrupt_count"] == 0


def test_native_status_json_bom_corrupt_and_statuses(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"title": "SING-15A Fixture", "status": "active"}),
        encoding="utf-8",
    )

    # Sidecars ignored by scanner.
    (shifts_dir / "a.staleness").write_text("123", encoding="utf-8")
    (shifts_dir / "b.staleness.json").write_text("{}", encoding="utf-8")
    (shifts_dir / "readme.txt").write_text("ignore", encoding="utf-8")

    # UTF-8 BOM active card.
    (shifts_dir / "01_bom_active.json").write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({"conversation_id": "cid-1", "slot": "s1", "status": "active"}).encode("utf-8")
    )
    # Normal active card.
    (shifts_dir / "02_running.json").write_text(
        json.dumps({"conversation_id": "cid-2", "slot": "s2", "status": "running"}),
        encoding="utf-8",
    )
    # Retired card.
    (shifts_dir / "03_retired.json").write_text(
        json.dumps({"conversation_id": "cid-3", "slot": "s3", "status": "archived"}),
        encoding="utf-8",
    )
    # Stale card.
    (shifts_dir / "04_stale.json").write_text(
        json.dumps({"conversation_id": "cid-4", "slot": "s4", "status": "stale"}),
        encoding="utf-8",
    )
    # Corrupt / truncated JSON.
    (shifts_dir / "05_truncated.json").write_text('{"conversation_id":"cid-5"', encoding="utf-8")
    # Invalid UTF-8 bytes with BOM.
    (shifts_dir / "06_bad_utf8.json").write_bytes(b"\xef\xbb\xbf\xff\xfe")

    proc = _run_native(native_bin, ["status", "--json"], cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    assert data["schema_version"] == "status_view.v1"
    scs = data["shift_card_scan"]
    assert scs["ok"] is True
    assert scs["backend"] == "native_blood_s0"
    assert scs["engine"] == "shift_card_scan_s0"
    assert scs["dir_exists"] is True
    assert scs["total_scanned"] == 6
    assert scs["active_count"] == 2
    assert scs["retired_count"] == 1
    assert scs["stale_count"] == 1
    assert scs["corrupt_count"] == 2
    assert scs["ignored_sidecars"] == 3
    assert scs["bom_stripped_count"] == 2
    assert isinstance(scs["scan_ms"], (int, float))
    assert scs["scan_ms"] >= 0.0


def test_native_status_json_latency_200_cards(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"title": "Latency Fixture", "status": "active"}),
        encoding="utf-8",
    )
    statuses = ("active", "retired", "stale")
    for idx in range(200):
        payload = {
            "conversation_id": f"cid-{idx:04d}",
            "slot": f"slot-{idx:04d}",
            "level": "L3",
            "role": "builder",
            "status": statuses[idx % len(statuses)],
        }
        (shifts_dir / f"card_{idx:04d}.json").write_text(json.dumps(payload), encoding="utf-8")

    # Warm OS page cache once so we measure steady-state scan latency rather than cold AV/FS scan.
    _run_native(native_bin, ["status", "--json"], cwd=tmp_path)
    t0 = time.perf_counter()
    proc = _run_native(native_bin, ["status", "--json"], cwd=tmp_path)
    wall_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    scs = data["shift_card_scan"]
    assert scs["total_scanned"] == 200
    assert scs["active_count"] + scs["retired_count"] + scs["stale_count"] == 200
    assert scs["corrupt_count"] == 0
    assert scs["scan_ms"] < 2000.0
    assert wall_ms >= scs["scan_ms"]
