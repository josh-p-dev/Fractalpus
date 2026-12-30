"""Behavioral acceptance tests for Crash A, Crash B, loud organ alarm, and monotonic ratchet."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus_cells import _deps
from fractalpus.capability_discovery import (
    _read_json_safe,
    _read_text_with_bom_detection,
)
from fractalpus.release_train.monotonic_ratchet_gate import run_monotonic_ratchet_gate
from fractalpus.release_train.policy import ReleaseTrainPolicy
from fractalpus.release_train.runner import (
    REASON_MONOTONIC_RATCHET_FAILED,
    plan_release,
)
from hooks.pre_invocation_cells import discover_and_run_cells
from hooks.pre_invocation_cells.loud_organ_alarm import check_degraded_organs_alarm
from hooks.pre_invocation_dispatcher import dispatch_pre_invocation


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _init_git_repo_with_commit(repo_root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_root, check=True)
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_root, check=True)
    subprocess.run(["git", "commit", "-m", "feat: initial commit"], cwd=repo_root, check=True, capture_output=True)


def test_crash_a_load_gear_shifting_without_scripts_on_sys_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    filtered_path = [p for p in sys.path if "scripts" not in p.replace("\\", "/").lower()]
    monkeypatch.setattr(sys, "path", filtered_path)
    monkeypatch.delitem(sys.modules, "gear_shifting", raising=False)
    monkeypatch.delitem(sys.modules, "scripts.gear_shifting", raising=False)

    _deps.reset_degraded_organs()
    loaded = _deps._load_gear_shifting()

    expected_symbols = (
        "AdaptiveGearController",
        "CoDelQueueDetector",
        "aimd_concurrency_step",
        "resolve_gear",
        "usl_n_peak",
    )
    for sym in expected_symbols:
        assert loaded.get(sym) is not None, f"expected {sym} to load cleanly"

    degraded = [row for row in _deps.get_degraded_organs() if row.get("organ") == "gear_shifting"]
    assert degraded == []


def test_crash_b_bom_detection_utf16_and_utf8(tmp_path: Path) -> None:
    utf16_le_file = tmp_path / "utf16_le.json"
    utf16_be_file = tmp_path / "utf16_be.json"
    utf8_bom_file = tmp_path / "utf8_bom.json"

    utf16_le_file.write_bytes(b"\xff\xfe" + '{"ok": true}'.encode("utf-16-le"))
    utf16_be_file.write_bytes(b"\xfe\xff" + '{"ok": true}'.encode("utf-16-be"))
    utf8_bom_file.write_bytes(b"\xef\xbb\xbf" + b'{"ok": true}')

    _deps.reset_degraded_organs()
    for path in (utf16_le_file, utf16_be_file, utf8_bom_file):
        text = _read_text_with_bom_detection(path)
        assert json.loads(text) == {"ok": True}
        assert _read_json_safe(path) == {"ok": True}

    assert _deps.get_degraded_organs() == []


def test_loud_organ_alarm_and_dynamic_cell_discovery(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    log_path = ops_dir / "degraded_organs.jsonl"

    now_iso = _utc_now_iso()
    recent_lines = [
        json.dumps({"utc": now_iso, "organ": "test_organ", "error": f"boom {i}"})
        for i in range(3)
    ]
    log_path.write_text("\n".join(recent_lines) + "\n", encoding="utf-8")

    resp = dispatch_pre_invocation({"cwd": str(tmp_path)}, allow_native=False)
    steps_text = json.dumps(resp.get("injectSteps", []))
    assert "[LOUD_ORGAN_ALARM]" in steps_text
    assert "test_organ" in steps_text
    assert "3" in steps_text

    # Verify bounded tail seek on a large (>200KB) file still finds the 3 recent errors.
    large_ops = tmp_path / "large" / ".ops"
    large_ops.mkdir(parents=True, exist_ok=True)
    large_log = large_ops / "degraded_organs.jsonl"
    padding_line = json.dumps({"utc": "2020-01-01T00:00:00Z", "organ": "old_organ", "error": "x" * 200})
    with large_log.open("w", encoding="utf-8") as fh:
        for _ in range(1000):
            fh.write(padding_line + "\n")
        for line in recent_lines:
            fh.write(line + "\n")
    assert large_log.stat().st_size > 200_000

    alarm = check_degraded_organs_alarm(large_ops)
    assert alarm is not None
    assert "[LOUD_ORGAN_ALARM]" in alarm
    assert "test_organ=3" in alarm

    # Verify dynamic drop-in cell discovery without editing pre_invocation_dispatcher.py.
    cells_dir = tmp_path / "custom_cells"
    cells_dir.mkdir(parents=True, exist_ok=True)
    (cells_dir / "sample_dropin.py").write_text(
        "def run_cell(payload, repo_root):\n"
        "    return {'injectSteps': ['[CUSTOM_DROPIN_OK]']}\n",
        encoding="utf-8",
    )
    cell_out = discover_and_run_cells({"cwd": str(tmp_path)}, tmp_path, cells_dir=cells_dir)
    assert "[CUSTOM_DROPIN_OK]" in json.dumps(cell_out.get("injectSteps", []))


def test_monotonic_ratchet_gate_modes_and_runner_wiring(tmp_path: Path) -> None:
    baseline = run_monotonic_ratchet_gate(tmp_path)
    assert baseline.ok is True
    assert baseline.passed is True
    assert baseline.failures == []

    # (a) Failed crucible receipt
    res_crucible = run_monotonic_ratchet_gate(
        tmp_path,
        crucible_receipt={"passed": False, "status": "failed"},
    )
    assert res_crucible.ok is False
    assert res_crucible.passed is False
    assert "crucible_failed" in res_crucible.failures

    # (b) Unwired new module regression
    res_unwired = run_monotonic_ratchet_gate(
        tmp_path,
        unwired_modules=["fractalpus/orphan_module.py"],
    )
    assert res_unwired.ok is False
    assert res_unwired.passed is False
    assert "unwired_new_module_regression" in res_unwired.failures

    # (c) Ghost Hands shortcut bypass
    res_bypass = run_monotonic_ratchet_gate(
        tmp_path,
        ghost_hands_bypass_violations=["shortcut_bypass:demo"],
    )
    assert res_bypass.ok is False
    assert res_bypass.passed is False
    assert "ghost_hands_shortcut_bypass" in res_bypass.failures

    # (d) >=3 recent degraded_organs.jsonl spike
    spike_log = tmp_path / "spike_degraded_organs.jsonl"
    now_iso = _utc_now_iso()
    spike_log.write_text(
        "\n".join(
            json.dumps({"timestamp": now_iso, "organ": "spike_organ", "error": f"err {i}"})
            for i in range(3)
        )
        + "\n",
        encoding="utf-8",
    )
    res_spike = run_monotonic_ratchet_gate(tmp_path, degraded_organs_path=spike_log)
    assert res_spike.ok is False
    assert res_spike.passed is False
    assert "degraded_organs_spike" in res_spike.failures

    # (e) Drop in organ_activation_audit active_live count
    res_drop = run_monotonic_ratchet_gate(
        tmp_path,
        organ_activation_current={"active_live": 4},
        organ_activation_baseline={"active_live": 5},
    )
    assert res_drop.ok is False
    assert res_drop.passed is False
    assert "organ_activation_active_live_drop" in res_drop.failures

    # Verify plan_release blocks with REASON_MONOTONIC_RATCHET_FAILED when ratchet fails.
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo_with_commit(repo)
    policy = ReleaseTrainPolicy(
        enabled=True,
        branch="main",
        remote="",
        min_commits=1,
        cooldown_seconds=0,
        require_ci_green=False,
        require_parity=False,
    )
    plan: dict[str, Any] = plan_release(
        repo,
        branch="main",
        policy=policy,
        run_parity=False,
        run_behavioral_delta=False,
        run_monotonic_ratchet=True,
        monotonic_ratchet_kwargs={"crucible_receipt": {"passed": False, "status": "failed"}},
    )
    assert plan["ok"] is False
    assert plan["reason"] == REASON_MONOTONIC_RATCHET_FAILED


def test_monotonic_ratchet_gate_utc_key_expiration_and_recent_spike(tmp_path: Path) -> None:
    # Old entries using the real "utc" key expire cleanly outside degraded_window_seconds.
    stale_log = tmp_path / "stale_utc_degraded_organs.jsonl"
    stale_log.write_text(
        "\n".join(
            json.dumps(
                {"utc": "2020-01-01T00:00:00Z", "organ": "stale_utc_organ", "error": f"old {i}"}
            )
            for i in range(5)
        )
        + "\n",
        encoding="utf-8",
    )
    res_stale = run_monotonic_ratchet_gate(
        tmp_path,
        degraded_organs_path=stale_log,
        degraded_window_seconds=3600,
    )
    assert res_stale.ok is True
    assert res_stale.passed is True
    assert res_stale.failures == []
    assert res_stale.checks["degraded_organs"]["spiking_organs"] == {}

    # Recent >=3 spike using the real "utc" key still fails closed.
    recent_log = tmp_path / "recent_utc_degraded_organs.jsonl"
    now_iso = _utc_now_iso()
    recent_log.write_text(
        "\n".join(
            json.dumps({"utc": now_iso, "organ": "recent_utc_organ", "error": f"boom {i}"})
            for i in range(3)
        )
        + "\n",
        encoding="utf-8",
    )
    res_recent = run_monotonic_ratchet_gate(
        tmp_path,
        degraded_organs_path=recent_log,
        degraded_window_seconds=3600,
    )
    assert res_recent.ok is False
    assert res_recent.passed is False
    assert "degraded_organs_spike" in res_recent.failures
    assert res_recent.checks["degraded_organs"]["spiking_organs"] == {"recent_utc_organ": 3}
