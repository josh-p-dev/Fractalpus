"""Behavioral & contract tests for HG-3 Strangler-Fig extraction (#9273)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.autopilot import merge_batch_planner as mbp
from fractalpus.commands import upgrade_cmd as uc
from fractalpus.strangler_cells import merge_batch_planner_helpers as mbph
from fractalpus.strangler_cells import upgrade_cmd_helpers as uch

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_extracted_helper_modules_are_under_800_loc() -> None:
    for rel in (
        "fractalpus/strangler_cells/upgrade_cmd_helpers.py",
        "fractalpus/strangler_cells/merge_batch_planner_helpers.py",
    ):
        line_count = len((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines())
        assert line_count < 800, f"{rel} has {line_count} lines (must be < 800)"


def test_upgrade_cmd_reexports_match_extracted_helpers() -> None:
    for name in (
        "_DAY0_BUDGET_SECONDS",
        "_TRANSPORT_ERROR_TOKENS",
        "_CHECKSUM_MISMATCH_TOKENS",
        "_SEMVER_RE",
        "_HEX_COMMIT_RE",
        "_resolve_gh_target_tag",
        "_is_checksum_mismatch",
        "_resolve_native_target_tag",
        "_format_native_refresh_line",
        "_should_refresh_gh_binaries",
        "_format_gh_refresh_line",
        "_format_day0_line",
        "_resolve_repo_root",
        "_resolve_home_dir",
        "_resolve_plugins_dir",
        "_resolve_git_commit_sha",
        "_is_valid_commit_sha",
        "_shas_match",
        "_is_local_head_at_or_ahead",
        "_read_lockfile_commit_sha",
        "_legacy_installer_eviction_context",
        "_should_check_monotonic_guard",
    ):
        assert getattr(uc, name) is getattr(uch, name), f"upgrade_cmd.{name} should re-export helper"


def test_merge_batch_planner_reexports_match_extracted_helpers() -> None:
    for name in (
        "DEFAULT_FORBIDDEN_PATH_PATTERNS",
        "SAFETY_CHECK_KEYWORDS",
        "GREEN_CHECK_CONCLUSIONS",
        "FAILED_CHECK_CONCLUSIONS",
        "ELIGIBLE_MERGE_STATES",
        "CONFLICT_MERGE_STATES",
        "COS_IDLE_TAKEOVER_SECONDS",
        "GREEN_PR_STALE_TAKEOVER_SECONDS",
        "PEER_REVIEW_FILE_COUNT_THRESHOLD",
        "_normalize_pr_id",
        "_exact_sha_matches",
        "_sha_matches",
        "load_allow_gpu_in_eval_worktrees",
        "build_eval_subprocess_env",
        "_record_is_local_verify_pass",
        "_classify_peer_review_record",
        "_record_has_inline_peer_review_pass",
        "_discover_local_verify_files",
        "_discover_peer_review_files",
        "_is_card_retired",
        "_parse_iso_epoch",
        "_load_oldest_unmerged_green_pr_age_s",
        "_resolve_candidate_shift_dirs",
        "_is_cos_cid_retired_fast",
    ):
        assert getattr(mbp, name) is getattr(mbph, name), f"merge_batch_planner.{name} should re-export helper"


def test_upgrade_cmd_helpers_behavior(tmp_path: Path) -> None:
    assert uch._is_checksum_mismatch("sha256_mismatch detected") is True
    assert uch._is_checksum_mismatch("network timeout during sha256_mismatch") is False
    assert uch._is_checksum_mismatch("sha256_mismatch", exc=TimeoutError("boom")) is False

    assert uch._is_valid_commit_sha("abcdef1234567") is True
    assert uch._is_valid_commit_sha("not-a-sha") is False
    assert uch._shas_match("abcdef1", "abcdef1234567890") is True
    assert uch._shas_match("abcdef1", "1234567890abcdef") is False

    tag, ver = uch._resolve_native_target_tag(ref="v1.2.3", payload=None, cli=object())
    assert (tag, ver) == ("v1.2.3", "1.2.3")
    assert uch._resolve_native_target_tag(ref="main", payload=None, cli=object()) == ("latest", "")

    assert "native_bin: [refreshed] v1.2.3" in uch._format_native_refresh_line(
        {"native_binaries_refresh": "refreshed", "native_binaries_tag": "v1.2.3"}
    )
    assert "day0" in uch._format_day0_line({"ok": True, "elapsed_seconds": 0.25, "detected_stacks": ["python"]})
    assert "2 repo(s)" in uch._format_day0_line({"all_repos": True, "total_repos_awakened": 2})

    ns = argparse.Namespace(dry_run=False, check=False, from_github=True, auto_upgrade=False, latest=False)
    assert uch._should_refresh_gh_binaries(ns) is True
    ns.dry_run = True
    assert uch._should_refresh_gh_binaries(ns) is False

    lock_dir = tmp_path / ".ops"
    lock_dir.mkdir(parents=True)
    (lock_dir / "fractalpus.lock.json").write_text(json.dumps({"commit_sha": "deadbeef1"}), encoding="utf-8")
    assert uch._read_lockfile_commit_sha(tmp_path) == "deadbeef1"
    assert uch._read_lockfile_commit_sha(tmp_path / "missing") == ""


def test_merge_batch_planner_helpers_behavior(tmp_path: Path) -> None:
    assert mbph._normalize_pr_id(" #42 ") == "42"
    assert mbph._exact_sha_matches("AbCdEf1", "abcdef1") is True
    assert mbph._exact_sha_matches("abcdef1", "abcdef12") is False
    assert mbph._sha_matches("abcdef1", "abcdef123456") is True
    assert mbph._sha_matches("", "abcdef123456") is False

    assert mbph._record_is_local_verify_pass({"local_verified": True}) is True
    assert mbph._record_is_local_verify_pass({"status": "passed"}) is True
    assert mbph._record_is_local_verify_pass({"status": "failed"}) is False

    assert mbph._classify_peer_review_record({"verdict": "approve"}) == "pass"
    assert mbph._classify_peer_review_record({"verdict": "changes_requested"}) == "fail"
    assert mbph._classify_peer_review_record({"status": "pending"}) == "pending"
    assert mbph._classify_peer_review_record({}) is None

    assert mbph._is_card_retired({"status": "retired"}) is True
    assert mbph._is_card_retired({"status": "active"}) is False

    epoch = mbph._parse_iso_epoch("2027-01-01T00:00:00Z")
    assert isinstance(epoch, float) and epoch > 0
    assert mbph._parse_iso_epoch("not-a-timestamp") is None

    env = mbph.build_eval_subprocess_env(tmp_path, base_env={"FOO": "bar"})
    assert env["FOO"] == "bar"
    assert env["CUDA_VISIBLE_DEVICES"] == ""
    assert env["HIP_VISIBLE_DEVICES"] == ""


def test_live_entrypoint_upgrade_cmd_delegates_to_helpers(tmp_path: Path) -> None:
    """Exercise real upgrade_cmd entrypoint functions backed by upgrade_cmd_helpers."""
    assert uc._is_checksum_mismatch("digest_mismatch") is True
    assert uc._is_checksum_mismatch("connection reset") is False
    assert uc._resolve_native_target_tag(ref="v2.3.4", payload=None, cli=object()) == ("v2.3.4", "2.3.4")
    assert "v2.3.4" in uc._format_native_refresh_line(
        {"native_binaries_refresh": "refreshed", "native_binaries_tag": "v2.3.4"}
    )
    assert "0.50s" in uc._format_day0_line({"ok": True, "elapsed_seconds": 0.5, "detected_stacks": ["python"]})

    lock_dir = tmp_path / ".ops"
    lock_dir.mkdir(parents=True)
    (lock_dir / "fractalpus.lock.json").write_text(json.dumps({"commit_sha": "abc1234"}), encoding="utf-8")
    assert uc._read_lockfile_commit_sha(tmp_path) == "abc1234"
    assert uc._is_valid_commit_sha("abc1234") is True
    assert uc._shas_match("abc1234", "abc1234567890") is True


def test_live_entrypoint_merge_batch_planner_delegates_to_helpers(tmp_path: Path) -> None:
    """Exercise real merge_batch_planner entrypoint functions backed by merge_batch_planner_helpers."""
    env = mbp.build_eval_subprocess_env(tmp_path, base_env={"PATH": "x"})
    assert env["CUDA_VISIBLE_DEVICES"] == ""
    assert env["HIP_VISIBLE_DEVICES"] == ""
    assert mbp.load_allow_gpu_in_eval_worktrees(tmp_path) is False

    is_live, reason, details = mbp.evaluate_cos_liveness(
        tmp_path,
        {"conversation_id": "cid-1", "role_key": "@cos", "status": "idle"},
        now_epoch=1000.0,
    )
    assert is_live is False
    assert reason == "cos_state_idle"
    assert details["status"] == "idle"

    ok, receipt = mbp.has_verified_local_and_peer_review_receipt(
        {
            "number": 77,
            "headRefOid": "abcdef1234567890",
            "local_verification_receipt": {
                "head_sha": "abcdef1234567890",
                "local_verified": True,
                "peer_review_passed": True,
            },
        },
        repo_dir=tmp_path,
    )
    assert ok is True
    assert receipt["local_verified"] is True
    assert receipt["peer_review_verified"] is True

