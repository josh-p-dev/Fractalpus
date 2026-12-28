"""Behavioral tests for REV83-02 (#3510) opt-in downstream auto-upgrade."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from fractalpus.autopilot.subsystems.downstream_auto_upgrade import (
    SUBSYSTEM_SPEC,
    run_downstream_auto_upgrade_tick,
)
from fractalpus.commands import auto_upgrade_cmd, upgrade_cmd
from fractalpus.upgrade_cells import downstream_auto_upgrade as dau

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_default_opt_in_disabled_and_config_precedence(tmp_path: Path) -> None:
    repo = tmp_path / "downstream"
    (repo / ".ops").mkdir(parents=True)
    user_cfg = tmp_path / "user_config.json"

    cfg = dau.resolve_auto_upgrade_config(repo, user_config_path=user_cfg)
    assert cfg["enabled"] is False
    assert cfg["allow_major"] is False
    assert cfg["check_interval_minutes"] == 15
    assert cfg["channel"] == "latest"

    dau.save_auto_upgrade_config(
        enabled=True,
        is_global=True,
        interval_minutes=30,
        user_config_path=user_cfg,
    )
    cfg_global = dau.resolve_auto_upgrade_config(repo, user_config_path=user_cfg)
    assert cfg_global["enabled"] is True
    assert cfg_global["check_interval_minutes"] == 30

    dau.save_auto_upgrade_config(
        enabled=False,
        repo_root=repo,
        interval_minutes=45,
        allow_major=True,
        user_config_path=user_cfg,
    )
    cfg_repo = dau.resolve_auto_upgrade_config(repo, user_config_path=user_cfg)
    assert cfg_repo["enabled"] is False
    assert cfg_repo["check_interval_minutes"] == 45
    assert cfg_repo["allow_major"] is True


def test_semver_major_guard_and_minor_patch_eligibility() -> None:
    ok_patch, reason_patch = dau.is_eligible_upgrade("5.3.0", "5.3.1", allow_major=False)
    assert ok_patch is True and reason_patch == "eligible"

    ok_minor, reason_minor = dau.is_eligible_upgrade("5.3.0", "5.4.0", allow_major=False)
    assert ok_minor is True and reason_minor == "eligible"

    blocked_major, reason_major = dau.is_eligible_upgrade("5.3.0", "6.0.0", allow_major=False)
    assert blocked_major is False and "major_upgrade_blocked" in reason_major

    allowed_major, reason_allowed = dau.is_eligible_upgrade("5.3.0", "6.0.0", allow_major=True)
    assert allowed_major is True and reason_allowed == "eligible"

    same_ver, reason_same = dau.is_eligible_upgrade("5.3.1", "v5.3.1", allow_major=True)
    assert same_ver is False and reason_same == "up_to_date"


def test_self_repo_is_skipped(tmp_path: Path) -> None:
    fake_self = tmp_path / "Fractalpus"
    (fake_self / "fractalpus").mkdir(parents=True)
    (fake_self / ".git").mkdir(parents=True)
    (fake_self / ".ops").mkdir(parents=True)
    (fake_self / "fractalpus" / "local_self_upgrade.py").write_text("# stub\n", encoding="utf-8")
    (fake_self / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")
    (fake_self / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/josh-p-dev/Fractalpus.git\n',
        encoding="utf-8",
    )
    user_cfg = tmp_path / "user.json"
    dau.save_auto_upgrade_config(enabled=True, repo_root=fake_self, user_config_path=user_cfg)

    res = dau.run_downstream_auto_upgrade(
        fake_self,
        user_config_path=user_cfg,
        state_dir=fake_self / ".ops",
        installed_version="5.3.0",
    )
    assert res["status"] == "skipped"
    assert res["skipped_reason"] == "self_repo"


def test_upgrade_execution_etag_304_and_rollback_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "downstream"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    user_cfg = tmp_path / "user.json"
    dau.save_auto_upgrade_config(enabled=True, repo_root=repo, interval_minutes=15, user_config_path=user_cfg)

    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    seen_etags: list[str] = []
    delegated_refs: list[str] = []

    def fetch_new(*, github_repo: str, etag: str = "") -> dict[str, object]:
        del github_repo
        seen_etags.append(etag)
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": "v5.3.2",
            "version": "5.3.2",
            "etag": '"etag-532"',
            "wheel_sha256_verified": True,
            "error": "",
        }

    def run_ok(target_ref: str, *, repo_root: Path | None = None) -> dict[str, object]:
        assert repo_root == repo.resolve()
        delegated_refs.append(target_ref)
        return {
            "ok": True,
            "changed": True,
            "installed_version": "5.3.2",
            "wheel_sha256_verified": True,
            "canary_ok": True,
            "rolled_back": False,
            "error": "",
        }

    res1 = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=user_cfg,
        state_dir=ops,
        installed_version="5.3.0",
        fetch_fn=fetch_new,
        upgrade_runner=run_ok,
        now=now,
    )
    assert res1["status"] == "upgraded"
    assert res1["upgraded_from"] == "5.3.0"
    assert res1["upgraded_to"] == "5.3.2"
    assert res1["canary_ok"] is True
    assert res1["rolled_back"] is False
    assert res1["etag"] == '"etag-532"'
    assert delegated_refs == ["v5.3.2"]

    # Interval not elapsed skips fetch
    res_cached = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=user_cfg,
        state_dir=ops,
        installed_version="5.3.2",
        fetch_fn=fetch_new,
        upgrade_runner=run_ok,
        now=now + timedelta(minutes=5),
    )
    assert res_cached["status"] == "skipped"
    assert res_cached["skipped_reason"] == "interval_not_elapsed"
    assert len(seen_etags) == 1

    # After interval, ETag 304 preserves cached version and handles rollback on older install
    def fetch_304(*, github_repo: str, etag: str = "") -> dict[str, object]:
        del github_repo
        seen_etags.append(etag)
        return {"ok": True, "status": 304, "not_modified": True, "tag": "", "version": "", "etag": etag, "error": ""}

    def run_rollback(target_ref: str) -> dict[str, object]:
        delegated_refs.append(target_ref)
        return {"ok": False, "canary_ok": False, "rolled_back": True, "error": "canary_failed"}

    res_rb = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=user_cfg,
        state_dir=ops,
        installed_version="5.3.0",
        fetch_fn=fetch_304,
        upgrade_runner=run_rollback,
        now=now + timedelta(minutes=20),
    )
    assert seen_etags[-1] == '"etag-532"'
    assert res_rb["status"] == "failed"
    assert res_rb["canary_ok"] is False
    assert res_rb["rolled_back"] is True
    assert res_rb["error"] == "canary_failed"


def test_lockfile_contention_and_stale_recovery(tmp_path: Path) -> None:
    lock_path = tmp_path / dau.LOCK_FILENAME
    # Live PID (current process) blocks second acquirer
    with dau.acquire_lock(lock_path) as first:
        assert first is True
        with dau.acquire_lock(lock_path) as second:
            assert second is False

    # Stale lock (old timestamp) is recovered automatically
    lock_path.write_text(
        json.dumps({"pid": 999999, "created_ts": time.time() - 3600.0}),
        encoding="utf-8",
    )
    with dau.acquire_lock(lock_path, stale_after_sec=60.0) as recovered:
        assert recovered is True


def test_subsystem_spec_contract_and_tick(tmp_path: Path) -> None:
    assert SUBSYSTEM_SPEC["name"] == "downstream_auto_upgrade"
    assert float(SUBSYSTEM_SPEC["cadence_sec"]) == 300.0
    assert float(SUBSYSTEM_SPEC["timeout_sec"]) == 180.0
    assert callable(SUBSYSTEM_SPEC["run"])

    res = run_downstream_auto_upgrade_tick({"repo_dir": tmp_path, "dry_run": True})
    assert res["ok"] is True
    assert res["subsystem"] == "downstream_auto_upgrade"
    assert res["result"]["status"] == "skipped"

    res_pos = run_downstream_auto_upgrade_tick(tmp_path, True)
    assert res_pos["ok"] is True
    assert res_pos["subsystem"] == "downstream_auto_upgrade"
    assert res_pos["result"]["status"] == "skipped"


def test_autopilot_supervisor_dispatches_downstream_auto_upgrade_without_type_error(
    tmp_path: Path,
) -> None:
    from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("downstream_auto_upgrade",),
    )
    payload = sup.tick(dry_run=True)
    assert payload["last_errors"] == []
    sub_state = payload["subsystems"]["downstream_auto_upgrade"]
    assert sub_state["ok"] is True
    assert "TypeError" not in json.dumps(payload["last_errors"])


def test_hook_isolated_self_test_and_latency() -> None:
    hook_path = REPO_ROOT / "hooks" / "guards" / "session_auto_upgrade.py"
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(hook_path), "--self-test"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "PASS: session_auto_upgrade self-test" in proc.stdout
    assert elapsed_ms < 5000.0


def test_schema_and_upgrade_cmd_forwarder(tmp_path: Path) -> None:
    schema = json.loads((REPO_ROOT / "fractalpus.config.schema.json").read_text(encoding="utf-8"))
    props = schema["properties"]["auto_upgrade"]
    assert props["type"] == "object"
    assert props["additionalProperties"] is False
    expected_keys = {
        "enabled",
        "channel",
        "check_interval_minutes",
        "allow_major",
        "verify_canary",
        "rollback_on_failure",
        "notify_on_upgrade",
    }
    assert expected_keys.issubset(props["properties"].keys())
    assert props["properties"]["enabled"]["default"] is False

    # Dead forwarder in upgrade_cmd.py must execute cleanly without AttributeError
    repo = tmp_path / "r"
    (repo / ".ops").mkdir(parents=True)
    user_cfg = tmp_path / "u.json"
    assert upgrade_cmd._is_auto_upgrade_hook_enabled(repo, user_config_path=user_cfg) is False
    dau.save_auto_upgrade_config(enabled=True, repo_root=repo, user_config_path=user_cfg)
    assert upgrade_cmd._is_auto_upgrade_hook_enabled(repo, user_config_path=user_cfg) is True


def test_cli_auto_upgrade_enable_status_disable(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "cli_repo"
    (repo / ".ops").mkdir(parents=True)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    auto_upgrade_cmd.register_parser(sub)

    args_en = parser.parse_args(["auto-upgrade", "enable", "--repo", str(repo), "--interval-minutes", "20", "--json"])
    assert auto_upgrade_cmd.cmd_auto_upgrade(args_en) == 0
    en_out = json.loads(capsys.readouterr().out)
    assert en_out["ok"] is True
    assert en_out["auto_upgrade"]["enabled"] is True
    assert en_out["auto_upgrade"]["check_interval_minutes"] == 20

    args_st = parser.parse_args(["auto-upgrade", "status", "--repo", str(repo), "--json"])
    assert auto_upgrade_cmd.cmd_auto_upgrade(args_st) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["config"]["enabled"] is True

    args_dis = parser.parse_args(["auto-upgrade", "disable", "--repo", str(repo), "--json"])
    assert auto_upgrade_cmd.cmd_auto_upgrade(args_dis) == 0
    dis_out = json.loads(capsys.readouterr().out)
    assert dis_out["auto_upgrade"]["enabled"] is False
    assert os.path.exists(dis_out["path"])


def test_p0_blocks_unverified_wheel_and_no_false_success(tmp_path: Path) -> None:
    repo = tmp_path / "downstream"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    user_cfg = tmp_path / "u.json"
    dau.save_auto_upgrade_config(enabled=True, repo_root=repo, user_config_path=user_cfg)

    called: list[str] = []

    def fetch_unverified(*, github_repo: str, etag: str = "") -> dict[str, object]:
        del github_repo, etag
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": "v5.3.9",
            "version": "5.3.9",
            "etag": '"e"',
            "wheel_sha256_verified": False,
            "error": "",
        }

    res_blocked = dau.run_downstream_auto_upgrade(
        repo,
        force=True,
        user_config_path=user_cfg,
        state_dir=ops,
        installed_version="5.3.0",
        fetch_fn=fetch_unverified,
        upgrade_runner=lambda ref, **_kw: called.append(ref) or {"ok": True},
    )
    assert res_blocked["status"] == "blocked"
    assert res_blocked["skipped_reason"] == "wheel_sha256_unverified"
    assert called == []

    def fetch_verified(*, github_repo: str, etag: str = "") -> dict[str, object]:
        del github_repo, etag
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": "v5.3.9",
            "version": "5.3.9",
            "etag": '"e2"',
            "wheel_sha256_verified": True,
            "error": "",
        }

    # No-op installer (changed=False) must record metadata_sync_only, never upgraded
    res_noop = dau.run_downstream_auto_upgrade(
        repo,
        force=True,
        user_config_path=user_cfg,
        state_dir=ops,
        installed_version="5.3.0",
        fetch_fn=fetch_verified,
        upgrade_runner=lambda ref, **_kw: {
            "ok": True,
            "changed": False,
            "installed_version": "5.3.0",
            "wheel_sha256_verified": True,
            "canary_ok": True,
            "rolled_back": False,
        },
    )
    assert res_noop["status"] == "metadata_sync_only"
    assert res_noop["upgraded_to"] == ""

    # Missing canary receipt must fail closed when verify_canary=True
    res_no_canary = dau.run_downstream_auto_upgrade(
        repo,
        force=True,
        user_config_path=user_cfg,
        state_dir=ops,
        installed_version="5.3.0",
        fetch_fn=fetch_verified,
        upgrade_runner=lambda ref, **_kw: {
            "ok": True,
            "changed": True,
            "installed_version": "5.3.9",
            "wheel_sha256_verified": True,
            "canary_ok": None,
            "rolled_back": False,
        },
    )
    assert res_no_canary["status"] == "failed"
    assert res_no_canary["error"] == "canary_not_verified"


def test_p1_strict_bool_and_fail_closed_config_save(tmp_path: Path) -> None:
    repo = tmp_path / "downstream"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    user_cfg = tmp_path / "u.json"
    cfg_path = ops / "fractalpus.json"
    cfg_path.write_text(
        json.dumps({"auto_upgrade": {"enabled": "false", "allow_major": "false"}}),
        encoding="utf-8",
    )
    cfg = dau.resolve_auto_upgrade_config(repo, user_config_path=user_cfg)
    assert cfg["enabled"] is False
    assert cfg["allow_major"] is False

    # Existing malformed JSON must raise ValueError instead of being overwritten
    cfg_path.write_text("{bad json", encoding="utf-8")
    try:
        dau.save_auto_upgrade_config(enabled=True, repo_root=repo, user_config_path=user_cfg)
        raise AssertionError("Expected ValueError for malformed config JSON")
    except ValueError:
        pass
    assert cfg_path.read_text(encoding="utf-8") == "{bad json"


def test_p1_downstream_monotonic_guard_without_git_tags(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "consumer"
    (repo / ".git").mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True)
    monkeypatch.setattr(dau, "get_installed_version", lambda: "5.3.0")

    up = upgrade_cmd._run_monotonic_guard(
        repo_root=repo,
        plugins_dir=plugins_dir,
        target_ref="v5.3.2",
        exact_tag=False,
    )
    assert up["allow_github_overwrite"] is True
    assert up["recommended_action"] == "proceed_github"

    eq = upgrade_cmd._run_monotonic_guard(
        repo_root=repo,
        plugins_dir=plugins_dir,
        target_ref="v5.3.0",
        exact_tag=False,
    )
    assert eq["allow_github_overwrite"] is False
    assert eq["recommended_action"] == "metadata_sync_only"

    down = upgrade_cmd._run_monotonic_guard(
        repo_root=repo,
        plugins_dir=plugins_dir,
        target_ref="v5.2.0",
        exact_tag=False,
    )
    assert down["allow_github_overwrite"] is False
    assert down["recommended_action"] == "block_downgrade"


def test_p2_hook_ack_uses_separate_file(tmp_path: Path) -> None:
    import importlib.util

    hook_path = REPO_ROOT / "hooks" / "guards" / "session_auto_upgrade.py"
    spec = importlib.util.spec_from_file_location("session_auto_upgrade_test", str(hook_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    repo = tmp_path / "consumer"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    state_payload = {
        "status": "upgraded",
        "upgraded_from": "5.3.0",
        "upgraded_to": "5.3.1",
        "canary_ok": None,
        "rolled_back": False,
        "next_check_utc": "2099-01-01T00:00:00Z",
    }
    state_path = ops / dau.STATE_FILENAME
    state_path.write_text(json.dumps(state_payload), encoding="utf-8")

    notice = mod.run_session_start_auto_upgrade(
        repo,
        user_config_path=tmp_path / "no_user.json",
        state_dir=ops,
        spawn_fn=lambda _r: None,
    )
    assert "canary unverified" in notice
    assert "5/5 PASS" not in notice
    # State file must remain untouched by ack write
    assert json.loads(state_path.read_text(encoding="utf-8")) == state_payload
    ack_data = json.loads((ops / dau.ACK_FILENAME).read_text(encoding="utf-8"))
    assert ack_data["last_notified_version"] == "5.3.1"
