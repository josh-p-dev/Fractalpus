"""Behavioral tests for v5.4.7 P0 consumer hardening fixes (#4271).

Covers:
1. P0 #9: `ci_triage_v2` draft PR filtering, RAM `can_spawn == false` backpressure,
   and `infra_billing_or_quota` zero-step/billing classification + rate-limited alerts.
2. P0 #15: `rotation.py` atomic per-`from_cid` rotation lock/claim guard and
   RAM `can_spawn == false` backpressure.
3. P0 #16: `comms/directory.py` cwd-first `_find_repo_root(start=None)` and
   `resolve_comms_ops_dir()` in standalone repositories.
4. P0 #11: `perturbation_scoreboard_v2.discover_intelligent_gates` dynamic package
   root discovery (`pyproject.toml`, `src/`, top-level packages, explicit `pkg_dir`).
5. P0 #18 / #4047: Windows `[WinError 5]` bounded retry + in-place atomic overlay
   fallback and dual-schema (`hooks.json` + `.codex/hooks.json`) absolute-Python stamping.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.ci_triage_v2 import CITriageSniperV2, classify_failure
from fractalpus.autopilot.heartbeat_cells.governor import DynamicResourceGovernor
from fractalpus.autopilot.heartbeat_supervisor import HeartbeatSupervisorDaemon
from fractalpus.commands.cli_cells import _install_helpers, upgrade_cell
from fractalpus.comms import directory as comms_dir
from fractalpus.jev_cells import perturbation_scoreboard_v2 as sb_v2


def _cp(cmd: list[str], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# 1. P0 #9 — CITriageSniperV2 storm guards
# ---------------------------------------------------------------------------


def test_ci_triage_skips_draft_prs_and_requests_is_draft_field(tmp_path: Path) -> None:
    captured_cmds: list[list[str]] = []
    launched: list[list[str]] = []

    prs = [
        {
            "number": 101,
            "isDraft": True,
            "headRefName": "wip/draft-pr",
            "headRefOid": "aaaa1111bbbb2222",
            "url": "https://github.com/org/repo/pull/101",
            "title": "WIP draft",
            "files": [{"path": "app/main.py"}],
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/9001/job/1",
                }
            ],
        },
        {
            "number": 102,
            "isDraft": False,
            "headRefName": "fix/real-pr",
            "headRefOid": "cccc3333dddd4444",
            "url": "https://github.com/org/repo/pull/102",
            "title": "Real PR",
            "files": [{"path": "app/main.py"}],
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/9002/job/2",
                }
            ],
        },
    ]

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        if cmd[:3] == ["gh", "pr", "list"]:
            return _cp(cmd, stdout=json.dumps(prs))
        if cmd[:3] == ["gh", "run", "view"]:
            return _cp(cmd, stdout="AssertionError in app/main.py:12\n")
        if cmd[:3] == ["fractalpus", "bus", "launch-sniper"]:
            launched.append(cmd)
            return _cp(cmd, stdout="{}")
        return _cp(cmd, stdout="")

    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        use_jev=False,
        subprocess_runner=runner,
        comms_emitter=lambda *a, **kw: {"ok": True},
        clock=lambda: 1000.0,
    )
    res = sniper.run_once()

    pr_list_cmds = [c for c in captured_cmds if c[:3] == ["gh", "pr", "list"]]
    assert len(pr_list_cmds) == 1
    assert "isDraft" in pr_list_cmds[0][pr_list_cmds[0].index("--json") + 1].split(",")
    assert res["skipped_draft_prs"] == [101]
    assert res["processed_prs"] == [102]
    # No log fetch or sniper dispatch for draft PR #101.
    assert not any("9001" in " ".join(c) for c in captured_cmds)
    assert len(launched) == 1
    assert "102" in " ".join(launched[0])


def test_ci_triage_defers_sniper_under_low_ram_backpressure(tmp_path: Path) -> None:
    launched: list[list[str]] = []
    prs = [
        {
            "number": 201,
            "isDraft": False,
            "headRefName": "fix/boom",
            "headRefOid": "eeee5555ffff6666",
            "files": [{"path": "pkg/mod.py"}],
            "statusCheckRollup": [
                {
                    "name": "Fast gate",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/9100/job/1",
                }
            ],
        }
    ]

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return _cp(cmd, stdout=json.dumps(prs))
        if cmd[:3] == ["gh", "run", "view"]:
            return _cp(cmd, stdout="FAILED tests/test_mod.py::test_a\n")
        if cmd[:3] == ["fractalpus", "bus", "launch-sniper"]:
            launched.append(cmd)
            return _cp(cmd, stdout="{}")
        return _cp(cmd, stdout="")

    low_ram_gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        min_ram_headroom_gb=10.0,
        ram_probe=lambda: 2.5,
        cpu_probe=lambda: 25.0,
        worktree_probe=lambda: 2,
    )
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        use_jev=False,
        governor=low_ram_gov,
        subprocess_runner=runner,
        comms_emitter=lambda *a, **kw: {"ok": True},
        clock=lambda: 2000.0,
    )
    res = sniper.run_once()

    assert launched == []
    assert res["deferred_prs"] == [201]
    assert res["actions"][0]["action"] == "defer_ci_triage_governor"
    assert res["actions"][0]["reason"] == "ram_below_headroom"
    state = json.loads(sniper.state_path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
    assert state["dispatched"] == {}


def test_ci_triage_billing_and_zero_step_never_spawn_and_rate_limit_alerts(tmp_path: Path) -> None:
    billing_log = (
        "The job was not started because recent account payments have failed "
        "or your spending limit needs to be increased."
    )
    cls_billing = classify_failure(billing_log, check_name="Fast gate", use_jev=True)
    assert cls_billing["family"] == "infra_billing_or_quota"
    assert cls_billing["deterministic_category"] == "infra_billing_or_quota"
    assert cls_billing["used_jev"] is False

    cls_zero_step = classify_failure(
        "",
        check_name="CI",
        check={"name": "CI", "conclusion": "FAILURE", "steps": []},
    )
    assert cls_zero_step["family"] == "infra_billing_or_quota"

    launched: list[list[str]] = []
    alerts: list[tuple[str, dict[str, Any]]] = []
    now_box = [1000.0]

    prs = [
        {
            "number": 301,
            "isDraft": False,
            "headRefName": "feat/one",
            "headRefOid": "1111aaaa2222bbbb",
            "files": [{"path": "pkg/a.py"}],
            "statusCheckRollup": [
                {
                    "name": "Fast gate",
                    "conclusion": "FAILURE",
                    "steps": [],
                    "detailsUrl": "https://github.com/org/repo/actions/runs/9201/job/1",
                }
            ],
        },
        {
            "number": 302,
            "isDraft": False,
            "headRefName": "feat/two",
            "headRefOid": "3333cccc4444dddd",
            "files": [{"path": "pkg/b.py"}],
            "statusCheckRollup": [
                {
                    "name": "Fast gate",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/9202/job/1",
                }
            ],
        },
    ]

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return _cp(cmd, stdout=json.dumps(prs))
        if cmd[:3] == ["gh", "run", "view"]:
            return _cp(cmd, stdout=billing_log)
        if cmd[:3] == ["fractalpus", "bus", "launch-sniper"]:
            launched.append(cmd)
            return _cp(cmd, stdout="{}")
        return _cp(cmd, stdout="")

    def emit(target: str, **kwargs: Any) -> dict[str, Any]:
        alerts.append((target, kwargs))
        return {"ok": True}

    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        use_jev=False,
        billing_alert_cooldown_sec=3600.0,
        subprocess_runner=runner,
        comms_emitter=emit,
        clock=lambda: now_box[0],
    )
    res1 = sniper.run_once()
    assert launched == []
    assert [t for t, _ in alerts] == ["@l0", "@cos"]
    assert res1["actions"][0]["action"] == "alert_infra_billing_or_quota"
    assert res1["actions"][1]["action"] == "skip_infra_billing_or_quota_rate_limited"

    # After cooldown expires, a fresh alert is allowed.
    now_box[0] = 5000.0
    res2 = sniper.run_once()
    assert launched == []
    assert [t for t, _ in alerts] == ["@l0", "@cos", "@l0", "@cos"]
    assert res2["actions"][0]["action"] == "alert_infra_billing_or_quota"


# ---------------------------------------------------------------------------
# 2. P0 #15 — rotation.py atomic per-from_cid lock & RAM backpressure
# ---------------------------------------------------------------------------


def _make_red_l1_card(shifts_dir: Path, cid: str = "l1-aaaa-1111") -> dict[str, Any]:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / f"{cid}.json"
    card = {
        "conversation_id": cid,
        "slot": "l1_stabilize",
        "title": "[L1] Stabilize",
        "level": "L1",
        "role": "coordinator",
        "status": "active",
        "watchdog_zone": "RED",
        "compactions": 1,
        "repo_root": str(shifts_dir.parent),
        "_card_path": str(card_path),
    }
    card_path.write_text(json.dumps({k: v for k, v in card.items() if k != "_card_path"}), encoding="utf-8")
    return card


def test_rotation_defers_under_low_ram_backpressure(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    card = _make_red_l1_card(shifts_dir, cid="l1-lowram-0001")
    spawned: list[list[str]] = []

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        spawned.append(cmd)
        return _cp(cmd, stdout=json.dumps({"conversation_id": "l1-new-9999"}))

    low_ram_gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        min_ram_headroom_gb=10.0,
        ram_probe=lambda: 3.0,
        cpu_probe=lambda: 20.0,
        worktree_probe=lambda: 1,
    )
    daemon = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        governor=low_ram_gov,
        subprocess_runner=runner,
        clock=lambda: 1000.0,
    )
    state: dict[str, Any] = {"lanes": {"l1-lowram-0001": {}}}
    event = daemon._auto_execute_red_shift_rotation(
        "l1-lowram-0001",
        card,
        lvl="L1",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        lane_state=state["lanes"]["l1-lowram-0001"],
        state=state,
        now=1000.0,
        all_cards_by_cid={"l1-lowram-0001": card},
    )

    assert spawned == []
    assert event is not None
    assert event["action"] == "defer_autonomic_red_shift_rotation_governor"
    assert event["reason"] == "ram_below_headroom"
    claim_dir = tmp_path / ".ops" / "autopilot" / "rotation_locks"
    assert not list(claim_dir.glob("*.claim.json")) if claim_dir.exists() else True


def test_rotation_atomic_per_from_cid_lock_prevents_duplicate_spawns(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    card = _make_red_l1_card(shifts_dir, cid="l1-race-0002")
    launch_count = 0
    launch_lock = threading.Lock()
    barrier = threading.Barrier(4)
    results: list[dict[str, Any] | None] = []
    results_lock = threading.Lock()

    def make_daemon() -> HeartbeatSupervisorDaemon:
        def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            nonlocal launch_count
            if cmd[:3] == ["fractalpus", "bus", "launch-one"]:
                with launch_lock:
                    launch_count += 1
                    idx = launch_count
                return _cp(cmd, stdout=json.dumps({"conversation_id": f"l1-rot-new-{idx}"}))
            return _cp(cmd, stdout="{}")

        ok_gov = DynamicResourceGovernor(
            repo_root=tmp_path,
            min_ram_headroom_gb=10.0,
            ram_probe=lambda: 32.0,
            cpu_probe=lambda: 15.0,
            worktree_probe=lambda: 1,
        )
        return HeartbeatSupervisorDaemon(
            repo_root=tmp_path,
            shifts_dir=shifts_dir,
            governor=ok_gov,
            subprocess_runner=runner,
            clock=lambda: 2000.0,
        )

    def worker() -> None:
        daemon = make_daemon()
        local_state: dict[str, Any] = {"lanes": {"l1-race-0002": {}}}
        barrier.wait()
        res = daemon._auto_execute_red_shift_rotation(
            "l1-race-0002",
            dict(card),
            lvl="L1",
            reasons=["compactions=1 >= 1"],
            compactions=1,
            lane_state=local_state["lanes"]["l1-race-0002"],
            state=local_state,
            now=2000.0,
            all_cards_by_cid={"l1-race-0002": dict(card)},
        )
        with results_lock:
            results.append(res)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert launch_count == 1
    spawned_events = [r for r in results if r and r.get("action") == "autonomic_red_shift_rotation"]
    skipped_events = [r for r in results if r and r.get("action") == "skip_autonomic_red_shift_rotation"]
    assert len(spawned_events) == 1
    assert len(skipped_events) == 3

    # Back-to-back tick with fresh empty state (and even an unpatched card file)
    # still sees completed claim lock and refuses to double-spawn.
    Path(card["_card_path"]).write_text(
        json.dumps({k: v for k, v in card.items() if k != "_card_path"}),
        encoding="utf-8",
    )
    followup_daemon = make_daemon()
    fresh_state: dict[str, Any] = {"lanes": {"l1-race-0002": {}}}
    followup = followup_daemon._auto_execute_red_shift_rotation(
        "l1-race-0002",
        dict(card),
        lvl="L1",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        lane_state=fresh_state["lanes"]["l1-race-0002"],
        state=fresh_state,
        now=9999.0,
        all_cards_by_cid={"l1-race-0002": dict(card)},
    )
    assert launch_count == 1
    assert followup is not None
    assert followup["action"] == "skip_autonomic_red_shift_rotation"
    assert followup["reason"] == "rotation_claim_completed"


# ---------------------------------------------------------------------------
# 3. P0 #16 — comms/directory.py cwd-first _find_repo_root
# ---------------------------------------------------------------------------


def test_comms_directory_find_repo_root_prefers_cwd_over_plugin_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    standalone = tmp_path / "standalone_app"
    nested = standalone / "src" / "pkg"
    nested.mkdir(parents=True)
    (standalone / ".ops").mkdir()
    (standalone / ".ops" / "bus_directory.json").write_text(
        json.dumps({"schema_version": "1.0", "entries": {"@l0": {"conversation_id": "cid-standalone"}}}),
        encoding="utf-8",
    )

    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    monkeypatch.chdir(nested)

    assert comms_dir._find_repo_root() == standalone.resolve()
    assert comms_dir.resolve_comms_ops_dir() == (standalone / ".ops").resolve()
    loaded = comms_dir.load_directory()
    assert loaded["entries"]["@l0"]["conversation_id"] == "cid-standalone"

    # When cwd has no repo marker at all, fall back to walking upward from directory.py.
    bare_dir = tmp_path / "no_markers_here"
    bare_dir.mkdir()
    monkeypatch.chdir(bare_dir)
    real_has_marker = comms_dir._has_repo_root_marker
    bare_ancestors = {bare_dir.resolve(), *bare_dir.resolve().parents}
    monkeypatch.setattr(
        comms_dir,
        "_has_repo_root_marker",
        lambda c: False if c.resolve() in bare_ancestors else real_has_marker(c),
    )
    fallback_root = comms_dir._find_repo_root()
    assert fallback_root == Path(comms_dir.__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 4. P0 #11 — perturbation_scoreboard_v2 dynamic package root discovery
# ---------------------------------------------------------------------------


def test_discover_intelligent_gates_supports_src_pyproject_and_explicit_pkg_dir(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "consumer_repo"
    pkg = repo / "src" / "acme_agent"
    pkg.mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "acme-agent"\nversion = "0.1.0"\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n',
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "gate.py").write_text(
        "from fractalpus.jev_adapter import ask_pack\n"
        "def decide(state):\n"
        '    return ask_pack(state, [{"id": "ok", "type": "noul"}], model="jev-1.16.0")\n',
        encoding="utf-8",
    )
    # Alternate package passed explicitly via pkg_dir.
    alt_pkg = repo / "custom_mod"
    alt_pkg.mkdir()
    (alt_pkg / "router.py").write_text(
        "def route(state):\n"
        '    return {"model": "jev-1.16.0", "questions": [{"id": "q", "type": "choice"}]}\n',
        encoding="utf-8",
    )

    discovered = sb_v2.discover_intelligent_gates(repo)
    assert any(g.rel_path == "src/acme_agent/gate.py" and g.symbol == "decide" for g in discovered)

    explicit = sb_v2.discover_intelligent_gates(repo, pkg_dir="custom_mod")
    assert [g.rel_path for g in explicit] == ["custom_mod/router.py"]

    audit = sb_v2.audit_repo_ss09_11(repo)
    assert audit["repo_sweep"]["total_gates"] >= 1
    assert audit["repo_sweep"]["passed"] is True


# ---------------------------------------------------------------------------
# 5. P0 #18 / #4047 — Windows WinError 5 retry + overlay & dual-schema stamping
# ---------------------------------------------------------------------------


def _make_dual_hooks_plugin_tree(root: Path, *, version: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}),
        encoding="utf-8",
    )
    (root / "hooks.json").write_text(
        json.dumps(
            {
                "fractalpus-session-mission": {
                    "enabled": True,
                    "SessionStart": [
                        {"type": "command", "command": "python ./hooks/session_start.py", "timeout": 5}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    codex_dir = root / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python3 -B -c \"print('{}')\"",
                                    "timeout": 5,
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    return root


def test_install_plugin_target_retries_winerror5_overlays_and_stamps_both_schemas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src_v1 = _make_dual_hooks_plugin_tree(tmp_path / "src_v1", version="5.4.6")
    src_v2 = _make_dual_hooks_plugin_tree(tmp_path / "src_v2", version="5.4.7")
    plugins_dir = tmp_path / "plugins"
    dst = plugins_dir / "fractalpus"

    ok1, _, msg1 = _install_helpers._install_plugin_target(src_v1, dst, "copy", force=True)
    assert ok1 is True, msg1

    real_rename = os.rename
    attempts = 0

    def access_denied_rename(old: Any, new: Any) -> None:
        nonlocal attempts
        if Path(old) == dst:
            attempts += 1
            err = PermissionError(13, "Access is denied")
            err.winerror = 5  # type: ignore[attr-defined]
            raise err
        real_rename(old, new)

    monkeypatch.setattr(os, "rename", access_denied_rename)
    monkeypatch.setattr(_install_helpers.time, "sleep", lambda _s: None)

    ok2, mode2, msg2 = _install_helpers._install_plugin_target(src_v2, dst, "copy", force=True)
    assert ok2 is True, msg2
    assert mode2 == "copy"
    assert attempts == 4  # bounded retry executed before in-place fallback
    assert "in-place fallback" in msg2
    assert json.loads((dst / "plugin.json").read_text(encoding="utf-8"))["version"] == "5.4.7"

    expected_exe = sys.executable
    ag_hooks = json.loads((dst / "hooks.json").read_text(encoding="utf-8"))
    ag_cmd = ag_hooks["fractalpus-session-mission"]["SessionStart"][0]["command"]
    assert ag_cmd.startswith(f'"{expected_exe}" ')

    codex_hooks = json.loads((dst / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    codex_cmd = codex_hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    assert codex_cmd.startswith(f'"{expected_exe}" ')


def test_upgrade_cell_recovers_from_winerror5_and_stamps_both_hooks_manifests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _make_dual_hooks_plugin_tree(tmp_path / "src", version="5.4.7")
    plugins_dir = tmp_path / "plugins"
    dst = plugins_dir / "fractalpus"
    _make_dual_hooks_plugin_tree(dst, version="5.4.6")

    def fake_refresh(**_kw: Any) -> dict[str, Any]:
        return {
            "status": "error",
            "changed": False,
            "installed_path": str(dst),
            "install_mode_before": "copy",
            "install_mode_after": "copy",
            "reason": f"plugin activation failed: [WinError 5] Access is denied: '{dst}'",
        }

    class _FakeMigrations:
        @staticmethod
        def run_repo_upgrade(**_kw: Any) -> dict[str, Any]:
            return {
                "repo_dir": str(tmp_path),
                "changed": False,
                "config": {"status": "unchanged", "changed": False, "config_path": str(tmp_path / ".ops" / "fractalpus.json")},
                "agents_md": {"status": "unchanged", "changed": False, "reason": "ok"},
                "actions": [],
                "warnings": [],
                "legacy_plugins": [],
            }

    monkeypatch.setattr(upgrade_cell, "find_plugin_root", lambda: src)
    monkeypatch.setattr(upgrade_cell, "_refresh_plugin_install", fake_refresh)
    monkeypatch.setattr(upgrade_cell, "_try_load_migrations_module", lambda: _FakeMigrations)
    monkeypatch.setattr(upgrade_cell, "_sync_repo_lockfile", lambda *_a, **_kw: (tmp_path / "lock.json", False))
    monkeypatch.setattr(upgrade_cell, "_try_prune_cards", lambda: None)

    args = argparse.Namespace(
        repo=str(tmp_path),
        all_repos=False,
        dry_run=False,
        migrate_legacy=False,
        plugins_dir=str(plugins_dir),
        from_github=False,
        auto_upgrade=False,
        ref="main",
        mode="copy",
        force=False,
        check=False,
        latest=False,
        allow_downgrade=False,
        local_main=False,
        repo_root=None,
        skip_native=False,
        rebuild_native=False,
        json=True,
    )
    rc = upgrade_cell.cmd_upgrade(args)
    assert rc == 0
    assert json.loads((dst / "plugin.json").read_text(encoding="utf-8"))["version"] == "5.4.7"
    ag_cmd = json.loads((dst / "hooks.json").read_text(encoding="utf-8"))[
        "fractalpus-session-mission"
    ]["SessionStart"][0]["command"]
    codex_cmd = json.loads((dst / ".codex" / "hooks.json").read_text(encoding="utf-8"))[
        "hooks"
    ]["SessionStart"][0]["hooks"][0]["command"]
    assert ag_cmd.startswith(f'"{sys.executable}" ')
    assert codex_cmd.startswith(f'"{sys.executable}" ')
