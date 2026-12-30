"""Behavioral tests for the Universal Parallel Private Chrome CDP Runner."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from fractalpus.ghost_hands.crucibles.creative_canvas_mission import (
    BackpressureBudget,
    TierBWallDetection,
    compute_dynamic_concurrency,
    detect_tier_b_wall,
    resolve_chrome_binary,
    run_parallel_chrome_cdp_mission,
    verify_downloaded_asset,
)
from fractalpus.ghost_hands.temporal_ring import TemporalRingContainmentError

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_compute_dynamic_concurrency_ram_cpu_and_rate_limit() -> None:
    # High RAM & low CPU: scales with requested with zero invented caps.
    high_budget = compute_dynamic_concurrency(
        25,
        ram_available_mb=32000.0,
        cpu_load_pct=10.0,
        mb_per_tab=180.0,
    )
    assert isinstance(high_budget, BackpressureBudget)
    assert high_budget.effective_concurrency == 25
    assert high_budget.rate_limited is False

    # Low RAM throttles gracefully below requested.
    low_ram_budget = compute_dynamic_concurrency(
        25,
        ram_available_mb=500.0,
        cpu_load_pct=10.0,
        mb_per_tab=180.0,
    )
    assert 1 <= low_ram_budget.effective_concurrency < 25

    # High CPU throttles gracefully below requested.
    high_cpu_budget = compute_dynamic_concurrency(
        25,
        ram_available_mb=32000.0,
        cpu_load_pct=95.0,
        mb_per_tab=180.0,
    )
    assert 1 <= high_cpu_budget.effective_concurrency < 25

    # HTTP 429 / Retry-After rate limit throttles gracefully.
    rate_limited_budget = compute_dynamic_concurrency(
        10,
        ram_available_mb=32000.0,
        cpu_load_pct=10.0,
        retry_after_s=5.0,
        rate_limited=True,
    )
    assert rate_limited_budget.rate_limited is True
    assert rate_limited_budget.retry_after_s == pytest.approx(5.0)
    assert 1 <= rate_limited_budget.effective_concurrency < 10


def test_detect_tier_b_wall_signals_and_public_pages() -> None:
    login_wall = detect_tier_b_wall(
        "https://example.com/login",
        title="Sign in to your account",
        body_text="Enter your email and password to sign in.",
    )
    assert isinstance(login_wall, TierBWallDetection)
    assert login_wall.detected is True
    assert login_wall.reason
    assert len(login_wall.matched_signals) >= 1

    mfa_wall = detect_tier_b_wall(
        "https://example.com/mfa",
        title="Two-Factor Authentication",
        body_text="Enter your 6-digit verification code from your authenticator app.",
    )
    assert mfa_wall.detected is True
    assert len(mfa_wall.matched_signals) >= 1

    captcha_wall = detect_tier_b_wall(
        "https://example.com/challenge",
        title="Verify you are human",
        body_text="Please complete the reCAPTCHA challenge to continue.",
    )
    assert captcha_wall.detected is True
    assert len(captcha_wall.matched_signals) >= 1

    payment_wall = detect_tier_b_wall(
        "https://example.com/checkout",
        title="Complete Payment",
        body_text="Enter your credit card number and billing address.",
    )
    assert payment_wall.detected is True
    assert len(payment_wall.matched_signals) >= 1

    public_page = detect_tier_b_wall(
        "https://en.wikipedia.org/wiki/Octopus",
        title="Octopus - Wikipedia",
        body_text="An octopus is a soft-bodied, eight-limbed mollusc of the order Octopoda.",
    )
    assert public_page.detected is False
    assert public_page.matched_signals == []


def test_ops_captures_containment_enforced(tmp_path: Path) -> None:
    with pytest.raises(TemporalRingContainmentError):
        run_parallel_chrome_cdp_mission(
            repo_root=tmp_path,
            output_dir=tmp_path / "outside",
            run_jev_vision=False,
        )

    traversal_dir = tmp_path / ".ops" / "captures" / ".." / "escape"
    with pytest.raises(TemporalRingContainmentError):
        run_parallel_chrome_cdp_mission(
            repo_root=tmp_path,
            output_dir=traversal_dir,
            run_jev_vision=False,
        )


def test_verify_downloaded_asset_sha256_size_and_containment(tmp_path: Path) -> None:
    captures_dir = tmp_path / ".ops" / "captures"
    captures_dir.mkdir(parents=True, exist_ok=True)

    payload = b"fractalpus-open-license-asset-payload-0123456789"
    valid_file = captures_dir / "sample_asset.bin"
    valid_file.write_bytes(payload)

    meta = verify_downloaded_asset(valid_file, repo_root=tmp_path, min_bytes=10)
    assert meta["size_bytes"] == len(payload)
    assert meta["sha256"] == hashlib.sha256(payload).hexdigest()

    # Empty / undersized file rejected.
    empty_file = captures_dir / "empty_asset.bin"
    empty_file.write_bytes(b"")
    with pytest.raises(ValueError):
        verify_downloaded_asset(empty_file, repo_root=tmp_path, min_bytes=1)

    # File outside .ops/captures/ rejected.
    outside_file = tmp_path / "outside_asset.bin"
    outside_file.write_bytes(payload)
    with pytest.raises(TemporalRingContainmentError):
        verify_downloaded_asset(outside_file, repo_root=tmp_path, min_bytes=1)


def test_resolve_chrome_binary_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"fake-chrome-binary")
    monkeypatch.setenv("CHROME_PATH", str(fake_chrome))

    resolved = resolve_chrome_binary()
    assert resolved is not None
    assert resolved.resolve() == fake_chrome.resolve()


@pytest.mark.skipif(
    resolve_chrome_binary() is None,
    reason="Chrome binary not available in test environment",
)
def test_live_parallel_chrome_cdp_mission_e2e() -> None:
    receipt = run_parallel_chrome_cdp_mission(
        repo_root=REPO_ROOT,
        run_jev_vision=False,
    )

    assert receipt.ok is True, f"Mission failed: {receipt.error}"
    assert receipt.live_verified is True
    assert receipt.profile_isolated is True
    assert receipt.focus_stolen is False
    assert receipt.cleanup_ok is True
    assert receipt.completed_tasks >= 3

    captures_root = (REPO_ROOT / ".ops" / "captures").resolve()
    for path_str in (receipt.before_png, receipt.after_png):
        artifact_path = Path(path_str).resolve()
        assert artifact_path.is_file(), f"Missing mission artifact: {artifact_path}"
        assert artifact_path.is_relative_to(captures_root), (
            f"Artifact {artifact_path} escaped {captures_root}"
        )

    if shutil.which("ffmpeg") is not None or receipt.mp4_clip:
        mp4_path = Path(receipt.mp4_clip).resolve()
        assert mp4_path.is_file(), f"Missing mission MP4 artifact: {mp4_path}"
        assert mp4_path.is_relative_to(captures_root), (
            f"Artifact {mp4_path} escaped {captures_root}"
        )
    else:
        assert receipt.mp4_skipped_reason == "ffmpeg_not_found"

    completed_tabs = [tab for tab in receipt.tabs if tab.get("status") == "completed"]
    assert len(completed_tabs) >= 3
    for tab in completed_tabs:
        shot_path = Path(tab["screenshot_png"]).resolve()
        asset_path = Path(tab["asset_path"]).resolve()
        assert shot_path.is_file()
        assert shot_path.is_relative_to(captures_root)
        assert asset_path.is_file()
        assert asset_path.is_relative_to(captures_root)
        assert tab["asset_bytes"] > 0
        assert len(tab["asset_sha256"]) == 64
