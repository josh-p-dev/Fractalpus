"""Unit tests for AlchemyGrid-N CLI --dry-run and validate_cli_config."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import BUDGET_TIERS, main, validate_cli_config  # noqa: E402


class TestValidateCliConfig:
    """Direct tests for benchmarks.alchemy_grid.validate_cli_config."""

    def test_valid_default_config(self) -> None:
        report = validate_cli_config()
        assert report["ok"] is True
        assert report["dry_run"] is True
        assert report["errors"] == []
        assert report["schema_version"] == "1.0"

    def test_valid_suite_seeds_parsing(self) -> None:
        report = validate_cli_config(suite_seeds="1, 2, 3")
        assert report["ok"] is True
        assert report["dry_run"] is True
        assert report["errors"] == []
        assert report["config"]["suite_seeds"] == [1, 2, 3]

    @pytest.mark.parametrize("bad_seeds", [0, -1, True, False])
    def test_invalid_seeds(self, bad_seeds: object) -> None:
        report = validate_cli_config(seeds=bad_seeds)  # type: ignore[arg-type]
        assert report["ok"] is False
        assert len(report["errors"]) > 0

    @pytest.mark.parametrize("bad_budget", [min(BUDGET_TIERS) - 1, 999999, True, False])
    def test_invalid_budget(self, bad_budget: object) -> None:
        report = validate_cli_config(budget=bad_budget)  # type: ignore[arg-type]
        assert report["ok"] is False
        assert len(report["errors"]) > 0

    def test_invalid_shift_type(self) -> None:
        report = validate_cli_config(shift_type="nonexistent_shift")
        assert report["ok"] is False
        assert len(report["errors"]) > 0

    @pytest.mark.parametrize("bad_seed", [True, False])
    def test_invalid_seed_bool(self, bad_seed: bool) -> None:
        report = validate_cli_config(seed=bad_seed)
        assert report["ok"] is False
        assert len(report["errors"]) > 0

    @pytest.mark.parametrize("bad_suite_seeds", ["", "1,abc,3"])
    def test_invalid_suite_seeds(self, bad_suite_seeds: str) -> None:
        report = validate_cli_config(suite_seeds=bad_suite_seeds)
        assert report["ok"] is False
        assert len(report["errors"]) > 0

    @pytest.mark.parametrize("bad_cross_seed", [True, False])
    def test_invalid_verify_cross_seed_bool(self, bad_cross_seed: bool) -> None:
        report = validate_cli_config(verify_cross_seed=bad_cross_seed)
        assert report["ok"] is False
        assert len(report["errors"]) > 0


class TestCliDryRun:
    """Tests for CLI --dry-run handling via main()."""

    def test_dry_run_default_pass(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--dry-run"])
        captured = capsys.readouterr()
        assert rc == 0
        assert "AlchemyGrid-N dry-run: PASS" in captured.out

    def test_dry_run_json_valid_args(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(
            [
                "--dry-run",
                "--json",
                "--seeds",
                "4",
                "--budget",
                "512",
                "--shift-type",
                "modulus_shift",
                "--suite-seeds",
                "7,8",
            ]
        )
        captured = capsys.readouterr()
        assert rc == 0
        payload = json.loads(captured.out)
        assert payload["ok"] is True
        assert payload["dry_run"] is True
        assert payload["config"]["suite_seeds"] == [7, 8]

    def test_dry_run_invalid_seeds_fails(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--dry-run", "--seeds", "0"])
        captured = capsys.readouterr()
        assert rc == 1
        assert "FAIL" in captured.out

    def test_dry_run_json_invalid_suite_seeds_fails(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["--dry-run", "--json", "--suite-seeds", "1,bad"])
        captured = capsys.readouterr()
        assert rc == 1
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert len(payload["errors"]) > 0

    def test_dry_run_short_circuits_self_test(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["--dry-run", "--self-test"])
        captured = capsys.readouterr()
        assert rc == 0
        assert "AlchemyGrid-N dry-run: PASS" in captured.out
        assert "self-test" not in captured.out.lower()
