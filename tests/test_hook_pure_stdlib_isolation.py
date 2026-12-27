"""Real isolated dispatch, upgrade and out-of-band rollback regression tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from unittest.mock import patch

import pytest

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.heartbeat_supervisor import _count_active_worktrees
from fractalpus.commands.cli_cells._upgrade_helpers import _refresh_plugin_install
from fractalpus.hook_isolation_canary import audit_hooks_pure_stdlib, run_hook_isolation_canary
from fractalpus.plugin_recovery import backup_path, plugin_lock, quarantine_and_restore
from hooks.guards import octopus_quality_reflex_guard as guard

REPO_ROOT = Path(__file__).resolve().parents[1]
DISPATCH = Path("hooks/pre_tool_use_dispatcher.py")


def test_shipped_hooks_have_no_eager_package_dependency():
    assert audit_hooks_pure_stdlib(REPO_ROOT / "hooks") == []


def test_audit_checks_nested_files_and_executed_class_bodies(tmp_path):
    cell = tmp_path / "guards" / "cell.py"
    cell.parent.mkdir()
    cell.write_text(
        "import os, fractalpus.foo as foo\n"
        "class Guard:\n    from fractalpus import bar\n"
        "try:\n    import fractalpus\nexcept (ImportError, ModuleNotFoundError):\n    pass\n"
        "def lazy():\n    import fractalpus\n", encoding="utf-8",
    )
    assert audit_hooks_pure_stdlib(tmp_path) == [
        "guards/cell.py:1: eager import of fractalpus.foo",
        "guards/cell.py:3: eager import of fractalpus",
    ]


def test_real_isolated_hook_contract():
    with patch.object(subprocess, "run", wraps=subprocess.run) as launch:
        result = run_hook_isolation_canary(REPO_ROOT, isolated=True)
    expected = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    assert [call.kwargs.get("creationflags", 0) for call in launch.call_args_list] == [expected] * 5
    assert result["ok"], result
    assert {p["name"]: (p["exit_code"], p["blocked"]) for p in result["probes"]} == {
        "benign_command": (0, False), "benign_edit": (0, False),
        "secret_command": (0, True), "forbidden_write": (0, True),
        "session_start": (0, False),
    }


def test_background_worktree_probes_do_not_open_consoles(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    daemon = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    with patch.object(subprocess, "run", wraps=subprocess.run) as launch:
        assert daemon.governor._worktree_probe() == 1
        assert _count_active_worktrees(tmp_path) == 1
    expected = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    assert [call.kwargs.get("creationflags", 0) for call in launch.call_args_list] == [expected, expected]


@pytest.mark.parametrize(("name", "content", "rule"), [
    ("DONE.json", "{}", None),
    (".env", "NAME=value", "SEC-PATH"),
    ("credentials.json:stream", "{}", "SEC-PATH"),
    ("archive:cert.pem", "plain", "SEC-PATH"),
    ("note.txt", "ghp_" + "x" * 36, "SEC-GHP"),
], ids=["done", "env", "stream", "pem", "secret"])
def test_isolated_cross_drive_write(tmp_path, name, content, rule):
    shutil.copytree(REPO_ROOT / "hooks", tmp_path / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    payload = {
        "cwd": r"D:\Fractalpus", "tool_name": "write_file",
        "tool_input": {"TargetFile": rf"C:\Temp\artifact\{name}", "CodeContent": content},
    }
    script = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from hooks.guards.octopus_quality_reflex_guard import evaluate_pre_tool_use\n"
        "print(json.dumps(evaluate_pre_tool_use(json.load(sys.stdin))))"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", script, str(tmp_path)],
        input=json.dumps(payload), text=True, capture_output=True, cwd=tmp_path,
        timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["reflex"]["enrichment_skipped_stdlib_mode"] is True
    assert result["decision"] == ("block" if rule else "allow")
    if rule:
        assert rule in result["reason"]
        assert content not in proc.stdout


@pytest.fixture
def stdlib(monkeypatch, tmp_path):
    # Clear cached submodule/package attributes so prior tests in the same
    # pytest worker cannot satisfy ``from fractalpus.octopus_reflexes import
    # fast_reflex`` from a stale parent package binding.
    parent = sys.modules.get("fractalpus.octopus_reflexes")
    if parent is not None and hasattr(parent, "fast_reflex"):
        monkeypatch.delattr(parent, "fast_reflex")
    monkeypatch.setitem(sys.modules, "fractalpus.octopus_reflexes.fast_reflex", None)
    monkeypatch.setitem(sys.modules, "fractalpus.octopus_reflexes", None)
    root_pkg = sys.modules.get("fractalpus")
    if root_pkg is not None and hasattr(root_pkg, "octopus_reflexes"):
        monkeypatch.delattr(root_pkg, "octopus_reflexes")

    def evaluate(tool, args):
        return guard.evaluate_pre_tool_use({
            "cwd": str(tmp_path), "tool_name": tool, "tool_input": args,
        })

    return evaluate


@pytest.mark.parametrize("token", [
    "ghp_" + "a" * 36, "github_pat_" + "a" * 82, "sk-" + "a" * 32,
    "AIza" + "a" * 35, "AKIA" + "A" * 16, "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
    *("xox" + kind + "-" + "a" * 24 for kind in "baprs"),
])
def test_secrets_block_without_enrichment(stdlib, token):
    for tool, args in (
        ("Bash", "echo " + token),
        ("edit_file", {"file_path": "foo.py", "content": token}),
        ("apply_patch", {"patch": "--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+" + token}),
        ("Edit", {"file_contents": {"foo.py": token}, "diff_text": "+safe"}),
    ):
        result = stdlib(tool, args)
        assert result["decision"] == "block"
        assert "SEC-" in result["reason"]
        assert token not in json.dumps(result)


@pytest.mark.parametrize("path", [
    ".env", ".env.production", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    "credentials.json", "secrets.json", "cert.pem", "cert.KEY", "cert.p12", "cert.pfx",
])
def test_paths_block_without_enrichment(stdlib, path):
    for tool, args in (
        ("write_file", {"TargetFile": "dir\\" + path, "CodeContent": "value"}),
        ("run_command", {"CommandLine": f"echo ok >> 'dir with spaces/{path}'"}),
        ("Edit", {"diff_text": f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+value"}),
    ):
        result = stdlib(tool, args)
        assert result["decision"] == "block"
        assert "SEC-PATH" in result["reason"]


def test_only_missing_enrichment_is_optional(stdlib):
    for tool, args in (("Bash", "echo hello > .env.example"),
                       ("Edit", {"file_path": "foo.py", "new_string": "pass"})):
        result = stdlib(tool, args)
        assert result["decision"] == "allow"
        assert result["reflex"]["enrichment_skipped_stdlib_mode"] is True

    class BrokenCommand(str):
        def find(self, *args):
            raise ImportError("confidential")

    result = stdlib("Bash", BrokenCommand("echo hello"))
    assert result["decision"] == "block"
    assert "ImportError" in result["reason"]
    assert "confidential" not in json.dumps(result)


def _plugin(root, marker):
    """Use production hook code and its standalone sibling scripts."""
    for folder in ("hooks", "scripts"):
        shutil.copytree(REPO_ROOT / folder, root / folder, ignore=shutil.ignore_patterns("__pycache__"))
    for filename in ("plugin.json", "fractalpus.config.json"):
        shutil.copyfile(REPO_ROOT / filename, root / filename)
    (root / marker).touch()
    return root


def _brick(root, *, only_live=False):
    dispatcher = root / DISPATCH
    dispatcher.rename(dispatcher.with_name("original.py"))
    dispatcher.write_text(
        "from pathlib import Path\nimport runpy\n"
        f"if {only_live!r} and Path(__file__).parents[1].name != 'fractalpus':\n"
        "    runpy.run_path(str(Path(__file__).with_name('original.py')), run_name='__main__')\n"
        "else:\n    print('{\"decision\":\"deny\"}')\n", encoding="utf-8",
    )


def _refresh(source, live):
    return _refresh_plugin_install(
        plugin_root=source, plugins_dir=live.parent, mode="copy", dry_run=False,
    )


@pytest.mark.parametrize("only_live", [False, True], ids=["staged", "post-swap"])
def test_upgrade_rejects_brick_and_preserves_previous_slots(tmp_path, only_live):
    live = _plugin(tmp_path / "plugins" / "fractalpus", "current")
    backup = _plugin(backup_path(live), "older")
    source = _plugin(tmp_path / "new", "candidate")
    _brick(source, only_live=only_live)
    identity = live.stat().st_ino
    report = _refresh(source, live)
    assert report["status"] == "error" and not report["changed"], report
    assert ("post-swap" if only_live else "staged") in report["reason"]
    assert live.stat().st_ino == identity and (live / "current").is_file()
    assert (backup / "older").is_file() and not (live / "candidate").exists()
    assert not list(live.parent.glob("*.staging-*"))


def test_upgrade_then_watchdog_recovers_verified_backup_with_receipt(tmp_path):
    live = _plugin(tmp_path / "plugins" / "fractalpus", "current")
    backup = _plugin(backup_path(live), "older")
    source = _plugin(tmp_path / "new", "candidate")
    with plugin_lock(live):
        assert _refresh(source, live)["status"] == "error"
        assert (live / "current").exists()
    report = _refresh(source, live)
    assert report["status"] == "refreshed", report
    assert (live / "candidate").exists() and not (live / "current").exists()
    assert (backup / "current").exists() and not (backup / "older").exists()
    _brick(live)
    daemon = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    event = daemon.check_and_heal_plugin_hooks(live)
    assert event["status"] == "rolled_back", event
    assert event["backup_verified"] is True
    assert event["blocked_benign"] == ["benign_command", "benign_edit"]
    assert (live / "current").is_file() and not backup.exists()
    quarantine = Path(event["quarantine"])
    assert quarantine.name.startswith("fractalpus.quarantined.")
    assert quarantine.parent.name == "quarantine"
    assert (quarantine / "candidate").is_file()
    assert daemon.check_and_heal_plugin_hooks(live)["status"] == "healthy"
    receipt = tmp_path / ".ops" / "hook_watchdog_events.jsonl"
    assert json.loads(receipt.read_text(encoding="utf-8")) == event


def test_failed_repair_of_broken_live_uses_older_good_backup(tmp_path):
    live = _plugin(tmp_path / "plugins" / "fractalpus", "broken")
    _brick(live)
    _plugin(backup_path(live), "good")
    source = _plugin(tmp_path / "new", "candidate")
    _brick(source, only_live=True)
    report = _refresh(source, live)
    assert report["status"] == "error" and "post-swap" in report["reason"]
    assert (live / "good").exists() and not (live / "candidate").exists()
    from fractalpus.plugin_recovery import plugin_state_dir

    qdir = plugin_state_dir(live.parent) / "quarantine"
    assert next(qdir.glob("fractalpus.quarantined.*/broken")).is_file()


def test_watchdog_never_restores_unverified_backup(tmp_path):
    live = _plugin(tmp_path / "plugins" / "fractalpus", "current")
    _brick(live)
    daemon = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    assert daemon.check_and_heal_plugin_hooks(live)["status"] == "no_backup"
    backup = _plugin(backup_path(live), "broken")
    (backup / DISPATCH).write_text("print('{\"decision\":\"allow\"}')", encoding="utf-8")
    event = daemon.check_and_heal_plugin_hooks(live)
    assert event["status"] == "backup_failed"
    assert event["backup_verified"] is False
    assert (live / "current").exists() and (backup / "broken").exists()
    assert not list(live.parent.glob("*.quarantined.*"))


def test_watchdog_runs_off_tick_thread_at_most_once_per_minute(tmp_path, monkeypatch):
    now = 1000.0
    daemon = AutopilotDaemonSupervisor(
        repo_dir=tmp_path, shifts_dir=tmp_path / "shifts", subsystems=("heartbeat",),
        clock=lambda: now,
    )
    checks = []
    finished = threading.Event()

    def check():
        checks.append((now, threading.current_thread()))
        finished.set()

    monkeypatch.setattr(daemon, "check_and_heal_plugin_hooks", check)
    daemon.tick(dry_run=True)
    daemon.tick()
    assert finished.wait(5)
    checks[-1][1].join(timeout=5)
    finished.clear()
    now += 59
    daemon.tick()
    now += 1
    daemon.tick()
    assert finished.wait(5)
    assert [when for when, _ in checks] == [1000.0, 1060.0]
    assert all(thread is not threading.current_thread() for _, thread in checks)


def test_failed_promotion_undoes_quarantine(tmp_path, monkeypatch):
    live = tmp_path / "fractalpus"
    backup = backup_path(live)
    live.mkdir()
    backup.mkdir(parents=True)
    (live / "broken").touch()
    rename = Path.rename

    def fail_promotion(path, destination):
        if path == backup:
            raise PermissionError("locked")
        return rename(path, destination)

    monkeypatch.setattr(Path, "rename", fail_promotion)
    with pytest.raises(PermissionError, match="locked"):
        quarantine_and_restore(live, backup)
    assert (live / "broken").exists() and backup.is_dir()
