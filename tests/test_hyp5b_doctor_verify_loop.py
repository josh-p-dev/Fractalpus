"""Falsification tests for HYP-5B (#9621): ``fractalpus doctor-verify`` loop."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import doctor_verify_cmd
from fractalpus.commands.cli_cells.doctor_verify_loop_cell import (
    format_doctor_verify_human,
    run_doctor_verify_loop,
)

EXPECTED_RECEIPT_KEYS = frozenset(
    {
        "ok",
        "converged",
        "stop_reason",
        "before_fault_count",
        "after_fault_count",
        "pass_history",
        "dry_run",
        "elapsed_ms",
    }
)


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            snapshot[str(path.relative_to(root))] = path.read_bytes()
    return snapshot


def _parse_and_run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    doctor_verify_cmd.register_parser(subparsers)
    args = parser.parse_args(argv)
    return int(args.func(args))


def test_command_spec_is_self_registering() -> None:
    spec = doctor_verify_cmd.COMMAND_SPEC
    assert spec.name == "doctor-verify"
    assert spec.register_parser is doctor_verify_cmd.register_parser
    assert spec.handler is doctor_verify_cmd.cmd_doctor_verify


def test_seeded_broken_repo_converges_via_cli_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    torn_a = ops_dir / "broken_a.json"
    torn_b = ops_dir / "broken_b.json"
    torn_a.write_text("{not valid json", encoding="utf-8")
    torn_b.write_text("{also broken", encoding="utf-8")

    exit_code = _parse_and_run(
        ["doctor-verify", "--fix", "--repo", str(tmp_path), "--json"]
    )
    captured = capsys.readouterr()
    payload: dict[str, Any] = json.loads(captured.out)

    assert exit_code == 0
    assert set(payload.keys()) == EXPECTED_RECEIPT_KEYS
    assert payload["ok"] is True
    assert payload["converged"] is True
    assert payload["stop_reason"] == "converged"
    assert payload["dry_run"] is False
    assert payload["before_fault_count"] >= 2
    assert payload["after_fault_count"] == 0
    assert payload["elapsed_ms"] >= 0.0
    assert len(payload["pass_history"]) == 1
    first_pass = payload["pass_history"][0]
    assert first_pass["pass_index"] == 1
    assert first_pass["before_faults"] == payload["before_fault_count"]
    assert first_pass["after_faults"] == 0
    assert len(first_pass["actions_applied"]) >= 2
    assert not torn_a.exists()
    assert not torn_b.exists()


def test_dry_run_performs_zero_disk_mutations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "corrupt_state.json").write_text("{torn", encoding="utf-8")
    (ops_dir / "healthy.json").write_text('{"ok": true}\n', encoding="utf-8")

    before = _snapshot_tree(tmp_path)
    exit_code = _parse_and_run(
        [
            "doctor-verify",
            "--fix",
            "--dry-run",
            "--max-passes",
            "4",
            "--repo",
            str(tmp_path),
            "--json",
        ]
    )
    after = _snapshot_tree(tmp_path)
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert before == after
    assert set(payload.keys()) == EXPECTED_RECEIPT_KEYS
    assert payload["dry_run"] is True
    assert payload["ok"] is True
    assert payload["converged"] is False
    assert payload["stop_reason"] == "dry_run"
    assert payload["before_fault_count"] == payload["after_fault_count"] >= 1
    assert len(payload["pass_history"]) == 1
    assert payload["pass_history"][0]["actions_applied"]


def test_stagnation_halts_immediately_with_exit_one(tmp_path: Path) -> None:
    diagnose_calls = 0
    repair_calls = 0

    def stuck_diagnose(_repo: Path) -> int:
        nonlocal diagnose_calls
        diagnose_calls += 1
        return 3

    def noop_repair(_repo: Path, _dry_run: bool) -> list[str]:
        nonlocal repair_calls
        repair_calls += 1
        return ["attempted:noop"]

    receipt = run_doctor_verify_loop(
        tmp_path,
        fix=True,
        max_passes=10,
        diagnose_fn=stuck_diagnose,
        repair_fn=noop_repair,
    )

    assert set(receipt.keys()) == EXPECTED_RECEIPT_KEYS
    assert receipt["ok"] is False
    assert receipt["converged"] is False
    assert receipt["stop_reason"] == "stagnated"
    assert receipt["before_fault_count"] == 3
    assert receipt["after_fault_count"] == 3
    assert repair_calls == 1
    assert diagnose_calls == 2
    assert len(receipt["pass_history"]) == 1
    assert receipt["pass_history"][0] == {
        "pass_index": 1,
        "before_faults": 3,
        "after_faults": 3,
        "actions_applied": ["attempted:noop"],
    }


def test_cli_stagnation_returns_exit_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        doctor_verify_cmd,
        "run_doctor_verify_loop",
        lambda *_args, **_kwargs: {
            "ok": False,
            "converged": False,
            "stop_reason": "stagnated",
            "before_fault_count": 2,
            "after_fault_count": 2,
            "pass_history": [
                {
                    "pass_index": 1,
                    "before_faults": 2,
                    "after_faults": 2,
                    "actions_applied": [],
                }
            ],
            "dry_run": False,
            "elapsed_ms": 1.25,
        },
    )

    exit_code = _parse_and_run(["doctor-verify", "--fix", "--repo", str(tmp_path)])
    out = capsys.readouterr().out

    assert exit_code == 1
    assert "stagnated" in out
    assert "2->2" in out


def test_multi_pass_convergence_records_each_pass(tmp_path: Path) -> None:
    faults = [4]

    def step_diagnose(_repo: Path) -> int:
        return faults[0]

    def step_repair(_repo: Path, _dry_run: bool) -> list[str]:
        faults[0] = max(0, faults[0] - 2)
        return [f"repaired:remaining_{faults[0]}"]

    receipt = run_doctor_verify_loop(
        tmp_path,
        fix=True,
        max_passes=5,
        diagnose_fn=step_diagnose,
        repair_fn=step_repair,
    )

    assert receipt["ok"] is True
    assert receipt["converged"] is True
    assert receipt["stop_reason"] == "converged"
    assert receipt["before_fault_count"] == 4
    assert receipt["after_fault_count"] == 0
    assert len(receipt["pass_history"]) == 2
    assert receipt["pass_history"][0]["before_faults"] == 4
    assert receipt["pass_history"][0]["after_faults"] == 2
    assert receipt["pass_history"][1]["before_faults"] == 2
    assert receipt["pass_history"][1]["after_faults"] == 0


def test_max_passes_bound_halts_cleanly(tmp_path: Path) -> None:
    faults = [5]

    def step_diagnose(_repo: Path) -> int:
        return faults[0]

    def step_repair(_repo: Path, _dry_run: bool) -> list[str]:
        faults[0] -= 1
        return [f"repaired:one_fault_left_{faults[0]}"]

    receipt = run_doctor_verify_loop(
        tmp_path,
        fix=True,
        max_passes=2,
        diagnose_fn=step_diagnose,
        repair_fn=step_repair,
    )

    assert receipt["ok"] is False
    assert receipt["converged"] is False
    assert receipt["stop_reason"] == "max_passes"
    assert receipt["before_fault_count"] == 5
    assert receipt["after_fault_count"] == 3
    assert len(receipt["pass_history"]) == 2


def test_diagnose_only_on_healthy_repo_converges(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".ops").mkdir(parents=True)
    # First bring the empty temp repo to a genuinely healthy state.
    assert (
        _parse_and_run(["doctor-verify", "--fix", "--repo", str(tmp_path), "--json"])
        == 0
    )
    capsys.readouterr()

    exit_code = _parse_and_run(["doctor-verify", "--repo", str(tmp_path), "--json"])
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["ok"] is True
    assert payload["converged"] is True
    assert payload["stop_reason"] == "converged"
    assert payload["before_fault_count"] == 0
    assert payload["after_fault_count"] == 0


def test_human_format_summarizes_passes() -> None:
    summary = format_doctor_verify_human(
        {
            "ok": True,
            "converged": True,
            "stop_reason": "converged",
            "before_fault_count": 2,
            "after_fault_count": 0,
            "pass_history": [
                {
                    "pass_index": 1,
                    "before_faults": 2,
                    "after_faults": 0,
                    "actions_applied": ["repaired:quarantine_and_remove:torn_ops_json"],
                }
            ],
            "dry_run": False,
            "elapsed_ms": 3.5,
        }
    )
    assert "doctor-verify [apply]" in summary
    assert "stop_reason=converged" in summary
    assert "faults=2->0" in summary
    assert "pass 1: faults 2 -> 0 | actions=1" in summary
    assert "repaired:quarantine_and_remove:torn_ops_json" in summary


def test_invalid_max_passes_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="max_passes must be >= 1"):
        run_doctor_verify_loop(tmp_path, max_passes=0)
