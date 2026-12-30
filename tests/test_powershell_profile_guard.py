"""Tests for PowerShell -NoProfile helpers and opt-in profile fast-guard.

All profile tests operate strictly on tmp_path fixtures and NEVER read or modify
the real user's $PROFILE.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.profile_guard_cmd import cmd_profile_guard, run_fix_profile
from fractalpus.env import (
    GUARD_END_MARKER,
    GUARD_START_MARKER,
    apply_profile_guard,
    build_powershell_argv,
    build_powershell_env,
    check_profile,
    revert_profile_guard,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize(
    ("name", "raw_bytes", "expect_bom", "expect_newline"),
    [
        (
            "utf8_lf.ps1",
            b"# sample profile\nconda initialize\noh-my-posh init pwsh\n",
            False,
            "\n",
        ),
        (
            "utf8_bom_crlf.ps1",
            b"\xef\xbb\xbf# sample profile\r\nstarship init powershell\r\nnvm use lts\r\n",
            True,
            "\r\n",
        ),
    ],
)
def test_check_apply_idempotent_revert_roundtrip(
    tmp_path: Path,
    name: str,
    raw_bytes: bytes,
    expect_bom: bool,
    expect_newline: str,
) -> None:
    profile = tmp_path / name
    backup_dir = tmp_path / "backups"
    profile.write_bytes(raw_bytes)
    original_sha = _sha256(raw_bytes)

    initial = check_profile(profile, backup_dir=backup_dir)
    assert initial["exists"] is True
    assert initial["guarded"] is False
    assert initial["has_bom"] is expect_bom
    assert initial["newline"] == expect_newline
    assert initial["sha256"] == original_sha
    assert initial["has_slow_patterns"]
    assert initial["backup_exists"] is False

    applied = apply_profile_guard(profile, backup_dir=backup_dir)
    assert applied["changed"] is True
    assert applied["already_guarded"] is False
    assert applied["guarded"] is True
    assert applied["original_sha256"] == original_sha
    assert applied["has_bom"] is expect_bom
    assert applied["newline"] == expect_newline
    backup_path = Path(applied["backup_path"])
    assert backup_path.is_file()
    assert backup_path.read_bytes() == raw_bytes

    after_apply = check_profile(profile, backup_dir=backup_dir)
    assert after_apply["guarded"] is True
    assert after_apply["has_bom"] is expect_bom
    assert after_apply["newline"] == expect_newline
    assert after_apply["backup_exists"] is True
    assert after_apply["backup_sha256"] == original_sha
    guarded_bytes = profile.read_bytes()
    assert guarded_bytes.startswith(b"\xef\xbb\xbf") is expect_bom

    # Re-applying is strictly idempotent and does not overwrite the original backup.
    applied_again = apply_profile_guard(profile, backup_dir=backup_dir)
    assert applied_again["changed"] is False
    assert applied_again["already_guarded"] is True
    assert applied_again["guarded"] is True
    assert applied_again["backup_path"] == str(backup_path)
    assert profile.read_bytes() == guarded_bytes
    text = profile.read_text(encoding="utf-8-sig")
    assert text.count(GUARD_START_MARKER) == 1
    assert text.count(GUARD_END_MARKER) == 1

    reverted = revert_profile_guard(profile, backup_dir=backup_dir)
    assert reverted["reverted"] is True
    assert reverted["restored_from_backup"] is True
    assert reverted["sha256_verified"] is True
    assert reverted["guarded"] is False
    assert reverted["sha256"] == original_sha
    assert profile.read_bytes() == raw_bytes


def test_build_powershell_argv_and_env_deduplicate_flags() -> None:
    argv = build_powershell_argv("Write-Output 'hi'", executable="powershell.exe")
    assert argv == [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        "Write-Output 'hi'",
    ]

    argv_existing = build_powershell_argv(
        ["-noprofile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned", "-Command", "1+1"],
        executable="pwsh",
    )
    lower = [a.lower() for a in argv_existing]
    assert lower.count("-noprofile") == 1
    assert lower.count("-noninteractive") == 1
    assert lower.count("-executionpolicy") == 1

    env = build_powershell_env({"PATH": "/usr/bin"}, non_interactive=True)
    assert env["FRACTALPUS_NONINTERACTIVE"] == "1"
    assert env["PATH"] == "/usr/bin"


def test_cli_cell_discovery_and_json_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = discover_commands()
    assert "profile-guard" in registry

    profile = tmp_path / "profile.ps1"
    backup_dir = tmp_path / "backups"
    profile.write_text("# fixture\n", encoding="utf-8")

    args = argparse.Namespace(
        check=True,
        apply=False,
        revert=False,
        profile_path=str(profile),
        backup_dir=str(backup_dir),
        benchmark=False,
        json=True,
    )
    rc = cmd_profile_guard(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["exists"] is True
    assert payload["guarded"] is False

    applied = run_fix_profile(profile_path=profile, backup_dir=backup_dir)
    assert applied["changed"] is True
    assert applied["guarded"] is True

    reverted = run_fix_profile(profile_path=profile, backup_dir=backup_dir, revert=True)
    assert reverted["reverted"] is True
    assert reverted["guarded"] is False


@pytest.mark.skipif(sys.platform != "win32", reason="Real powershell.exe live test is Windows-only")
def test_live_powershell_guard_short_circuits_slow_init(tmp_path: Path) -> None:
    profile = tmp_path / "slow_profile.ps1"
    backup_dir = tmp_path / "backups"
    profile.write_text(
        'Start-Sleep -Milliseconds 350\nWrite-Output "SLOW_INIT_RAN"\n',
        encoding="utf-8",
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = build_powershell_env(non_interactive=True)
    escaped = str(profile).replace("'", "''")
    dot_source_cmd = f". '{escaped}'; Write-Output 'AFTER_PROFILE'"

    unguarded = subprocess.run(
        build_powershell_argv(dot_source_cmd, executable="powershell.exe", non_interactive=True),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        creationflags=creationflags,
    )
    assert "SLOW_INIT_RAN" in unguarded.stdout
    assert "AFTER_PROFILE" in unguarded.stdout

    apply_profile_guard(profile, backup_dir=backup_dir)

    guarded = subprocess.run(
        build_powershell_argv(dot_source_cmd, executable="powershell.exe", non_interactive=True),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        creationflags=creationflags,
    )
    assert "SLOW_INIT_RAN" not in guarded.stdout
    assert "AFTER_PROFILE" in guarded.stdout
