"""Tests for the crash-safe world-state compounding ledger and CLI command."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest

import fractalpus.commands
from fractalpus.commands.world_compounding_cmd import COMMAND_SPEC
from fractalpus.ghost_hands.world_state_compounding_ledger import (
    PERCEPTION_MODE,
    CompoundingWindowRecord,
    RecoveryStats,
    RegressionTolerances,
    WorldStateCompoundingLedger,
)


def _make_record(
    *,
    window_id: str,
    concurrent_seats: int,
    cache_hit_rate: float = 0.85,
    dirty_tile_freshness_ms: float = 12.0,
    visual_grounding_accuracy: float = 0.96,
    cost_per_action_usd: float = 0.0040,
    throughput_actions_per_sec: float = 100.0,
    timestamp_utc: str = "2026-12-30T00:00:00+00:00",
    verification_tier: str = "unit_verified",
    mode: str = PERCEPTION_MODE,
) -> CompoundingWindowRecord:
    return CompoundingWindowRecord(
        window_id=window_id,
        concurrent_seats=concurrent_seats,
        cache_hit_rate=cache_hit_rate,
        dirty_tile_freshness_ms=dirty_tile_freshness_ms,
        visual_grounding_accuracy=visual_grounding_accuracy,
        cost_per_action_usd=cost_per_action_usd,
        throughput_actions_per_sec=throughput_actions_per_sec,
        timestamp_utc=timestamp_utc,
        verification_tier=verification_tier,
        mode=mode,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    COMMAND_SPEC.register_parser(subparsers)
    return parser


class TestCrashSafePersistence:
    """Verify real fsync durability and cross-instance persistence."""

    def test_append_invokes_real_fsync_and_persists_across_instances(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ledger_path = tmp_path / "compounding.jsonl"
        fsync_calls: list[int] = []
        real_fsync = os.fsync

        def spying_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", spying_fsync)

        writer = WorldStateCompoundingLedger(ledger_path)
        rec_a = _make_record(window_id="w-10", concurrent_seats=10, throughput_actions_per_sec=50.0)
        rec_b = _make_record(window_id="w-20", concurrent_seats=20, throughput_actions_per_sec=95.0)
        writer.append(rec_a)
        writer.append(rec_b)

        assert len(fsync_calls) == 2
        assert ledger_path.exists()

        reader = WorldStateCompoundingLedger(ledger_path)
        loaded, stats = reader.read_records()
        assert loaded == [rec_a, rec_b]
        assert stats == RecoveryStats(
            valid_records=2,
            corrupted_lines_skipped=0,
            nul_corrupted_lines=0,
            truncated_lines=0,
        )


class TestCorruptionRecovery:
    """Verify NUL-byte and truncated trailing line recovery."""

    def test_recovers_valid_records_around_nul_and_truncated_lines(
        self,
        tmp_path: Path,
    ) -> None:
        ledger_path = tmp_path / "corrupt.jsonl"
        ledger = WorldStateCompoundingLedger(ledger_path)

        rec_1 = _make_record(window_id="w-1", concurrent_seats=10)
        rec_2 = _make_record(window_id="w-2", concurrent_seats=50)
        ledger.append(rec_1)
        ledger.append(rec_2)

        with ledger_path.open("ab") as handle:
            handle.write(b'{"window_id":"bad-nul",\x00\x00"concurrent_seats":99}\n')
            handle.write(b'{"window_id":"truncated","concurrent_seats":100')

        loaded, stats = ledger.read_records()
        assert loaded == [rec_1, rec_2]
        assert stats == RecoveryStats(
            valid_records=2,
            corrupted_lines_skipped=2,
            nul_corrupted_lines=1,
            truncated_lines=1,
        )


class TestMonotonicCompounding:
    """Verify multi-hundred-seat compounding with zero invented seat caps."""

    def test_compounding_scales_from_10_to_1000_seats(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / "scale.jsonl"
        ledger = WorldStateCompoundingLedger(ledger_path)

        windows = [
            (10, 0.72, 18.0, 0.94, 0.0080, 45.0),
            (100, 0.84, 15.0, 0.96, 0.0045, 420.0),
            (250, 0.89, 12.5, 0.97, 0.0028, 1080.0),
            (500, 0.93, 10.5, 0.98, 0.0019, 2210.0),
            (1000, 0.96, 8.5, 0.988, 0.0012, 4650.0),
        ]
        for seats, hit, fresh, acc, cost, tput in windows:
            ledger.append(
                _make_record(
                    window_id=f"seat-{seats}",
                    concurrent_seats=seats,
                    cache_hit_rate=hit,
                    dirty_tile_freshness_ms=fresh,
                    visual_grounding_accuracy=acc,
                    cost_per_action_usd=cost,
                    throughput_actions_per_sec=tput,
                )
            )

        report = ledger.build_report()
        slopes = report.slopes

        assert report.record_count == 5
        assert slopes.min_seats == 10
        assert slopes.max_seats == 1000
        assert slopes.throughput_slope_per_seat > 0.0
        assert slopes.cache_hit_rate_slope_per_seat > 0.0
        assert slopes.cost_per_action_slope_per_seat < 0.0
        assert slopes.freshness_ms_slope_per_seat <= 0.0
        assert slopes.visual_grounding_accuracy_slope_per_seat >= 0.0
        assert slopes.is_monotonically_compounding is True
        assert report.has_regressions is False
        assert report.regressions == []


class TestRegressionDetection:
    """Verify automatic regression detection for all five tracked metrics."""

    @pytest.mark.parametrize(
        ("metric", "override"),
        [
            ("throughput_actions_per_sec", {"throughput_actions_per_sec": 80.0}),
            ("dirty_tile_freshness_ms", {"dirty_tile_freshness_ms": 20.0}),
            ("visual_grounding_accuracy", {"visual_grounding_accuracy": 0.90}),
            ("cache_hit_rate", {"cache_hit_rate": 0.80}),
            ("cost_per_action_usd", {"cost_per_action_usd": 0.0050}),
        ],
    )
    def test_detects_each_metric_regression(
        self,
        tmp_path: Path,
        metric: str,
        override: dict[str, float],
    ) -> None:
        ledger = WorldStateCompoundingLedger(tmp_path / f"{metric}.jsonl")
        baseline = _make_record(window_id="w-prev", concurrent_seats=100)
        regressed = _make_record(window_id="w-curr", concurrent_seats=200, **override)
        ledger.append(baseline)
        ledger.append(regressed)

        report = ledger.build_report(tolerances=RegressionTolerances())
        assert report.has_regressions is True
        assert len(report.regressions) == 1

        alert = report.regressions[0]
        assert alert.metric == metric
        assert alert.previous_window_id == "w-prev"
        assert alert.current_window_id == "w-curr"
        assert alert.previous_seats == 100
        assert alert.current_seats == 200
        assert alert.severity == "warning"
        assert metric in alert.message


class TestHonestyLadderAndCanonLaw1:
    """Verify verification tier accounting and strict read_only_perception mode."""

    def test_report_tracks_unit_and_live_verification_tiers(self, tmp_path: Path) -> None:
        ledger = WorldStateCompoundingLedger(tmp_path / "tiers.jsonl")
        ledger.append(_make_record(window_id="u-1", concurrent_seats=10, verification_tier="unit_verified"))
        ledger.append(_make_record(window_id="u-2", concurrent_seats=20, verification_tier="unit_verified"))
        ledger.append(_make_record(window_id="l-1", concurrent_seats=30, verification_tier="live_verified"))

        report = ledger.build_report()
        assert report.mode == PERCEPTION_MODE
        assert report.verification_tiers == {
            "unit_verified": 2,
            "live_verified": 1,
        }

    def test_invalid_verification_tier_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="verification_tier"):
            _make_record(
                window_id="bad-tier",
                concurrent_seats=10,
                verification_tier="assumed_verified",
            )

    def test_non_read_only_perception_mode_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="read_only_perception"):
            _make_record(
                window_id="bad-mode",
                concurrent_seats=10,
                mode="write_mutation",
            )


class TestWorldCompoundingCLI:
    """Verify real CLI execution via COMMAND_SPEC.register_parser."""

    def test_record_report_and_check_regressions_cli(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        parser = _build_parser()
        ledger_path = str(tmp_path / "cli.jsonl")

        args_r1 = parser.parse_args(
            [
                "world-compounding",
                "record",
                "--ledger-path",
                ledger_path,
                "--window-id",
                "cli-10",
                "--concurrent-seats",
                "10",
                "--cache-hit-rate",
                "0.80",
                "--freshness-ms",
                "14.0",
                "--visual-grounding-accuracy",
                "0.95",
                "--cost-per-action-usd",
                "0.0050",
                "--throughput-actions-per-sec",
                "60.0",
                "--verification-tier",
                "unit_verified",
                "--json",
            ]
        )
        assert args_r1.func(args_r1) == 0
        out_r1 = json.loads(capsys.readouterr().out)
        assert out_r1["command"] == "record"
        assert out_r1["record"]["window_id"] == "cli-10"

        args_r2 = parser.parse_args(
            [
                "world-compounding",
                "record",
                "--ledger-path",
                ledger_path,
                "--window-id",
                "cli-100",
                "--concurrent-seats",
                "100",
                "--cache-hit-rate",
                "0.90",
                "--freshness-ms",
                "10.0",
                "--visual-grounding-accuracy",
                "0.97",
                "--cost-per-action-usd",
                "0.0030",
                "--throughput-actions-per-sec",
                "480.0",
                "--verification-tier",
                "live_verified",
                "--json",
            ]
        )
        assert args_r2.func(args_r2) == 0
        out_r2 = json.loads(capsys.readouterr().out)
        assert out_r2["command"] == "record"
        assert out_r2["record"]["verification_tier"] == "live_verified"

        args_report = parser.parse_args(
            ["world-compounding", "report", "--ledger-path", ledger_path, "--json"]
        )
        assert args_report.func(args_report) == 0
        out_report = json.loads(capsys.readouterr().out)
        assert out_report["command"] == "report"
        assert out_report["record_count"] == 2
        assert out_report["has_regressions"] is False
        assert out_report["slopes"]["is_monotonically_compounding"] is True
        assert out_report["verification_tiers"] == {
            "unit_verified": 1,
            "live_verified": 1,
        }

        args_check_ok = parser.parse_args(
            ["world-compounding", "check-regressions", "--ledger-path", ledger_path, "--json"]
        )
        assert args_check_ok.func(args_check_ok) == 0
        out_check_ok = json.loads(capsys.readouterr().out)
        assert out_check_ok["command"] == "check-regressions"
        assert out_check_ok["has_regressions"] is False

        # Append a regressing window and verify exit code 1.
        args_r3 = parser.parse_args(
            [
                "world-compounding",
                "record",
                "--ledger-path",
                ledger_path,
                "--window-id",
                "cli-200-regress",
                "--concurrent-seats",
                "200",
                "--cache-hit-rate",
                "0.75",
                "--freshness-ms",
                "25.0",
                "--visual-grounding-accuracy",
                "0.91",
                "--cost-per-action-usd",
                "0.0080",
                "--throughput-actions-per-sec",
                "300.0",
                "--verification-tier",
                "unit_verified",
                "--json",
            ]
        )
        assert args_r3.func(args_r3) == 0
        capsys.readouterr()

        args_check_fail = parser.parse_args(
            ["world-compounding", "check-regressions", "--ledger-path", ledger_path, "--json"]
        )
        assert args_check_fail.func(args_check_fail) == 1
        out_check_fail = json.loads(capsys.readouterr().out)
        assert out_check_fail["command"] == "check-regressions"
        assert out_check_fail["has_regressions"] is True
        assert len(out_check_fail["regressions"]) == 5

    def test_live_commands_entrypoint_dispatches_world_compounding(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        spec = fractalpus.commands.get_command_spec("world-compounding")
        assert spec is not None
        assert spec.name == "world-compounding"

        parser = argparse.ArgumentParser(prog="fractalpus")
        subparsers = parser.add_subparsers(dest="command")
        registered = fractalpus.commands.register_all_commands(subparsers)
        assert "world-compounding" in registered

        ledger_file = tmp_path / "live_entrypoint.jsonl"
        args_record = parser.parse_args(
            [
                "world-compounding",
                "record",
                "--ledger-path",
                str(ledger_file),
                "--window-id",
                "live-ep-1",
                "--concurrent-seats",
                "50",
                "--cache-hit-rate",
                "0.88",
                "--freshness-ms",
                "11.5",
                "--visual-grounding-accuracy",
                "0.96",
                "--cost-per-action-usd",
                "0.0035",
                "--throughput-actions-per-sec",
                "250.0",
                "--verification-tier",
                "unit_verified",
                "--json",
            ]
        )
        assert args_record.func(args_record) == 0
        out_record = json.loads(capsys.readouterr().out)
        assert out_record["command"] == "record"
        assert out_record["record"]["window_id"] == "live-ep-1"
        assert ledger_file.exists()

        args_report = parser.parse_args(
            ["world-compounding", "report", "--ledger-path", str(ledger_file), "--json"]
        )
        assert args_report.func(args_report) == 0
        out_report = json.loads(capsys.readouterr().out)
        assert out_report["command"] == "report"
        assert out_report["record_count"] == 1
        assert out_report["has_regressions"] is False

        args_check = parser.parse_args(
            ["world-compounding", "check-regressions", "--ledger-path", str(ledger_file), "--json"]
        )
        assert args_check.func(args_check) == 0
        out_check = json.loads(capsys.readouterr().out)
        assert out_check["command"] == "check-regressions"
        assert out_check["has_regressions"] is False
