"""Behavioral tests for #4597: Hands-free continuous micro-release train verification,
<1s idempotent no-op fast path, and clean_micro_releases / blood_podcast_cli_us telemetry.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from fractalpus.release_train import (
    REASON_NO_UNRELEASED_COMMITS,
    CIStatus,
    ReleaseTrainPolicy,
    plan_release,
    record_clean_micro_release,
    run_release,
    verify_published_release_assets,
)
from fractalpus.reopen_radar.telemetry import collect_telemetry_snapshot


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _init_tagged_repo(repo: Path, *, tag: str = "v6.5.0", annotated: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@fractalpus.local")
    _git(repo, "config", "user.name", "Fractalpus Test")
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: initial commit")
    if annotated:
        _git(repo, "tag", "-a", tag, "-m", f"Release {tag}")
    else:
        _git(repo, "tag", tag)


def _green_ci(repo: Path, head_sha: str) -> CIStatus:
    return CIStatus(green=True, state="success", head_sha=head_sha, source="test", detail="green")


@pytest.mark.parametrize("annotated", [True, False])
def test_idempotent_noop_fast_path_under_500ms_and_zero_network(
    tmp_path: Path,
    annotated: bool,
) -> None:
    """When HEAD matches the latest release tag, plan_release & run_release return
    decision='no_op' in <500ms without invoking CI network calls or parity sweeps.
    """
    repo = tmp_path / f"repo_annotated_{annotated}"
    _init_tagged_repo(repo, tag="v6.5.0", annotated=annotated)

    ci_called = False

    def _forbid_network_ci(r: Path, head_sha: str) -> CIStatus:
        nonlocal ci_called
        ci_called = True
        raise AssertionError("CI network provider must not be called on idempotent no-op")

    policy = ReleaseTrainPolicy(
        enabled=True,
        min_commits=1,
        require_ci_green=True,
        require_parity=True,
    )

    t0 = time.perf_counter()
    plan = plan_release(
        repo,
        branch="main",
        policy=policy,
        ci_provider=_forbid_network_ci,
        run_parity=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert plan["decision"] == "no_op"
    assert plan["reason"] == REASON_NO_UNRELEASED_COMMITS
    assert plan["unreleased_commits"] == 0
    assert plan["unreleased_commit_count"] == 0
    assert plan["no_op"] is True
    assert plan["ci_status"] is None
    assert plan["parity"] is None
    assert not ci_called
    assert elapsed_ms < 500.0, f"Idempotent no-op took {elapsed_ms:.1f}ms (expected <500ms)"

    # Also verify run_release dry-run stays fast and no-op
    t1 = time.perf_counter()
    res = run_release(
        repo,
        branch="main",
        execute=False,
        policy=policy,
        ci_provider=_forbid_network_ci,
        run_parity=True,
    )
    elapsed_run_ms = (time.perf_counter() - t1) * 1000.0
    assert res["decision"] == "no_op"
    assert res["unreleased_commits"] == 0
    assert not ci_called
    assert elapsed_run_ms < 500.0


def test_verify_published_release_assets_passes_and_writes_notification(tmp_path: Path) -> None:
    """verify_published_release_assets succeeds when wheel + non-empty SHA256SUMS exist
    and writes `.ops/release_train_latest.json`.
    """
    assets = [
        {"name": "fractalpus-6.5.0-py3-none-any.whl", "size": 420_000},
        {"name": "fractalpus-6.5.0.tar.gz", "size": 510_000},
        {"name": "SHA256SUMS", "size": 256},
    ]
    receipt = verify_published_release_assets(
        "v6.5.0",
        repo_root=tmp_path,
        assets=assets,
        write_notification=True,
    )
    assert receipt["ok"] is True
    assert receipt["sha256_manifest_present"] is True
    assert receipt["verified_assets_count"] == 3
    assert receipt["missing_requirements"] == []
    assert receipt["auto_upgrade_ready"] is True

    notif = tmp_path / ".ops" / "release_train_latest.json"
    assert notif.is_file()
    loaded = json.loads(notif.read_text(encoding="utf-8"))
    assert loaded["tag"] == "v6.5.0"
    assert loaded["ok"] is True
    assert loaded["sha256_manifest_present"] is True


def test_verify_published_release_assets_fails_closed_on_missing_or_empty_sha256sums(
    tmp_path: Path,
) -> None:
    """Missing or zero-byte SHA256SUMS must fail closed."""
    missing_sha = verify_published_release_assets(
        "v6.5.0",
        repo_root=tmp_path,
        assets=[{"name": "fractalpus-6.5.0-py3-none-any.whl", "size": 420_000}],
        write_notification=False,
    )
    assert missing_sha["ok"] is False
    assert missing_sha["sha256_manifest_present"] is False
    assert "SHA256SUMS" in missing_sha["missing_requirements"]

    empty_sha = verify_published_release_assets(
        "v6.5.0",
        repo_root=tmp_path,
        assets=[
            {"name": "fractalpus-6.5.0-py3-none-any.whl", "size": 420_000},
            {"name": "SHA256SUMS", "size": 0},
        ],
        write_notification=False,
    )
    assert empty_sha["ok"] is False
    assert empty_sha["sha256_manifest_present"] is False


def test_clean_micro_releases_counter_and_reopen_radar_telemetry(tmp_path: Path) -> None:
    """Executing a verified micro-release increments clean_micro_releases monotonically,
    and reopen_radar.telemetry extracts non-null clean_micro_releases + blood_podcast_cli_us.
    """
    repo = tmp_path / "repo"
    _init_tagged_repo(repo, tag="v6.5.0")

    # Add a feature commit so run_release executes v6.6.0
    (repo / "feature.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-m", "feat: add hands-free verification")

    res = run_release(
        repo,
        branch="main",
        execute=True,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0, require_parity=False),
        ci_provider=_green_ci,
        run_parity=False,
        verify_assets=True,
        published_assets=[
            {"name": "fractalpus-6.6.0-py3-none-any.whl", "size": 420_000},
            {"name": "SHA256SUMS", "size": 128},
        ],
    )
    assert res["executed"] is True
    assert res["asset_verification"]["ok"] is True
    assert res["release_train_state"]["clean_micro_releases"] == 1

    # Idempotent re-recording of same tag does not double-count; new tag increments monotonically
    st_same = record_clean_micro_release(repo, tag="v6.6.0", rolled_back=False, verified=True)
    assert st_same["clean_micro_releases"] == 1
    st_next = record_clean_micro_release(repo, tag="v6.6.1", rolled_back=False, verified=True)
    assert st_next["clean_micro_releases"] == 2

    # Write a native blood_podcast_cli bench receipt
    bench_path = repo / ".ops" / "blood_podcast_cli_bench.json"
    bench_path.write_text(json.dumps({"blood_podcast_cli_us": 412.5}), encoding="utf-8")

    metrics, sources = collect_telemetry_snapshot(repo)
    assert isinstance(metrics.get("clean_micro_releases"), int)
    assert metrics["clean_micro_releases"] == 2
    assert ".ops/release_train_state.json" in sources
    assert metrics.get("blood_podcast_cli_us") == pytest.approx(412.5)


def test_reopen_radar_telemetry_falls_back_to_git_v_tags(tmp_path: Path) -> None:
    """Even without `.ops/release_train_state.json`, reopen_radar counts local v* git tags
    instead of returning None.
    """
    repo = tmp_path / "tag_only_repo"
    _init_tagged_repo(repo, tag="v6.5.0")
    metrics, sources = collect_telemetry_snapshot(repo)
    assert isinstance(metrics.get("clean_micro_releases"), int)
    assert metrics["clean_micro_releases"] >= 1
    assert "git:tags:v*" in sources
