"""Behavioral tests for BH-20A (#9595) daemon_supervisor strangler-fig extractions."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fractalpus.strangler_cells import daemon_supervisor_helpers as ds_helpers


def test_latest_merge_event_ts_reads_most_recent_merged_row(tmp_path: Path) -> None:
    log_path = tmp_path / ".ops" / "autopilot" / "merge_train_v2.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text(
        "\n".join(
            [
                json.dumps({"timestamp": "2027-01-01T10:00:00Z", "merged_prs": [101]}),
                json.dumps({"timestamp": "2027-01-01T11:00:00Z", "merged_prs": []}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ts = ds_helpers.latest_merge_event_ts(tmp_path, None)
    assert ts is not None
    assert ds_helpers.latest_merge_event_ts(tmp_path, ts + 60.0) == ts + 60.0


def test_resolve_current_package_version_prefers_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "9.8.7"\n',
        encoding="utf-8",
    )
    assert ds_helpers.resolve_current_package_version(tmp_path) == "9.8.7"


def test_load_live_autopilot_config_caches_by_stat_sig(tmp_path: Path) -> None:
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({"autopilot": {"ci_triage": False}}), encoding="utf-8")

    sig1, data1 = ds_helpers.load_live_autopilot_config(tmp_path, None, {})
    assert sig1 is not None
    assert data1 == {"autopilot": {"ci_triage": False}}

    sig2, data2 = ds_helpers.load_live_autopilot_config(tmp_path, sig1, data1)
    assert sig2 == sig1
    assert data2 is data1

    cfg_path.unlink()
    sig3, data3 = ds_helpers.load_live_autopilot_config(tmp_path, sig2, data2)
    assert sig3 is None
    assert data3 == {}


def test_build_status_payload_marks_stale_running_as_stopped(tmp_path: Path) -> None:
    inspection = SimpleNamespace(is_active=False, is_stale=True, pid=None, data=None)
    payload = ds_helpers.build_status_payload(
        inspection=inspection,
        status_data={
            "status": "running",
            "pid": 4242,
            "tick_count": 7,
            "active_subsystems": ["custom"],
            "shifts_dir": "/ignored/when/stopped",
        },
        pid_path=tmp_path / "daemon.pid",
        status_path=tmp_path / "status.json",
        default_active_subsystems=("heartbeat",),
        default_shifts_dir=tmp_path / "shifts",
        last_tick_cells={"a": 1},
        evaluate_backpressure_fn=lambda: {"throttled": False},
        lease_health_fn=lambda: {"total_evicted": 0},
        last_hook_watchdog_event={"ok": True},
    )
    assert payload["alive"] is False
    assert payload["status"] == "stopped"
    assert payload["pid"] == 4242
    assert payload["tick_count"] == 7
    assert payload["active_subsystems"] == ["heartbeat"]
    assert payload["shifts_dir"] == str(tmp_path / "shifts")
    assert payload["last_hook_watchdog_event"] == {"ok": True}


def test_run_smartscript_canary_dry_run_and_absent_store(tmp_path: Path) -> None:
    assert ds_helpers.run_smartscript_canary(tmp_path, dry_run=True) == {
        "dry_run": True,
        "status": "dry_run_fast_path",
    }
    res = ds_helpers.run_smartscript_canary(tmp_path, dry_run=False)
    assert res["status"] == "skipped"
    assert res["reason"] == "smartscripts_store_absent"


def test_strangler_helpers_line_count_under_800() -> None:
    helpers_path = Path(ds_helpers.__file__)
    assert len(helpers_path.read_text(encoding="utf-8").splitlines()) < 800
