"""Track K4 (#3938) behavioral tests: Kill #5 stripped-PATH canary & Kill #6 @l0 fencing."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import sys
from typing import Any

import pytest

from fractalpus.bus.rebind import rebind_children
from fractalpus.bus.send import _handle_directory
from fractalpus.commands.upgrade_cmd import _stamp_installed_plugin_hooks_json
from fractalpus.comms.directory import (
    StaleFencingTokenError,
    get_rotation_journal,
    load_directory,
    rebind_logical_role,
    register_entry,
    resolve_address,
)
from fractalpus.doctor_cells.hooks_canary import (
    _check_hooks_registration,
    _check_hooks_stripped_path_canary,
)
from fractalpus.hook_isolation_canary import (
    _collect_hooks_json_commands,
    run_stripped_path_hook_canary,
)
from fractalpus.native_cutover.hooks_rewriter import (
    resolve_absolute_python_exe,
    stamp_hooks_config_python_exe,
    stamp_hooks_json_python_exe,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_HOOKS_JSON = REPO_ROOT / "hooks.json"

_BARE_LEADING_PYTHON_RE = re.compile(
    r"^\s*python(?:\d+(?:\.\d+)*)?(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)


def _set_all_hook_timeouts(config: dict[str, Any], timeout_s: int) -> dict[str, Any]:
    """Return a copy of hooks.json config with every command entry timeout set to timeout_s."""
    data = json.loads(json.dumps(config))
    for section in data.values():
        if not isinstance(section, dict):
            continue
        for items in section.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "command" and "command" in item:
                    item["timeout"] = timeout_s
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict) and sub.get("type") == "command" and "command" in sub:
                            sub["timeout"] = timeout_s
    return data


def _dir_ns(dir_action: str, ops_dir: Path, **kwargs: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "dir_action": dir_action,
        "ops_dir": str(ops_dir),
        "role_key": "",
        "conversation_id": "",
        "new_cid": "",
        "old_cid": "",
        "slot": "",
        "role": "",
        "level": "",
        "parent_cid": "",
        "owned_glob": [],
        "topic": "",
        "subscriber": "",
        "address": "",
        "sender_cid": "",
        "json": True,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


# ---------------------------------------------------------------------------
# Kill #5: hooks_rewriter stamping
# ---------------------------------------------------------------------------


def test_resolve_absolute_python_exe_defaults_and_validation() -> None:
    expected = sys.executable
    assert resolve_absolute_python_exe(None) == expected
    assert resolve_absolute_python_exe("") == expected
    assert resolve_absolute_python_exe("python") == expected
    assert resolve_absolute_python_exe("python3") == expected
    assert resolve_absolute_python_exe("python.exe") == expected
    assert resolve_absolute_python_exe("python3.exe") == expected

    for bad in ("python;whoami", "python | cat", "python && dir", "$(which python)", 'python"'):
        with pytest.raises(ValueError, match="forbidden shell metacharacter"):
            resolve_absolute_python_exe(bad)


def test_stamp_hooks_json_rewrites_all_5_events_and_is_idempotent(tmp_path: Path) -> None:
    tmp_hooks = tmp_path / "hooks.json"
    shutil.copy2(REPO_HOOKS_JSON, tmp_hooks)

    res1 = stamp_hooks_json_python_exe(tmp_hooks, python_exe=sys.executable)
    assert res1.ok is True
    assert res1.mode == "python_stamp"
    assert res1.commands_rewritten > 0

    stamped_text = tmp_hooks.read_text(encoding="utf-8")
    stamped_data = json.loads(stamped_text)
    cmds = _collect_hooks_json_commands(stamped_data)
    events_seen = {event for _entry, event, _cmd in cmds}
    assert {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"}.issubset(
        events_seen
    )

    quoted_exe = f'"{sys.executable}"'
    for _entry, _event, cmd in cmds:
        assert not _BARE_LEADING_PYTHON_RE.match(cmd), f"Bare python remained: {cmd}"
        assert cmd.startswith(quoted_exe), f"Expected quoted sys.executable prefix in: {cmd}"

    # Second pass must be a clean no-op
    res2 = stamp_hooks_json_python_exe(tmp_hooks, python_exe=sys.executable)
    assert res2.ok is True
    assert res2.commands_rewritten == 0
    assert res2.reason == "already_stamped"
    assert tmp_hooks.read_text(encoding="utf-8") == stamped_text


def test_stamp_hooks_config_quotes_whitespace_python_path() -> None:
    ws_python = (
        r"C:\Program Files\Python 312\python.exe"
        if sys.platform == "win32"
        else "/opt/my python/bin/python3"
    )
    cfg = {
        "fractalpus-session-mission": {
            "enabled": True,
            "SessionStart": [{"type": "command", "command": "python ./hooks/session_start.py"}],
        },
        "fractalpus-post-tool-use": {
            "enabled": True,
            "PostToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [
                        {"type": "command", "command": "python3 ./hooks/post_tool_use_dispatcher.py"}
                    ],
                }
            ],
        },
    }
    stamped, count = stamp_hooks_config_python_exe(cfg, python_exe=ws_python)
    assert count == 2
    cmd1 = stamped["fractalpus-session-mission"]["SessionStart"][0]["command"]
    cmd2 = stamped["fractalpus-post-tool-use"]["PostToolUse"][0]["hooks"][0]["command"]
    assert cmd1 == f'"{ws_python}" ./hooks/session_start.py'
    assert cmd2 == f'"{ws_python}" ./hooks/post_tool_use_dispatcher.py'


# ---------------------------------------------------------------------------
# Kill #5: run_stripped_path_hook_canary & _check_hooks_stripped_path_canary
# ---------------------------------------------------------------------------


def _expected_registered_hook_count(raw_cfg: dict) -> int:
    """Derive unique enabled (event, command) entrypoints dynamically from hooks.json."""
    seen: set[tuple[str, str]] = set()
    for section in raw_cfg.values():
        if not isinstance(section, dict) or not section.get("enabled", True):
            continue
        for event_name, entries in section.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                sub_hooks = entry.get("hooks") if isinstance(entry.get("hooks"), list) else [entry]
                for hook in sub_hooks:
                    if isinstance(hook, dict) and hook.get("command"):
                        seen.add((event_name, str(hook["command"])))
    return len(seen)


def test_stripped_path_canary_passes_5_of_5_stamped_and_fails_unstamped(tmp_path: Path) -> None:
    raw_cfg = json.loads(REPO_HOOKS_JSON.read_text(encoding="utf-8"))
    expected_count = _expected_registered_hook_count(raw_cfg)
    assert expected_count >= 5
    generous_cfg = _set_all_hook_timeouts(raw_cfg, 60)

    unstamped_hooks = tmp_path / "hooks_unstamped.json"
    unstamped_hooks.write_text(json.dumps(generous_cfg, indent=2) + "\n", encoding="utf-8")

    stamped_hooks = tmp_path / "hooks_stamped.json"
    stamped_hooks.write_text(json.dumps(generous_cfg, indent=2) + "\n", encoding="utf-8")
    stamp_res = stamp_hooks_json_python_exe(stamped_hooks, python_exe=sys.executable)
    assert stamp_res.ok is True
    assert stamp_res.commands_rewritten > 0

    pass_result = run_stripped_path_hook_canary(REPO_ROOT, hooks_json_path=stamped_hooks)
    assert pass_result["ok"] is True, (
        f"Expected {expected_count}/{expected_count} pass, got: {pass_result}"
    )
    assert pass_result["checked_count"] == expected_count
    assert pass_result["failed_count"] == 0
    assert {r["event"] for r in pass_result["results"]} == {
        "SessionStart",
        "PreInvocation",
        "PreToolUse",
        "PostToolUse",
        "Stop",
    }

    fail_result = run_stripped_path_hook_canary(REPO_ROOT, hooks_json_path=unstamped_hooks)
    assert fail_result["ok"] is False
    assert fail_result["failed_count"] >= 1


def test_doctor_hooks_stripped_path_canary_reports_5_of_5_and_errors_unstamped(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    plugin_root = plugins_dir / "fractalpus"
    shutil.copytree(
        REPO_ROOT / "hooks",
        plugin_root / "hooks",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(
        REPO_ROOT / "scripts",
        plugin_root / "scripts",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    raw_cfg = json.loads(REPO_HOOKS_JSON.read_text(encoding="utf-8"))
    expected_count = _expected_registered_hook_count(raw_cfg)
    assert expected_count >= 5
    generous_cfg = _set_all_hook_timeouts(raw_cfg, 60)
    installed_hooks = plugin_root / "hooks.json"
    installed_hooks.write_text(json.dumps(generous_cfg, indent=2) + "\n", encoding="utf-8")

    # Unstamped install must fail closed
    bad_check = _check_hooks_stripped_path_canary(REPO_ROOT, {"plugins_dir": str(plugins_dir)})
    assert bad_check["status"] == "error"
    assert bad_check["evidence"]["failed_count"] >= 1
    assert bad_check["evidence"]["checked_count"] == expected_count

    # Stamped install must pass all registered entrypoints
    stamp_hooks_json_python_exe(installed_hooks, python_exe=sys.executable)
    ok_check = _check_hooks_stripped_path_canary(REPO_ROOT, {"plugins_dir": str(plugins_dir)})
    assert ok_check["status"] == "ok", f"Expected ok check, got: {ok_check}"
    assert ok_check["evidence"]["passed_count"] == expected_count
    assert ok_check["evidence"]["checked_count"] == expected_count
    assert ok_check["evidence"]["failed_count"] == 0


def test_doctor_hooks_registration_real_repo_and_orphan_detection(tmp_path: Path) -> None:
    real_check = _check_hooks_registration(REPO_ROOT, {})
    assert real_check["status"] == "ok", f"Expected real repo hooks.registration ok: {real_check}"

    tmp_repo = tmp_path / "repo"
    shutil.copytree(
        REPO_ROOT / "hooks",
        tmp_repo / "hooks",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copy2(REPO_HOOKS_JSON, tmp_repo / "hooks.json")
    (tmp_repo / "hooks" / "orphan_unreferenced.py").write_text(
        '"""Unregistered orphan hook for testing."""\n',
        encoding="utf-8",
    )

    orphan_check = _check_hooks_registration(tmp_repo, {})
    assert orphan_check["status"] == "error", f"Expected orphan error, got: {orphan_check}"
    assert "orphan_unreferenced.py" in orphan_check["evidence"]["missing"]


def test_doctor_hooks_stripped_path_canary_timeout_floor_non_mutating(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    plugin_root = plugins_dir / "fractalpus"
    shutil.copytree(
        REPO_ROOT / "hooks",
        plugin_root / "hooks",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(
        REPO_ROOT / "scripts",
        plugin_root / "scripts",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    raw_cfg = json.loads(REPO_HOOKS_JSON.read_text(encoding="utf-8"))
    expected_count = _expected_registered_hook_count(raw_cfg)
    assert expected_count >= 5
    low_timeout_cfg = _set_all_hook_timeouts(raw_cfg, 2)
    installed_hooks = plugin_root / "hooks.json"
    installed_hooks.write_text(json.dumps(low_timeout_cfg, indent=2) + "\n", encoding="utf-8")
    stamp_hooks_json_python_exe(installed_hooks, python_exe=sys.executable)
    original_bytes = installed_hooks.read_bytes()

    ok_check = _check_hooks_stripped_path_canary(
        REPO_ROOT,
        {"plugins_dir": str(plugins_dir), "hook_canary_timeout": 60.0},
    )
    assert ok_check["status"] == "ok", (
        f"Expected {expected_count}/{expected_count} ok with timeout floor, got: {ok_check}"
    )
    assert ok_check["evidence"]["passed_count"] == expected_count
    assert ok_check["evidence"]["checked_count"] == expected_count
    assert ok_check["evidence"]["failed_count"] == 0
    assert installed_hooks.read_bytes() == original_bytes


# ---------------------------------------------------------------------------
# Kill #5: upgrade_cmd._stamp_installed_plugin_hooks_json
# ---------------------------------------------------------------------------


def test_upgrade_stamp_installed_plugin_hooks_and_repo_guard(tmp_path: Path) -> None:
    # 1. Normal installed plugin copy outside repo_root gets stamped
    plugins_dir = tmp_path / "plugins"
    installed_dir = plugins_dir / "fractalpus"
    installed_dir.mkdir(parents=True)
    installed_hooks = installed_dir / "hooks.json"
    shutil.copy2(REPO_HOOKS_JSON, installed_hooks)

    dry_res = _stamp_installed_plugin_hooks_json(
        plugins_dir=plugins_dir,
        repo_root=REPO_ROOT,
        dry_run=True,
    )
    assert dry_res["ok"] is True
    assert dry_res["skipped"] is True
    assert dry_res["reason"] == "dry_run"

    res = _stamp_installed_plugin_hooks_json(
        plugins_dir=plugins_dir,
        repo_root=REPO_ROOT,
        dry_run=False,
    )
    assert res["ok"] is True
    assert res["commands_rewritten"] > 0
    cmds = _collect_hooks_json_commands(json.loads(installed_hooks.read_text(encoding="utf-8")))
    for _entry, _event, cmd in cmds:
        assert not _BARE_LEADING_PYTHON_RE.match(cmd)

    # 2. Guard refuses to mutate when hooks.json resolves inside repo_root
    fake_repo = tmp_path / "repo"
    fake_plugins = fake_repo / "plugins"
    fake_plugin_dir = fake_plugins / "fractalpus"
    fake_plugin_dir.mkdir(parents=True)
    inside_hooks = fake_plugin_dir / "hooks.json"
    shutil.copy2(REPO_HOOKS_JSON, inside_hooks)
    original_bytes = inside_hooks.read_bytes()

    guarded = _stamp_installed_plugin_hooks_json(
        plugins_dir=fake_plugins,
        repo_root=fake_repo,
        dry_run=False,
    )
    assert guarded["ok"] is True
    assert guarded["skipped"] is True
    assert guarded["reason"] == "source_repo_hooks_guarded"
    assert inside_hooks.read_bytes() == original_bytes


# ---------------------------------------------------------------------------
# Kill #6: Monotonic @l0 fencing in directory.py
# ---------------------------------------------------------------------------


def test_l0_monotonic_fencing_and_stale_rejection(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    l0_v1 = "11111111-1111-1111-1111-111111111111"
    l0_v2 = "22222222-2222-2222-2222-222222222222"
    l0_stale = "99999999-9999-9999-9999-999999999999"

    # Initial @l0 registration gets rotation_seq == 1
    entry1 = register_entry("@l0", l0_v1, level="L0", role="l0", ops_dir=ops_dir)
    assert entry1["rotation_seq"] == 1
    resolved1 = resolve_address("@l0", ops_dir=ops_dir)
    assert len(resolved1) == 1
    assert resolved1[0]["conversation_id"] == l0_v1
    assert resolved1[0]["rotation_seq"] == 1

    # Atomic rebind advances rotation_seq monotonically
    entry2 = rebind_logical_role("@l0", l0_v2, old_cid=l0_v1, ops_dir=ops_dir)
    assert entry2["conversation_id"] == l0_v2
    assert entry2["rotation_seq"] >= 2
    active_seq = entry2["rotation_seq"]

    resolved2 = resolve_address("@l0", ops_dir=ops_dir)
    assert resolved2[0]["conversation_id"] == l0_v2
    assert resolved2[0]["rotation_seq"] == active_seq

    # Delayed/stale duplicate L0 boot (no seq, stale seq, or superseded CID) raises StaleFencingTokenError
    assert issubclass(StaleFencingTokenError, ValueError)
    with pytest.raises(StaleFencingTokenError):
        register_entry("@l0", l0_stale, level="L0", role="l0", ops_dir=ops_dir)
    with pytest.raises(StaleFencingTokenError):
        register_entry("@l0", l0_stale, level="L0", role="l0", rotation_seq=1, ops_dir=ops_dir)
    with pytest.raises(StaleFencingTokenError):
        register_entry(
            "@l0", l0_v1, level="L0", role="l0", rotation_seq=active_seq + 5, ops_dir=ops_dir
        )

    # Stale rebind attempts fail closed
    with pytest.raises(StaleFencingTokenError):
        rebind_logical_role("@l0", l0_stale, expected_rotation_seq=1, ops_dir=ops_dir)
    with pytest.raises(StaleFencingTokenError):
        rebind_logical_role("@l0", l0_stale, rotation_seq=1, ops_dir=ops_dir)
    with pytest.raises(StaleFencingTokenError):
        rebind_logical_role("@l0", l0_v1, old_cid=l0_v2, ops_dir=ops_dir)

    # @l0 still resolves to l0_v2 at unchanged rotation_seq
    still_active = resolve_address("@l0", ops_dir=ops_dir)
    assert still_active[0]["conversation_id"] == l0_v2
    assert still_active[0]["rotation_seq"] == active_seq

    # Idempotent same-CID refresh preserves rotation_seq; downgrade fails closed
    refreshed = register_entry("@l0", l0_v2, level="L0", role="l0", ops_dir=ops_dir)
    assert refreshed["conversation_id"] == l0_v2
    assert refreshed["rotation_seq"] == active_seq

    with pytest.raises(StaleFencingTokenError):
        register_entry(
            "@l0", l0_v2, level="L0", role="l0", rotation_seq=active_seq - 1, ops_dir=ops_dir
        )

    journal = get_rotation_journal(ops_dir=ops_dir, role_key="@l0")
    assert len(journal) == 1
    assert journal[0]["old_cid"] == l0_v1
    assert journal[0]["new_cid"] == l0_v2
    assert journal[0]["entry_rotation_seq"] == active_seq


# ---------------------------------------------------------------------------
# Kill #6: rebind_children fencing in fractalpus/bus/rebind.py
# ---------------------------------------------------------------------------


def test_rebind_children_fences_l0_and_rejects_stale_hijack(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    l0_v1 = "aaaaaaaa-1111-1111-1111-111111111111"
    l0_v2 = "bbbbbbbb-2222-2222-2222-222222222222"
    l0_hijack = "cccccccc-9999-9999-9999-999999999999"

    register_entry("@l0", l0_v1, level="L0", role="l0", ops_dir=ops_dir)

    # Dry-run advances projected rotation_seq without mutating bus_directory.json
    dry_res, dry_rc = rebind_children(
        new_parent_cid=l0_v2,
        from_parent_cid=l0_v1,
        logical_role="@l0",
        expected_rotation_seq=1,
        dry_run=True,
        no_notify=True,
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
    )
    assert dry_rc == 0
    assert dry_res["logical_role"] == "@l0"
    assert dry_res["rotation_seq"] >= 2
    assert resolve_address("@l0", ops_dir=ops_dir)[0]["conversation_id"] == l0_v1

    # Real rebind via from_parent_cid == l0_v1 detects @l0 automatically and advances fencing
    res, rc = rebind_children(
        new_parent_cid=l0_v2,
        from_parent_cid=l0_v1,
        no_notify=True,
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
    )
    assert rc == 0, f"Expected rc=0, got {rc}: {res}"
    assert res["logical_role"] == "@l0"
    assert res["rotation_seq"] >= 2
    active_seq = res["rotation_seq"]
    assert resolve_address("@l0", ops_dir=ops_dir)[0]["conversation_id"] == l0_v2

    # Stale hijack via wrong expected_rotation_seq fails closed
    bad1, rc1 = rebind_children(
        new_parent_cid=l0_hijack,
        from_parent_cid=l0_v2,
        logical_role="@l0",
        expected_rotation_seq=1,
        no_notify=True,
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
    )
    assert rc1 == 2
    assert bad1["fencing_error"] is True

    # Stale hijack via stale rotation_seq fails closed
    bad2, rc2 = rebind_children(
        new_parent_cid=l0_hijack,
        from_parent_cid=l0_v2,
        logical_role="@l0",
        rotation_seq=1,
        no_notify=True,
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
    )
    assert rc2 == 2
    assert bad2["fencing_error"] is True

    # Active @l0 lease unchanged
    cur = load_directory(ops_dir=ops_dir)["entries"]["@l0"]
    assert cur["conversation_id"] == l0_v2
    assert cur["rotation_seq"] == active_seq


# ---------------------------------------------------------------------------
# Kill #6: End-to-end _handle_directory (register | list | rebind | reject)
# ---------------------------------------------------------------------------


def test_bus_directory_handler_register_list_rebind_and_reject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops_dir = tmp_path / ".ops"
    l0_v1 = "dddddddd-1111-1111-1111-111111111111"
    l0_v2 = "eeeeeeee-2222-2222-2222-222222222222"
    l0_stale = "ffffffff-9999-9999-9999-999999999999"

    # register
    rc = _handle_directory(_dir_ns("register", ops_dir, role_key="@l0", conversation_id=l0_v1, level="L0"))
    assert rc == 0
    reg_out = json.loads(capsys.readouterr().out)
    assert reg_out["ok"] is True
    assert reg_out["entry"]["rotation_seq"] == 1

    # list
    rc = _handle_directory(_dir_ns("list", ops_dir))
    assert rc == 0
    list_out = json.loads(capsys.readouterr().out)
    assert list_out["ok"] is True
    assert list_out["directory"]["entries"]["@l0"]["conversation_id"] == l0_v1

    # rebind
    rc = _handle_directory(
        _dir_ns("rebind", ops_dir, role_key="@l0", old_cid=l0_v1, new_cid=l0_v2)
    )
    assert rc == 0
    rebind_out = json.loads(capsys.readouterr().out)
    assert rebind_out["ok"] is True
    assert rebind_out["result"]["conversation_id"] == l0_v2
    assert rebind_out["result"]["rotation_seq"] >= 2

    # stale hijack via register fails closed with rc=2 + JSON error
    rc = _handle_directory(
        _dir_ns("register", ops_dir, role_key="@l0", conversation_id=l0_stale, level="L0")
    )
    assert rc == 2
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["ok"] is False
    assert "error" in err_out

    # stale rebind with superseded old_cid fails closed with rc=2 + JSON error
    rc = _handle_directory(
        _dir_ns("rebind", ops_dir, role_key="@l0", old_cid=l0_v1, new_cid=l0_stale)
    )
    assert rc == 2
    err_out2 = json.loads(capsys.readouterr().out)
    assert err_out2["ok"] is False
    assert "error" in err_out2

    # @l0 remains l0_v2
    assert resolve_address("@l0", ops_dir=ops_dir)[0]["conversation_id"] == l0_v2
