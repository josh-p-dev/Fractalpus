"""Unit tests for the zero-trust PR Origin Gate."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from fractalpus.security.pr_origin_gate import (
    BLOCKED_ACTIONS,
    REASON_ALLOWED_FOUNDER_APPROVAL,
    REASON_ALLOWED_SOLE_FOUNDER,
    REASON_BLOCKED_SHA_MISMATCH,
    REASON_BLOCKED_UNTRUSTED,
    SOLE_FOUNDER_ASSOCIATION,
    SOLE_FOUNDER_LOGIN,
    PROriginGateError,
    evaluate_pr_origin_gate,
    load_founder_pr_approval_receipt,
    require_founder_pr_approval,
    write_founder_pr_approval_receipt,
)

_SHA_A = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
_SHA_B = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345679"  # differs by 1 char


def _snake_founder_pr(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "pr_number": 42,
        "head_sha": _SHA_A,
        "author_login": SOLE_FOUNDER_LOGIN,
        "author_association": SOLE_FOUNDER_ASSOCIATION,
        "is_cross_repository": False,
        "head_repo_full_name": "josh-p-dev/Fractalpus",
        "base_repo_full_name": "josh-p-dev/Fractalpus",
    }
    base.update(overrides)
    return base


def _gh_camel_founder_pr(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "number": 42,
        "headRefOid": _SHA_A,
        "author": {"login": SOLE_FOUNDER_LOGIN},
        "authorAssociation": SOLE_FOUNDER_ASSOCIATION,
        "isCrossRepository": False,
        "headRepository": {"name": "Fractalpus", "nameWithOwner": "josh-p-dev/Fractalpus"},
        "headRepositoryOwner": {"login": "josh-p-dev"},
        "baseRepository": {"name": "Fractalpus", "nameWithOwner": "josh-p-dev/Fractalpus"},
        "baseRepositoryOwner": {"login": "josh-p-dev"},
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    ("login", "association", "is_cross_repo", "head_repo"),
    [
        ("external-user", "NONE", False, "josh-p-dev/Fractalpus"),
        ("collab-dev", "COLLABORATOR", False, "josh-p-dev/Fractalpus"),
        ("org-member", "MEMBER", False, "josh-p-dev/Fractalpus"),
        ("helpful-contrib", "CONTRIBUTOR", False, "josh-p-dev/Fractalpus"),
        (SOLE_FOUNDER_LOGIN, SOLE_FOUNDER_ASSOCIATION, True, "external/Fractalpus"),
        (SOLE_FOUNDER_LOGIN, SOLE_FOUNDER_ASSOCIATION, False, "external/Fractalpus"),
        (SOLE_FOUNDER_LOGIN, "owner", False, "josh-p-dev/Fractalpus"),
    ],
)
def test_external_and_fork_prs_fail_closed(
    login: str,
    association: str,
    is_cross_repo: bool,
    head_repo: str,
) -> None:
    pr = _snake_founder_pr(
        author_login=login,
        author_association=association,
        is_cross_repository=is_cross_repo,
        head_repo_full_name=head_repo,
    )
    decision = evaluate_pr_origin_gate(pr)
    assert decision.allowed is False
    assert decision.reason == REASON_BLOCKED_UNTRUSTED
    assert decision.blocked_actions == BLOCKED_ACTIONS
    for action in ("auto_merge", "fork_code_checkout", "auto_triage", "agent_dispatch"):
        assert action in decision.blocked_actions
    assert decision.approval_verified is False
    assert decision.approval_invalidated_by_sha_change is False
    assert decision.to_dict()["allowed"] is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"author_login": ""},
        {"author_association": ""},
        {"is_cross_repository": None},
        {"head_sha": ""},
        {"head_sha": "not-a-sha"},
        {"head_sha": "abc12"},
    ],
)
def test_missing_or_malformed_metadata_fails_closed(overrides: dict[str, Any]) -> None:
    pr = _snake_founder_pr(**overrides)
    decision = evaluate_pr_origin_gate(pr)
    assert decision.allowed is False
    assert decision.reason == REASON_BLOCKED_UNTRUSTED
    assert decision.blocked_actions == BLOCKED_ACTIONS


def test_missing_is_cross_repository_key_fails_closed() -> None:
    pr = _snake_founder_pr()
    del pr["is_cross_repository"]
    decision = evaluate_pr_origin_gate(pr)
    assert decision.allowed is False
    assert decision.reason == REASON_BLOCKED_UNTRUSTED


def test_sole_founder_same_repo_pr_allowed_snake_and_camel() -> None:
    snake_decision = evaluate_pr_origin_gate(_snake_founder_pr())
    assert snake_decision.allowed is True
    assert snake_decision.reason == REASON_ALLOWED_SOLE_FOUNDER
    assert snake_decision.blocked_actions == ()

    camel_decision = evaluate_pr_origin_gate(_gh_camel_founder_pr())
    assert camel_decision.allowed is True
    assert camel_decision.reason == REASON_ALLOWED_SOLE_FOUNDER
    assert camel_decision.pr_number == 42
    assert camel_decision.head_sha == _SHA_A
    assert camel_decision.author_login == SOLE_FOUNDER_LOGIN
    assert camel_decision.author_association == SOLE_FOUNDER_ASSOCIATION
    assert camel_decision.is_cross_repository is False
    assert camel_decision.blocked_actions == ()


def test_explicit_founder_approval_inline_receipt() -> None:
    pr = _snake_founder_pr(
        author_login="external-user",
        author_association="CONTRIBUTOR",
        is_cross_repository=True,
        head_repo_full_name="external-user/Fractalpus",
    )
    receipt = {
        "pr_number": 42,
        "head_sha": _SHA_A,
        "approver_login": SOLE_FOUNDER_LOGIN,
        "approver_association": SOLE_FOUNDER_ASSOCIATION,
        "approved": True,
    }
    decision = evaluate_pr_origin_gate(pr, approval_receipt=receipt)
    assert decision.allowed is True
    assert decision.reason == REASON_ALLOWED_FOUNDER_APPROVAL
    assert decision.approval_verified is True
    assert decision.approval_source == "inline_receipt"
    assert decision.blocked_actions == ()


def test_explicit_founder_approval_on_disk_receipt(tmp_path: Path) -> None:
    pr = _snake_founder_pr(
        author_login="external-user",
        author_association="NONE",
        is_cross_repository=True,
        head_repo_full_name="external-user/Fractalpus",
    )
    path = write_founder_pr_approval_receipt(
        tmp_path,
        pr_number=42,
        head_sha=_SHA_A,
        note="reviewed diff line by line",
    )
    assert path.is_file()
    loaded = load_founder_pr_approval_receipt(tmp_path, 42)
    assert loaded is not None
    assert loaded["head_sha"] == _SHA_A
    assert loaded["approver_login"] == SOLE_FOUNDER_LOGIN

    decision = evaluate_pr_origin_gate(pr, repo_dir=tmp_path)
    assert decision.allowed is True
    assert decision.reason == REASON_ALLOWED_FOUNDER_APPROVAL
    assert decision.approval_verified is True
    assert decision.approval_source == "disk_receipt"


def test_explicit_founder_approval_github_review() -> None:
    pr = _gh_camel_founder_pr(
        author={"login": "external-user"},
        authorAssociation="CONTRIBUTOR",
        isCrossRepository=True,
        headRepository={"name": "Fractalpus", "nameWithOwner": "external-user/Fractalpus"},
        headRepositoryOwner={"login": "external-user"},
        reviews=[
            {
                "author": {"login": SOLE_FOUNDER_LOGIN},
                "authorAssociation": SOLE_FOUNDER_ASSOCIATION,
                "state": "APPROVED",
                "commit": {"oid": _SHA_A},
            }
        ],
    )
    decision = evaluate_pr_origin_gate(pr)
    assert decision.allowed is True
    assert decision.reason == REASON_ALLOWED_FOUNDER_APPROVAL
    assert decision.approval_verified is True
    assert decision.approval_source == "github_review"


def test_sha_change_post_approval_immediately_reblocks(tmp_path: Path) -> None:
    write_founder_pr_approval_receipt(tmp_path, pr_number=42, head_sha=_SHA_A)

    pr_changed = _snake_founder_pr(
        head_sha=_SHA_B,
        author_login="external-user",
        author_association="CONTRIBUTOR",
        is_cross_repository=True,
        head_repo_full_name="external-user/Fractalpus",
    )
    decision = evaluate_pr_origin_gate(pr_changed, repo_dir=tmp_path)
    assert decision.allowed is False
    assert decision.reason == REASON_BLOCKED_SHA_MISMATCH
    assert decision.blocked_actions == BLOCKED_ACTIONS
    assert decision.approval_verified is False
    assert decision.approval_invalidated_by_sha_change is True


def test_non_founder_and_expired_receipts_rejected() -> None:
    pr = _snake_founder_pr(
        author_login="external-user",
        author_association="CONTRIBUTOR",
        is_cross_repository=True,
        head_repo_full_name="external-user/Fractalpus",
    )
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)

    # Non-founder association
    d_collab = evaluate_pr_origin_gate(
        pr,
        approval_receipt={
            "pr_number": 42,
            "head_sha": _SHA_A,
            "approver_login": SOLE_FOUNDER_LOGIN,
            "approver_association": "COLLABORATOR",
            "approved": True,
        },
        now_utc=now,
    )
    assert d_collab.allowed is False
    assert d_collab.reason == REASON_BLOCKED_UNTRUSTED

    # Different login
    d_other = evaluate_pr_origin_gate(
        pr,
        approval_receipt={
            "pr_number": 42,
            "head_sha": _SHA_A,
            "approver_login": "someone-else",
            "approver_association": SOLE_FOUNDER_ASSOCIATION,
            "approved": True,
        },
        now_utc=now,
    )
    assert d_other.allowed is False
    assert d_other.reason == REASON_BLOCKED_UNTRUSTED

    # Expired receipt
    expired = (now - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    d_exp = evaluate_pr_origin_gate(
        pr,
        approval_receipt={
            "pr_number": 42,
            "head_sha": _SHA_A,
            "approver_login": SOLE_FOUNDER_LOGIN,
            "approver_association": SOLE_FOUNDER_ASSOCIATION,
            "approved": True,
            "expires_at_utc": expired,
        },
        now_utc=now,
    )
    assert d_exp.allowed is False
    assert d_exp.reason == REASON_BLOCKED_UNTRUSTED

    # require_founder_pr_approval raises PROriginGateError with attached decision
    with pytest.raises(PROriginGateError) as exc_info:
        require_founder_pr_approval(pr)
    assert exc_info.value.decision is not None
    assert exc_info.value.decision.reason == REASON_BLOCKED_UNTRUSTED


def test_merge_train_v2_pr_json_fields_include_origin_metadata() -> None:
    from fractalpus.autopilot.merge_train_v2 import MergeTrainDaemonV2

    fields = {f.strip() for f in MergeTrainDaemonV2._PR_JSON_FIELDS.split(",") if f.strip()}
    for required in (
        "author",
        "authorAssociation",
        "isCrossRepository",
        "headRepository",
        "headRepositoryOwner",
    ):
        assert required in fields


def test_merge_train_v2_evaluate_pr_eligibility_blocks_external_and_fork_prs() -> None:
    from fractalpus.autopilot.merge_train_v2 import evaluate_pr_eligibility

    base_pr = {
        "number": 5770,
        "title": "External fork PR",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        "headRefName": "feat/fork-pr",
        "headRefOid": "a" * 40,
        "files": [{"path": "fractalpus/security/pr_origin_gate.py"}],
        "createdAt": "2026-12-31T00:00:00Z",
        "body": "",
    }

    # External author PR is blocked fail-closed
    ext_pr = {
        **base_pr,
        "author": {"login": "external-contributor"},
        "authorAssociation": "CONTRIBUTOR",
        "isCrossRepository": True,
        "headRepository": {"name": "Fractalpus"},
        "headRepositoryOwner": {"login": "external-contributor"},
    }
    ev_ext = evaluate_pr_eligibility(ext_pr)
    assert ev_ext.eligible is False
    assert ev_ext.escalate is True
    assert ev_ext.reason == REASON_BLOCKED_UNTRUSTED
    assert ev_ext.violations == (REASON_BLOCKED_UNTRUSTED,)

    # Missing origin metadata fails closed when enforce_origin_gate=True
    ev_missing = evaluate_pr_eligibility(base_pr, enforce_origin_gate=True)
    assert ev_missing.eligible is False
    assert ev_missing.escalate is True
    assert ev_missing.reason == REASON_BLOCKED_UNTRUSTED

    # Sole-founder same-repo PR passes
    founder_pr = {
        **base_pr,
        "author": {"login": SOLE_FOUNDER_LOGIN},
        "authorAssociation": SOLE_FOUNDER_ASSOCIATION,
        "isCrossRepository": False,
        "headRepository": {"name": "Fractalpus"},
        "headRepositoryOwner": {"login": SOLE_FOUNDER_LOGIN},
    }
    ev_founder = evaluate_pr_eligibility(founder_pr)
    assert ev_founder.eligible is True
    assert ev_founder.reason == "eligible"


def test_merge_train_daemon_v2_blocks_fork_pr_before_checkout_triage_or_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import subprocess

    from fractalpus.autopilot import merge_train_v2

    fork_pr = {
        "number": 9001,
        "title": "Untrusted fork PR",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        "headRefName": "feat/untrusted",
        "headRefOid": "b" * 40,
        "files": [{"path": "README.md"}],
        "createdAt": "2026-12-31T00:00:00Z",
        "body": "",
        "author": {"login": "untrusted-user"},
        "authorAssociation": "FIRST_TIME_CONTRIBUTOR",
        "isCrossRepository": True,
        "headRepository": {"name": "Fractalpus"},
        "headRepositoryOwner": {"login": "untrusted-user"},
    }

    commands_seen: list[list[str]] = []

    def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands_seen.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps([fork_pr]),
                stderr="",
            )
        if cmd[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="c" * 40 + "\n", stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    triage_called = False

    def fail_if_triage_called(*args: object, **kwargs: object) -> dict[str, object]:
        nonlocal triage_called
        triage_called = True
        raise AssertionError("triage_pr_with_hosted_jev must never run on origin-blocked PRs")

    monkeypatch.setattr(merge_train_v2, "triage_pr_with_hosted_jev", fail_if_triage_called)

    daemon = merge_train_v2.MergeTrainDaemonV2(
        repo_dir=tmp_path,
        dry_run=False,
        runner=fake_runner,
        enforce_origin_gate=True,
    )
    cycle = daemon.run_once()

    assert triage_called is False
    assert cycle.merged_prs == []
    assert any(
        s.get("pr_number") == 9001 and s.get("reason") == REASON_BLOCKED_UNTRUSTED
        for s in cycle.skipped_prs
    )
    assert any(
        e.get("pr_number") == 9001 and e.get("reason") == REASON_BLOCKED_UNTRUSTED
        for e in cycle.escalations
    )
    # Must NEVER merge or check out fork code
    assert not any(cmd[:3] == ["gh", "pr", "merge"] for cmd in commands_seen)
    assert not any(cmd[:3] == ["git", "worktree", "add"] for cmd in commands_seen)

