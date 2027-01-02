"""Adversarial falsification tests for ci-unblock git-ref flaky-classification false positives (#10003)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_ci_inspect_and_classify,
    _strip_git_ref_lines,
)


def _run_offline_inspect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log_text: str) -> dict[str, Any]:
    """Run _fleet_ci_inspect_and_classify strictly in s0_offline_fallback mode."""
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    def _fake_cmd(argv: list[str], *, cwd: Path, **_: Any) -> tuple[int, str, str]:
        if argv[:3] == ["gh", "run", "view"]:
            return 0, log_text, ""
        return 1, "", f"unexpected command: {argv}"

    def _fake_validate(repo_root: str) -> tuple[Path | None, dict[str, Any] | None]:
        return tmp_path, None

    return _fleet_ci_inspect_and_classify(
        repo_root=str(tmp_path),
        run_id="999999",
        run_cmd_fn=_fake_cmd,
        validate_repo_root_fn=_fake_validate,
    )


@pytest.mark.parametrize(
    "log_text",
    [
        # Raw git fetch branch line containing "timeout"
        (
            "From https://github.com/org/repo-timeout-guard\n"
            " * [new branch]      feat/upgrade-timeout-guard -> origin/feat/upgrade-timeout-guard\n"
            "HEAD is now at abc1234 feat: guard timeout path\n"
            "RuntimeError: invalid state transition in dispatcher"
        ),
        # GHA ISO-timestamped git fetch branch lines containing "timeout", "flaky", "rate-limit"
        (
            "2027-01-02T10:15:30.1234567Z From https://github.com/org/repo\n"
            "2027-01-02T10:15:30.2345678Z  * [new branch]      feat/fix-timeout-bug -> origin/feat/fix-timeout-bug\n"
            "2027-01-02T10:15:30.3456789Z  * [new tag]         v1.2.3-rate-limit-fix -> v1.2.3-rate-limit-fix\n"
            "2027-01-02T10:15:30.4567890Z  * [updated]         feat/flaky-retry-guard -> origin/feat/flaky-retry-guard\n"
            "2027-01-02T10:15:31.0000000Z HEAD is now at deadbee chore: fix rate limit docs\n"
            "2027-01-02T10:15:35.0000000Z AssertionError: expected 200, got 500"
        ),
        # gh run view --log-failed tab-prefixed format: job\tstep\ttimestamp line
        (
            "test\tCheckout\t2027-01-02T10:15:30.1234567Z  * [new branch]      fix/econnreset-timeout -> origin/fix/econnreset-timeout\n"
            "test\tCheckout\t2027-01-02T10:15:30.9876543Z   abcdef0..1234567  fix/rate-limit -> origin/fix/rate-limit\n"
            "test\tRun pytest\t2027-01-02T10:16:00.0000000Z E   RuntimeError: deterministic boom"
        ),
        # Bare refspec line with -> origin/
        (
            "feat/temporarily-unavailable-timeout -> origin/feat/temporarily-unavailable-timeout\n"
            "AssertionError: contract violated"
        ),
    ],
)
def test_branch_ref_lines_do_not_trigger_flaky_classification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_text: str,
) -> None:
    res = _run_offline_inspect(tmp_path, monkeypatch, log_text)
    assert res["ok"] is True
    assert res["triage_source"] == "s0_offline_fallback"
    assert res["classification"] == "deterministic"
    assert res["recommended_action"] == "fix_code_and_push"
    assert any("Error" in line for line in res["failing_lines"])
    assert not any("[new branch]" in line or "[new tag]" in line for line in res["failing_lines"])


@pytest.mark.parametrize(
    "transient_line",
    [
        "subprocess.TimeoutExpired: Command timed out after 30 seconds",
        "urllib3.exceptions.ReadTimeoutError: ReadTimeout during HTTP GET",
        "Error: connect ETIMEDOUT 192.0.2.1:443",
        "HTTP Error 502 Bad Gateway",
        "API rate limit exceeded for user",
        "TimeoutError: The read operation timed out",
    ],
)
def test_real_transient_failures_remain_flaky(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transient_line: str,
) -> None:
    log_text = (
        "2027-01-02T10:15:30.1234567Z  * [new branch]      feat/normal-branch -> origin/feat/normal-branch\n"
        f"2027-01-02T10:16:00.0000000Z {transient_line}"
    )
    res = _run_offline_inspect(tmp_path, monkeypatch, log_text)
    assert res["ok"] is True
    assert res["triage_source"] == "s0_offline_fallback"
    assert res["classification"] == "flaky"
    assert res["recommended_action"] == "gh run rerun --failed"


def test_strip_git_ref_lines_preserves_error_lines_containing_arrows() -> None:
    sample = (
        "2027-01-02T10:15:30.0Z  * [new branch] feat/timeout -> origin/feat/timeout\n"
        "AssertionError: invalid state transition foo -> origin/main detected by guard"
    )
    cleaned = _strip_git_ref_lines(sample)
    assert "[new branch]" not in cleaned
    assert "AssertionError: invalid state transition" in cleaned
