"""Behavioral & adversarial tests for GK-2 (#9125, Epic #9122, Discussion #9117).

Verifies:
1. Canonical ``fractalpus.honesty_ladder`` import, tiers, and receipt classification.
2. Deterministic ``fractalpus.smartscripts.store_gc`` version-bloat pruning with
   active, parent, and pinned version preservation.
3. Fail-closed ``fractalpus.bus_cells.done_honesty_cell`` atomic DONE.json writer
   and board-closeout / PR URL+SHA drift validator.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus import honesty_ladder
from fractalpus.bus_cells.done_honesty_cell import (
    validate_done_board_closeout,
    write_done_json_atomic,
)
from fractalpus.smartscripts.store_gc import (
    prune_old_script_versions,
    prune_version_bloat,
)


def test_honesty_ladder_canonical_tiers_and_ranking() -> None:
    assert honesty_ladder.CANONICAL_VERIFICATION_TIERS == frozenset(
        {"live_verified", "unit_verified", "deduction", "hypothesis"}
    )
    assert honesty_ladder.is_valid_verification_tier("LIVE_VERIFIED")
    assert honesty_ladder.is_valid_verification_tier("unit_verified")
    assert honesty_ladder.is_valid_verification_tier("deduction")
    assert honesty_ladder.is_valid_verification_tier("hypothesis")
    assert not honesty_ladder.is_valid_verification_tier("self_certified")
    assert not honesty_ladder.is_valid_verification_tier(None)

    assert honesty_ladder.tier_meets_minimum("live_verified", "unit_verified")
    assert not honesty_ladder.tier_meets_minimum("unit_verified", "live_verified")
    assert honesty_ladder.tier_meets_minimum("deduction", "hypothesis")
    assert not honesty_ladder.tier_meets_minimum("hypothesis", "deduction")


def test_honesty_ladder_classifies_unit_vs_live_and_downgrades_contradiction() -> None:
    unit_res = honesty_ladder.classify_receipt(
        {"verification_tier": "unit_verified", "exit_code": 0}
    )
    assert unit_res.tier == "unit_verified"
    assert unit_res.is_verified is True
    assert unit_res.is_live is False
    assert unit_res.classified_at_utc.endswith("Z")

    live_res = honesty_ladder.classify_receipt(
        {"verification_tier": "live_verified", "activated_live": True}
    )
    assert live_res.tier == "live_verified"
    assert live_res.is_verified is True
    assert live_res.is_live is True

    # Adversarial: claiming live_verified while activated_live=False must downgrade.
    downgraded = honesty_ladder.classify_receipt(
        {"verification_tier": "live_verified", "activated_live": False, "exit_code": 0}
    )
    assert downgraded.tier == "unit_verified"
    assert downgraded.is_live is False
    assert "activated_live_false_downgraded_from_live_verified" in downgraded.reasons

    # Evidence-only receipt infers deduction; empty receipt defaults to hypothesis.
    deduced = honesty_ladder.classify_receipt({"evidence": ["log line"]})
    assert deduced.tier == "deduction"
    assert deduced.is_verified is False

    hyp = honesty_ladder.classify_receipt({})
    assert hyp.tier == "hypothesis"
    assert hyp.is_verified is False


def test_store_gc_prunes_25_ci_unblock_versions_preserving_active_parent_pinned_latest(
    tmp_path: Path,
) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    skill_dir = store / "ci-unblock"
    skill_dir.mkdir(parents=True)

    for ver in range(1, 26):
        manifest: dict[str, object] = {
            "skill_id": "ci-unblock",
            "version": ver,
            "script_filename": f"v{ver}_script.py",
        }
        if ver == 3:
            manifest["pinned"] = True
        if ver == 10:
            manifest["parent_version"] = 9
        (skill_dir / f"v{ver}.manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        (skill_dir / f"v{ver}_script.py").write_text(
            f"# version {ver}\nprint({ver})\n", encoding="utf-8"
        )

    active_payload = {
        "skill_id": "ci-unblock",
        "active_version": 10,
        "pinned_versions": [5],
        "versions": list(range(1, 26)),
    }
    (skill_dir / "active.json").write_text(json.dumps(active_payload), encoding="utf-8")

    expected_kept = [3, 5, 9, 10, 25]
    expected_removed = [ver for ver in range(1, 26) if ver not in expected_kept]

    # Dry run must not delete anything.
    dry_report = prune_version_bloat(store, keep_latest=1, dry_run=True)
    assert dry_report["kept_versions"]["ci-unblock"] == expected_kept
    assert dry_report["removed_versions"]["ci-unblock"] == expected_removed
    assert (skill_dir / "v1_script.py").is_file()

    # Live run reclaims all superseded versions and updates active.json atomically.
    report = prune_version_bloat(store, keep_latest=1, dry_run=False)
    assert report["kept_versions"]["ci-unblock"] == expected_kept
    assert report["removed_versions"]["ci-unblock"] == expected_removed
    assert report["bytes_reclaimed"] > 0

    for kept in (3, 5, 9, 10, 25):
        assert (skill_dir / f"v{kept}.manifest.json").is_file()
        assert (skill_dir / f"v{kept}_script.py").is_file()
    for removed in (1, 2, 4, 6, 7, 8, 11, 24):
        assert not (skill_dir / f"v{removed}.manifest.json").exists()
        assert not (skill_dir / f"v{removed}_script.py").exists()

    updated_active = json.loads((skill_dir / "active.json").read_text(encoding="utf-8"))
    assert updated_active["versions"] == [3, 5, 9, 10, 25]

    # Single-dir call also preserves pinned_versions_preserved metadata.
    single_report = prune_old_script_versions(skill_dir, keep_latest=1, dry_run=True)
    assert single_report["pinned_versions_preserved"] == [3, 5]
    assert single_report["active_version_preserved"] == 10


def test_done_board_closeout_passes_valid_receipt_and_writes_atomically(
    tmp_path: Path,
) -> None:
    done_path = tmp_path / "DONE.json"
    payload = {
        "ticket_issue": 9125,
        "gh_issue_updated": True,
        "pr_number": 9199,
        "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/9199",
        "head_sha": "abc1234def567890",
        "pr_sha": "abc1234",
        "verification_tier": "unit_verified",
        "activated_live": False,
    }
    res = write_done_json_atomic(done_path, payload)
    assert res["written"] is True
    assert res["board_closeout"]["ok"] is True
    assert res["board_closeout"]["drift_detected"] is False
    assert res["honesty_classification"]["tier"] == "unit_verified"
    assert done_path.is_file()
    on_disk = json.loads(done_path.read_text(encoding="utf-8"))
    assert on_disk["pr_number"] == 9199


def test_done_board_closeout_fails_closed_on_board_and_sha_drift(
    tmp_path: Path,
) -> None:
    # 1. Missing gh_issue_updated when sibling pcp_card.json has ticket_issue.
    (tmp_path / "pcp_card.json").write_text(
        json.dumps({"ticket_issue": 9125}), encoding="utf-8"
    )
    done_path = tmp_path / "DONE.json"
    missing_board = {
        "pr_number": 9200,
        "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/9200",
        "head_sha": "deadbeef1234",
    }
    with pytest.raises(ValueError, match="done_board_drift:missing_gh_issue_updated"):
        write_done_json_atomic(done_path, missing_board)
    assert not done_path.exists()

    # 2. PR URL / PR number mismatch + SHA mismatch + missing SHA.
    drift_res = validate_done_board_closeout(
        {
            "ticket_issue": 9125,
            "gh_issue_updated": True,
            "pr_number": 9201,
            "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/9999",
            "head_sha": "1111111aaaa",
            "pr_sha": "2222222bbbb",
        }
    )
    assert drift_res["ok"] is False
    assert drift_res["drift_detected"] is True
    assert any("pr_url_number_mismatch" in e for e in drift_res["errors"])
    assert any("pr_sha_mismatch" in e for e in drift_res["errors"])

    missing_sha = validate_done_board_closeout(
        {
            "ticket_issue": 9125,
            "gh_issue_updated": True,
            "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/9202",
        }
    )
    assert missing_sha["ok"] is False
    assert "done_board_drift:missing_pr_sha" in missing_sha["errors"]
