"""Edge-case & fail-closed behavioral tests for autopilot crucibles (#6500)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.autopilot.hub_scale_crucible import (
    _compute_sentinel_digest,
    _percentile,
    _verify_cross_repo_isolation,
    run_hub_scale_crucible,
)
from fractalpus.autopilot.multi_repo_flywheel_crucible import (
    _canonical_sha256,
    _discover_and_inherit_pack_in_repo_b,
    measure_current_rss_mb,
    run_multi_repo_flywheel_crucible,
)


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), float("-inf"), 0.0, -1.5, True, False],
)
def test_hub_scale_crucible_rejects_invalid_budgets_and_timeouts(bad_value: float) -> None:
    with pytest.raises((ValueError, TypeError)):
        run_hub_scale_crucible(max_rss_delta_mb=bad_value)
    with pytest.raises((ValueError, TypeError)):
        run_hub_scale_crucible(max_p95_ms=bad_value)
    with pytest.raises((ValueError, TypeError)):
        run_hub_scale_crucible(git_timeout=bad_value)


@pytest.mark.parametrize("bad_count", [0, -3, True, False])
def test_hub_scale_crucible_rejects_invalid_repo_count_and_ticks(bad_count: int) -> None:
    with pytest.raises(ValueError):
        run_hub_scale_crucible(repo_count=bad_count)
    with pytest.raises(ValueError):
        run_hub_scale_crucible(ticks=bad_count)


@pytest.mark.parametrize(
    "bad_pct",
    [float("nan"), float("inf"), -0.1, 100.1],
)
def test_percentile_rejects_invalid_pct(bad_pct: float) -> None:
    with pytest.raises(ValueError):
        _percentile([1.0, 2.0, 3.0], bad_pct)


@pytest.mark.parametrize("bad_sample", [float("nan"), float("inf"), float("-inf")])
def test_percentile_rejects_non_finite_samples(bad_sample: float) -> None:
    with pytest.raises(ValueError):
        _percentile([1.0, bad_sample, 3.0], 50.0)


def test_verify_cross_repo_isolation_fails_closed_on_empty_inputs() -> None:
    ok, leaks, per_repo = _verify_cross_repo_isolation([], expected_ticks=1)
    assert ok is False
    assert leaks == []
    assert per_repo == {}

    ok2, leaks2, per_repo2 = _verify_cross_repo_isolation(
        [{"repo_id": "repo_001", "repo_dir": ".", "token": "t", "sha256": "s"}],
        expected_ticks=0,
    )
    assert ok2 is False
    assert leaks2 == []
    assert per_repo2 == {}


def test_verify_cross_repo_isolation_fails_on_missing_tick_and_digest_mismatch(
    tmp_path: Path,
) -> None:
    repo_id = "repo_001"
    repo_dir = tmp_path / repo_id
    repo_dir.mkdir(parents=True)
    token = "SENTINEL-repo_001-abc"
    digest = _compute_sentinel_digest(repo_id, token)
    (repo_dir / "README.md").write_text("# r\n", encoding="utf-8")
    (repo_dir / "SENTINEL.json").write_text(
        json.dumps({"repo_id": repo_id, "token": token, "sha256": "wrong-sha"}),
        encoding="utf-8",
    )
    spec = {
        "repo_id": repo_id,
        "repo_dir": repo_dir,
        "token": token,
        "sha256": digest,
    }
    ok, leaks, per_repo = _verify_cross_repo_isolation([spec], expected_ticks=2)
    assert ok is False
    assert leaks == []
    errors = per_repo[repo_id]["errors"]
    assert "sentinel_digest_mismatch" in errors
    assert "missing_tick_receipt:1" in errors
    assert "missing_tick_receipt:2" in errors


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), float("-inf"), 0.0, -5.0, True, False],
)
def test_flywheel_crucible_rejects_invalid_budgets_and_timeouts(bad_value: float) -> None:
    with pytest.raises((ValueError, TypeError)):
        run_multi_repo_flywheel_crucible(max_rss_mb=bad_value)
    with pytest.raises((ValueError, TypeError)):
        run_multi_repo_flywheel_crucible(hook_timeout_seconds=bad_value)


def test_discover_and_inherit_fails_closed_on_missing_and_corrupt_manifests(
    tmp_path: Path,
) -> None:
    depot = tmp_path / "depot"
    repo_b = tmp_path / "repo_b"
    repo_b.mkdir(parents=True)

    # Empty identity
    res_empty = _discover_and_inherit_pack_in_repo_b(
        repo_b=repo_b,
        depot_dir=depot,
        expected_pack_id="",
        expected_pack_sha256="",
        session_stdout="",
    )
    assert res_empty["inherited"] is False
    assert res_empty["sha256_verified"] is False
    assert res_empty["reason"] == "missing_expected_pack_identity"

    # Corrupt JSON manifest
    pack_dir = depot / "packs" / "pack-bad-json"
    pack_dir.mkdir(parents=True)
    (pack_dir / "pack_manifest.json").write_text("{not-json", encoding="utf-8")
    res_corrupt = _discover_and_inherit_pack_in_repo_b(
        repo_b=repo_b,
        depot_dir=depot,
        expected_pack_id="pack-bad-json",
        expected_pack_sha256="abc123",
        session_stdout="pack-bad-json",
    )
    assert res_corrupt["inherited"] is False
    assert res_corrupt["sha256_verified"] is False
    assert res_corrupt["reason"].startswith("pack_manifest_read_error:")

    # Non-object JSON manifest
    pack_dir_list = depot / "packs" / "pack-list"
    pack_dir_list.mkdir(parents=True)
    (pack_dir_list / "pack_manifest.json").write_text("[]", encoding="utf-8")
    res_list = _discover_and_inherit_pack_in_repo_b(
        repo_b=repo_b,
        depot_dir=depot,
        expected_pack_id="pack-list",
        expected_pack_sha256="abc123",
        session_stdout="",
    )
    assert res_list["inherited"] is False
    assert res_list["reason"] == "pack_manifest_not_object"

    # Tampered manifest fails SHA-256 verification
    pack_dir_tamper = depot / "packs" / "pack-tamper"
    pack_dir_tamper.mkdir(parents=True)
    body = {"pack_id": "pack-tamper", "bucket": "A_SAFE", "admitted": True}
    good_sha = _canonical_sha256(body)
    tampered = dict(body, bucket="MUTATED", sha256=good_sha)
    (pack_dir_tamper / "pack_manifest.json").write_text(
        json.dumps(tampered), encoding="utf-8"
    )
    res_tamper = _discover_and_inherit_pack_in_repo_b(
        repo_b=repo_b,
        depot_dir=depot,
        expected_pack_id="pack-tamper",
        expected_pack_sha256=good_sha,
        session_stdout="pack-tamper",
    )
    assert res_tamper["inherited"] is False
    assert res_tamper["sha256_verified"] is False


def test_measure_current_rss_mb_never_returns_non_finite() -> None:
    rss = measure_current_rss_mb()
    assert math.isfinite(rss)
    assert rss >= 0.0
