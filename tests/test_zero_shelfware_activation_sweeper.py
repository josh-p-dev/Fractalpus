"""Behavioral tests for Zero-Shelfware Activation Sweeper and CLI organ."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import activation_sweeper_cmd
from fractalpus.vitals.scoreboard_publisher import _is_live_capability_event
from fractalpus.vitals.zero_shelfware_sweeper import (
    CANONICAL_PROVENANCES,
    SHELFWARE_INTEGRATION_GAP,
    SHELFWARE_UNREALIZED_POTENTIAL,
    classify_shelfware,
    compute_behavioral_delta_report,
    compute_headroom_concurrency,
    discover_command_organs,
    discover_organs,
    load_capability_ledger,
    run_activation_sweep,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_dummy_cmd(commands_dir: Path, stem: str, name: str, help_text: str) -> Path:
    """Create a real self-registering ``*_cmd.py`` cell inside ``commands_dir``."""
    commands_dir.mkdir(parents=True, exist_ok=True)
    target = commands_dir / f"{stem}_cmd.py"
    target.write_text(
        f'''"""Dummy test command cell {name!r}."""

from __future__ import annotations

import argparse

from fractalpus.commands import CommandSpec


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p = subparsers.add_parser({name!r}, help={help_text!r})
    p.set_defaults(func=cmd_handler)
    return p


def cmd_handler(args: argparse.Namespace) -> int:
    return 0


COMMAND_SPEC = CommandSpec(
    name={name!r},
    help={help_text!r},
    register_parser=register_parser,
    handler=cmd_handler,
    group="test",
)
''',
        encoding="utf-8",
    )
    return target


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def test_dynamic_cellular_discovery_real_and_drop_in(tmp_path: Path) -> None:
    assert discover_organs is discover_command_organs

    real_organs = discover_command_organs()
    assert "activation-sweeper" in real_organs
    assert "status" in real_organs

    tmp_cmds = tmp_path / "cmds"
    _write_dummy_cmd(tmp_cmds, "alpha", "alpha-organ", "Alpha probe command")
    discovered_before = discover_command_organs(tmp_cmds)
    assert "alpha-organ" in discovered_before
    assert "beta-dropin" not in discovered_before

    _write_dummy_cmd(tmp_cmds, "beta_dropin", "beta-dropin", "Dynamically added organ")
    discovered_after = discover_command_organs(tmp_cmds)
    assert {"alpha-organ", "beta-dropin"}.issubset(discovered_after)
    assert len(discovered_after) == len(discovered_before) + 1
    assert discovered_after["beta-dropin"].group == "test"


@pytest.mark.parametrize("provenance", sorted(CANONICAL_PROVENANCES))
def test_run_activation_sweep_records_canonical_provenance(
    tmp_path: Path, provenance: str
) -> None:
    tmp_cmds = tmp_path / "cmds"
    _write_dummy_cmd(tmp_cmds, "one", "organ-one", "First test organ")
    _write_dummy_cmd(tmp_cmds, "two", "organ-two", "Second test organ")
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"

    result = run_activation_sweep(
        commands_dir=tmp_cmds,
        ledger_path=ledger,
        provenance=provenance,
    )

    assert result["ok"] is True
    assert result["provenance"] == provenance
    assert result["discovered_count"] == 2
    assert result["probed_count"] == 2
    assert result["effective_count"] == 2
    assert result["failed_count"] == 0
    assert ledger.exists()

    rows = _read_jsonl(ledger)
    assert len(rows) == 2
    for row in rows:
        assert row["provenance"] == provenance
        assert row["capability_id"] in {"organ-one", "organ-two"}
        assert row["organ"] == row["capability_id"]
        assert row["state"] == "effective"
        assert isinstance(row["elapsed_ms"], (int, float))
        assert row["elapsed_ms"] >= 0
        assert isinstance(row["timestamp_utc"], str) and row["timestamp_utc"]
        assert isinstance(row["detail"], dict)
        expected_live = provenance == "live_execution"
        assert _is_live_capability_event(row) is expected_live


@pytest.mark.parametrize("bad_provenance", ["fake_prov", "", {"source": "live_execution"}])
def test_run_activation_sweep_rejects_invalid_provenance_fail_closed(
    tmp_path: Path, bad_provenance: Any
) -> None:
    tmp_cmds = tmp_path / "cmds"
    _write_dummy_cmd(tmp_cmds, "one", "organ-one", "First test organ")
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"

    with pytest.raises(ValueError, match="Invalid provenance"):
        run_activation_sweep(
            commands_dir=tmp_cmds,
            ledger_path=ledger,
            provenance=bad_provenance,
        )

    assert not ledger.exists()


def test_classify_shelfware_reverse_inactivity_and_malformed_jsonl(
    tmp_path: Path,
) -> None:
    tmp_cmds = tmp_path / "cmds"
    _write_dummy_cmd(tmp_cmds, "one", "organ-one", "First test organ")
    _write_dummy_cmd(tmp_cmds, "two", "organ-two", "Second test organ")
    missing_ledger = tmp_path / "missing_ledger.jsonl"

    empty_res = classify_shelfware(commands_dir=tmp_cmds, ledger_path=missing_ledger)
    assert empty_res["discovered_count"] == 2
    assert empty_res["active_count"] == 0
    assert empty_res["shelfware_count"] == 2
    assert empty_res["classification_counts"][SHELFWARE_UNREALIZED_POTENTIAL] == 2
    assert empty_res["classification_counts"][SHELFWARE_INTEGRATION_GAP] == 0

    active_ledger = tmp_path / "capability_ledger.jsonl"
    active_ledger.write_text(
        "\n".join(
            [
                "{not valid json",
                "[]",
                json.dumps(
                    {
                        "capability_id": "organ-one",
                        "organ": "organ-one",
                        "state": "effective",
                        "provenance": "synthetic_test",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    loaded = load_capability_ledger(active_ledger)
    assert loaded["exists"] is True
    assert loaded["total_events"] == 1
    assert loaded["parse_errors"] == 2

    active_res = classify_shelfware(commands_dir=tmp_cmds, ledger_path=active_ledger)
    assert active_res["active_organs"] == ["organ-one"]
    assert active_res["shelfware_count"] == 1
    assert active_res["shelfware_organs"][0]["organ"] == "organ-two"
    assert active_res["shelfware_organs"][0]["classification"] == SHELFWARE_INTEGRATION_GAP
    assert active_res["ledger_summary"]["parse_errors"] >= 1


def test_compute_headroom_concurrency_positive_and_bounded() -> None:
    info = compute_headroom_concurrency(2)
    assert isinstance(info["concurrency"], int)
    assert 1 <= info["concurrency"] <= 2
    assert "cpu" in info
    assert "ram" in info


def test_compute_behavioral_delta_report_dict_and_file_paths(tmp_path: Path) -> None:
    tmp_cmds = tmp_path / "cmds"
    _write_dummy_cmd(tmp_cmds, "one", "organ-one", "First test organ")
    ledger = tmp_path / "ledger.jsonl"

    baseline = {
        "latency_samples_ms": [100.0, 200.0, 300.0, 400.0, 500.0],
        "cache_hit_rate_pct": 25.0,
        "cost_usd": 1.25,
        "shelfware_organ_count": 3,
    }
    post = {
        "latency_samples_ms": [50.0, 100.0, 150.0, 200.0, 250.0],
        "cache_hit_rate_pct": 65.0,
        "cost_usd": 0.75,
    }

    report_dict = compute_behavioral_delta_report(
        baseline=baseline,
        post=post,
        commands_dir=tmp_cmds,
        ledger_path=ledger,
    )
    deltas = report_dict["deltas"]
    assert deltas["latency_ms_p50_delta"] == -150.0
    assert deltas["latency_ms_p95_delta"] == -240.0
    assert deltas["cache_hit_rate_pct_delta"] == 40.0
    assert deltas["cost_usd_delta"] == -0.5
    assert deltas["cost_savings_usd"] == 0.5
    assert report_dict["shelfware_delta"] == -2
    assert report_dict["missing_metrics"] == []

    baseline_path = tmp_path / "baseline.json"
    post_path = tmp_path / "post.json"
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
    post_path.write_text(json.dumps(post), encoding="utf-8")

    report_file = compute_behavioral_delta_report(
        baseline=baseline_path,
        post=post_path,
        commands_dir=tmp_cmds,
        ledger_path=ledger,
    )
    assert report_file["deltas"] == deltas
    assert report_file["missing_metrics"] == []


def test_compute_behavioral_delta_report_missing_baselines_honest(
    tmp_path: Path,
) -> None:
    tmp_cmds = tmp_path / "cmds"
    _write_dummy_cmd(tmp_cmds, "one", "organ-one", "First test organ")
    ledger = tmp_path / "ledger.jsonl"

    report = compute_behavioral_delta_report(
        baseline=tmp_path / "does_not_exist.json",
        post=None,
        commands_dir=tmp_cmds,
        ledger_path=ledger,
    )
    deltas = report["deltas"]
    assert deltas["latency_ms_p50_delta"] is None
    assert deltas["latency_ms_p95_delta"] is None
    assert deltas["cache_hit_rate_pct_delta"] is None
    assert deltas["cost_usd_delta"] is None
    assert deltas["cost_savings_usd"] is None
    assert len(report["missing_metrics"]) == 4
    assert report["reasons"]


def test_cli_entrypoint_sweep_shelfware_and_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tmp_cmds = tmp_path / "cmds"
    _write_dummy_cmd(tmp_cmds, "one", "organ-one", "First test organ")
    ledger = tmp_path / "ledger.jsonl"
    baseline_path = tmp_path / "baseline.json"
    post_path = tmp_path / "post.json"
    baseline_path.write_text(
        json.dumps(
            {
                "latency_ms_p50": 200.0,
                "latency_ms_p95": 400.0,
                "cache_hit_rate_pct": 10.0,
                "cost_usd": 2.0,
            }
        ),
        encoding="utf-8",
    )
    post_path.write_text(
        json.dumps(
            {
                "latency_ms_p50": 120.0,
                "latency_ms_p95": 240.0,
                "cache_hit_rate_pct": 55.0,
                "cost_usd": 1.1,
            }
        ),
        encoding="utf-8",
    )

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    activation_sweeper_cmd.register_parser(subparsers)
    assert activation_sweeper_cmd.COMMAND_SPEC.name == "activation-sweeper"

    sweep_args = parser.parse_args(
        [
            "activation-sweeper",
            "sweep",
            "--json",
            "--provenance",
            "synthetic_test",
            "--commands-dir",
            str(tmp_cmds),
            "--ledger-path",
            str(ledger),
        ]
    )
    assert activation_sweeper_cmd.cmd_activation_sweeper(sweep_args) == 0
    sweep_payload = json.loads(capsys.readouterr().out)
    assert sweep_payload["ok"] is True
    assert sweep_payload["provenance"] == "synthetic_test"
    assert ledger.exists()

    shelfware_args = parser.parse_args(
        [
            "activation-sweeper",
            "shelfware",
            "--json",
            "--commands-dir",
            str(tmp_cmds),
            "--ledger-path",
            str(ledger),
        ]
    )
    assert activation_sweeper_cmd.cmd_activation_sweeper(shelfware_args) == 0
    shelfware_payload = json.loads(capsys.readouterr().out)
    assert shelfware_payload["active_count"] == 1
    assert shelfware_payload["shelfware_count"] == 0

    report_args = parser.parse_args(
        [
            "activation-sweeper",
            "report",
            "--json",
            "--baseline-path",
            str(baseline_path),
            "--post-path",
            str(post_path),
            "--commands-dir",
            str(tmp_cmds),
            "--ledger-path",
            str(ledger),
        ]
    )
    assert activation_sweeper_cmd.cmd_activation_sweeper(report_args) == 0
    report_payload = json.loads(capsys.readouterr().out)
    assert report_payload["deltas"]["cost_savings_usd"] == 0.9


def test_clean_wheel_no_scripts_imports() -> None:
    targets = [
        REPO_ROOT / "fractalpus" / "vitals" / "zero_shelfware_sweeper.py",
        REPO_ROOT / "fractalpus" / "commands" / "activation_sweeper_cmd.py",
        REPO_ROOT / "tests" / "test_zero_shelfware_activation_sweeper.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "scripts" and not alias.name.startswith(
                        "scripts."
                    ), f"Forbidden import {alias.name!r} in {path}"
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                assert node.module != "scripts" and not node.module.startswith(
                    "scripts."
                ), f"Forbidden from-import {node.module!r} in {path}"
