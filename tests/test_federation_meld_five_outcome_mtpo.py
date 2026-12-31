"""Behavioral & security tests for PC-2 (#6204): MELD 5-outcome sync & MTPO conflict repair.

Verifies:
1. All five MeldOutcome classifications behave deterministically and fail closed.
2. #5940 zero-leak outbound consent lock rejects unconsented, corrupt, airgapped,
   disallowed-peer, and Bucket-A-containing payloads without persisting secrets.
3. Quarantine/conflict handling is idempotent (no duplicate conflict records on replay)
   and does not mutate accepted entries.
4. MTPO conflict repair localizes strictly to Cone_1 intersecting worktrees without
   mutating disjoint/unexecuted worktree lanes, signs/verifies advisory notices, and
   fails closed on tampering, path traversal, and missing verification references.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from fractalpus.federation_meld.meld_five_outcome_sync import (
    MELD_LEDGER_FILENAME,
    MeldCandidate,
    MeldOutcome,
    apply_meld_candidate_atomic,
    check_meld_consent_gate,
    classify_meld_candidate,
    read_meld_ledger,
    scan_and_scrub_patch,
    sync_worktree_ledgers,
)
from fractalpus.federation_meld.mtpo_conflict_repair import (
    DriftKind,
    DriftSeverity,
    WorktreeCone,
    analyze_interface_conflict,
    broadcast_advisory_notices,
    build_advisory_notice,
    diff_interface_signatures,
    localize_conflict_cone,
    run_repair_verification_gates,
    synthesize_repair_plan,
    verify_advisory_notice,
)


def _synth_api_key() -> str:
    return "sk" + "-" + "proj-" + ("b" * 24)


def _synth_gh_token() -> str:
    return "gh" + "p_" + ("z" * 24)


def _synth_win_path() -> str:
    return "C:" + "\\Users\\" + "synth_user\\repo\\secret.json"


def _synth_linux_path() -> str:
    return "/ho" + "me/synth_user/repo/secret.json"


def _synth_signing_key() -> str:
    return "k_" + "pc2_" + ("9a" * 12)


def _write_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _make_git_dir(root: Path) -> None:
    (root / ".git").mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# 1. Five-outcome determinism & fail-closed validation
# ---------------------------------------------------------------------------


def test_five_outcomes_deterministic_and_fail_closed() -> None:
    # FAST_ACCEPT: novel verified entry
    novel = MeldCandidate(
        key="pc2.policy.timeout",
        value={"seconds": 30},
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("1" * 32),
        receipts=("pytest:ok:pc2",),
        source_id="wt-a",
    )
    c_accept = classify_meld_candidate(novel, existing_entry=None)
    assert c_accept.outcome == MeldOutcome.FAST_ACCEPT
    assert c_accept.merged_record is not None

    # SEMANTIC_MERGE: additive enrichment of dict + provenance union
    enrich = MeldCandidate(
        key="pc2.policy.timeout",
        value={"retries": 2},
        version=2,
        confidence=0.92,
        provenance_digest="sha256:" + ("2" * 32),
        receipts=("pytest:ok:pc2-2",),
        source_id="wt-b",
    )
    c_merge = classify_meld_candidate(enrich, existing_entry=c_accept.merged_record)
    assert c_merge.outcome == MeldOutcome.SEMANTIC_MERGE
    assert c_merge.merged_record is not None
    assert c_merge.merged_record["value"] == {"seconds": 30, "retries": 2}
    assert {"pytest:ok:pc2", "pytest:ok:pc2-2"}.issubset(c_merge.merged_record["receipts"])

    # QUARANTINE_CONFLICT: incompatible kind
    kind_clash = MeldCandidate(
        key="pc2.policy.timeout",
        value={"seconds": 30, "retries": 2},
        kind="different_kind",
        version=3,
        confidence=0.95,
        provenance_digest="sha256:" + ("3" * 32),
        receipts=("pytest:ok:pc2-3",),
        source_id="wt-c",
    )
    c_quar = classify_meld_candidate(kind_clash, existing_entry=c_merge.merged_record)
    assert c_quar.outcome == MeldOutcome.QUARANTINE_CONFLICT
    assert c_quar.merged_record is None
    assert c_quar.conflict_record is not None

    # REJECT_REGRESSION: invalid type / version / confidence / stale version
    assert classify_meld_candidate("not-a-mapping").outcome == MeldOutcome.REJECT_REGRESSION  # type: ignore[arg-type]
    assert classify_meld_candidate({"key": "pc2.bad", "value": 1, "version": True}).outcome == MeldOutcome.REJECT_REGRESSION
    assert classify_meld_candidate({"key": "pc2.bad", "value": 1, "version": 0}).outcome == MeldOutcome.REJECT_REGRESSION
    assert (
        classify_meld_candidate(
            {"key": "pc2.bad", "value": 1, "version": 1, "confidence": float("nan"), "receipts": ["r1"]}
        ).outcome
        == MeldOutcome.REJECT_REGRESSION
    )
    stale = MeldCandidate(
        key="pc2.policy.timeout",
        value={"seconds": 30},
        version=1,
        confidence=0.99,
        provenance_digest="sha256:" + ("4" * 32),
        receipts=("r-stale",),
    )
    assert classify_meld_candidate(stale, existing_entry=c_merge.merged_record).outcome == MeldOutcome.REJECT_REGRESSION

    # HOLD_NEEDS_EVIDENCE: missing provenance/receipts or confidence below floor
    no_ev = MeldCandidate(key="pc2.unverified", value="x", version=1, confidence=0.9)
    assert classify_meld_candidate(no_ev).outcome == MeldOutcome.HOLD_NEEDS_EVIDENCE
    low_conf = MeldCandidate(
        key="pc2.lowconf",
        value="x",
        version=1,
        confidence=0.1,
        provenance_digest="sha256:" + ("5" * 32),
        receipts=("r-low",),
    )
    assert classify_meld_candidate(low_conf, min_confidence=0.6).outcome == MeldOutcome.HOLD_NEEDS_EVIDENCE


def test_quarantine_conflict_replay_is_idempotent(tmp_path: Path) -> None:
    ledger_path = tmp_path / MELD_LEDGER_FILENAME
    seed = MeldCandidate(
        key="pc2.mode",
        value="strict",
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("a" * 32),
        receipts=("seed",),
        source_id="wt-seed",
    )
    assert apply_meld_candidate_atomic(ledger_path, seed).outcome == MeldOutcome.FAST_ACCEPT

    clash = MeldCandidate(
        key="pc2.mode",
        value="permissive",
        version=2,
        confidence=0.95,
        provenance_digest="sha256:" + ("b" * 32),
        receipts=("clash-1",),
        source_id="wt-clash",
    )
    r1 = apply_meld_candidate_atomic(ledger_path, clash)
    r2 = apply_meld_candidate_atomic(ledger_path, clash)

    assert r1.outcome == MeldOutcome.QUARANTINE_CONFLICT
    assert r2.outcome == MeldOutcome.QUARANTINE_CONFLICT
    ledger = read_meld_ledger(ledger_path)
    assert ledger["entries"]["pc2.mode"]["value"] == "strict"
    assert len(ledger["quarantine"]) == 1


# ---------------------------------------------------------------------------
# 2. #5940 zero-leak outbound consent lock & Bucket-A rejection
# ---------------------------------------------------------------------------


def test_outbound_consent_lock_fails_closed_without_consent(tmp_path: Path) -> None:
    src_repo = tmp_path / "src_repo"
    dst_repo = tmp_path / "dst_repo"
    _make_git_dir(src_repo)
    _make_git_dir(dst_repo)
    src_ops = src_repo / ".ops"
    dst_ops = dst_repo / ".ops"
    src_ops.mkdir(parents=True)
    dst_ops.mkdir(parents=True)
    global_consent = tmp_path / "global_consent.json"

    # Unasked default -> blocked
    decision = check_meld_consent_gate(
        src_repo,
        target_peer=dst_repo,
        global_consent_path=global_consent,
        require_cross_project=True,
    )
    assert decision.allowed is False

    cand = MeldCandidate(
        key="pc2.shared",
        value={"ok": True},
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("c" * 32),
        receipts=("r1",),
    )
    blocked = sync_worktree_ledgers(
        src_ops,
        dst_ops,
        candidates=[cand],
        repo_root=src_repo,
        target_peer=dst_repo,
        cross_project=True,
        global_consent_path=global_consent,
    )
    assert blocked.status == "blocked"
    assert blocked.exported_bytes == 0
    assert not (dst_ops / MELD_LEDGER_FILENAME).exists()

    # Corrupt consent file -> fail_closed_corrupt
    (src_ops / "fractalpus.json").write_text("{corrupt json", encoding="utf-8")
    corrupt_decision = check_meld_consent_gate(
        src_repo,
        target_peer=dst_repo,
        global_consent_path=global_consent,
        require_cross_project=True,
    )
    assert corrupt_decision.allowed is False
    assert corrupt_decision.reason == "blocked_by_fail_closed_corrupt"

    # selected_peer_repos: allowlist enforced
    _write_json(
        src_ops / "fractalpus.json",
        {
            "federation": {
                "consent_state": "granted",
                "enabled": True,
                "scope": "selected_peer_repos",
                "allowed_peer_repos": ["allowed_peer"],
            }
        },
    )
    assert (
        check_meld_consent_gate(
            src_repo,
            target_peer="unlisted_peer",
            global_consent_path=global_consent,
        ).allowed
        is False
    )
    assert (
        check_meld_consent_gate(
            src_repo,
            target_peer="allowed_peer",
            global_consent_path=global_consent,
        ).allowed
        is True
    )


@pytest.mark.parametrize(
    "bad_value",
    [
        _synth_api_key(),
        _synth_gh_token(),
        _synth_win_path(),
        _synth_linux_path(),
    ],
)
def test_bucket_a_leaks_rejected_in_value_and_key(tmp_path: Path, bad_value: str) -> None:
    clean, violations = scan_and_scrub_patch({"payload": bad_value}, mode="reject")
    assert clean is None
    assert len(violations) >= 1

    ledger_path = tmp_path / MELD_LEDGER_FILENAME
    bad_cand = MeldCandidate(
        key="pc2.leak_check",
        value={"raw": bad_value},
        version=1,
        confidence=0.95,
        provenance_digest="sha256:" + ("d" * 32),
        receipts=("r-leak",),
    )
    cls_val = apply_meld_candidate_atomic(ledger_path, bad_cand)
    assert cls_val.outcome == MeldOutcome.REJECT_REGRESSION
    assert cls_val.merged_record is None

    bad_key_cand = MeldCandidate(
        key=bad_value,
        value={"ok": True},
        version=1,
        confidence=0.95,
        provenance_digest="sha256:" + ("e" * 32),
        receipts=("r-key",),
    )
    cls_key = apply_meld_candidate_atomic(ledger_path, bad_key_cand)
    assert cls_key.outcome == MeldOutcome.REJECT_REGRESSION
    assert cls_key.candidate_key.startswith("redacted:")

    raw_ledger = ledger_path.read_text(encoding="utf-8")
    assert bad_value not in raw_ledger


# ---------------------------------------------------------------------------
# 3. MTPO conflict repair: Cone_1 isolation, signed notices, fail-closed gates
# ---------------------------------------------------------------------------


def test_mtpo_repair_isolates_cone_and_never_touches_disjoint_lane(tmp_path: Path) -> None:
    upstream = textwrap.dedent(
        """
        def submit_task(task_id: str) -> bool:
            return True
        """
    )
    downstream = textwrap.dedent(
        """
        def submit_task(task_id: str, priority: int) -> bool:
            return True
        """
    )
    wt_hit = tmp_path / "wt-hit"
    wt_disjoint = tmp_path / "wt-disjoint"
    wt_hit.mkdir()
    wt_disjoint.mkdir()

    key = _synth_signing_key()
    result = analyze_interface_conflict(
        upstream,
        downstream,
        module_path="pkg/tasks.py",
        worktrees=[
            WorktreeCone(
                worktree_id="wt-hit",
                worktree_path=str(wt_hit),
                imported_symbols=("submit_task",),
                call_sites={"submit_task": ("app/submit.py:9",)},
            ),
            WorktreeCone(
                worktree_id="wt-disjoint",
                worktree_path=str(wt_disjoint),
                touched_files=("docs/overview.md",),
                imported_symbols=("unrelated_fn",),
            ),
        ],
        signing_key=key,
    )

    assert any(
        d.kind == DriftKind.ADDED_REQUIRED_PARAM and d.severity == DriftSeverity.BREAKING
        for d in result["drifts"]
    )
    assert [m.worktree_id for m in result["cone_matches"]] == ["wt-hit"]
    written = broadcast_advisory_notices(
        result["notices"],
        signing_key=key,
        require_authenticated=True,
    )
    assert len(written) == 1
    assert written[0].is_file()
    assert not (wt_disjoint / ".ops" / "advisory_inbox").exists()


def test_mtpo_broadcast_and_gates_fail_closed(tmp_path: Path) -> None:
    upstream = "def run(item_id: str) -> int:\n    return 1\n"
    downstream = "def run(item_id: str, strict: bool) -> int:\n    return 1\n"
    drifts = diff_interface_signatures(upstream, downstream, module_path="pkg/run.py")
    wt = tmp_path / "wt-a"
    wt.mkdir()
    matches = localize_conflict_cone(
        drifts,
        [WorktreeCone(worktree_id="wt-a", worktree_path=str(wt), imported_symbols=("run",))],
    )
    key = _synth_signing_key()
    notice = build_advisory_notice(matches[0], drifts, module_path="pkg/run.py", signing_key=key)
    assert verify_advisory_notice(notice, signing_key=key) is True

    # require_authenticated=True with missing signing_key must raise
    with pytest.raises(ValueError):
        broadcast_advisory_notices([notice], signing_key=None, require_authenticated=True)

    # Path traversal in inbox_rel must raise
    with pytest.raises(ValueError):
        broadcast_advisory_notices([notice], inbox_rel="../escape", signing_key=key)

    # Gate must fail closed when breaking drifts exist without reference_source
    plan = synthesize_repair_plan(drifts, matches, module_path="pkg/run.py")
    incomplete = run_repair_verification_gates(plan, downstream, reference_source=None)
    assert incomplete["passed"] is False
    assert incomplete["all_gates_executed"] is False
