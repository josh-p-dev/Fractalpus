"""Behavioral and parity tests for meld_sync_s0 and its stdlib bridge."""

from __future__ import annotations

from fractalpus.federation_meld.native_meld_sync_bridge import (
    evaluate_meld_sync,
    evaluate_meld_sync_stdlib,
)


def _base_payload() -> dict[str, object]:
    return {
        "fast_accept": 2,
        "semantic_merge": 1,
        "quarantine_conflict": 0,
        "reject_regression": 0,
        "hold_needs_evidence": 0,
        "expected_revision": 4,
        "current_revision": 4,
        "consent_allowed": True,
    }


def test_ok_sync_verdict() -> None:
    res = evaluate_meld_sync_stdlib(_base_payload())
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["status"] == "ok"
    assert res["total_outcomes"] == 3
    assert res["next_revision"] == 5
    assert res["reason_codes"] == ["OK"]


def test_quarantined_sync_verdict() -> None:
    payload = _base_payload()
    payload["quarantine_conflict"] = 1
    res = evaluate_meld_sync_stdlib(payload)
    assert res["valid"] is True
    assert res["status"] == "quarantined"
    assert "QUARANTINED" in res["reason_codes"]


def test_partial_sync_verdict() -> None:
    payload = _base_payload()
    payload["reject_regression"] = 1
    payload["hold_needs_evidence"] = 2
    res = evaluate_meld_sync_stdlib(payload)
    assert res["valid"] is True
    assert res["status"] == "partial"
    assert res["total_outcomes"] == 6
    assert "PARTIAL" in res["reason_codes"]


def test_consent_blocked_verdict() -> None:
    payload = _base_payload()
    payload["consent_allowed"] = False
    res = evaluate_meld_sync_stdlib(payload)
    assert res["valid"] is True
    assert res["status"] == "blocked"
    assert res["next_revision"] == 4
    assert "CONSENT_BLOCKED" in res["reason_codes"]


def test_invalid_negative_and_revision_mismatch() -> None:
    payload = _base_payload()
    payload["fast_accept"] = -1
    payload["expected_revision"] = 2
    payload["current_revision"] = 5
    res = evaluate_meld_sync_stdlib(payload)
    assert res["valid"] is False
    assert res["status"] == "invalid"
    assert "NEGATIVE_COUNT" in res["reason_codes"]
    assert "REVISION_MISMATCH" in res["reason_codes"]


def test_bridge_fallback_when_binary_missing() -> None:
    res = evaluate_meld_sync(_base_payload(), binary_path="__nonexistent_meld_sync_s0__")
    assert res["backend"] == "python_stdlib_fallback"
    assert res["valid"] is True
    assert res["status"] == "ok"


def test_sync_worktree_ledgers_live_consumer(tmp_path) -> None:
    from fractalpus.federation_meld.meld_five_outcome_sync import (
        MeldCandidate,
        sync_worktree_ledgers,
    )

    src_ops = tmp_path / "src" / ".ops"
    dst_ops = tmp_path / "dst" / ".ops"
    src_ops.mkdir(parents=True)
    dst_ops.mkdir(parents=True)

    result = sync_worktree_ledgers(
        src_ops,
        dst_ops,
        candidates=[
            MeldCandidate(
                key="kb/example",
                value={"summary": "hello"},
                confidence=0.9,
                provenance_digest="sha256:abc",
                receipts=("rcpt-1",),
                source_id="src",
            )
        ],
        repo_root=tmp_path / "src",
        global_consent_path=tmp_path / "missing_consent.json",
    )
    assert result.status in {"ok", "partial", "quarantined", "blocked"}

