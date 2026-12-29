"""Cross-OS hooks, PyPI-clean pyproject.toml, and Day-0 ``fractalpus start`` tests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[import-not-found,no-redef]

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_hooks_json_stamp_and_isolation_canary(tmp_path: Path) -> None:
    """Verify hooks.json cross-OS fallback, stamping, and real isolation canary (5/5)."""
    from fractalpus.hook_isolation_canary import (
        _collect_hooks_json_commands,
        _has_bare_python_executable,
        run_hook_isolation_canary,
    )
    from fractalpus.local_self_upgrade import stamp_installed_hooks_json_python

    hooks_json_src = REPO_ROOT / "hooks.json"
    assert hooks_json_src.is_file()
    raw_data = json.loads(hooks_json_src.read_text(encoding="utf-8"))
    commands = _collect_hooks_json_commands(raw_data)
    assert len(commands) > 0
    for entry, event, cmd in commands:
        assert "|| python3" in cmd, f"{entry}/{event} missing python3 fallback: {cmd}"

    # Stamp a temporary copy — never mutate repo hooks.json.
    dst_root = tmp_path / "plugin"
    dst_root.mkdir()
    dst_hooks = dst_root / "hooks.json"
    dst_hooks.write_text(hooks_json_src.read_text(encoding="utf-8"), encoding="utf-8")

    stamp_res = stamp_installed_hooks_json_python(dst_hooks, python_exe=sys.executable)
    assert stamp_res["ok"] is True, f"stamp failed: {stamp_res}"
    assert stamp_res["stamped_count"] > 0

    stamped_data = json.loads(dst_hooks.read_text(encoding="utf-8"))
    for entry, event, cmd in _collect_hooks_json_commands(stamped_data):
        assert not _has_bare_python_executable(cmd), (
            f"{entry}/{event} still starts with bare python after stamping: {cmd}"
        )

    canary = run_hook_isolation_canary(REPO_ROOT, verify_native="auto")
    assert canary["ok"] is True, f"canary failed: {canary}"
    probes = canary["probes"]
    assert len(probes) == 5
    assert all(p["ok"] is True for p in probes)


def test_install_plugin_target_stamps_copy_and_symlink_modes(tmp_path: Path) -> None:
    """Verify _install_plugin_target stamps resolved Python in copy and symlink/junction modes."""
    from fractalpus.commands.cli_cells._install_helpers import _install_plugin_target
    from fractalpus.hook_isolation_canary import (
        _collect_hooks_json_commands,
        _has_bare_python_executable,
    )

    sample_hooks = {
        "sample-session": {
            "enabled": True,
            "SessionStart": [
                {
                    "type": "command",
                    "command": "python ./hooks/session_start.py || python3 ./hooks/session_start.py",
                    "timeout": 5,
                }
            ],
        }
    }

    for mode in ("copy", "symlink"):
        src = tmp_path / f"src-{mode}"
        src.mkdir()
        (src / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "0.0.0"}), encoding="utf-8")
        (src / "hooks.json").write_text(json.dumps(sample_hooks, indent=2), encoding="utf-8")
        dst = tmp_path / f"dst-{mode}" / "fractalpus"

        ok, actual_mode, msg = _install_plugin_target(src, dst, mode, force=True)
        assert ok is True, f"mode={mode} failed: {msg}"
        assert actual_mode in ("copy", "symlink", "junction")

        installed_hooks = json.loads((dst / "hooks.json").read_text(encoding="utf-8"))
        for entry, event, cmd in _collect_hooks_json_commands(installed_hooks):
            assert not _has_bare_python_executable(cmd), (
                f"mode={mode} ({actual_mode}) left bare python in {entry}/{event}: {cmd}"
            )


def test_pyproject_pypi_clean_and_depot_fail_open(monkeypatch) -> None:
    """Verify pyproject.toml has no direct URLs in dependencies and depot fails open."""
    pyproject_path = REPO_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    deps = data["project"]["dependencies"]
    assert isinstance(deps, list)
    for dep in deps:
        assert "git+" not in dep
        assert "@ " not in dep

    opt_deps = data["project"]["optional-dependencies"]
    assert "depot" in opt_deps
    assert any("smartscript-depot" in item for item in opt_deps["depot"])

    # Block smartscript_depot and verify fail-open probe_depot_capabilities.
    monkeypatch.setitem(sys.modules, "smartscript_depot", None)
    from fractalpus.bridges.ssdepot_v021_bridge import probe_depot_capabilities

    probe = probe_depot_capabilities()
    assert isinstance(probe, dict)
    assert probe.get("installed") is False


def test_fractalpus_start_cli_creates_and_preserves_config(tmp_path: Path) -> None:
    """Run ``fractalpus start --non-interactive --json`` on a fresh temp git repo."""
    tmp_repo = tmp_path / "sample-repo"
    tmp_repo.mkdir()
    subprocess.run(
        ["git", "init", str(tmp_repo)],
        check=True,
        capture_output=True,
        text=True,
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "start",
            "--non-interactive",
            "--json",
            "--repo-root",
            str(tmp_repo),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    receipt = json.loads(proc.stdout)
    for key in (
        "schema_version",
        "ok",
        "mode",
        "repo_root",
        "environment",
        "config",
        "hooks",
        "health",
        "demo",
        "next_command",
        "elapsed_ms",
        "warnings",
    ):
        assert key in receipt, f"missing receipt key: {key}"

    assert receipt["ok"] is True
    assert receipt["mode"] == "non_interactive"
    assert receipt["environment"]["git"]["is_git_repo"] is True
    assert receipt["config"]["status"] == "created"
    assert receipt["hooks"]["total"] == 5
    assert receipt["hooks"]["passed"] == 5

    cfg_path = tmp_repo / ".ops" / "fractalpus.json"
    assert cfg_path.is_file()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert len(cfg) == 5

    # Customize config and re-run to confirm non-destructive preservation.
    cfg["org_name"] = "CustomOrg"
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    proc2 = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "start",
            "--non-interactive",
            "--json",
            "--skip-demo",
            "--repo-root",
            str(tmp_repo),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc2.returncode == 0, f"stderr={proc2.stderr}\nstdout={proc2.stdout}"
    receipt2 = json.loads(proc2.stdout)
    assert receipt2["config"]["status"] == "preserved"
    assert receipt2["demo"]["skipped"] is True

    cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg_after["org_name"] == "CustomOrg"
