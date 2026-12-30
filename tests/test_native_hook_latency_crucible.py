"""Behavioral tests for the sub-2ms native hook latency crucible & cross-OS parity benchmark."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.hooks_bench import (
    HOOK_EVENTS,
    build_hook_event_payload,
    compute_latency_stats,
    discover_native_binary,
    evaluate_cross_os_parity,
    normalize_platform,
    run_hook_latency_crucible,
)


class TestComputeLatencyStats:
    def test_empty_samples_returns_nulls(self) -> None:
        stats = compute_latency_stats([])
        assert stats == {
            "samples": 0,
            "min_ms": None,
            "max_ms": None,
            "mean_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
        }

    def test_single_sample(self) -> None:
        stats = compute_latency_stats([1.23456])
        assert stats["samples"] == 1
        assert stats["min_ms"] == 1.2346
        assert stats["max_ms"] == 1.2346
        assert stats["mean_ms"] == 1.2346
        assert stats["p50_ms"] == 1.2346
        assert stats["p95_ms"] == 1.2346
        assert stats["p99_ms"] == 1.2346

    def test_unsorted_odd_count(self) -> None:
        stats = compute_latency_stats([5.0, 1.0, 3.0, 2.0, 4.0])
        assert stats["samples"] == 5
        assert stats["min_ms"] == 1.0
        assert stats["max_ms"] == 5.0
        assert stats["mean_ms"] == 3.0
        assert stats["p50_ms"] == 3.0
        assert stats["p95_ms"] == pytest.approx(4.8, abs=1e-4)
        assert stats["p99_ms"] == pytest.approx(4.96, abs=1e-4)

    def test_unsorted_even_count(self) -> None:
        stats = compute_latency_stats([40.0, 10.0, 30.0, 20.0])
        assert stats["samples"] == 4
        assert stats["min_ms"] == 10.0
        assert stats["max_ms"] == 40.0
        assert stats["mean_ms"] == 25.0
        assert stats["p50_ms"] == 25.0
        assert stats["p95_ms"] == pytest.approx(38.5, abs=1e-4)
        assert stats["p99_ms"] == pytest.approx(39.7, abs=1e-4)


class TestBuildHookEventPayload:
    @pytest.mark.parametrize("event_name", HOOK_EVENTS)
    def test_all_four_events_produce_valid_payloads(self, event_name: str, tmp_path: Path) -> None:
        payload = build_hook_event_payload(event_name, repo_root=tmp_path)
        assert payload["hook_event_name"] == event_name
        assert payload["cwd"] == str(tmp_path.resolve())
        encoded = json.dumps(payload)
        assert json.loads(encoded) == payload

    def test_overrides_applied(self) -> None:
        payload = build_hook_event_payload("PreToolUse", tool_name="Write", custom="value")
        assert payload["tool_name"] == "Write"
        assert payload["custom"] == "value"

    def test_unknown_event_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Unsupported hook event"):
            build_hook_event_payload("NotARealEvent")


class TestDiscoverNativeBinary:
    def _exe_name(self) -> str:
        return "fractalpus-native.exe" if sys.platform == "win32" else "fractalpus-native"

    def test_prefers_path_lookup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        bin_path = tmp_path / self._exe_name()
        bin_path.write_bytes(b"binary")
        monkeypatch.setattr(shutil, "which", lambda name: str(bin_path) if name == "fractalpus-native" else None)

        found = discover_native_binary(repo_root=tmp_path)
        assert found == bin_path.resolve()

    def test_falls_back_to_local_bin(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "home"
        local_bin = fake_home / ".local" / "bin" / self._exe_name()
        local_bin.parent.mkdir(parents=True)
        local_bin.write_bytes(b"binary")

        monkeypatch.setattr(shutil, "which", lambda _name: None)
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        found = discover_native_binary(repo_root=tmp_path)
        assert found == local_bin.resolve()

    def test_falls_back_to_repo_target_release(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "empty_home"
        fake_home.mkdir()
        repo_bin = tmp_path / "fractalpus-native" / "target" / "release" / self._exe_name()
        repo_bin.parent.mkdir(parents=True)
        repo_bin.write_bytes(b"binary")

        monkeypatch.setattr(shutil, "which", lambda _name: None)
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        found = discover_native_binary(repo_root=tmp_path)
        assert found == repo_bin.resolve()

    def test_returns_none_when_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "empty_home"
        fake_home.mkdir()
        monkeypatch.setattr(shutil, "which", lambda _name: None)
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        assert discover_native_binary(repo_root=tmp_path) is None


class TestCrossOsParity:
    def test_platform_alias_normalization(self) -> None:
        assert normalize_platform("win32") == "windows"
        assert normalize_platform("Windows") == "windows"
        assert normalize_platform("linux2") == "linux"
        assert normalize_platform("LINUX") == "linux"
        assert normalize_platform("darwin") == "darwin"
        assert normalize_platform("macOS") == "darwin"

    def test_all_three_platforms_pass(self) -> None:
        receipts = [
            {"platform": "win32", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 1.1}},
            {"platform": "linux2", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 0.8}},
            {"platform": "macos", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 0.9}},
        ]
        report = evaluate_cross_os_parity(receipts, sla_ms=2.0)
        assert report["parity_passed"] is True
        assert report["status"] == "pass"
        assert report["passing_platforms"] == ["windows", "linux", "darwin"]
        assert report["failing_platforms"] == []
        assert report["unavailable_platforms"] == []
        assert report["missing_platforms"] == []

    def test_sla_failure_blocks_parity(self) -> None:
        receipts = [
            {"platform": "windows", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 1.2}},
            {"platform": "linux", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 3.5}},
            {"platform": "darwin", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 1.0}},
        ]
        report = evaluate_cross_os_parity(receipts, sla_ms=2.0)
        assert report["parity_passed"] is False
        assert report["failing_platforms"] == ["linux"]

    def test_missing_platform_blocks_parity(self) -> None:
        receipts = [
            {"platform": "windows", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 1.0}},
            {"platform": "linux", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 1.0}},
        ]
        report = evaluate_cross_os_parity(receipts, sla_ms=2.0)
        assert report["parity_passed"] is False
        assert report["missing_platforms"] == ["darwin"]

    def test_unavailable_receipt_blocks_parity(self) -> None:
        receipts = [
            {"platform": "windows", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 1.0}},
            {"platform": "linux", "status": "pass", "mode": "daemon", "aggregate": {"p95_ms": 1.0}},
            {"platform": "darwin", "status": "unavailable", "mode": "unavailable", "aggregate": {"p95_ms": None}},
        ]
        report = evaluate_cross_os_parity(receipts, sla_ms=2.0)
        assert report["parity_passed"] is False
        assert report["unavailable_platforms"] == ["darwin"]


class TestCrucibleExecution:
    def test_unavailable_daemon_returns_honest_unavailable_status(self, tmp_path: Path) -> None:
        missing_state = tmp_path / "no_such_daemon.json"
        receipt = run_hook_latency_crucible(
            repo_root=tmp_path,
            iterations=2,
            mode="daemon",
            state_path=missing_state,
        )
        assert receipt["status"] == "unavailable"
        assert receipt["mode"] == "unavailable"
        assert receipt["sla_passed"] is None
        assert receipt["daemon_reachable"] is False
        assert receipt["aggregate"]["samples"] == 0
        assert receipt["aggregate"]["p95_ms"] is None
        assert set(HOOK_EVENTS).issubset(receipt["events"])
        assert all(ev["status"] == "unavailable" for ev in receipt["events"].values())
        assert receipt["diagnostics"]

    def test_unavailable_auto_without_daemon_or_binary(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake_home = tmp_path / "empty_home"
        fake_home.mkdir()
        monkeypatch.setattr(shutil, "which", lambda _name: None)
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        receipt = run_hook_latency_crucible(
            repo_root=tmp_path,
            iterations=2,
            mode="auto",
            state_path=tmp_path / "missing.json",
        )
        assert receipt["status"] == "unavailable"
        assert receipt["mode"] == "unavailable"
        assert receipt["aggregate"]["p50_ms"] is None

    def test_invalid_inputs_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Unsupported crucible mode"):
            run_hook_latency_crucible(repo_root=tmp_path, mode="bogus")
        with pytest.raises(ValueError, match="iterations"):
            run_hook_latency_crucible(repo_root=tmp_path, iterations=0)
        with pytest.raises(ValueError, match="sla_ms"):
            run_hook_latency_crucible(repo_root=tmp_path, sla_ms=-1.0)

    def test_live_daemon_mode_measures_real_ipc(self, tmp_path: Path) -> None:
        from hooks import hook_daemon

        state_file = tmp_path / ".ops" / "hook_daemon.json"
        hook_daemon.start_daemon(repo_root=tmp_path, state_path=state_file, startup_timeout_s=10.0)
        try:
            receipt = run_hook_latency_crucible(
                repo_root=tmp_path,
                iterations=3,
                mode="daemon",
                sla_ms=5000.0,
                state_path=state_file,
            )
            assert receipt["mode"] == "daemon"
            assert receipt["daemon_reachable"] is True
            assert receipt["aggregate"]["samples"] == 9
            assert receipt["events"]["PreToolUse"]["stats"]["samples"] == 3
            assert receipt["events"]["PostToolUse"]["stats"]["samples"] == 3
            assert receipt["events"]["PreInvocation"]["stats"]["samples"] == 3
            assert receipt["events"]["SessionStart"]["status"] == "unsupported"
            assert receipt["status"] == "pass"
        finally:
            hook_daemon.stop_daemon(repo_root=tmp_path, state_path=state_file)

    def test_live_direct_binary_when_available(self, tmp_path: Path) -> None:
        native_bin = discover_native_binary(repo_root=tmp_path)
        if native_bin is None:
            pytest.skip("fractalpus-native binary not installed on host")

        receipt = run_hook_latency_crucible(
            repo_root=tmp_path,
            iterations=2,
            mode="direct_binary",
            sla_ms=5000.0,
            native_bin=native_bin,
        )
        assert receipt["mode"] == "direct_binary"
        assert receipt["aggregate"]["samples"] == 8
        assert set(HOOK_EVENTS).issubset(receipt["events"])
        assert all(receipt["events"][ev]["stats"]["samples"] == 2 for ev in HOOK_EVENTS)


class TestHookBenchCli:
    def test_commands_entrypoint_registers_and_runs_hook_bench_status(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import argparse

        import fractalpus.commands as commands_pkg

        commands_pkg.discover_commands()
        spec = commands_pkg.get_command_spec("hook-bench")
        assert spec is not None
        assert spec.name == "hook-bench"
        assert spec.register_parser is not None

        parser = argparse.ArgumentParser(prog="fractalpus")
        subparsers = parser.add_subparsers(dest="command", required=True)
        spec.register_parser(subparsers)
        args = parser.parse_args(["hook-bench", "status", "--json"])
        rc = args.func(args)
        assert rc == 0

        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert data["platform"] in ("windows", "linux", "darwin")
        assert "daemon_reachable" in data
        assert "native_binary_available" in data
        assert set(HOOK_EVENTS).issubset(data["supported_events"])

    def test_cli_status_json(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus", "hook-bench", "status", "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["platform"] in ("windows", "linux", "darwin")
        assert "daemon_reachable" in data
        assert "native_binary_available" in data
        assert set(data["supported_events"]) == set(HOOK_EVENTS)

    def test_cli_parity_check_json(self, tmp_path: Path) -> None:
        paths: list[str] = []
        for plat, p95 in (("windows", 1.1), ("linux", 0.9), ("darwin", 1.3)):
            p = tmp_path / f"{plat}.json"
            p.write_text(
                json.dumps({
                    "platform": plat,
                    "status": "pass",
                    "mode": "daemon",
                    "aggregate": {"p95_ms": p95},
                }),
                encoding="utf-8",
            )
            paths.append(str(p))

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus",
                "hook-bench",
                "parity-check",
                "--receipts",
                *paths,
                "--sla-ms",
                "2.0",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        )
        assert proc.returncode == 0, proc.stderr
        report = json.loads(proc.stdout)
        assert report["parity_passed"] is True
        assert report["status"] == "pass"
