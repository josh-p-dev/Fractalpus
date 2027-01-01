"""Regression tests for ``fractalpus upgrade`` CLI fastpath and stage timings."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus import cli_fastpath
from fractalpus.commands import upgrade_cmd
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_WORKTREE_ROOT = Path(__file__).resolve().parents[1]
_EAGER_CLI_MODULES = (
    "scripts.fractalpus_cli",
    "fractalpus_cli",
    "fractalpus.commands.cli_cells",
    "_fractalpus_cli_loaded",
)


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    root = str(_WORKTREE_ROOT)
    env["PYTHONPATH"] = f"{root}{os.pathsep}{existing}" if existing else root
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def _build_upgrade_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(subparsers)
    return parser.parse_args(["upgrade", *argv])


def test_upgrade_registered_in_direct_cell_fast_modules() -> None:
    assert (
        cli_fastpath._DIRECT_CELL_FAST_MODULES.get("upgrade")
        == "fractalpus.commands.upgrade_cmd"
    )


def test_upgrade_cmd_imports_without_eager_cli_discovery() -> None:
    code = (
        "import json, sys; "
        "import fractalpus.commands.upgrade_cmd; "
        f"loaded = [m for m in {_EAGER_CLI_MODULES!r} if m in sys.modules]; "
        "print(json.dumps(loaded))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(_WORKTREE_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=30.0,
        shell=False,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    loaded = json.loads(proc.stdout.strip())
    assert loaded == [], f"Unexpected eager CLI modules loaded: {loaded}"


def test_cli_fastpath_upgrade_help_skips_register_all_commands() -> None:
    code = (
        "import io, json, sys, contextlib; "
        "import fractalpus.cli as cli; "
        "buf = io.StringIO(); "
        "code = 0; "
        "\ntry:\n"
        "    with contextlib.redirect_stdout(buf):\n"
        "        code = cli.main(['upgrade', '--help'])\n"
        "except SystemExit as exc:\n"
        "    code = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)\n"
        f"loaded = [m for m in {_EAGER_CLI_MODULES!r} if m in sys.modules]\n"
        "print(json.dumps({'rc': code, 'stdout': buf.getvalue(), 'loaded': loaded}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(_WORKTREE_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=30.0,
        shell=False,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout.strip())
    assert payload["rc"] == 0
    assert "upgrade" in payload["stdout"]
    assert "--local-main" in payload["stdout"]
    assert payload["loaded"] == [], f"Unexpected eager CLI modules loaded: {payload['loaded']}"


def test_cmd_upgrade_local_main_emits_flushed_stage_timings_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    repo_dir.mkdir()
    plugins_dir.mkdir()

    def _fake_local_main_sync(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "rc": 0, "stage_timings": {"total_ms": 12.5}}

    monkeypatch.setattr(upgrade_cmd, "_run_local_main_sync_upgrade", _fake_local_main_sync)
    args = _build_upgrade_args(
        [
            "--local-main",
            "--dry-run",
            "--skip-wheel",
            "--skip-native",
            "--no-consent",
            "--repo",
            str(repo_dir),
            "--plugins-dir",
            str(plugins_dir),
        ]
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    captured = capsys.readouterr()

    assert rc == 0
    assert "[upgrade] stage=local_main_sync start" in captured.out
    assert re.search(
        r"\[upgrade\] stage=local_main_sync done \(\d+\.\d{2}s\)",
        captured.out,
    )


def test_cmd_upgrade_local_main_json_keeps_stdout_pure_and_progress_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    repo_dir.mkdir()
    plugins_dir.mkdir()

    def _fake_local_main_sync(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "rc": 0, "stage_timings": {"total_ms": 12.5}}

    monkeypatch.setattr(upgrade_cmd, "_run_local_main_sync_upgrade", _fake_local_main_sync)
    args = _build_upgrade_args(
        [
            "--local-main",
            "--dry-run",
            "--skip-wheel",
            "--skip-native",
            "--no-consent",
            "--json",
            "--repo",
            str(repo_dir),
            "--plugins-dir",
            str(plugins_dir),
        ]
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    captured = capsys.readouterr()

    assert rc == 0
    data = json.loads(captured.out)
    assert isinstance(data, dict)
    assert "stage_timings" in data
    assert "[upgrade] stage=" not in captured.out
    assert "[upgrade] stage=local_main_sync start" in captured.err
    assert re.search(
        r"\[upgrade\] stage=local_main_sync done \(\d+\.\d{2}s\)",
        captured.err,
    )


def test_cmd_upgrade_github_json_keeps_stdout_pure_and_progress_on_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _fake_cli_upgrade(_args: Any) -> int:
        print(
            json.dumps(
                {
                    "ok": True,
                    "status": "upgraded",
                    "installed_version": "0.1.0",
                }
            )
        )
        return 0

    fake_cli = SimpleNamespace(
        cmd_upgrade=_fake_cli_upgrade,
        _cmd_upgrade_from_github=lambda **_kwargs: {
            "ok": True,
            "status": "upgraded",
            "installed_version": "0.1.0",
        },
        get_plugin_version=lambda: "0.1.0",
        _refresh_plugin_install=lambda *_a, **_kw: {"ok": True},
        _resolve_github_ref=lambda *_a, **_kw: "main",
        _resolve_upgrade_mode=lambda *_a, **_kw: "github",
        _resolve_verified_release_wheel_spec=lambda *_a, **_kw: None,
        _run_doctor_subprocess=lambda *_a, **_kw: 0,
    )
    monkeypatch.setattr(upgrade_cmd, "get_cli_module", lambda: fake_cli)
    monkeypatch.setattr(upgrade_cmd, "_should_check_monotonic_guard", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        upgrade_cmd,
        "_refresh_gh_binaries",
        lambda **_kw: {"gh_binaries_refresh": "skipped_flag"},
    )
    monkeypatch.setattr(
        upgrade_cmd,
        "_refresh_native_blood_binaries",
        lambda **_kw: {"native_binaries_refresh": "skipped_flag"},
    )
    monkeypatch.setattr(upgrade_cmd, "_finalize_github_activation", lambda **_kw: None)
    monkeypatch.setattr(upgrade_cmd, "_should_run_day0_awakening", lambda *_a, **_kw: False)

    args = _build_upgrade_args(["--from-github", "--json", "--no-consent"])
    rc = upgrade_cmd.cmd_upgrade(args)
    captured = capsys.readouterr()

    assert rc == 0
    data = json.loads(captured.out)
    assert isinstance(data, dict)
    assert data.get("ok") is True
    assert "[upgrade] stage=" not in captured.out
    for stage in ("cli_upgrade", "gh_binaries_refresh", "native_binaries_refresh"):
        assert f"[upgrade] stage={stage} start" in captured.err
        assert re.search(
            rf"\[upgrade\] stage={stage} done \(\d+\.\d{{2}}s\)",
            captured.err,
        )


def test_upgrade_stage_progress_emits_failed_line_and_reraises(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with (
        pytest.raises(RuntimeError, match="kaboom"),
        upgrade_cmd._upgrade_stage_progress("boom", as_json=True),
    ):
        raise RuntimeError("kaboom")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[upgrade] stage=boom start" in captured.err
    assert re.search(
        r"\[upgrade\] stage=boom failed \(\d+\.\d{2}s\)",
        captured.err,
    )
