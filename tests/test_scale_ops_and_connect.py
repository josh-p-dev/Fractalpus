"""Behavioral tests for ``fractalpus.scale_ops``, ``connect_bridge``, and ``connect`` CLI."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.connect_bridge import (
    SUPPORTED_HARNESSES,
    bridge_dispatch,
    detect_harnesses,
    get_adapter,
    get_bridge_status,
)
from fractalpus.scale_ops import (
    MECHANICAL_LOCKFILES,
    ProviderBackoffManager,
    find_git_lock_files,
    heal_git_locks,
    is_mechanical_lockfile,
    parse_retry_after,
    resolve_conflict_text,
    resolve_git_dirs,
    resolve_mechanical_conflicts,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    _run_git(repo, "config", "user.name", "Test User")
    _run_git(repo, "config", "user.email", "test@example.com")


def _make_stale(path: Path, age_seconds: float, *, now: float) -> None:
    target_mtime = now - age_seconds
    os.utime(path, (target_mtime, target_mtime))


class _FakeRateLimitError(RuntimeError):
    def __init__(
        self,
        message: str = "HTTP 429 rate limit exceeded",
        *,
        status_code: int = 429,
        retry_after: str | float | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.headers = headers or {}


# ---------------------------------------------------------------------------
# 1. git_lock_healer.py
# ---------------------------------------------------------------------------


class TestGitLockHealer:
    def test_removes_stale_index_lock_in_real_repo(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        lock = repo / ".git" / "index.lock"
        lock.write_text("", encoding="utf-8")

        now = time.time()
        _make_stale(lock, 300.0, now=now)

        report = heal_git_locks(
            repo,
            stale_after_seconds=120.0,
            live_git_pids_fn=list,
            now_fn=lambda: now,
        )

        assert not lock.exists()
        assert report.removed_count == 1
        assert report.skipped_count == 0
        assert report.error_count == 0
        assert report.probe_error is None
        assert len(report.receipts) == 1
        assert report.receipts[0].action == "removed"
        assert report.receipts[0].age_seconds >= 299.0

    def test_dry_run_preserves_stale_lock(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        lock = repo / ".git" / "index.lock"
        lock.write_text("", encoding="utf-8")

        now = time.time()
        _make_stale(lock, 300.0, now=now)

        report = heal_git_locks(
            repo,
            stale_after_seconds=120.0,
            dry_run=True,
            live_git_pids_fn=list,
            now_fn=lambda: now,
        )

        assert lock.exists()
        assert report.removed_count == 0
        assert report.skipped_count == 1
        assert report.receipts[0].action == "would_remove"

    def test_removes_stale_lock_in_linked_worktree(self, tmp_path: Path) -> None:
        repo = tmp_path / "main-repo"
        _init_git_repo(repo)
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        _run_git(repo, "add", "README.md")
        _run_git(repo, "commit", "-m", "init")

        wt = tmp_path / "linked-wt"
        _run_git(repo, "worktree", "add", "-b", "wt-branch", str(wt))

        git_dirs = resolve_git_dirs(wt)
        assert len(git_dirs) >= 2

        wt_git_dir = git_dirs[0]
        wt_lock = wt_git_dir / "index.lock"
        wt_lock.write_text("", encoding="utf-8")

        now = time.time()
        _make_stale(wt_lock, 600.0, now=now)

        found = find_git_lock_files(wt)
        assert wt_lock.resolve() in found

        report = heal_git_locks(
            wt,
            stale_after_seconds=120.0,
            live_git_pids_fn=list,
            now_fn=lambda: now,
        )

        assert not wt_lock.exists()
        assert report.removed_count == 1
        assert report.receipts[0].action == "removed"

    def test_skips_fresh_lock_fail_closed(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        lock = repo / ".git" / "index.lock"
        lock.write_text("", encoding="utf-8")

        now = time.time()
        _make_stale(lock, 15.0, now=now)

        report = heal_git_locks(
            repo,
            stale_after_seconds=120.0,
            live_git_pids_fn=list,
            now_fn=lambda: now,
        )

        assert lock.exists()
        assert report.removed_count == 0
        assert report.skipped_count == 1
        assert report.receipts[0].action == "skipped_fresh"

    def test_skips_when_live_git_process_detected(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        lock = repo / ".git" / "index.lock"
        lock.write_text("", encoding="utf-8")

        now = time.time()
        _make_stale(lock, 300.0, now=now)

        report = heal_git_locks(
            repo,
            stale_after_seconds=120.0,
            live_git_pids_fn=lambda: [12345],
            now_fn=lambda: now,
        )

        assert lock.exists()
        assert report.removed_count == 0
        assert report.skipped_count == 1
        assert report.receipts[0].action == "skipped_live_git"
        assert report.receipts[0].live_git_pids == (12345,)

    def test_skips_when_process_probe_raises(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        lock = repo / ".git" / "index.lock"
        lock.write_text("", encoding="utf-8")

        now = time.time()
        _make_stale(lock, 300.0, now=now)

        def _boom() -> list[int]:
            raise RuntimeError("tasklist unavailable")

        report = heal_git_locks(
            repo,
            stale_after_seconds=120.0,
            live_git_pids_fn=_boom,
            now_fn=lambda: now,
        )

        assert lock.exists()
        assert report.removed_count == 0
        assert report.skipped_count == 1
        assert report.probe_error == "tasklist unavailable"
        assert report.receipts[0].action == "skipped_probe_error"


# ---------------------------------------------------------------------------
# 2. lockfile_autorebase.py
# ---------------------------------------------------------------------------


class TestLockfileAutorebase:
    @pytest.mark.parametrize(
        "filename",
        sorted(MECHANICAL_LOCKFILES),
    )
    def test_resolves_mechanical_lockfile_conflicts(
        self, tmp_path: Path, filename: str
    ) -> None:
        assert is_mechanical_lockfile(filename)
        repo = tmp_path / "repo"
        repo.mkdir()
        target = repo / filename
        target.write_text(
            "header\n"
            "<<<<<<< HEAD\n"
            "version = 1\n"
            "=======\n"
            "version = 2\n"
            ">>>>>>> origin/main\n"
            "footer\n",
            encoding="utf-8",
        )

        receipt = resolve_mechanical_conflicts(repo, paths=[filename], strategy="theirs")
        assert receipt.resolved_count == 1
        assert receipt.skipped_count == 0
        assert receipt.resolutions[0].action == "resolved"
        assert receipt.resolutions[0].kind == "lockfile"
        assert target.read_text(encoding="utf-8") == "header\nversion = 2\nfooter\n"

    def test_resolves_ours_strategy_with_diff3_base(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        lockfile = repo / "Cargo.lock"
        lockfile.write_text(
            "<<<<<<< HEAD\n"
            'version = "1.1"\n'
            "||||||| base\n"
            'version = "1.0"\n'
            "=======\n"
            'version = "1.2"\n'
            ">>>>>>> feature\n",
            encoding="utf-8",
        )

        receipt = resolve_mechanical_conflicts(repo, paths=["Cargo.lock"], strategy="ours")
        assert receipt.resolved_count == 1
        assert lockfile.read_text(encoding="utf-8") == 'version = "1.1"\n'

    def test_resolves_autogen_and_managed_marker_regions(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        doc = repo / "AGENTS.md"
        doc.write_text(
            "# Title\n"
            "<!-- FRACTALPUS:AUTOGEN:SLASH_COMMANDS:START -->\n"
            "<<<<<<< HEAD\n"
            "`/old`\n"
            "=======\n"
            "`/new`\n"
            ">>>>>>> main\n"
            "<!-- FRACTALPUS:AUTOGEN:SLASH_COMMANDS:END -->\n"
            "<!-- FRACTALPUS:MANAGED:START -->\n"
            "<<<<<<< HEAD\n"
            "managed-v1\n"
            "=======\n"
            "managed-v2\n"
            ">>>>>>> main\n"
            "<!-- FRACTALPUS:MANAGED:END -->\n",
            encoding="utf-8",
        )

        receipt = resolve_mechanical_conflicts(repo, paths=["AGENTS.md"], strategy="theirs")
        assert receipt.resolved_count == 1
        assert receipt.resolutions[0].conflicts_found == 2
        assert receipt.resolutions[0].conflicts_resolved == 2
        assert receipt.resolutions[0].kind == "managed_region"
        resolved = doc.read_text(encoding="utf-8")
        assert "`/new`" in resolved
        assert "managed-v2" in resolved
        assert "<<<<<<<" not in resolved

    def test_refuses_source_code_conflict_fail_closed(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        src = repo / "app.py"
        original = (
            "def add(a, b):\n"
            "<<<<<<< HEAD\n"
            "    return a + b\n"
            "=======\n"
            "    return a + b + 1\n"
            ">>>>>>> other\n"
        )
        src.write_text(original, encoding="utf-8")

        receipt = resolve_mechanical_conflicts(repo, paths=["app.py"], strategy="theirs")
        assert receipt.resolved_count == 0
        assert receipt.skipped_count == 1
        assert receipt.resolutions[0].action == "skipped"
        assert receipt.resolutions[0].reason == "non_mechanical_conflict"
        assert src.read_text(encoding="utf-8") == original

    def test_refuses_conflict_outside_managed_marker_block(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        doc = repo / "README.md"
        original = (
            "<!-- FRACTALPUS:MANAGED:START -->\n"
            "<<<<<<< HEAD\n"
            "gen-old\n"
            "=======\n"
            "gen-new\n"
            ">>>>>>> main\n"
            "<!-- FRACTALPUS:MANAGED:END -->\n"
            "Human section\n"
            "<<<<<<< HEAD\n"
            "human-a\n"
            "=======\n"
            "human-b\n"
            ">>>>>>> main\n"
        )
        doc.write_text(original, encoding="utf-8")

        receipt = resolve_mechanical_conflicts(repo, paths=["README.md"], strategy="theirs")
        assert receipt.resolved_count == 0
        assert receipt.skipped_count == 1
        assert receipt.resolutions[0].action == "skipped"
        assert receipt.resolutions[0].reason == "non_mechanical_conflict"
        assert doc.read_text(encoding="utf-8") == original

    def test_refuses_mismatched_managed_markers(self) -> None:
        text = (
            "<!-- FRACTALPUS:MANAGED:START -->\n"
            "<<<<<<< HEAD\n"
            "a\n"
            "=======\n"
            "b\n"
            ">>>>>>> main\n"
            "<!-- FRACTALPUS:AUTOGEN:OTHER:END -->\n"
        )
        out, _found, resolved, reason = resolve_conflict_text(text, strategy="theirs")
        assert out == text
        assert resolved == 0
        assert reason == "non_mechanical_conflict"


# ---------------------------------------------------------------------------
# 3. provider_backoff.py
# ---------------------------------------------------------------------------


class TestProviderBackoff:
    def test_parse_retry_after_delta_seconds_and_http_date(self) -> None:
        assert parse_retry_after("30") == 30.0
        assert parse_retry_after("1.5") == 1.5
        assert parse_retry_after("-5") == 0.0
        assert parse_retry_after(None) is None
        assert parse_retry_after("not-a-date") is None

        now = 1_700_000_000.0
        future_dt = datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(seconds=42)
        http_date = format_datetime(future_dt, usegmt=True)
        parsed = parse_retry_after(http_date, now_wall=now)
        assert parsed is not None
        assert abs(parsed - 42.0) < 1.0

    def test_jittered_exponential_progression_is_deterministic(self) -> None:
        now = 100.0
        sleeps: list[float] = []
        rng = random.Random(7)
        expected_rng = random.Random(7)

        mgr = ProviderBackoffManager(
            base_delay_seconds=1.0,
            max_delay_seconds=10.0,
            jitter_ratio=0.2,
            clock=lambda: now,
            rng=rng,
            sleep_fn=sleeps.append,
        )

        d1 = mgr.record_rate_limit("github")
        e1 = 1.0 + expected_rng.uniform(-0.2, 0.2)
        assert d1 == pytest.approx(e1)

        d2 = mgr.record_rate_limit("github")
        e2 = 2.0 + expected_rng.uniform(-0.4, 0.4)
        assert d2 == pytest.approx(e2)

        d3 = mgr.record_rate_limit("github")
        e3 = 4.0 + expected_rng.uniform(-0.8, 0.8)
        assert d3 == pytest.approx(e3)

        assert d1 < d2 < d3

    def test_strict_per_provider_isolation(self) -> None:
        now = 50.0
        mgr = ProviderBackoffManager(
            base_delay_seconds=2.0,
            max_delay_seconds=60.0,
            jitter_ratio=0.0,
            clock=lambda: now,
        )

        delay_gh = mgr.record_rate_limit("github", retry_after="30")
        assert delay_gh == 30.0
        assert mgr.next_delay_seconds("github") == 30.0

        for other in ("openrouter", "jev", "antigravity_cs"):
            assert mgr.next_delay_seconds(other) == 0.0

    def test_record_success_resets_provider_state(self) -> None:
        now = 10.0
        mgr = ProviderBackoffManager(
            base_delay_seconds=1.0,
            max_delay_seconds=60.0,
            jitter_ratio=0.0,
            clock=lambda: now,
        )

        assert mgr.record_rate_limit("openrouter") == 1.0
        assert mgr.record_rate_limit("openrouter") == 2.0
        assert mgr.next_delay_seconds("openrouter") == 2.0

        mgr.record_success("openrouter")
        assert mgr.next_delay_seconds("openrouter") == 0.0
        assert mgr.record_rate_limit("openrouter") == 1.0

    def test_execute_with_backoff_retries_then_succeeds(self) -> None:
        now = 0.0
        sleeps: list[float] = []

        def _sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        mgr = ProviderBackoffManager(
            base_delay_seconds=1.0,
            max_delay_seconds=30.0,
            jitter_ratio=0.0,
            clock=lambda: now,
            sleep_fn=_sleep,
        )

        calls = 0

        def _flaky() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _FakeRateLimitError(headers={"Retry-After": "1.5"})
            if calls == 2:
                raise _FakeRateLimitError()
            return "ok"

        result, receipt = mgr.execute_with_backoff("github", _flaky, max_attempts=5)
        assert result == "ok"
        assert calls == 3
        assert receipt.succeeded is True
        assert receipt.attempts == 3
        assert receipt.retry_after_used is True
        assert receipt.sleeps == (1.5, 2.0)
        assert receipt.total_sleep_seconds == pytest.approx(3.5)
        assert sleeps == [1.5, 2.0]
        assert mgr.next_delay_seconds("github") == 0.0

    def test_execute_with_backoff_does_not_retry_non_rate_limit_error(self) -> None:
        sleeps: list[float] = []
        mgr = ProviderBackoffManager(sleep_fn=sleeps.append)

        def _fatal() -> None:
            raise ValueError("bad request")

        with pytest.raises(ValueError, match="bad request"):
            mgr.execute_with_backoff("jev", _fatal, max_attempts=3)

        assert sleeps == []


# ---------------------------------------------------------------------------
# 4. connect_bridge.py & connect_cmd.py
# ---------------------------------------------------------------------------


class TestConnectBridgeAndCli:
    def test_detect_harnesses_with_injected_which_and_env(self) -> None:
        fake_bins = {
            "codex": "/usr/local/bin/codex",
            "gemini": "/usr/local/bin/gemini",
        }
        fake_env = {
            "OPENAI_API_KEY": "present",
            "GEMINI_API_KEY": "present",
        }

        detections = detect_harnesses(
            which_fn=lambda name: fake_bins.get(name),
            env=fake_env,
        )
        by_name = {d.harness: d for d in detections}
        assert set(SUPPORTED_HARNESSES).issubset(by_name)
        assert by_name["codex"].available is True
        assert by_name["codex"].executable_path == "/usr/local/bin/codex"
        assert by_name["codex"].env_hints["OPENAI_API_KEY"] is True
        assert by_name["gemini-cli"].available is True
        assert by_name["antigravity"].available is False
        assert by_name["claude-code"].available is False

    def test_get_bridge_status_without_and_with_receipt(self, tmp_path: Path) -> None:
        status_empty = get_bridge_status(
            output_dir=tmp_path,
            which_fn=lambda _: None,
            env={},
        )
        assert status_empty["receipt_exists"] is False
        assert status_empty["receipt"] is None
        assert status_empty["available_count"] == 0

        receipt_payload = {"schema_version": "1.0", "status": "completed", "harness": "codex"}
        (tmp_path / "DONE.json").write_text(json.dumps(receipt_payload), encoding="utf-8")

        status_with = get_bridge_status(
            output_dir=tmp_path,
            which_fn=lambda name: f"/bin/{name}" if name == "codex" else None,
            env={},
        )
        assert status_with["receipt_exists"] is True
        assert status_with["receipt"] == receipt_payload
        assert status_with["available_harnesses"] == ["codex"]

    @pytest.mark.parametrize("harness", SUPPORTED_HARNESSES)
    def test_bridge_dispatch_uniform_receipt_for_all_harnesses(
        self, tmp_path: Path, harness: str
    ) -> None:
        out_dir = tmp_path / harness
        recorded_cmds: list[list[str]] = []

        def _fake_runner(
            cmd: list[str],
            *,
            capture_output: bool,
            text: bool,
            check: bool,
        ) -> Any:
            assert capture_output is True
            assert text is True
            assert check is False
            recorded_cmds.append(cmd)
            return SimpleNamespace(returncode=0, stdout=f"{harness}-ok\n", stderr="")

        receipt = bridge_dispatch(
            harness,
            "run health check",
            output_dir=out_dir,
            slot="s1",
            epic=4340,
            issue=4342,
            runner_fn=_fake_runner,
            which_fn=lambda name: f"/fake/{name}",
            env={},
        )

        assert len(recorded_cmds) == 1
        assert receipt["harness"] == harness
        assert receipt["status"] == "completed"
        assert receipt["exit_code"] == 0
        assert receipt["stdout"] == f"{harness}-ok\n"
        assert receipt["dry_run"] is False
        done_path = out_dir / "DONE.json"
        assert done_path.is_file()
        persisted = json.loads(done_path.read_text(encoding="utf-8"))
        assert persisted["harness"] == harness
        assert persisted["status"] == "completed"

    def test_bridge_dispatch_dry_run_skips_runner(self, tmp_path: Path) -> None:
        def _must_not_run(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("runner_fn must not be called in dry_run mode")

        receipt = bridge_dispatch(
            "codex",
            "preview only",
            output_dir=tmp_path / "dry",
            dry_run=True,
            runner_fn=_must_not_run,
            which_fn=lambda name: f"/fake/{name}",
            env={},
        )
        assert receipt["status"] == "dry_run"
        assert receipt["exit_code"] == 0
        assert receipt["dry_run"] is True
        assert (tmp_path / "dry" / "DONE.json").is_file()

    def test_get_adapter_rejects_unknown_harness(self) -> None:
        with pytest.raises(ValueError, match="Unknown harness"):
            get_adapter("does-not-exist")

    def test_cli_connect_subcommands(self, tmp_path: Path) -> None:
        base = [sys.executable, "-m", "fractalpus", "connect"]

        help_proc = subprocess.run(
            [*base, "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert help_proc.returncode == 0
        assert "detect" in help_proc.stdout
        assert "status" in help_proc.stdout
        assert "bridge" in help_proc.stdout

        detect_proc = subprocess.run(
            [*base, "detect", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert detect_proc.returncode == 0, detect_proc.stderr
        detect_data = json.loads(detect_proc.stdout)
        assert detect_data["supported_harnesses"] == list(SUPPORTED_HARNESSES)

        status_proc = subprocess.run(
            [*base, "status", "--output-dir", str(tmp_path), "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert status_proc.returncode == 0, status_proc.stderr
        status_data = json.loads(status_proc.stdout)
        assert status_data["receipt_exists"] is False

        bridge_dir = tmp_path / "cli-bridge"
        bridge_proc = subprocess.run(
            [
                *base,
                "bridge",
                "--harness",
                "codex",
                "--prompt",
                "hello from cli",
                "--output-dir",
                str(bridge_dir),
                "--dry-run",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert bridge_proc.returncode == 0, bridge_proc.stderr
        bridge_data = json.loads(bridge_proc.stdout)
        assert bridge_data["harness"] == "codex"
        assert bridge_data["status"] == "dry_run"
        assert (bridge_dir / "DONE.json").is_file()

    def test_bridge_dispatch_uses_backoff_manager(self, tmp_path: Path) -> None:
        now = 0.0
        sleeps: list[float] = []

        def _sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        mgr = ProviderBackoffManager(
            base_delay_seconds=1.0,
            jitter_ratio=0.0,
            clock=lambda: now,
            sleep_fn=_sleep,
        )
        attempts = 0

        def _flaky_runner(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise _FakeRateLimitError(headers={"Retry-After": "0.25"})
            return SimpleNamespace(returncode=0, stdout="recovered\n", stderr="")

        receipt = bridge_dispatch(
            "codex",
            "retry me",
            output_dir=tmp_path / "backoff",
            runner_fn=_flaky_runner,
            which_fn=lambda name: f"/fake/{name}",
            env={},
            backoff_manager=mgr,
        )
        assert attempts == 2
        assert sleeps == [0.25]
        assert receipt["status"] == "completed"
        assert receipt["stdout"] == "recovered\n"

    def test_cli_connect_heal_dry_run_json(self, tmp_path: Path) -> None:
        repo = tmp_path / "heal-repo"
        _init_git_repo(repo)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus",
                "connect",
                "heal",
                "--repo",
                str(repo),
                "--autorebase",
                "--dry-run",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["dry_run"] is True
        assert data["lock_heal"]["error_count"] == 0
        assert "autorebase" in data
