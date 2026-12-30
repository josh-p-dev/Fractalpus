"""Real-behavior tests for autonomic track-laying, fast-mode, and signal hygiene (#4593)."""

from __future__ import annotations

import argparse
import json
import pathlib
import time
from typing import Any

import pytest

from fractalpus.board_cells import cli, lifecycle
from fractalpus.board_cells.roadmap_track_layer import (
    build_replenishment_plan,
    check_and_emit_runway_alert,
    cmd_replenish,
    harvest_graveyard_signals,
    harvest_mission_signals,
)


class TestSignalHygiene:
    def test_graveyard_filters_zero_firing_and_resolved_scars(
        self, tmp_path: pathlib.Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "graveyard_scars_index.json").write_text(
            json.dumps(
                {
                    "scars": [
                        {
                            "scar_id": "scar-zero",
                            "title": "Zero firing scar should be ignored",
                            "firing_count": 0,
                            "active": True,
                        },
                        {
                            "scar_id": "scar-missing-count",
                            "title": "Missing firing_count defaults to zero",
                            "active": True,
                        },
                        {
                            "scar_id": "scar-resolved-flag",
                            "title": "Explicitly resolved scar",
                            "firing_count": 5,
                            "resolved": True,
                        },
                        {
                            "scar_id": "scar-live",
                            "title": "Active recurring pipe hang",
                            "firing_count": 2,
                            "severity": "HIGH",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        items, stats = harvest_graveyard_signals(tmp_path, ops_dir=ops)

        assert stats["status"] == "ok"
        assert stats["count"] == 1
        assert stats["skipped_zero_firing"] == 2
        assert stats["skipped_inactive"] == 1
        assert items[0]["evidence"]["scar_id"] == "scar-live"

    def test_mission_filters_motto_and_metadata_keys(
        self, tmp_path: pathlib.Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "MISSION.json").write_text(
            json.dumps(
                {
                    "status": "active",
                    "scope_repo": "org/fractalpus",
                    "superseded_by": None,
                    "north_star": {
                        "motto": "Through the work, it grows.",
                        "tagline": "Autonomous engineering organism",
                        "owner": "founder",
                        "objectives": [
                            "Eliminate silent board starvation with autonomic runway alerts",
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )

        items, stats = harvest_mission_signals(
            tmp_path, ops_dir=ops, repo="org/fractalpus"
        )

        assert stats["status"] == "ok"
        assert stats["count"] == 1
        assert stats["skipped_metadata"] == 3
        assert "Through the work" not in items[0]["title"]
        assert "autonomic runway alerts" in items[0]["title"]


class TestFastModeAndBoundedTimeouts:
    def test_fast_mode_skips_slow_scans_and_finishes_quickly(
        self, tmp_path: pathlib.Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "MISSION.json").write_text(
            json.dumps(
                {
                    "status": "active",
                    "scope_repo": "org/fractalpus",
                    "superseded_by": None,
                    "north_star": ["Deliver sub-5s fast replenish mode"],
                }
            ),
            encoding="utf-8",
        )

        def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("Slow harvester must not run in --fast mode")

        t0 = time.monotonic()
        plan = build_replenishment_plan(
            repo="org/fractalpus",
            repo_root=tmp_path,
            ops_dir=ops,
            low_water_mark=5,
            fast=True,
            open_issues=[],
            closed_issues=[],
            wiring_runner=fail_if_called,
            architect_scanner=fail_if_called,
        )
        elapsed = time.monotonic() - t0

        assert elapsed < 5.0
        assert plan["fast_mode"] is True
        assert plan["signals"]["organ_wiring"]["status"] == "skipped"
        assert plan["signals"]["organ_wiring"]["reason"] == "fast_mode"
        assert plan["signals"]["architect"]["status"] == "skipped"
        assert plan["signals"]["architect"]["reason"] == "fast_mode"
        assert plan["signals"]["mission"]["status"] == "ok"
        assert len(plan["proposals"]) == 1

    def test_slow_harvester_times_out_cleanly_within_bound(
        self, tmp_path: pathlib.Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()

        def slow_wiring(_cmd: list[str]) -> str:
            time.sleep(2.0)
            return "{}"

        t0 = time.monotonic()
        plan = build_replenishment_plan(
            repo="org/fractalpus",
            repo_root=tmp_path,
            ops_dir=ops,
            low_water_mark=5,
            signals=["organ_wiring"],
            harvester_timeout_s=0.3,
            open_issues=[],
            closed_issues=[],
            wiring_runner=slow_wiring,
        )
        elapsed = time.monotonic() - t0

        assert elapsed < 1.5
        assert plan["signals"]["organ_wiring"]["status"] == "degraded"
        assert plan["signals"]["organ_wiring"]["reason"] == "timeout"

    def test_cmd_replenish_emits_stderr_progress_in_non_json_mode(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        args = argparse.Namespace(
            repo="",
            repo_root=str(tmp_path),
            ops_dir=str(ops),
            low_water_mark=5,
            epic=0,
            closed_limit=10,
            signal=None,
            fast=True,
            harvester_timeout=1.0,
            apply=False,
            dry_run=True,
            json=False,
        )
        rc = cmd_replenish(args)
        captured = capsys.readouterr()

        assert rc == 0
        assert "[replenish] runway:" in captured.err
        assert "[replenish] signals:" in captured.err

    def test_cli_parser_accepts_fast_and_harvester_timeout(self) -> None:
        parser = cli._build_parser()
        ns = parser.parse_args(["replenish", "--dry-run", "--fast", "--harvester-timeout", "2.5"])
        assert ns.fast is True
        assert ns.dry_run is True
        assert ns.harvester_timeout == 2.5


class TestBoardCloseAutonomicRunwayHook:
    def test_cmd_close_writes_alert_and_emits_signal_below_low_water_mark(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "fractalpus.json").write_text(
            json.dumps({"board": {"low_water_mark": 5}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops))

        def fake_run_gh(cmd: list[str], **_kwargs: Any) -> str:
            if cmd[:2] == ["issue", "list"]:
                return json.dumps(
                    [
                        {"number": 101, "labels": [{"name": "status:ready"}]},
                        {"number": 102, "labels": [{"name": "status:ready"}]},
                    ]
                )
            return ""

        monkeypatch.setattr(lifecycle, "resolve_repo", lambda _r: "org/fractalpus")
        monkeypatch.setattr(
            lifecycle,
            "_get_issue_node",
            lambda _repo, _num: {"id": "I_1", "labels": [{"name": "status:in-review"}]},
        )
        monkeypatch.setattr(lifecycle, "run_gh", fake_run_gh)

        args = argparse.Namespace(
            repo="org/fractalpus",
            issue=4593,
            comment="Merged PR #4600 verified with pytest",
            allow_no_evidence=False,
            approve_mega_epic_close=False,
        )
        rc = lifecycle.cmd_close(args)
        captured = capsys.readouterr()

        assert rc == 0
        payload = json.loads(captured.out)
        assert payload["closed"] is True
        assert payload["board_low_runway"]["signal"] == "BOARD_LOW_RUNWAY"
        assert payload["board_low_runway"]["ready_count"] == 2
        assert payload["board_low_runway"]["low_water_mark"] == 5
        assert payload["board_low_runway"]["deficit"] == 3
        assert "[BOARD_LOW_RUNWAY]" in captured.err

        alert_file = ops / "board_runway_alert.json"
        assert alert_file.is_file()
        disk_alert = json.loads(alert_file.read_text(encoding="utf-8"))
        assert disk_alert["signal"] == "BOARD_LOW_RUNWAY"
        assert disk_alert["deficit"] == 3

    def test_healthy_runway_clears_stale_alert_file(
        self, tmp_path: pathlib.Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        alert_file = ops / "board_runway_alert.json"
        alert_file.write_text('{"signal": "BOARD_LOW_RUNWAY"}', encoding="utf-8")

        open_issues = [
            {"number": i, "labels": [{"name": "status:ready"}]} for i in range(1, 6)
        ]
        alert = check_and_emit_runway_alert(
            "org/fractalpus",
            open_issues=open_issues,
            repo_root=tmp_path,
            ops_dir=ops,
            low_water_mark=5,
        )

        assert alert is None
        assert not alert_file.exists()
