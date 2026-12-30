"""End-to-end tests for MultiRepoAutopilotHub -> downstream_auto_upgrade pipeline.

Strictly isolated in tmp_path so global autopilot_hub.json is never touched.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot import multi_repo_hub as hub_mod
from fractalpus.autopilot import native_hub_bridge, native_tick_bridge
from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    enroll_repo,
    list_enrolled_repos,
    prune_stale_repos,
)
from fractalpus.autopilot.subsystems import downstream_auto_upgrade as subsys_mod


@pytest.fixture(autouse=True)
def _isolate_hub_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    hub_dir = tmp_path / "isolated_hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    state_path = hub_dir / "autopilot_hub.json"
    monkeypatch.setenv("FRACTALPUS_AUTOPILOT_HUB_DIR", str(hub_dir))
    monkeypatch.setenv("FRACTALPUS_AUTOPILOT_HUB_STATE", str(state_path))
    return {"hub_dir": hub_dir, "state_path": state_path}


def _init_downstream_repo(base_dir: Path, name: str = "downstream-repo") -> Path:
    repo_dir = base_dir / name
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"auto_upgrade": {"enabled": True}}, indent=2),
        encoding="utf-8",
    )
    return repo_dir


def test_hub_run_once_native_bridges_valid_kwargs_and_executes_subsystem(
    tmp_path: Path,
    _isolate_hub_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = _init_downstream_repo(tmp_path, "repo-native-ok")
    hub_dir = _isolate_hub_env["hub_dir"]
    state_path = _isolate_hub_env["state_path"]

    native_calls: dict[str, list[dict[str, Any]]] = {"hub": [], "tick": []}
    upgrade_calls: list[dict[str, Any]] = []

    monkeypatch.setattr(
        native_hub_bridge,
        "resolve_autopilot_hub_bin",
        lambda *, repo_root=None: Path("mock-hub-bin"),
    )

    def _fake_run_hub_tick(**kwargs: Any) -> dict[str, Any]:
        native_calls["hub"].append(kwargs)
        assert "use_native" not in kwargs
        assert kwargs.get("disable_native") is False
        return {"used_native": False, "ok": True, "status": "running"}

    monkeypatch.setattr(native_hub_bridge, "run_hub_tick", _fake_run_hub_tick)

    monkeypatch.setattr(
        native_tick_bridge,
        "resolve_autopilot_native_bin",
        lambda *, repo_root=None: Path("mock-tick-bin"),
    )

    def _fake_run_native_tick(**kwargs: Any) -> dict[str, Any]:
        native_calls["tick"].append(kwargs)
        assert "use_native" not in kwargs
        assert kwargs.get("prefer_native") is True
        return {"used_native": False, "ok": True, "status": "running"}

    monkeypatch.setattr(native_tick_bridge, "run_native_autopilot_tick", _fake_run_native_tick)

    def _fake_upgrade(**kwargs: Any) -> dict[str, Any]:
        upgrade_calls.append(kwargs)
        return {
            "status": "up_to_date",
            "action": "noop",
            "reason": "already_latest",
            "skipped_reason": "",
            "error": "",
            "active_shifts": 0,
            "installed_version": "1.0.0",
            "latest_version": "1.0.0",
            "target_ref": "v1.0.0",
        }

    monkeypatch.setattr(subsys_mod, "run_downstream_auto_upgrade", _fake_upgrade)

    enroll_repo(
        repo_dir,
        subsystems=["downstream_auto_upgrade"],
        state_path=state_path,
        hub_dir=hub_dir,
    )
    hub = MultiRepoAutopilotHub(state_path=state_path, hub_dir=hub_dir)
    receipts = hub.run_once()

    assert len(receipts) == 1
    assert receipts[0]["status"] == "running"
    assert receipts[0]["error_count"] == 0
    assert len(native_calls["hub"]) == 1
    assert len(native_calls["tick"]) == 1
    assert len(upgrade_calls) == 1


def test_hub_native_bridge_typeerror_falls_back_cleanly(
    tmp_path: Path,
    _isolate_hub_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = _init_downstream_repo(tmp_path, "repo-native-typeerror")
    hub_dir = _isolate_hub_env["hub_dir"]
    state_path = _isolate_hub_env["state_path"]
    upgrade_calls: list[dict[str, Any]] = []

    monkeypatch.setattr(
        native_hub_bridge,
        "resolve_autopilot_hub_bin",
        lambda *, repo_root=None: Path("mock-hub-bin"),
    )

    def _raising_hub_tick(**_kwargs: Any) -> dict[str, Any]:
        raise TypeError("simulated unexpected keyword argument")

    monkeypatch.setattr(native_hub_bridge, "run_hub_tick", _raising_hub_tick)

    monkeypatch.setattr(
        native_tick_bridge,
        "resolve_autopilot_native_bin",
        lambda *, repo_root=None: Path("mock-tick-bin"),
    )

    def _raising_native_tick(**_kwargs: Any) -> dict[str, Any]:
        raise TypeError("simulated signature mismatch")

    monkeypatch.setattr(native_tick_bridge, "run_native_autopilot_tick", _raising_native_tick)

    def _fake_upgrade(**kwargs: Any) -> dict[str, Any]:
        upgrade_calls.append(kwargs)
        return {"status": "ok", "action": "checked"}

    monkeypatch.setattr(subsys_mod, "run_downstream_auto_upgrade", _fake_upgrade)

    enroll_repo(
        repo_dir,
        subsystems=["downstream_auto_upgrade"],
        state_path=state_path,
        hub_dir=hub_dir,
    )
    hub = MultiRepoAutopilotHub(state_path=state_path, hub_dir=hub_dir)
    receipts = hub.run_once()

    assert len(receipts) == 1
    assert receipts[0]["status"] == "running"
    assert receipts[0]["error_count"] == 0
    assert len(upgrade_calls) == 1


def test_native_fast_path_does_not_starve_downstream_auto_upgrade(
    tmp_path: Path,
    _isolate_hub_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = _init_downstream_repo(tmp_path, "repo-no-starvation")
    hub_dir = _isolate_hub_env["hub_dir"]
    state_path = _isolate_hub_env["state_path"]
    upgrade_calls: list[dict[str, Any]] = []

    monkeypatch.setattr(
        hub_mod,
        "_try_blood_s0_tick",
        lambda _repo, _entry: {"used_native": True, "ok": True, "status": "running"},
    )

    def _fake_upgrade(**kwargs: Any) -> dict[str, Any]:
        upgrade_calls.append(kwargs)
        return {"status": "up_to_date", "action": "noop", "reason": "current"}

    monkeypatch.setattr(subsys_mod, "run_downstream_auto_upgrade", _fake_upgrade)

    enroll_repo(
        repo_dir,
        subsystems=["downstream_auto_upgrade"],
        state_path=state_path,
        hub_dir=hub_dir,
    )
    hub = MultiRepoAutopilotHub(state_path=state_path, hub_dir=hub_dir)
    merged = hub._default_tick(repo_dir, {"subsystems": ["downstream_auto_upgrade"]})

    assert merged["used_native"] is True
    assert merged["status"] == "running"
    assert len(upgrade_calls) == 1


def test_prune_stale_repos_and_run_once_remove_deleted_repos(
    tmp_path: Path,
    _isolate_hub_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = _isolate_hub_env["hub_dir"]
    state_path = _isolate_hub_env["state_path"]

    valid_repo = _init_downstream_repo(tmp_path, "repo-valid")
    stale_repo_a = _init_downstream_repo(tmp_path, "repo-stale-a")
    stale_repo_b = _init_downstream_repo(tmp_path, "repo-stale-b")

    enroll_repo(
        valid_repo,
        subsystems=["downstream_auto_upgrade"],
        state_path=state_path,
        hub_dir=hub_dir,
    )
    enroll_repo(
        stale_repo_a,
        subsystems=["downstream_auto_upgrade"],
        state_path=state_path,
        hub_dir=hub_dir,
    )
    enroll_repo(
        stale_repo_b,
        subsystems=["downstream_auto_upgrade"],
        state_path=state_path,
        hub_dir=hub_dir,
    )

    shutil.rmtree(stale_repo_a)
    prune_res = prune_stale_repos(state_path=state_path, hub_dir=hub_dir)
    assert prune_res["ok"] is True
    assert prune_res["pruned_count"] == 1
    assert prune_res["remaining_count"] == 2

    shutil.rmtree(stale_repo_b)
    monkeypatch.setattr(
        subsys_mod,
        "run_downstream_auto_upgrade",
        lambda **_kwargs: {"status": "ok", "action": "noop"},
    )
    hub = MultiRepoAutopilotHub(state_path=state_path, hub_dir=hub_dir)
    receipts = hub.run_once()

    assert len(receipts) == 1
    assert Path(receipts[0]["repo_dir"]).resolve() == valid_repo.resolve()
    remaining = list_enrolled_repos(state_path=state_path, hub_dir=hub_dir)
    assert len(remaining) == 1
    assert Path(remaining[0]["repo_dir"]).resolve() == valid_repo.resolve()


def test_downstream_auto_upgrade_tick_telemetry_exceptions_and_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert float(subsys_mod.SUBSYSTEM_SPEC["timeout_sec"]) == 180.0

    repo_dir = _init_downstream_repo(tmp_path, "repo-telemetry")
    hub_dir = tmp_path / "hub-timeout-check"
    state_path = hub_dir / "autopilot_hub.json"
    enroll_repo(
        repo_dir,
        interval=0.05,
        dry_run=True,
        subsystems=["downstream_auto_upgrade"],
        state_path=state_path,
        hub_dir=hub_dir,
    )
    monkeypatch.setattr(
        subsys_mod,
        "run_downstream_auto_upgrade",
        lambda **_kwargs: {"status": "ok", "action": "noop"},
    )
    hub = MultiRepoAutopilotHub(state_path=state_path, hub_dir=hub_dir)
    hub.run_once()
    assert len(hub._supervisors) == 1
    sup = next(iter(hub._supervisors.values()))
    assert float(sup.subsystem_timeouts["downstream_auto_upgrade"]) >= 240.0
    expected_fields = {
        "ok",
        "status",
        "subsystem",
        "action",
        "reason",
        "skipped_reason",
        "error",
        "active_shifts",
        "installed_version",
        "latest_version",
        "target_ref",
        "result",
    }

    monkeypatch.setattr(
        subsys_mod,
        "run_downstream_auto_upgrade",
        lambda **_kwargs: {
            "status": "upgraded",
            "action": "upgrade",
            "reason": "new_release",
            "skipped_reason": "",
            "error": "",
            "active_shifts": 2,
            "installed_version": "1.0.0",
            "latest_version": "1.1.0",
            "target_ref": "v1.1.0",
        },
    )
    ok_payload = subsys_mod.run_downstream_auto_upgrade_tick(repo_dir, {"dry_run": True})
    assert expected_fields.issubset(ok_payload.keys())
    assert ok_payload["ok"] is True
    assert ok_payload["status"] == "upgraded"
    assert ok_payload["subsystem"] == "downstream_auto_upgrade"
    assert ok_payload["active_shifts"] == 2
    assert ok_payload["installed_version"] == "1.0.0"
    assert ok_payload["latest_version"] == "1.1.0"
    assert ok_payload["target_ref"] == "v1.1.0"
    assert isinstance(ok_payload["result"], dict)

    def _boom(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("network down")

    monkeypatch.setattr(subsys_mod, "run_downstream_auto_upgrade", _boom)
    err_payload = subsys_mod.run_downstream_auto_upgrade_tick(repo_dir, {"dry_run": False})
    assert expected_fields.issubset(err_payload.keys())
    assert err_payload["ok"] is False
    assert err_payload["status"] == "error"
    assert err_payload["subsystem"] == "downstream_auto_upgrade"
    assert "RuntimeError: network down" in err_payload["error"]
    assert err_payload["active_shifts"] == 0
    assert err_payload["result"] == {}
