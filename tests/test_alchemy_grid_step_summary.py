"""Unit tests for AlchemyGrid-N write_step_summary and CLI --step-summary."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import (  # noqa: E402
    format_markdown_summary,
    main,
    write_step_summary,
)


class TestWriteStepSummary:
    """Direct tests for benchmarks.alchemy_grid.write_step_summary."""

    def test_returns_none_when_env_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        assert write_step_summary("### Test") is None

    @pytest.mark.parametrize("raw_value", ["", "   ", "\t\n"])
    def test_returns_none_when_env_empty_or_whitespace(
        self, monkeypatch: pytest.MonkeyPatch, raw_value: str
    ) -> None:
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", raw_value)
        assert write_step_summary("### Test") is None

    def test_creates_parents_and_appends_with_explicit_path(self, tmp_path: Path) -> None:
        target = tmp_path / "nested" / "dir" / "summary.md"
        first = write_step_summary("### First — α", path=target)
        second = write_step_summary("### Second — β", path=target)

        assert first == str(target)
        assert second == str(target)
        content = target.read_text(encoding="utf-8")
        assert content == "### First — α\n### Second — β\n"
        assert content.endswith("\n")

    def test_creates_parents_and_appends_with_env_var(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        target = tmp_path / "env" / "nested" / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target))

        first = write_step_summary("### One\n")
        second = write_step_summary("### Two")

        assert first == str(target)
        assert second == str(target)
        content = target.read_text(encoding="utf-8")
        assert content == "### One\n### Two\n"
        assert content.endswith("\n")


class TestCliStepSummary:
    """Tests for CLI --step-summary handling via main()."""

    def test_dry_run_writes_deterministic_step_summary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        target1 = tmp_path / "dry1.md"
        target2 = tmp_path / "dry2.md"

        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target1))
        rc1 = main(["--dry-run", "--step-summary"])
        out1 = capsys.readouterr().out

        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target2))
        rc2 = main(["--dry-run", "--step-summary"])
        out2 = capsys.readouterr().out

        assert rc1 == 0
        assert rc2 == 0
        assert out1.startswith("AlchemyGrid-N dry-run: PASS")
        assert out2.startswith("AlchemyGrid-N dry-run: PASS")

        content1 = target1.read_text(encoding="utf-8")
        content2 = target2.read_text(encoding="utf-8")
        assert content1 == content2
        assert "PASS" in content1
        assert "dry" in content1.lower()
        assert content1.endswith("\n")

    def test_self_test_writes_deterministic_step_summary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        target1 = tmp_path / "self1.md"
        target2 = tmp_path / "self2.md"

        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target1))
        rc1 = main(["--self-test", "--seeds", "12", "--step-summary"])

        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target2))
        rc2 = main(["--self-test", "--seeds", "12", "--step-summary"])

        assert rc1 == 0
        assert rc2 == 0
        content1 = target1.read_text(encoding="utf-8")
        content2 = target2.read_text(encoding="utf-8")
        assert content1 == content2
        assert "PASS" in content1
        assert content1.endswith("\n")

    def test_baseline_eval_writes_deterministic_step_summary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        target1 = tmp_path / "base1.md"
        target2 = tmp_path / "base2.md"

        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target1))
        rc1 = main(["--baseline-eval", "--seeds", "2", "--step-summary"])

        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target2))
        rc2 = main(["--baseline-eval", "--seeds", "2", "--step-summary"])

        assert rc1 == 0
        assert rc2 == 0
        content1 = target1.read_text(encoding="utf-8")
        content2 = target2.read_text(encoding="utf-8")
        assert content1 == content2
        assert "### AlchemyGrid-N Baseline Eval (PASS)" in content1
        assert content1.endswith("\n")

    def test_dry_run_step_summary_when_env_unset_exits_zero(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        rc = main(["--dry-run", "--step-summary"])
        captured = capsys.readouterr()
        assert rc == 0
        assert captured.out.startswith("AlchemyGrid-N dry-run: PASS")
        assert callable(format_markdown_summary)
