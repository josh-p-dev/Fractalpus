"""Behavioral tests for PowerShell non-interactive / -NoProfile helpers and doctor check."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.doctor_cells import build_check_registry, shell_profile
from fractalpus.doctor_cells._common import CHECK_IDS
from fractalpus.subprocess_utils import (
    build_powershell_command,
    normalize_powershell_args,
)


class TestNormalizePowershellArgs:
    @pytest.mark.parametrize(
        "exe",
        [
            "powershell",
            "powershell.exe",
            "POWERSHELL.EXE",
            "pwsh",
            "pwsh.exe",
            "PWSH",
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "/usr/bin/pwsh",
        ],
    )
    def test_detects_powershell_executables(self, exe: str) -> None:
        result = normalize_powershell_args([exe, "-Command", "Write-Output 1"])
        assert result[0] == exe
        assert "-NoProfile" in result[1:3]
        assert "-NonInteractive" in result[1:3]
        assert result[3:] == ["-Command", "Write-Output 1"]

    @pytest.mark.parametrize("flag", ["-Command", "-File", "-EncodedCommand"])
    def test_injects_flags_before_invocation_flag(self, flag: str) -> None:
        argv = ["powershell.exe", flag, "target"]
        result = normalize_powershell_args(argv)
        assert result == ["powershell.exe", "-NoProfile", "-NonInteractive", flag, "target"]
        # Does not mutate input list
        assert argv == ["powershell.exe", flag, "target"]

    @pytest.mark.parametrize(
        "existing_nop,existing_noni",
        [
            ("-NoProfile", "-NonInteractive"),
            ("-noprofile", "-noninteractive"),
            ("-nop", "-noni"),
            ("-NOP", "-NONI"),
        ],
    )
    def test_deduplicates_existing_flags_case_insensitive(
        self, existing_nop: str, existing_noni: str
    ) -> None:
        argv = ["powershell.exe", existing_nop, existing_noni, "-Command", "1"]
        result = normalize_powershell_args(argv)
        assert result == argv

    def test_respects_noexit_opt_out(self) -> None:
        result = normalize_powershell_args(["powershell.exe", "-NoExit", "-Command", "1"])
        assert "-NoProfile" in result
        assert "-NonInteractive" not in result

    def test_respects_explicit_boolean_overrides(self) -> None:
        res_no_ni = normalize_powershell_args(
            ["pwsh", "-Command", "1"], non_interactive=False
        )
        assert "-NoProfile" in res_no_ni
        assert "-NonInteractive" not in res_no_ni

        res_no_np = normalize_powershell_args(
            ["pwsh", "-Command", "1"], no_profile=False
        )
        assert "-NoProfile" not in res_no_np
        assert "-NonInteractive" in res_no_np

        res_neither = normalize_powershell_args(
            ["pwsh", "-Command", "1"], no_profile=False, non_interactive=False
        )
        assert res_neither == ["pwsh", "-Command", "1"]

    @pytest.mark.parametrize(
        "argv",
        [
            ["git", "status"],
            ["python", "-c", "1"],
            [],
        ],
    )
    def test_leaves_non_powershell_untouched(self, argv: list[str]) -> None:
        assert normalize_powershell_args(argv) == argv


class TestBuildPowershellCommand:
    def test_builds_default_command(self) -> None:
        cmd = build_powershell_command("Write-Output 'hi'")
        assert cmd[0].lower() in {"powershell", "powershell.exe"}
        assert "-NoProfile" in cmd
        assert "-NonInteractive" in cmd
        assert "-Command" in cmd
        assert cmd[-1] == "Write-Output 'hi'"

    def test_supports_executable_and_extra_args(self) -> None:
        cmd = build_powershell_command(
            "1 + 1",
            executable="pwsh",
            extra_args=["-ExecutionPolicy", "Bypass"],
        )
        assert cmd[0] == "pwsh"
        assert "-NoProfile" in cmd
        assert "-NonInteractive" in cmd
        assert "-ExecutionPolicy" in cmd
        assert "Bypass" in cmd
        assert cmd[-2:] == ["-Command", "1 + 1"]


class TestDoctorPowershellProfileCheck:
    def test_registered_in_check_ids_and_registry(self) -> None:
        assert "env.powershell_profile" in CHECK_IDS
        registry = build_check_registry()
        assert "env.powershell_profile" in registry
        assert callable(registry["env.powershell_profile"])

    def test_non_windows_returns_ok_cleanly(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(shell_profile.sys, "platform", "linux")
        result = shell_profile.CELL_CHECKS["env.powershell_profile"](tmp_path, {})
        assert result["status"] == "ok"
        assert result.get("evidence", {}).get("applicable") is False

    def test_windows_fast_profile_returns_ok_with_ms_evidence(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(shell_profile.sys, "platform", "win32")
        monkeypatch.setattr(
            shell_profile.shutil,
            "which",
            lambda _name: "C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        )

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(args[0], 0, stdout="1\n", stderr="")

        clock = iter([10.0, 10.05, 20.0, 20.12])
        with (
            patch.object(shell_profile.subprocess, "run", side_effect=fake_run),
            patch.object(time, "perf_counter", side_effect=lambda: next(clock)),
        ):
            result = shell_profile.CELL_CHECKS["env.powershell_profile"](tmp_path, {})

        assert result["status"] == "ok"
        evidence = result["evidence"]
        assert "noprofile_ms" in evidence
        assert "default_ms" in evidence
        assert "delta_ms" in evidence

    def test_windows_slow_profile_warns_and_never_mutates_profile(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(shell_profile.sys, "platform", "win32")
        monkeypatch.setattr(
            shell_profile.shutil,
            "which",
            lambda _name: "C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        )
        profile_file = tmp_path / "Microsoft.PowerShell_profile.ps1"
        original_content = "Write-Host 'slow profile'\n"
        profile_file.write_text(original_content, encoding="utf-8")

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(args[0], 0, stdout="1\n", stderr="")

        # noprofile = 50ms, default = 850ms -> delta = 800ms >= 500ms
        clock = iter([10.0, 10.05, 20.0, 20.85])
        with (
            patch.object(shell_profile.subprocess, "run", side_effect=fake_run),
            patch.object(time, "perf_counter", side_effect=lambda: next(clock)),
        ):
            result = shell_profile.CELL_CHECKS["env.powershell_profile"](
                tmp_path, {"apply_fix": True}
            )

        assert result["status"] == "warn"
        evidence = result["evidence"]
        assert evidence["delta_ms"] >= 500.0
        remediation = result.get("remediation", "")
        assert "ConsoleHost" in remediation or "PROFILE" in remediation
        assert profile_file.read_text(encoding="utf-8") == original_content

    def test_windows_timeout_warns_cleanly(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(shell_profile.sys, "platform", "win32")
        monkeypatch.setattr(
            shell_profile.shutil,
            "which",
            lambda _name: "C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        )
        calls = {"count": 0}

        def fake_run(cmd, *args, **kwargs):
            calls["count"] += 1
            if any(str(part).lower() in {"-noprofile", "-nop"} for part in cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 1.8))

        with patch.object(shell_profile.subprocess, "run", side_effect=fake_run):
            result = shell_profile.CELL_CHECKS["env.powershell_profile"](tmp_path, {})

        assert result["status"] == "warn"
        assert result["evidence"].get("timed_out") is True
