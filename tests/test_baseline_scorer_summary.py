"""Unit tests for baseline_scorer.py --summary compact JSON output flag."""
from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "benchmarks") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "benchmarks"))

import baseline_scorer  # noqa: E402

EXPECTED_KEYS = {
    "score",
    "sufficient_baseline",
    "baseline_n",
    "baseline_mean",
    "baseline_std",
    "sample_value",
    "excluded_self",
}


def test_build_parser_has_summary_flag() -> None:
    parser = baseline_scorer.build_parser()
    args = parser.parse_args(["--history", "[1, 2, 3]", "--sample", "4", "--summary"])
    assert args.summary is True
    assert args.json is False


def test_summary_outputs_compact_single_line_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = baseline_scorer.main(
        ["--history", "[10, 12, 11, 13, 12]", "--sample", "15", "--summary"]
    )

    assert rc == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) < 2048

    data = json.loads(lines[0])
    assert set(data.keys()) == EXPECTED_KEYS
    assert data["sufficient_baseline"] is True
    assert data["baseline_n"] == 5


def test_summary_insufficient_baseline(capsys: pytest.CaptureFixture[str]) -> None:
    rc = baseline_scorer.main(["--history", "[]", "--sample", "10", "--summary"])

    assert rc == 0
    data = json.loads(capsys.readouterr().out.strip())
    assert data["sufficient_baseline"] is False
    assert data["baseline_n"] == 0
    assert data["baseline_mean"] is None
    assert data["baseline_std"] is None


def test_default_output_unchanged_multi_line_json(capsys: pytest.CaptureFixture[str]) -> None:
    history = [10, 12, 11, 13, 12]
    sample = 15
    expected = baseline_scorer.score_against_prior_baseline(history, sample)

    rc = baseline_scorer.main(["--history", json.dumps(history), "--sample", str(sample)])

    assert rc == 0
    out = capsys.readouterr().out
    assert out.strip() == json.dumps(asdict(expected), indent=2)
    assert len(out.splitlines()) > 1


def test_json_flag_takes_precedence_over_summary(capsys: pytest.CaptureFixture[str]) -> None:
    history = [10, 12, 11, 13, 12]
    sample = 15
    expected = baseline_scorer.score_against_prior_baseline(history, sample)

    rc = baseline_scorer.main(
        ["--history", json.dumps(history), "--sample", str(sample), "--json", "--summary"]
    )

    assert rc == 0
    out = capsys.readouterr().out
    assert json.loads(out) == asdict(expected)
    assert len(out.splitlines()) > 1


def test_summary_accepts_history_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    history_file = tmp_path / "history.json"
    history_file.write_text(json.dumps([10, 11, 13, 14, 15]), encoding="utf-8")

    rc = baseline_scorer.main(
        ["--history", str(history_file), "--sample", "12", "--summary"]
    )

    assert rc == 0
    data = json.loads(capsys.readouterr().out.strip())
    assert data["baseline_n"] == 5
