from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi_cockpit import delta_auditor
from fractalpus.rsi_cockpit.delta_auditor import (
    DEFAULT_SUBPROCESS_TIMEOUT_S,
    _default_run_cmd,
    collect_live_snapshot,
    collect_wave_history,
)


def _make_git_tags_output(count: int) -> str:
    base = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    lines: list[str] = []
    for idx in range(count):
        dt = base - timedelta(minutes=30 * idx)
        version = f"v5.4.{count - idx}"
        unix_ts = int(dt.timestamp())
        iso_ts = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        lines.append(f"{version}|{unix_ts}|{iso_ts}")
    return "\n".join(lines) + "\n"


def _make_parsed_tags(count: int) -> list[dict[str, Any]]:
    base = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    tags: list[dict[str, Any]] = []
    for idx in range(count):
        dt = base - timedelta(minutes=30 * idx)
        tags.append(
            {
                "tag": f"v5.4.{count - idx}",
                "timestamp": dt,
                "published_utc": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
    return tags


def test_wave_history_parallelizes_subprocess_calls(tmp_path: Path) -> None:
    tags = _make_parsed_tags(11)  # 10 intervals -> 10 diff + 10 rev-list calls
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    total_call_time = 0.0

    def fake_run(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal in_flight, max_in_flight, total_call_time
        call_start = time.monotonic()
        with lock:
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
        try:
            time.sleep(0.10)
            if cmd[:3] == ["git", "diff", "--shortstat"]:
                return 0, " 2 files changed, 15 insertions(+), 5 deletions(-)\n", ""
            if cmd[:3] == ["git", "rev-list", "--count"]:
                return 0, "3\n", ""
            return 1, "", "unexpected cmd"
        finally:
            call_dur = time.monotonic() - call_start
            with lock:
                total_call_time += call_dur
                in_flight -= 1

    start = time.monotonic()
    history = collect_wave_history(tmp_path, limit=10, run_cmd=fake_run, git_tags=tags)
    elapsed = time.monotonic() - start

    assert len(history) == 10
    assert history[0]["wave"] == "v5.4.11"
    assert history[0]["prev_wave"] == "v5.4.10"
    assert history[0]["net_loc_delta"] == 10
    assert history[0]["files_changed"] == 2
    assert history[0]["commit_count"] == 3
    assert history[-1]["wave"] == "v5.4.2"
    assert history[-1]["prev_wave"] == "v5.4.1"
    # 20 x 100ms calls overlap in parallel (well below sequential sum even under CPU load).
    assert max_in_flight >= 5
    assert elapsed < total_call_time * 0.35, (
        f"expected parallel wave history speedup (>2.8x), got elapsed={elapsed:.3f}s "
        f"vs sum={total_call_time:.3f}s (max_in_flight={max_in_flight})"
    )


def test_live_snapshot_parallelizes_independent_subprocesses(tmp_path: Path) -> None:
    tags_out = _make_git_tags_output(4)
    runs_payload = json.dumps(
        [
            {
                "databaseId": 1,
                "name": "CI",
                "workflowName": "CI",
                "status": "completed",
                "conclusion": "success",
                "createdAt": "2026-12-28T11:00:00Z",
                "updatedAt": "2026-12-28T11:02:00Z",
                "event": "pull_request",
                "headBranch": "feat/a",
            },
            {
                "databaseId": 2,
                "name": "CI",
                "workflowName": "CI",
                "status": "completed",
                "conclusion": "success",
                "createdAt": "2026-12-28T11:00:00Z",
                "updatedAt": "2026-12-28T11:04:00Z",
                "event": "pull_request",
                "headBranch": "feat/b",
            },
        ]
    )
    issues_payload = json.dumps([{"number": 10}, {"number": 11}, {"number": 12}])

    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    total_call_time = 0.0

    def fake_run(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal in_flight, max_in_flight, total_call_time
        call_start = time.monotonic()
        with lock:
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
        try:
            time.sleep(0.10)
            if cmd[:3] == ["git", "remote", "get-url"]:
                return 0, "https://github.com/example/fractalpus.git\n", ""
            if cmd[:2] == ["git", "tag"]:
                return 0, tags_out, ""
            if cmd[:3] == ["gh", "run", "list"]:
                return 0, runs_payload, ""
            if cmd[:3] == ["gh", "issue", "list"]:
                return 0, issues_payload, ""
            if cmd[:3] == ["git", "rev-list", "--count"]:
                return 0, "4\n", ""
            if cmd[:3] == ["git", "diff", "--shortstat"]:
                return 0, " 3 files changed, 20 insertions(+), 5 deletions(-)\n", ""
            return 1, "", f"unexpected cmd: {cmd}"
        finally:
            call_dur = time.monotonic() - call_start
            with lock:
                total_call_time += call_dur
                in_flight -= 1

    start = time.monotonic()
    snap = collect_live_snapshot(tmp_path, run_cmd=fake_run, allow_network=True)
    elapsed = time.monotonic() - start

    assert snap.repo_name == "example/fractalpus"
    assert snap.wave_label == "v5.4.4"
    assert snap.previous_wave_label == "v5.4.3"
    assert snap.metrics["open_issue_count"].value == 3
    assert snap.metrics["pr_ci_p50_seconds"].status == "ok"
    assert snap.metrics["net_loc_delta"].value == 15
    assert snap.metrics["release_cadence_minutes"].value == 30.0
    # Phase 1 overlaps 4 calls + Phase 2 runs rev-list then diff (theoretical min ~0.50x sum).
    assert max_in_flight >= 3
    assert elapsed < total_call_time * 0.75, (
        f"expected parallel snapshot speedup, got elapsed={elapsed:.3f}s "
        f"vs sum={total_call_time:.3f}s (max_in_flight={max_in_flight})"
    )


def test_list_git_tags_deduplicated_across_snapshot_and_history(tmp_path: Path) -> None:
    tags_out = _make_git_tags_output(5)
    lock = threading.Lock()
    tag_calls = 0

    def fake_run(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal tag_calls
        if cmd[:2] == ["git", "tag"]:
            with lock:
                tag_calls += 1
            return 0, tags_out, ""
        if cmd[:3] == ["git", "remote", "get-url"]:
            return 0, "git@github.com:example/fractalpus.git\n", ""
        if cmd[:3] == ["git", "rev-list", "--count"]:
            return 0, "2\n", ""
        if cmd[:3] == ["git", "diff", "--shortstat"]:
            return 0, " 1 file changed, 5 insertions(+), 1 deletion(-)\n", ""
        return 1, "", "unused"

    snap = collect_live_snapshot(tmp_path, run_cmd=fake_run, allow_network=False)
    history = collect_wave_history(tmp_path, limit=4, run_cmd=fake_run)

    assert snap.wave_label == "v5.4.5"
    assert len(history) == 4
    assert tag_calls == 1, f"expected single git tag call across snapshot+history, got {tag_calls}"

    # Explicit git_tags argument bypasses git tag subprocess entirely.
    history_explicit = collect_wave_history(
        tmp_path,
        limit=2,
        run_cmd=fake_run,
        git_tags=_make_parsed_tags(3),
    )
    assert len(history_explicit) == 2
    assert tag_calls == 1

    # Single-use handoff: a second snapshot fetches fresh tags instead of reusing stale data.
    collect_live_snapshot(tmp_path, run_cmd=fake_run, allow_network=False)
    assert tag_calls == 2

    # Failed _list_git_tags must NOT poison the handoff cache for the next wave history call.
    fail_calls = 0

    def fail_then_succeed(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal fail_calls
        if cmd[:2] == ["git", "tag"]:
            fail_calls += 1
            if fail_calls == 1:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=DEFAULT_SUBPROCESS_TIMEOUT_S)
            return 0, tags_out, ""
        if cmd[:3] == ["git", "remote", "get-url"]:
            return 0, "git@github.com:example/fractalpus.git\n", ""
        if cmd[:3] == ["git", "rev-list", "--count"]:
            return 0, "1\n", ""
        if cmd[:3] == ["git", "diff", "--shortstat"]:
            return 0, " 1 file changed, 2 insertions(+), 0 deletions(-)\n", ""
        return 1, "", "unused"

    other_repo = tmp_path / "other"
    collect_live_snapshot(other_repo, run_cmd=fail_then_succeed, allow_network=False)
    recovered_history = collect_wave_history(other_repo, limit=2, run_cmd=fail_then_succeed)
    assert fail_calls == 2
    assert len(recovered_history) == 2


def test_timeout_degrades_gracefully(tmp_path: Path, monkeypatch: Any) -> None:
    assert 5.0 <= DEFAULT_SUBPROCESS_TIMEOUT_S <= 8.0

    observed_timeouts: list[float] = []

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> Any:
        observed_timeouts.append(float(kwargs["timeout"]))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(delta_auditor.subprocess, "run", fake_subprocess_run)
    rc, out, err = _default_run_cmd(["git", "status"], tmp_path)
    assert rc == 127
    assert out == ""
    assert "timed out" in err.lower() or "timeout" in err.lower()
    assert observed_timeouts == [DEFAULT_SUBPROCESS_TIMEOUT_S]

    tags_out = _make_git_tags_output(3)

    def flaky_run(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
        if cmd[:2] == ["git", "tag"]:
            return 0, tags_out, ""
        if cmd[:3] == ["git", "remote", "get-url"]:
            return 0, "https://github.com/example/fractalpus.git\n", ""
        if cmd[:3] in (["gh", "run", "list"], ["gh", "issue", "list"], ["git", "diff", "--shortstat"]):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=DEFAULT_SUBPROCESS_TIMEOUT_S)
        if cmd[:3] == ["git", "rev-list", "--count"]:
            return 0, "1\n", ""
        return 1, "", "unexpected"

    snap = collect_live_snapshot(tmp_path, run_cmd=flaky_run, allow_network=True)
    assert snap.wave_label == "v5.4.3"
    assert snap.metrics["release_cadence_minutes"].status == "ok"
    assert snap.metrics["pr_ci_p50_seconds"].status == "unavailable"
    assert snap.metrics["pr_ci_p95_seconds"].status == "unavailable"
    assert snap.metrics["open_issue_count"].status == "unavailable"
    assert snap.metrics["net_loc_delta"].status == "unavailable"

    def flaky_history_run(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
        if cmd[:3] == ["git", "diff", "--shortstat"] and "v5.4.2..v5.4.3" in cmd[3]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=DEFAULT_SUBPROCESS_TIMEOUT_S)
        if cmd[:3] == ["git", "diff", "--shortstat"]:
            return 0, " 1 file changed, 4 insertions(+), 1 deletion(-)\n", ""
        if cmd[:3] == ["git", "rev-list", "--count"]:
            return 0, "2\n", ""
        return 1, "", "unexpected"

    history = collect_wave_history(
        tmp_path,
        limit=2,
        run_cmd=flaky_history_run,
        git_tags=_make_parsed_tags(3),
    )
    assert len(history) == 2
    assert history[0]["net_loc_delta"] is None
    assert history[0]["commit_count"] == 2
    assert history[1]["net_loc_delta"] == 3
    assert history[1]["commit_count"] == 2
