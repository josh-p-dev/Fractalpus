"""Unit tests for AlchemyGrid-N format_markdown_summary and CLI --markdown-summary."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import (  # noqa: E402
    diff_baseline_eval,
    format_markdown_summary,
    main,
    run_baseline_eval,
    validate_cli_config,
)


class TestFormatMarkdownSummary:
    """Direct tests for benchmarks.alchemy_grid.format_markdown_summary."""

    def test_dry_run_pass(self) -> None:
        report = validate_cli_config(seeds=4, budget=512, shift_type="phase_threshold", seed=42)
        md = format_markdown_summary(report)
        assert isinstance(md, str)
        assert "PASS" in md
        assert "dry" in md.lower()

    def test_dry_run_fail_includes_errors(self) -> None:
        report = validate_cli_config(seeds=0, shift_type="bad_shift")
        md = format_markdown_summary(report)
        assert isinstance(md, str)
        assert "FAIL" in md
        assert len(report["errors"]) > 0
        for err in report["errors"]:
            assert err in md

    def test_baseline_eval_report(self) -> None:
        report = run_baseline_eval([42, 43])
        md = format_markdown_summary(report)
        assert isinstance(md, str)
        assert "### AlchemyGrid-N Baseline Eval (PASS)" in md
        assert "| Seed |" in md or "|" in md
        assert "Aggregate" in md or "aggregate" in md.lower()
        assert report["receipt_sha256"][:12] in md

    def test_baseline_diff_pass(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)
        candidate["eval_accuracy"] = round(min(1.0, candidate["eval_accuracy"] + 0.1), 6)
        candidate["accuracy"] = round(min(1.0, candidate["accuracy"] + 0.1), 6)
        candidate["generalization_gap"] = round(max(0.0, candidate["generalization_gap"] - 0.1), 6)
        diff = diff_baseline_eval(baseline, candidate)

        md = format_markdown_summary(diff)
        assert isinstance(md, str)
        assert "PASS" in md
        assert "diff" in md.lower()

    def test_baseline_diff_regression(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)
        candidate["eval_accuracy"] = round(max(0.0, candidate["eval_accuracy"] - 0.1), 6)
        candidate["generalization_gap"] = round(candidate["generalization_gap"] + 0.1, 6)
        diff = diff_baseline_eval(baseline, candidate)

        md = format_markdown_summary(diff)
        assert isinstance(md, str)
        assert "FAIL" in md or "REGRESS" in md.upper()
        assert str(len(diff["regressions"])) in md

    def test_self_test_report(self) -> None:
        report = {
            "schema_version": "1.0",
            "ok": True,
            "shift_type": "phase_threshold",
            "budget_tokens": 512,
            "n_seeds": 2,
            "ablations": [
                {"name": "full", "accuracy": 0.9, "pass": True},
                {"name": "no_memory", "accuracy": 0.5, "pass": False},
            ],
        }
        md = format_markdown_summary(report)
        assert isinstance(md, str)
        assert "PASS" in md
        assert "phase_threshold" in md
        assert "512" in md
        assert "2" in md

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"ok": True},
            {"ok": False},
            {"dry_run": True},
            {"dry_run": True, "ok": False, "errors": []},
            {"baseline_eval": True},
            {"has_regression": True},
        ],
    )
    def test_empty_and_minimal_reports_never_crash(self, payload: dict[str, object]) -> None:
        md = format_markdown_summary(payload)
        assert isinstance(md, str)
        assert len(md) > 0


class TestCliMarkdownSummary:
    """Tests for CLI --markdown-summary handling via main()."""

    def test_dry_run_markdown_summary_pass(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--dry-run", "--markdown-summary"])
        captured = capsys.readouterr()
        assert rc == 0
        assert "PASS" in captured.out
        assert captured.out.lstrip().startswith("#")

    def test_dry_run_invalid_seeds_markdown_summary_fail(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["--dry-run", "--seeds", "0", "--markdown-summary"])
        captured = capsys.readouterr()
        assert rc == 1
        assert "FAIL" in captured.out
        assert captured.out.lstrip().startswith("#")

    def test_baseline_eval_markdown_summary(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--baseline-eval", "--seeds", "2", "--markdown-summary"])
        captured = capsys.readouterr()
        assert rc == 0
        assert "### AlchemyGrid-N Baseline Eval (PASS)" in captured.out
        assert "|" in captured.out

    def test_json_precedence_over_markdown_summary(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["--dry-run", "--json", "--markdown-summary"])
        captured = capsys.readouterr()
        assert rc == 0
        payload = json.loads(captured.out)
        assert payload["ok"] is True
        assert payload["dry_run"] is True
        assert not captured.out.lstrip().startswith("#")


class TestRegressionChecks:
    """Ensure existing CLI default and --summary-table outputs are unchanged."""

    def test_dry_run_default_text_unchanged(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--dry-run"])
        captured = capsys.readouterr()
        assert rc == 0
        assert captured.out.startswith("AlchemyGrid-N dry-run: PASS")

    def test_baseline_eval_summary_table_unchanged(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["--baseline-eval", "--seeds", "2", "--summary-table"])
        captured = capsys.readouterr()
        assert rc == 0
        assert "### AlchemyGrid-N Baseline Eval (PASS)" in captured.out
