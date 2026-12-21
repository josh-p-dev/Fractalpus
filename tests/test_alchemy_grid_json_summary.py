"""Unit tests for AlchemyGrid-N build_json_summary and CLI --json-summary."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import (  # noqa: E402
    build_json_summary,
    canonical_json,
    main,
)


class TestBuildJsonSummary:
    """Direct tests for benchmarks.alchemy_grid.build_json_summary."""

    def test_assertions_pass_deterministic(self) -> None:
        report = {
            "ok": True,
            "assertions": {"a": True, "b": True, "c": True},
        }
        s1 = build_json_summary(report, elapsed_ms=12.3456)
        s2 = build_json_summary(report, elapsed_ms=12.3456)
        assert canonical_json(s1) == canonical_json(s2)
        assert s1["ok"] is True
        assert s1["status"] == "PASS"
        assert s1["passed"] == 3
        assert s1["total"] == 3
        assert s1["score"] == 1.0
        assert s1["runtime_ms"] == 12.346

    def test_assertions_fail_computes_partial_score(self) -> None:
        report = {
            "ok": False,
            "assertions": {"a": True, "b": False, "c": True, "d": False},
        }
        summary = build_json_summary(report)
        assert summary["ok"] is False
        assert summary["status"] == "FAIL"
        assert summary["passed"] == 2
        assert summary["total"] == 4
        assert summary["score"] == 0.5
        assert summary["runtime_ms"] is None

    def test_baseline_eval_fields_preserved(self) -> None:
        report = {
            "ok": True,
            "accuracy": 0.87654321,
            "seed_count": 2,
            "receipt_sha256": "abc123",
        }
        summary = build_json_summary(report, elapsed_ms=5.0)
        assert summary["score"] == 0.876543
        assert summary["seed_count"] == 2
        assert summary["receipt_sha256"] == "abc123"
        assert summary["runtime_ms"] == 5.0


class TestCliJsonSummary:
    """CLI tests for --json-summary via main() and subprocess."""

    def test_dry_run_json_summary(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--dry-run", "--json-summary"])
        out = capsys.readouterr().out.strip()
        assert rc == 0
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["status"] == "PASS"
        assert payload["score"] == 1.0
        assert payload["passed"] == 1
        assert payload["total"] == 1
        assert isinstance(payload["runtime_ms"], (int, float))
        assert payload["runtime_ms"] >= 0.0

    def test_dry_run_default_output_unchanged(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--dry-run"])
        out = capsys.readouterr().out
        assert rc == 0
        assert out.startswith("AlchemyGrid-N dry-run: PASS")

    def test_baseline_eval_json_summary(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--baseline-eval", "--seeds", "2", "--json-summary"])
        out = capsys.readouterr().out.strip()
        assert rc == 0
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["status"] == "PASS"
        assert payload["seed_count"] == 2
        assert "receipt_sha256" in payload
        assert isinstance(payload["score"], float)
        assert isinstance(payload["runtime_ms"], (int, float))

    def test_self_test_json_summary(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--self-test", "--seeds", "12", "--json-summary"])
        out = capsys.readouterr().out.strip()
        assert rc == 0
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["status"] == "PASS"
        assert payload["score"] == 1.0
        assert payload["passed"] == payload["total"]
        assert isinstance(payload["runtime_ms"], (int, float))

    def test_subprocess_dry_run_json_summary(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "benchmarks.alchemy_grid", "--dry-run", "--json-summary"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout.strip())
        assert payload["ok"] is True
        assert payload["status"] == "PASS"
