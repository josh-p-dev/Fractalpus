"""Targeted unit tests for `--summary` flag on scripts/routing_bandit.py."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import routing_bandit as rb  # noqa: E402


def _seed_ledger(ledger: Path) -> Path:
    rb.record_outcome(
        ledger,
        task_features={"domain": "cli", "risk": "low"},
        model_tier="worker",
        pass_first_try=True,
        steps=4,
        token_estimate=1200,
    )
    rb.record_outcome(
        ledger,
        task_features={"domain": "schema", "risk": "elevated"},
        model_tier="l2",
        pass_first_try=False,
        steps=8,
        token_estimate=3400,
    )
    return ledger


def test_help_lists_summary(capsys: pytest.CaptureFixture[str]) -> None:
    rc = rb.main(["--help"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "--summary" in captured.out

    sub_rc = rb.main(["summary", "--help"])
    assert sub_rc == 0
    sub_captured = capsys.readouterr()
    assert "--summary" in sub_captured.out


def test_missing_ledger_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "does_not_exist.jsonl"
    rc = rb.main(["summary", "--ledger", str(missing), "--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    assert "valid=0" in captured.out
    assert "tiers=none" in captured.out


def test_top_level_summary_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = _seed_ledger(tmp_path / "routing_ledger.jsonl")

    rc_top = rb.main(["--ledger", str(ledger), "--summary"])
    top_out = capsys.readouterr().out

    rc_sub = rb.main(["summary", "--ledger", str(ledger), "--summary"])
    sub_out = capsys.readouterr().out

    assert rc_top == 0
    assert rc_sub == 0
    assert top_out == sub_out


def test_populated_ledger_summary_compact_and_accurate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = _seed_ledger(tmp_path / "routing_ledger.jsonl")

    rc_default = rb.main(["summary", "--ledger", str(ledger)])
    default_out = capsys.readouterr().out

    rc_summary = rb.main(["summary", "--ledger", str(ledger), "--summary"])
    summary_out = capsys.readouterr().out

    assert rc_default == 0
    assert rc_summary == 0
    assert "Routing Summary:" in summary_out
    assert "valid=2" in summary_out
    assert "worker:1" in summary_out
    assert "l2:1" in summary_out
    assert len(summary_out) < len(default_out)


def test_default_output_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = _seed_ledger(tmp_path / "routing_ledger.jsonl")

    rc = rb.main(["summary", "--ledger", str(ledger)])
    captured = capsys.readouterr()

    expected = rb.format_summary_text(rb.summarize_ledger(ledger)) + "\n"
    assert rc == 0
    assert captured.out == expected
