"""Behavioral tests for P37.3 multi_repo_hub_s0 Blood bridge & HUD telemetry."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.autopilot.multi_repo_hub import (
    aggregate_hub_state_s0,
    enroll_repo,
    inspect_hub_status,
    resolve_multi_repo_hub_s0_bin,
)
from fractalpus.vitals.live_hud_receipt_generator import (
    generate_multi_repo_hub_telemetry,
    refresh_live_hud_receipts,
)

FIXED_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _seed_hub_with_repos(tmp_path: Path, count: int = 12) -> tuple[Path, list[Path]]:
    """Enroll ``count`` temp repos and seed realistic tick/error states."""
    hub_dir = tmp_path / "hub"
    state_path = hub_dir / "autopilot_hub.json"
    repo_dirs: list[Path] = []
    for idx in range(count):
        repo = tmp_path / f"repo-{idx:02d}"
        repo.mkdir(parents=True, exist_ok=True)
        enroll_repo(repo, state_path=state_path, hub_dir=hub_dir)
        repo_dirs.append(repo)

    raw = json.loads(state_path.read_text(encoding="utf-8"))
    repos_map = raw["repos"]
    for idx, entry in enumerate(repos_map.values()):
        entry["tick_count"] = idx + 1
        if idx % 4 == 0:
            entry["status"] = "degraded"
            entry["last_errors"] = [f"err-{idx}-a", f"err-{idx}-b"]
        else:
            entry["status"] = "running"
            entry["last_errors"] = []
    state_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    return state_path, repo_dirs


def test_unbounded_12_repo_aggregation_and_inspect_status(tmp_path: Path) -> None:
    state_path, _ = _seed_hub_with_repos(tmp_path, count=12)

    py_agg = aggregate_hub_state_s0(
        state_path=state_path,
        prefer_native=False,
    )
    assert py_agg["ok"] is True
    assert py_agg["crate"] == "multi_repo_hub_s0"
    assert py_agg["used_native"] is False
    assert py_agg["backend"] == "python_fallback"
    assert py_agg["zero_gil"] is False
    assert py_agg["enrolled_repos_count"] == 12
    assert py_agg["degraded_repos_count"] == 3
    assert py_agg["active_repos_count"] == 9
    assert py_agg["total_tick_count"] == sum(range(1, 13))
    assert py_agg["total_error_count"] == 6
    assert py_agg["hud_status"] == "degraded"
    assert py_agg["elapsed_ms"] < 500.0

    status = inspect_hub_status(state_path=state_path)
    assert status["enrolled_repos_count"] == 12
    assert "hub_telemetry" in status
    assert status["hub_telemetry"]["enrolled_repos_count"] == 12
    assert status["hub_telemetry"]["degraded_repos_count"] == 3
    assert status["hub_telemetry"]["active_repos_count"] == 9


def test_python_fallback_and_native_parity(tmp_path: Path) -> None:
    state_path, _ = _seed_hub_with_repos(tmp_path, count=12)

    py_agg = aggregate_hub_state_s0(state_path=state_path, prefer_native=False)
    auto_agg = aggregate_hub_state_s0(state_path=state_path, prefer_native=True)

    for key in (
        "ok",
        "crate",
        "enrolled_repos_count",
        "active_repos_count",
        "degraded_repos_count",
        "total_tick_count",
        "total_error_count",
        "hud_status",
    ):
        assert auto_agg[key] == py_agg[key]

    resolved = resolve_multi_repo_hub_s0_bin()
    if resolved is not None:
        assert auto_agg["used_native"] is True
        assert auto_agg["backend"] == "blood_s0"
        assert auto_agg["zero_gil"] is True
    else:
        assert auto_agg["used_native"] is False
        assert auto_agg["backend"] == "python_fallback"
        assert auto_agg["zero_gil"] is False


def test_live_hud_multi_repo_hub_telemetry_and_refresh(tmp_path: Path) -> None:
    state_path, _ = _seed_hub_with_repos(tmp_path, count=12)
    repo_root = tmp_path / "synthetic-root"
    (repo_root / "fractalpus" / "commands").mkdir(parents=True, exist_ok=True)
    (repo_root / "fractalpus" / "commands" / "alpha_cmd.py").write_text(
        'COMMAND_SPEC = {"name": "alpha"}\n',
        encoding="utf-8",
    )
    (repo_root / "pyproject.toml").write_text(
        '[project]\nname = "synthetic"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo_root / "plugin.json").write_text(
        json.dumps({"name": "synthetic", "version": "0.1.0"}),
        encoding="utf-8",
    )

    telemetry = generate_multi_repo_hub_telemetry(
        repo_root,
        state_path=state_path,
        prefer_native=False,
        now_utc=FIXED_NOW,
    )
    assert telemetry["ok"] is True
    assert telemetry["generated_utc"] == FIXED_NOW.isoformat()
    assert telemetry["hud_status"] == "degraded"
    assert telemetry["enrolled_repos_count"] == 12
    assert telemetry["active_repos_count"] == 9
    assert telemetry["degraded_repos_count"] == 3
    assert telemetry["total_tick_count"] == sum(range(1, 13))
    assert telemetry["total_error_count"] == 6
    assert telemetry["backend"] == "python_fallback"

    refreshed = refresh_live_hud_receipts(
        repo_root,
        gpu_preference="cpu",
        now_utc=FIXED_NOW,
    )
    assert refreshed["ok"] is True
    assert "multi_repo_hub_telemetry" in refreshed["receipt_paths"]
    assert "multi_repo_hub_telemetry" in refreshed
    receipt_path = Path(refreshed["receipt_paths"]["multi_repo_hub_telemetry"])
    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["ok"] is True


def test_direct_blood_binary_if_present(tmp_path: Path) -> None:
    resolved = resolve_multi_repo_hub_s0_bin()
    if resolved is None:
        return
    bin_path, is_unified = resolved
    state_path, _ = _seed_hub_with_repos(tmp_path, count=12)
    cmd = (
        [str(bin_path), "multi-repo-hub-s0", "aggregate", str(state_path)]
        if is_unified
        else [str(bin_path), "aggregate", str(state_path)]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0, check=False)
    assert proc.returncode == 0, f"binary failed: {proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["crate"] == "multi_repo_hub_s0"
    assert payload["zero_gil"] is True
    assert payload["enrolled_repos_count"] == 12
    assert payload["degraded_repos_count"] == 3
    assert payload["active_repos_count"] == 9
