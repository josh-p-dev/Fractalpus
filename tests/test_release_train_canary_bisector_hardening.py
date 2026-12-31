"""Behavioral hardening tests for release-train canary scorer and regression bisector."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

import pytest

from fractalpus.release_train.canary_scorer import (
    EVIDENCE_LIVE_VERIFIED,
    VERDICT_DEGRADED,
    VERDICT_HEALTHY,
    VERDICT_ROLLBACK_ADVISED,
    score_release_canary,
)
from fractalpus.release_train.regression_bisector import bisect_regression


def _healthy_signals() -> dict[str, object]:
    return {
        "cli_discovery_errors": 0,
        "native_self_test": {"ok": True, "failed_checks": []},
        "wire_mesh_breaker": {"state": "closed"},
        "hook_protojson_latency_ms": 42.0,
        "wheel_sha_parity": True,
    }


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_linear_repo(tmp_path: Path) -> tuple[Path, list[str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    shas: list[str] = []
    for idx in range(5):
        (repo / f"z_file_{idx}.txt").write_text(f"step {idx}\n", encoding="utf-8")
        (repo / f"a_file_{idx}.txt").write_text(f"step {idx}\n", encoding="utf-8")
        if idx >= 3:
            (repo / "marker.txt").write_text("bad\n", encoding="utf-8")
        else:
            (repo / "marker.txt").write_text("good\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", f"commit {idx}")
        shas.append(_git(repo, "rev-parse", "HEAD"))
    return repo, shas


class TestCanaryScorerHardening:
    def test_healthy_baseline_is_live_verified(self) -> None:
        result = score_release_canary(_healthy_signals(), release_tag="v1.0.0")
        assert result.verdict == VERDICT_HEALTHY
        assert result.score == 100.0
        assert result.evidence_level == EVIDENCE_LIVE_VERIFIED
        assert result.degraded_reasons == []
        assert result.rollback_reasons == []

    @pytest.mark.parametrize(
        "bad_latency",
        [math.nan, math.inf, -math.inf, -1.0, -0.01, "not-a-number"],
    )
    def test_invalid_or_non_finite_latency_fails_closed(self, bad_latency: object) -> None:
        signals = _healthy_signals()
        signals["hook_protojson_latency_ms"] = bad_latency
        result = score_release_canary(signals, release_tag="v1.0.1")
        assert result.verdict == VERDICT_ROLLBACK_ADVISED
        assert result.score < 100.0
        assert any("hook_protojson_latency_invalid" in r for r in result.rollback_reasons)

    @pytest.mark.parametrize(
        "bad_budget",
        [math.nan, math.inf, -math.inf, 0.0, -10.0],
    )
    def test_invalid_budget_raises_value_error(self, bad_budget: float) -> None:
        with pytest.raises(ValueError, match="hook_latency_budget_ms"):
            score_release_canary(_healthy_signals(), hook_latency_budget_ms=bad_budget)

    @pytest.mark.parametrize(
        "bad_multiplier",
        [math.nan, math.inf, -math.inf, 0.5, -2.0],
    )
    def test_invalid_multiplier_raises_value_error(self, bad_multiplier: float) -> None:
        with pytest.raises(ValueError, match="rollback_latency_multiplier"):
            score_release_canary(_healthy_signals(), rollback_latency_multiplier=bad_multiplier)

    @pytest.mark.parametrize(
        "bad_cli_errors",
        [-1, -5, math.nan, math.inf, -math.inf, {"count": -2, "errors": []}, {"count": math.nan}],
    )
    def test_invalid_cli_discovery_errors_never_pass_as_zero(self, bad_cli_errors: object) -> None:
        signals = _healthy_signals()
        signals["cli_discovery_errors"] = bad_cli_errors
        result = score_release_canary(signals, release_tag="v1.0.2")
        assert result.verdict in {VERDICT_DEGRADED, VERDICT_ROLLBACK_ADVISED}
        assert result.score < 100.0

    def test_latency_boundaries_exact(self) -> None:
        at_budget = _healthy_signals()
        at_budget["hook_protojson_latency_ms"] = 250.0
        assert score_release_canary(at_budget).verdict == VERDICT_HEALTHY

        over_budget = _healthy_signals()
        over_budget["hook_protojson_latency_ms"] = 250.1
        assert score_release_canary(over_budget).verdict == VERDICT_DEGRADED

        at_critical = _healthy_signals()
        at_critical["hook_protojson_latency_ms"] = 750.0
        assert score_release_canary(at_critical).verdict == VERDICT_DEGRADED

        over_critical = _healthy_signals()
        over_critical["hook_protojson_latency_ms"] = 750.1
        assert score_release_canary(over_critical).verdict == VERDICT_ROLLBACK_ADVISED


class TestRegressionBisectorHardening:
    @pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf, 0.0, -5.0, True])
    def test_invalid_timeout_fails_closed(self, tmp_path: Path, bad_timeout: object) -> None:
        witness = bisect_regression(
            tmp_path,
            good_ref="HEAD~1",
            bad_ref="HEAD",
            predicate=lambda _p: True,
            timeout_seconds=bad_timeout,  # type: ignore[arg-type]
        )
        assert not witness.ok
        assert not witness.found
        assert "timeout_seconds" in witness.error
        assert witness.worktree_cleaned

    @pytest.mark.parametrize("bad_ref", ["-n", "--upload-pack=evil", "   ", ""])
    def test_invalid_or_option_ref_fails_closed(self, tmp_path: Path, bad_ref: str) -> None:
        repo, _ = _init_linear_repo(tmp_path)
        witness = bisect_regression(
            repo,
            good_ref=bad_ref,
            bad_ref="HEAD",
            predicate=lambda p: (p / "marker.txt").read_text(encoding="utf-8").strip() == "good",
        )
        assert not witness.ok
        assert not witness.found
        assert witness.worktree_cleaned

    @pytest.mark.parametrize("bad_predicate", [[], "echo hi", b"echo hi"])
    def test_invalid_predicate_fails_closed(self, tmp_path: Path, bad_predicate: object) -> None:
        witness = bisect_regression(
            tmp_path,
            good_ref="HEAD~1",
            bad_ref="HEAD",
            predicate=bad_predicate,  # type: ignore[arg-type]
        )
        assert not witness.ok
        assert not witness.found
        assert "predicate" in witness.error
        assert witness.worktree_cleaned

    def test_bisection_is_deterministic_and_sorts_changed_files(self, tmp_path: Path) -> None:
        repo, shas = _init_linear_repo(tmp_path)

        def pred(wt: Path) -> bool:
            return (wt / "marker.txt").read_text(encoding="utf-8").strip() == "good"

        w1 = bisect_regression(repo, good_ref=shas[0], bad_ref=shas[4], predicate=pred)
        w2 = bisect_regression(repo, good_ref=shas[0], bad_ref=shas[4], predicate=pred)

        assert w1.ok and w1.found
        assert w2.ok and w2.found
        assert w1.first_bad_sha == shas[3]
        assert w2.first_bad_sha == shas[3]
        assert [c["sha"] for c in w1.tested_commits] == [c["sha"] for c in w2.tested_commits]
        assert w1.changed_files == sorted(w1.changed_files)
        assert w1.changed_files == w2.changed_files
        assert w1.worktree_cleaned and w2.worktree_cleaned
