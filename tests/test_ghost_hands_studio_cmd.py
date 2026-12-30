"""Real CLI parser & execution tests for Ghost Hands Studio CLI commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import fractalpus_cli


@pytest.mark.parametrize(
    "argv",
    [
        ["ghost-hands", "studio", "--help"],
        ["hands", "studio", "--help"],
        ["hands-studio", "--help"],
    ],
)
def test_studio_help_invocations(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        fractalpus_cli.main(argv)
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "--output-dir" in captured.out
    assert "--dry-run" in captured.out
    assert "--json" in captured.out
    assert "--benchmark-daemon" in captured.out
    assert "--iterations" in captured.out


def test_dry_run_json_with_goal_and_output_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "my-studio-out"
    goal = "Create a 30-second product demo video"

    rc = fractalpus_cli.main(
        [
            "ghost-hands",
            "studio",
            goal,
            "--output-dir",
            str(out_dir),
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["command"] == "hands-studio"
    assert payload["action"] == "studio"
    assert payload["goal"] == goal
    assert payload["dry_run"] is True
    assert Path(payload["output_dir"]).resolve() == out_dir.resolve()
    assert isinstance(payload["message"], str) and payload["message"].strip()

    caps = payload["capabilities"]
    assert isinstance(caps, dict) and len(caps) > 0
    for info in caps.values():
        assert isinstance(info["label"], str) and info["label"].strip()
        assert isinstance(info["available"], bool)
    assert payload["total_count"] == len(caps)
    assert payload["available_count"] == sum(1 for info in caps.values() if info["available"])


def test_benchmark_daemon_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = fractalpus_cli.main(
        [
            "ghost-hands",
            "studio",
            "--benchmark-daemon",
            "--json",
            "--iterations",
            "10",
        ]
    )
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["command"] == "hands-studio"
    assert payload["action"] == "benchmark-daemon"
    assert payload["iterations"] == 10
    assert payload["p50_ms"] < 10.0
    assert payload["p95_ms"] < 10.0
    assert payload["cold_spawn_ms"] > 0
    assert payload["speedup_vs_cold"] > 1.0
    assert payload["under_10ms_p50"] is True
    assert payload["under_10ms_p95"] is True


def test_dry_run_human_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_dir = tmp_path / "human-out"
    goal = "Build a quick launch teaser"

    rc = fractalpus_cli.main(
        [
            "hands-studio",
            goal,
            "--output-dir",
            str(out_dir),
            "--dry-run",
        ]
    )
    assert rc == 0

    out = capsys.readouterr().out
    assert "Ghost Hands Studio" in out
    assert goal in out
    assert "dry run" in out.lower()
    assert str(out_dir.resolve()) in out
    assert "Available building blocks:" in out


def test_benchmark_daemon_human_output(capsys: pytest.CaptureFixture[str]) -> None:
    rc = fractalpus_cli.main(
        [
            "ghost-hands",
            "studio",
            "--benchmark-daemon",
            "--iterations",
            "5",
        ]
    )
    assert rc == 0

    out = capsys.readouterr().out
    assert "Warm Daemon Speed Check" in out
    assert "5 warm round-trips" in out
    assert "Warm median p50:" in out
    assert "Warm 95th p95:" in out
    assert "Cold CLI start:" in out
    assert "Speedup vs cold:" in out


def test_missing_goal_without_benchmark_returns_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = fractalpus_cli.main(["ghost-hands", "studio"])
    assert rc != 0
    captured = capsys.readouterr()
    assert "describe what you want to create" in captured.err.lower()
    assert "--benchmark-daemon" in captured.err


def test_top_level_studio_help_non_regression(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        fractalpus_cli.main(["studio", "--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "studio" in captured.out.lower()
