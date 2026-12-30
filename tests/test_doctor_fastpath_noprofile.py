"""Behavioral tests for doctor fast-path probes and PowerShell -NoProfile enforcement."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, doctor_fastpath_cmd
from fractalpus.doctor_cells.fast_doctor_noprofile import (
    CELL_CHECKS,
    POWERSHELL_EXECUTABLES,
    ProbeTTLCache,
    audit_powershell_commands,
    compute_cpu_headroom_workers,
    enforce_powershell_noprofile,
    is_powershell_command,
    probe_astra_coverage,
    probe_compiled_code_guards,
    run_bounded_probe,
    run_probes_parallel,
)


def _make_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    (repo / "fractalpus").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_smoke.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    return repo


class TestPowerShellNoProfileEnforcement:
    @pytest.mark.parametrize(
        "exe",
        [
            "powershell",
            "powershell.exe",
            "pwsh",
            "pwsh.exe",
            "POWERSHELL.EXE",
            "PWSH",
            "C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
            r"C:\Program Files\PowerShell\7\pwsh.exe",
        ],
    )
    def test_injects_noprofile_and_noninteractive(self, exe: str) -> None:
        cmd = [exe, "-Command", "Write-Output ok"]
        assert is_powershell_command(cmd) is True
        result = enforce_powershell_noprofile(cmd)
        assert result[0] == exe
        assert "-NoProfile" in result
        assert "-NonInteractive" in result
        assert result[-2:] == ["-Command", "Write-Output ok"]
        # Flags injected right after executable without mutating caller input
        assert cmd == [exe, "-Command", "Write-Output ok"]

    @pytest.mark.parametrize(
        "existing_flags",
        [
            ["-NoProfile", "-NonInteractive"],
            ["-noprofile", "-noninteractive"],
            ["-nop", "-noni"],
            ["-NoProfile", "-noni"],
            ["-nop", "-NonInteractive"],
        ],
    )
    def test_no_duplicate_flags_when_already_present(self, existing_flags: list[str]) -> None:
        cmd = ["pwsh.exe", *existing_flags, "-Command", "1+1"]
        result = enforce_powershell_noprofile(cmd)
        lowered = [token.lower() for token in result]
        assert sum(t in ("-noprofile", "-nop") for t in lowered) == 1
        assert sum(t in ("-noninteractive", "-noni") for t in lowered) == 1

    @pytest.mark.parametrize(
        "cmd",
        [
            ["python", "-c", "print(1)"],
            ["git", "status"],
            ["/usr/bin/env", "bash", "-c", "echo hi"],
            [],
        ],
    )
    def test_non_powershell_commands_untouched(self, cmd: list[str]) -> None:
        assert is_powershell_command(cmd) is False
        assert enforce_powershell_noprofile(cmd) == list(cmd)

    def test_powershell_executables_constant(self) -> None:
        assert POWERSHELL_EXECUTABLES == frozenset(
            {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
        )


class TestPowerShellAudit:
    def test_audit_detects_violations_with_fixed_command(self) -> None:
        commands = [
            ["powershell.exe", "-Command", "Get-Date"],
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", "Get-Host"],
            ["python", "-V"],
            ["pwsh.exe", "-nop", "-Command", "1"],
        ]
        report = audit_powershell_commands(commands)
        assert report["total_commands"] == 4
        assert report["powershell_commands"] == 3
        assert report["compliant"] == 1
        assert report["ok"] is False
        assert len(report["violations"]) == 2

        v0 = report["violations"][0]
        assert v0["index"] == 0
        assert "-NoProfile" in v0["missing_flags"]
        assert "-NonInteractive" in v0["missing_flags"]
        assert "-NoProfile" in v0["fixed_command"]
        assert "-NonInteractive" in v0["fixed_command"]

        v1 = report["violations"][1]
        assert v1["index"] == 3
        assert v1["missing_flags"] == ["-NonInteractive"]
        assert "-NonInteractive" in v1["fixed_command"]

    def test_audit_ok_when_all_compliant(self) -> None:
        commands = [
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", "exit 0"],
            ["pwsh.exe", "-nop", "-noni", "-Command", "exit 0"],
            ["git", "rev-parse", "HEAD"],
        ]
        report = audit_powershell_commands(commands)
        assert report["ok"] is True
        assert report["violations"] == []
        assert report["compliant"] == 2
        assert report["powershell_commands"] == 2


class TestProbeTTLCacheAndSubSecondExecution:
    def test_cache_set_get_clear_and_size(self) -> None:
        cache = ProbeTTLCache()
        assert cache.size() == 0
        assert cache.get("missing") is None
        cache.set("k1", {"status": "PASS", "value": 1}, ttl_s=10.0)
        assert cache.size() == 1
        assert cache.get("k1") == {"status": "PASS", "value": 1}
        cache.clear()
        assert cache.size() == 0
        assert cache.get("k1") is None

    def test_parallel_probes_sub_second_and_cache_behavior(self, tmp_path: Path) -> None:
        repo = _make_temp_repo(tmp_path)
        cache = ProbeTTLCache()

        def make_probes(force_refresh: bool = False):
            return [
                (
                    "compiled_code_guards",
                    lambda: probe_compiled_code_guards(
                        repo, timeout_s=0.5, cache=cache, ttl_s=30.0, force_refresh=force_refresh
                    ),
                ),
                (
                    "astra_coverage",
                    lambda: probe_astra_coverage(
                        repo, timeout_s=0.5, cache=cache, ttl_s=30.0, force_refresh=force_refresh
                    ),
                ),
            ]

        first = run_probes_parallel(make_probes(force_refresh=False), timeout_s=0.5)
        assert first["elapsed_ms"] < 1000.0
        assert len(first["probes"]) == 2
        for probe in first["probes"]:
            assert probe["cached"] is False
            assert probe["timed_out"] is False

        second = run_probes_parallel(make_probes(force_refresh=False), timeout_s=0.5)
        assert second["elapsed_ms"] < 1000.0
        assert len(second["probes"]) == 2
        for probe in second["probes"]:
            assert probe["cached"] is True

        refreshed = run_probes_parallel(make_probes(force_refresh=True), timeout_s=0.5)
        assert refreshed["elapsed_ms"] < 1000.0
        for probe in refreshed["probes"]:
            assert probe["cached"] is False

    def test_run_bounded_probe_captures_exception(self) -> None:
        def boom() -> dict:
            raise RuntimeError("boom-detail")

        res = run_bounded_probe("boom", boom, timeout_s=0.5)
        assert res["status"] == "FAIL"
        assert res["timed_out"] is False
        assert res["cached"] is False
        assert "boom-detail" in res["error"]


class TestBoundedTimeouts:
    def test_compiled_code_guards_times_out_cleanly(self, tmp_path: Path) -> None:
        repo = _make_temp_repo(tmp_path)

        def slow_runner() -> dict:
            time.sleep(0.5)
            return {"status": "PASS"}

        t0 = time.monotonic()
        res = probe_compiled_code_guards(repo, timeout_s=0.05, runner=slow_runner)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.4
        assert res["timed_out"] is True
        assert res["status"] == "WARN"
        assert res["cached"] is False

    def test_astra_coverage_times_out_cleanly(self, tmp_path: Path) -> None:
        repo = _make_temp_repo(tmp_path)

        def slow_runner() -> dict:
            time.sleep(0.5)
            return {"status": "PASS"}

        t0 = time.monotonic()
        res = probe_astra_coverage(repo, timeout_s=0.05, runner=slow_runner)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.4
        assert res["timed_out"] is True
        assert res["status"] == "WARN"
        assert res["cached"] is False


class TestCPUHeadroomWorkers:
    @pytest.mark.parametrize(
        ("cpu_count", "task_count", "expected"),
        [
            (32, 24, 24),
            (64, 64, 64),
            (4, 10, 4),
            (16, 0, 1),
            (1, 5, 1),
        ],
    )
    def test_scales_dynamically_with_zero_invented_caps(
        self, cpu_count: int, task_count: int, expected: int
    ) -> None:
        assert compute_cpu_headroom_workers(task_count, cpu_count=cpu_count) == expected


class TestDoctorFastpathCLI:
    def test_command_registered_in_fractalpus_commands(self) -> None:
        specs = discover_commands()
        spec = specs.get("doctor-fastpath")
        assert spec is not None
        assert spec.name == "doctor-fastpath"
        assert "env.doctor_fastpath_noprofile" in CELL_CHECKS

    def test_cli_json_with_compliant_and_non_compliant_audit_cmd(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _make_temp_repo(tmp_path)
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="command")
        doctor_fastpath_cmd.register_parser(subparsers)

        args_ok = parser.parse_args(
            [
                "doctor-fastpath",
                "--repo",
                str(repo),
                "--json",
                "--audit-cmd",
                "pwsh -NoProfile -NonInteractive -Command exit 0",
            ]
        )
        rc_ok = doctor_fastpath_cmd.cmd_doctor_fastpath(args_ok)
        out_ok = json.loads(capsys.readouterr().out)
        assert rc_ok == 0
        assert out_ok["ok"] is True
        assert out_ok["elapsed_ms"] < 1000.0
        assert out_ok["powershell_audit"]["ok"] is True

        args_bad = parser.parse_args(
            [
                "doctor-fastpath",
                "--repo",
                str(repo),
                "--json",
                "--audit-cmd",
                "powershell.exe -Command Get-Date",
            ]
        )
        rc_bad = doctor_fastpath_cmd.cmd_doctor_fastpath(args_bad)
        out_bad = json.loads(capsys.readouterr().out)
        assert rc_bad == 1
        assert out_bad["ok"] is False
        assert out_bad["powershell_audit"]["ok"] is False
        assert len(out_bad["powershell_audit"]["violations"]) == 1
