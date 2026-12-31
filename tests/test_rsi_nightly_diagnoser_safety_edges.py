"""Behavioral fail-closed edge tests for Nightly RSI diagnoser and safety rails."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.rsi_nightly.diagnoser import (
    classify_pillar,
    compute_roi_score,
    diagnose_and_propose,
    normalize_family_key,
)
from fractalpus.rsi_nightly.models import (
    PROPOSAL_SCHEMA_VERSION,
    FrictionSignal,
    RsiNightlyProposalV1,
)
from fractalpus.rsi_nightly.safety import (
    NightlyRsiSafetyPolicy,
    assert_not_main_branch,
    check_proposal_safety,
    check_rate_limit,
    check_target_path_safe,
    is_family_in_cooldown,
    load_safety_policy,
)


def _make_signal(**overrides: Any) -> FrictionSignal:
    defaults: dict[str, Any] = {
        "source": "rsi_events",
        "mast_tag": "MAST-SPEC",
        "family_hint": "topology_guard_bypass",
        "receipt_path": ".ops/rsi/events.jsonl#L1",
        "summary": "Guard bypass detected",
        "timestamp": "2026-12-30T10:00:00Z",
        "severity": "medium",
    }
    defaults.update(overrides)
    return FrictionSignal(**defaults)


def _make_proposal(**overrides: Any) -> RsiNightlyProposalV1:
    defaults: dict[str, Any] = {
        "schema_version": PROPOSAL_SCHEMA_VERSION,
        "proposal_id": "rsi-prop-0123456789",
        "family_key": "mast_spec:topology_guard_bypass",
        "title": "[Nightly RSI] Prevent mast_spec:topology_guard_bypass (program_gate)",
        "pillar_class": "program_gate",
        "reason": "Observed twice in shift receipts",
        "expiry_iso": "2027-01-30T00:00:00Z",
        "roi_score": 4.2,
        "signal_count": 2,
        "receipt_refs": [".ops/rsi/events.jsonl#L1"],
        "before_after_check": {"before": "unguarded", "after": "guarded"},
        "target_paths": ["tests/rsi_gates/gate_example.py"],
        "synthesized_patch_spec": {"kind": "program_gate"},
        "dedup_fingerprint": "0123456789abcdef",
        "status": "proposed",
    }
    defaults.update(overrides)
    return RsiNightlyProposalV1(**defaults)


def test_diagnoser_handles_empty_and_malformed_signals(tmp_path: Path) -> None:
    proposals, clustered, receipts = diagnose_and_propose(
        [],
        repo_root=tmp_path,
        fetch_gh_open=False,
    )
    assert proposals == []
    assert clustered == 0
    assert receipts[-1]["skipped_malformed"] == 0

    malformed: list[Any] = [None, "not-a-signal", {"summary": "raw dict"}, _make_signal()]
    proposals, clustered, receipts = diagnose_and_propose(
        malformed,
        repo_root=tmp_path,
        open_items=[None, "bad-item"],  # type: ignore[list-item]
        prior_ledger_entries=[None, "bad-entry"],  # type: ignore[list-item]
        expiry_days=math.nan,  # type: ignore[arg-type]
        fetch_gh_open=False,
    )
    assert len(proposals) == 1
    assert clustered == 1
    assert receipts[-1]["skipped_malformed"] == 3
    assert proposals[0].expiry_iso.endswith("Z")


def test_normalize_and_classify_tolerate_empty_or_non_string_fields() -> None:
    sig = _make_signal(mast_tag="", family_hint="", summary="")
    assert normalize_family_key(sig) == "mast_verify:mast-verify"
    assert classify_pillar("", [sig]) == "regression_test"

    none_sig = _make_signal()
    object.__setattr__(none_sig, "mast_tag", None)
    object.__setattr__(none_sig, "family_hint", None)
    object.__setattr__(none_sig, "summary", None)
    assert normalize_family_key(none_sig) == "unknown_friction"
    assert classify_pillar(None, [none_sig]) == "regression_test"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_recurrence",
    [math.nan, math.inf, -math.inf, -5, True, "bad"],
)
def test_compute_roi_score_rejects_non_finite_or_invalid_recurrence(bad_recurrence: Any) -> None:
    sig = _make_signal(severity="unknown_severity")
    score = compute_roi_score([sig], "regression_test", prior_recurrence=bad_recurrence)
    assert math.isfinite(score)
    assert score > 0.0
    assert score == compute_roi_score([sig], "regression_test", prior_recurrence=0)


def test_load_safety_policy_fails_closed_on_non_finite_params(tmp_path: Path) -> None:
    policy = load_safety_policy(
        tmp_path,
        max_live_prs=math.inf,  # type: ignore[arg-type]
        cooldown_hours=math.nan,
    )
    assert policy.max_live_prs == 0
    assert policy.cooldown_hours == 24.0


@pytest.mark.parametrize(
    ("bad_path", "expected_prefix"),
    [
        (None, "non_string_target_path"),
        ("tests/bad\x00path.py", "null_byte_in_target_path"),
        ("   ", "empty_target_path"),
        ("../outside.py", "path_traversal_forbidden:"),
        ("/abs/path.py", "absolute_path_forbidden:"),
        (".git/config", "git_dir_forbidden:"),
    ],
)
def test_check_target_path_safe_rejects_malformed_and_unsafe_paths(
    bad_path: Any,
    expected_prefix: str,
) -> None:
    policy = NightlyRsiSafetyPolicy()
    ok, reason = check_target_path_safe(bad_path, policy)
    assert ok is False
    assert reason.startswith(expected_prefix)


def test_check_proposal_safety_fails_closed_on_edge_violations() -> None:
    policy = NightlyRsiSafetyPolicy()

    ok, reason = check_proposal_safety(None, policy)  # type: ignore[arg-type]
    assert ok is False and reason == "invalid_proposal_type"

    for bad_score in (math.nan, math.inf, -math.inf, True, "bad"):
        ok, reason = check_proposal_safety(_make_proposal(roi_score=bad_score), policy)
        assert ok is False and reason.startswith("non_finite_roi_score:")

    for bad_count in (0, -1, True, "2"):
        ok, reason = check_proposal_safety(_make_proposal(signal_count=bad_count), policy)
        assert ok is False and reason.startswith("invalid_signal_count:")

    ok, reason = check_proposal_safety(_make_proposal(pillar_class="bogus"), policy)
    assert ok is False and reason.startswith("invalid_pillar_class:")

    ok, reason = check_proposal_safety(_make_proposal(expiry_iso="not-a-date"), policy)
    assert ok is False and reason.startswith("invalid_expiry_iso:")

    ok, reason = check_proposal_safety(_make_proposal(), policy)
    assert ok is True and reason == "ok"


def test_check_rate_limit_and_cooldown_and_branch_guards() -> None:
    policy = NightlyRsiSafetyPolicy(max_live_prs=1, cooldown_hours=24.0)
    assert check_rate_limit(-1, policy)[0] is False
    assert check_rate_limit(True, policy)[0] is False
    assert check_rate_limit(0, policy) == (True, "ok")
    assert check_rate_limit(1, policy)[0] is False

    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    assert is_family_in_cooldown("", {}, policy, now=now) == (True, "invalid_dedup_fingerprint")
    bad_policy = NightlyRsiSafetyPolicy(cooldown_hours=math.nan)
    assert is_family_in_cooldown("abc", {}, bad_policy, now=now) == (True, "invalid_cooldown_hours")
    assert is_family_in_cooldown("abc", None, policy, now=now) == (True, "invalid_cooldown_map")  # type: ignore[arg-type]

    for bad_branch in ("", "main", "master", "HEAD", "refs/heads/main", "refs/heads/master", None):
        with pytest.raises((RuntimeError, TypeError)):
            assert_not_main_branch(bad_branch)  # type: ignore[arg-type]
    assert_not_main_branch("feat/tu1-6690-rsi-nightly-edges")
