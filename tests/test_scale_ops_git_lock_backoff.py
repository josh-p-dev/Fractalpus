"""Real behavioral tests for git_lock_healer and provider_backoff."""

from __future__ import annotations

import os
import random
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest

from fractalpus.scale_ops.git_lock_healer import (
    find_git_lock_files,
    heal_git_locks,
)
from fractalpus.scale_ops.provider_backoff import (
    ProviderBackoffManager,
    parse_retry_after,
)


def _make_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    git_dir = repo / ".git"
    (git_dir / "objects").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return repo


def _touch_with_age(path: Path, *, now: float, age_seconds: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    mtime = now - age_seconds
    os.utime(path, (mtime, mtime))
    return path


class _RateLimitError(Exception):
    def __init__(
        self,
        message: str = "429 Too Many Requests",
        *,
        status_code: int = 429,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers or {}


def test_heal_git_locks_removes_stale_and_preserves_fresh(tmp_path: Path) -> None:
    repo = _make_temp_repo(tmp_path)
    now = 1_700_000_000.0
    stale_lock = _touch_with_age(repo / ".git" / "index.lock", now=now, age_seconds=300.0)
    fresh_lock = _touch_with_age(repo / ".git" / "HEAD.lock", now=now, age_seconds=10.0)

    report = heal_git_locks(
        repo,
        stale_after_seconds=120.0,
        dry_run=False,
        live_git_pids_fn=list,
        now_fn=lambda: now,
    )

    assert not stale_lock.exists()
    assert fresh_lock.exists()
    assert report.removed_count == 1
    assert report.skipped_count == 1
    assert report.error_count == 0
    assert report.probe_error is None

    by_name = {Path(r.path).name: r for r in report.receipts}
    assert by_name["index.lock"].action == "removed"
    assert by_name["HEAD.lock"].action == "skipped_fresh"


def test_heal_git_locks_skips_when_live_git_pid_present(tmp_path: Path) -> None:
    repo = _make_temp_repo(tmp_path)
    now = 1_700_000_000.0
    stale_lock = _touch_with_age(repo / ".git" / "index.lock", now=now, age_seconds=600.0)

    report = heal_git_locks(
        repo,
        stale_after_seconds=120.0,
        dry_run=False,
        live_git_pids_fn=lambda: [4242],
        now_fn=lambda: now,
    )

    assert stale_lock.exists()
    assert report.removed_count == 0
    assert report.skipped_count == 1
    assert report.receipts[0].action == "skipped_live_git"
    assert report.receipts[0].live_git_pids == (4242,)


def test_heal_git_locks_fails_closed_on_probe_error(tmp_path: Path) -> None:
    repo = _make_temp_repo(tmp_path)
    now = 1_700_000_000.0
    stale_lock = _touch_with_age(repo / ".git" / "index.lock", now=now, age_seconds=600.0)

    def _boom() -> list[int]:
        raise RuntimeError("tasklist unavailable")

    report = heal_git_locks(
        repo,
        stale_after_seconds=120.0,
        dry_run=False,
        live_git_pids_fn=_boom,
        now_fn=lambda: now,
    )

    assert stale_lock.exists()
    assert report.removed_count == 0
    assert report.skipped_count == 1
    assert report.probe_error == "tasklist unavailable"
    assert report.receipts[0].action == "skipped_probe_error"


def test_heal_git_locks_dry_run_reports_would_remove_without_unlinking(tmp_path: Path) -> None:
    repo = _make_temp_repo(tmp_path)
    now = 1_700_000_000.0
    stale_lock = _touch_with_age(repo / ".git" / "index.lock", now=now, age_seconds=600.0)
    ref_lock = _touch_with_age(
        repo / ".git" / "refs" / "heads" / "main.lock",
        now=now,
        age_seconds=600.0,
    )

    discovered = find_git_lock_files(repo)
    assert len(discovered) == 2

    report = heal_git_locks(
        repo,
        stale_after_seconds=120.0,
        dry_run=True,
        live_git_pids_fn=list,
        now_fn=lambda: now,
    )

    assert stale_lock.exists()
    assert ref_lock.exists()
    assert report.removed_count == 0
    assert report.skipped_count == 2
    assert {r.action for r in report.receipts} == {"would_remove"}


def test_parse_retry_after_numeric_edge_cases_and_http_dates() -> None:
    now_wall = 1_700_000_000.0

    # Numeric delta-seconds
    assert parse_retry_after(15, now_wall=now_wall) == 15.0
    assert parse_retry_after(2.5, now_wall=now_wall) == 2.5
    assert parse_retry_after("30", now_wall=now_wall) == 30.0
    assert parse_retry_after(" 1.25 ", now_wall=now_wall) == 1.25

    # Negatives clamp to 0.0
    assert parse_retry_after(-5, now_wall=now_wall) == 0.0
    assert parse_retry_after("-3.5", now_wall=now_wall) == 0.0

    # Reject NaN, inf, bool, None, blank, invalid text
    assert parse_retry_after(None, now_wall=now_wall) is None
    assert parse_retry_after(True, now_wall=now_wall) is None
    assert parse_retry_after(False, now_wall=now_wall) is None
    assert parse_retry_after(float("nan"), now_wall=now_wall) is None
    assert parse_retry_after(float("inf"), now_wall=now_wall) is None
    assert parse_retry_after(float("-inf"), now_wall=now_wall) is None
    assert parse_retry_after("nan", now_wall=now_wall) is None
    assert parse_retry_after("inf", now_wall=now_wall) is None
    assert parse_retry_after("", now_wall=now_wall) is None
    assert parse_retry_after("not-a-date", now_wall=now_wall) is None

    # HTTP-date future & past
    future_dt = datetime.fromtimestamp(now_wall + 45.0, tz=timezone.utc)
    past_dt = datetime.fromtimestamp(now_wall - 45.0, tz=timezone.utc)
    assert parse_retry_after(format_datetime(future_dt, usegmt=True), now_wall=now_wall) == pytest.approx(45.0)
    assert parse_retry_after(format_datetime(past_dt, usegmt=True), now_wall=now_wall) == 0.0


def test_per_provider_isolation_429_does_not_delay_other_provider() -> None:
    clock_now = [100.0]
    mgr = ProviderBackoffManager(
        base_delay_seconds=2.0,
        max_delay_seconds=30.0,
        jitter_ratio=0.0,
        clock=lambda: clock_now[0],
        sleep_fn=lambda s: clock_now.__setitem__(0, clock_now[0] + s),
    )

    delay_a = mgr.record_rate_limit("github", retry_after="12")
    assert delay_a == 12.0
    assert mgr.next_delay_seconds("github") == pytest.approx(12.0)
    assert mgr.next_delay_seconds("openrouter") == 0.0
    assert mgr.next_delay_seconds("jev") == 0.0

    mgr.record_success("github")
    assert mgr.next_delay_seconds("github") == 0.0


def test_execute_with_backoff_exponential_jitter_and_receipt() -> None:
    clock_now = [0.0]
    recorded_sleeps: list[float] = []

    def _sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)
        clock_now[0] += seconds

    mgr = ProviderBackoffManager(
        base_delay_seconds=1.0,
        max_delay_seconds=10.0,
        jitter_ratio=0.25,
        clock=lambda: clock_now[0],
        rng=random.Random(12345),
        sleep_fn=_sleep,
    )

    attempts = [0]

    def _flaky() -> str:
        attempts[0] += 1
        if attempts[0] == 1:
            raise _RateLimitError("429 hit #1")
        if attempts[0] == 2:
            raise _RateLimitError("429 hit #2", headers={"Retry-After": "3"})
        return "ok"

    result, receipt = mgr.execute_with_backoff("openrouter", _flaky, max_attempts=4)

    assert result == "ok"
    assert receipt.succeeded is True
    assert receipt.provider == "openrouter"
    assert receipt.attempts == 3
    assert receipt.retry_after_used is True
    assert len(recorded_sleeps) == 2
    assert 0.75 <= recorded_sleeps[0] <= 1.25
    assert recorded_sleeps[1] == pytest.approx(3.0)
    assert receipt.total_sleep_seconds == pytest.approx(sum(recorded_sleeps))
    assert receipt.sleeps == tuple(recorded_sleeps)
    assert receipt.last_error == "429 hit #2"
