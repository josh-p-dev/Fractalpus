"""Tests for fractalpus.crystallizer.shadow_promoter (Issue #8437, Epic CW #8423)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.crystallizer.differential_oracle import (
    DEFAULT_MIN_VECTORS,
    DifferentialOracleReport,
    run_differential_oracle,
)
from fractalpus.crystallizer.shadow_promoter import (
    ALLOWED_PROMOTION_TRANSITIONS,
    PromotionState,
    ShadowPromotionReceipt,
    promote_crystallized_artifact,
    transition_promotion_state,
    verify_shadow_promotion_receipt,
)
from fractalpus.crystallizer.strangler_deleter import DeletionCandidate


def _make_legacy_file(tmp_path: Path, name: str = "legacy_mod.py") -> Path:
    legacy_file = tmp_path / name
    legacy_file.write_text("def compute(x):\n    return x * 2\n", encoding="utf-8")
    return legacy_file


def _make_candidate(legacy_file: Path, tmp_path: Path) -> DeletionCandidate:
    replacement_file = tmp_path / "replacement_mod.so"
    replacement_file.write_bytes(b"compiled")
    return DeletionCandidate(
        module_path=str(legacy_file),
        loc=42,
        invoked=10,
        replacement_path=str(replacement_file),
        replacement_kind="blood_s0",
        artifact_verified=True,
        observation_waves=3,
        taste_decision="act",
        ephemeral_mind_decision="act",
    )


def _mapping_oracle_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "total_vectors": 200,
        "exact_matches": 200,
        "mismatch_count": 0,
        "canonical_equivalence": True,
        "speedup_ratio": 1.0,
        "token_improvement": 0.0,
        "oracle_report_sha256": "a" * 64,
        "passed": True,
    }
    payload.update(overrides)
    return payload


def test_divergence_block_mapping_oracle(tmp_path: Path) -> None:
    legacy_file = _make_legacy_file(tmp_path)
    deleter_calls: list[Any] = []

    def deleter_fn(cand: Any) -> dict[str, Any]:
        deleter_calls.append(cand)
        legacy_file.unlink()
        return {"status": "deleted"}

    receipt = promote_crystallized_artifact(
        {"module_path": str(legacy_file)},
        lambda _c: _mapping_oracle_payload(
            exact_matches=199,
            mismatch_count=1,
            canonical_equivalence=False,
            speedup_ratio=2.5,
        ),
        deleter_fn,
    )

    assert receipt.promoted is False
    assert receipt.reason == "differential_divergence"
    assert receipt.deleter_invoked is False
    assert receipt.state is PromotionState.DRAFT
    assert receipt.transitions == (PromotionState.DRAFT,)
    assert receipt.mismatch_count == 1
    assert receipt.parity < 1.0
    assert deleter_calls == []
    assert legacy_file.exists()
    assert verify_shadow_promotion_receipt(receipt) == (True, "verified")


def test_divergence_block_real_differential_oracle(tmp_path: Path) -> None:
    legacy_file = _make_legacy_file(tmp_path)
    candidate = _make_candidate(legacy_file, tmp_path)
    deleter_calls: list[Any] = []

    def legacy_fn(x: int) -> int:
        return x * 2

    def candidate_fn(x: int) -> int:
        return x * 2 + (1 if x == 7 else 0)

    def oracle_fn(_cand: Any) -> DifferentialOracleReport:
        return run_differential_oracle(
            legacy_fn,
            candidate_fn,
            recorded_vectors=list(range(DEFAULT_MIN_VECTORS)),
            min_vectors=DEFAULT_MIN_VECTORS,
        )

    def deleter_fn(cand: Any) -> dict[str, Any]:
        deleter_calls.append(cand)
        legacy_file.unlink()
        return {"status": "deleted"}

    receipt = promote_crystallized_artifact(candidate, oracle_fn, deleter_fn)

    assert receipt.promoted is False
    assert receipt.reason == "differential_divergence"
    assert receipt.deleter_invoked is False
    assert receipt.state is PromotionState.DRAFT
    assert receipt.mismatch_count >= 1
    assert receipt.total_vectors >= DEFAULT_MIN_VECTORS
    assert deleter_calls == []
    assert legacy_file.exists()


def test_non_improving_block(tmp_path: Path) -> None:
    legacy_file = _make_legacy_file(tmp_path)
    deleter_calls: list[Any] = []

    receipt = promote_crystallized_artifact(
        {"module_path": str(legacy_file)},
        lambda _c: _mapping_oracle_payload(
            speedup_ratio=1.0,
            token_improvement=0.0,
        ),
        lambda c: deleter_calls.append(c),
    )

    assert receipt.promoted is False
    assert receipt.reason == "no_measurable_improvement"
    assert receipt.deleter_invoked is False
    assert receipt.state is PromotionState.SHADOW_VERIFIED
    assert receipt.transitions == (
        PromotionState.DRAFT,
        PromotionState.SHADOW_VERIFIED,
    )
    assert deleter_calls == []
    assert legacy_file.exists()


def test_verified_promotion_via_speedup(tmp_path: Path) -> None:
    legacy_file = _make_legacy_file(tmp_path)

    def deleter_fn(_cand: Any) -> dict[str, Any]:
        legacy_file.unlink()
        return {"status": "deleted", "removed": str(legacy_file)}

    receipt = promote_crystallized_artifact(
        {"module_path": str(legacy_file)},
        lambda _c: _mapping_oracle_payload(speedup_ratio=1.8, token_improvement=0.0),
        deleter_fn,
    )

    assert receipt.promoted is True
    assert receipt.reason == "promoted"
    assert receipt.deleter_invoked is True
    assert receipt.state is PromotionState.RETIRED_LEGACY
    assert receipt.transitions == (
        PromotionState.DRAFT,
        PromotionState.SHADOW_VERIFIED,
        PromotionState.PROMOTED,
        PromotionState.RETIRED_LEGACY,
    )
    assert receipt.speedup_ratio == 1.8
    assert verify_shadow_promotion_receipt(receipt) == (True, "verified")
    assert not legacy_file.exists()
    assert receipt.deleter_result == {"status": "deleted", "removed": str(legacy_file)}


def test_verified_promotion_via_token_improvement(tmp_path: Path) -> None:
    legacy_file = _make_legacy_file(tmp_path)

    def deleter_fn(_cand: Any) -> dict[str, Any]:
        legacy_file.unlink()
        return {"status": "deleted"}

    receipt = promote_crystallized_artifact(
        {"module_path": str(legacy_file)},
        lambda _c: _mapping_oracle_payload(speedup_ratio=1.0, token_improvement=12.5),
        deleter_fn,
    )

    assert receipt.promoted is True
    assert receipt.reason == "promoted"
    assert receipt.deleter_invoked is True
    assert receipt.state is PromotionState.RETIRED_LEGACY
    assert receipt.token_improvement == 12.5
    assert verify_shadow_promotion_receipt(receipt) == (True, "verified")
    assert not legacy_file.exists()


def test_adversarial_empty_replay_corpus(tmp_path: Path) -> None:
    legacy_file = _make_legacy_file(tmp_path)
    deleter_calls: list[Any] = []

    receipt = promote_crystallized_artifact(
        {"module_path": str(legacy_file)},
        lambda _c: _mapping_oracle_payload(
            total_vectors=0,
            exact_matches=0,
            mismatch_count=0,
            speedup_ratio=3.0,
        ),
        lambda c: deleter_calls.append(c),
    )

    assert receipt.promoted is False
    assert receipt.reason == "empty_replay_corpus"
    assert receipt.deleter_invoked is False
    assert receipt.state is PromotionState.DRAFT
    assert receipt.total_vectors == 0
    assert deleter_calls == []
    assert legacy_file.exists()


def test_state_transition_integrity() -> None:
    assert ALLOWED_PROMOTION_TRANSITIONS[PromotionState.DRAFT] == frozenset(
        {PromotionState.SHADOW_VERIFIED}
    )
    assert ALLOWED_PROMOTION_TRANSITIONS[PromotionState.SHADOW_VERIFIED] == frozenset(
        {PromotionState.PROMOTED}
    )
    assert ALLOWED_PROMOTION_TRANSITIONS[PromotionState.PROMOTED] == frozenset(
        {PromotionState.RETIRED_LEGACY}
    )
    assert ALLOWED_PROMOTION_TRANSITIONS[PromotionState.RETIRED_LEGACY] == frozenset()

    assert (
        transition_promotion_state(PromotionState.DRAFT, PromotionState.SHADOW_VERIFIED)
        is PromotionState.SHADOW_VERIFIED
    )
    assert (
        transition_promotion_state(
            PromotionState.SHADOW_VERIFIED, PromotionState.PROMOTED
        )
        is PromotionState.PROMOTED
    )
    assert (
        transition_promotion_state(
            PromotionState.PROMOTED, PromotionState.RETIRED_LEGACY
        )
        is PromotionState.RETIRED_LEGACY
    )

    invalid_pairs = [
        # Skipping transitions
        (PromotionState.DRAFT, PromotionState.PROMOTED),
        (PromotionState.DRAFT, PromotionState.RETIRED_LEGACY),
        (PromotionState.SHADOW_VERIFIED, PromotionState.RETIRED_LEGACY),
        # Backwards transitions
        (PromotionState.RETIRED_LEGACY, PromotionState.PROMOTED),
        (PromotionState.PROMOTED, PromotionState.SHADOW_VERIFIED),
        (PromotionState.SHADOW_VERIFIED, PromotionState.DRAFT),
        # Self-transitions
        (PromotionState.DRAFT, PromotionState.DRAFT),
        (PromotionState.SHADOW_VERIFIED, PromotionState.SHADOW_VERIFIED),
        (PromotionState.PROMOTED, PromotionState.PROMOTED),
        (PromotionState.RETIRED_LEGACY, PromotionState.RETIRED_LEGACY),
    ]
    for current, target in invalid_pairs:
        with pytest.raises(ValueError):
            transition_promotion_state(current, target)


def test_atomic_receipt_persistence(tmp_path: Path) -> None:
    legacy_file = _make_legacy_file(tmp_path)
    receipt_file = tmp_path / "receipts" / "promo.json"

    receipt = promote_crystallized_artifact(
        {"module_path": str(legacy_file)},
        lambda _c: _mapping_oracle_payload(speedup_ratio=1.5),
        lambda _c: {"status": "deleted"},
        receipt_path=receipt_file,
    )

    assert receipt.receipt_path == str(receipt_file)
    assert receipt_file.exists()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted == receipt.to_dict()
    assert list(receipt_file.parent.glob("*.tmp")) == []

    # Also verify auto-named receipt persistence via ops_dir
    ops_dir = tmp_path / "ops"
    receipt_ops = promote_crystallized_artifact(
        {"module_path": str(legacy_file)},
        lambda _c: _mapping_oracle_payload(speedup_ratio=2.0),
        lambda _c: {"status": "deleted"},
        ops_dir=ops_dir,
    )

    assert receipt_ops.receipt_path is not None
    ops_receipt_path = Path(receipt_ops.receipt_path)
    assert ops_receipt_path.parent == ops_dir
    assert ops_receipt_path.exists()
    assert json.loads(ops_receipt_path.read_text(encoding="utf-8")) == (
        receipt_ops.to_dict()
    )
    assert list(ops_dir.glob("*.tmp")) == []


def test_tampered_receipt_detection(tmp_path: Path) -> None:
    legacy_file = _make_legacy_file(tmp_path)

    receipt = promote_crystallized_artifact(
        {"module_path": str(legacy_file)},
        lambda _c: _mapping_oracle_payload(speedup_ratio=1.6),
        lambda _c: {"status": "deleted"},
    )
    assert verify_shadow_promotion_receipt(receipt) == (True, "verified")

    tampered: ShadowPromotionReceipt = dataclasses.replace(
        receipt, speedup_ratio=99.0
    )
    assert verify_shadow_promotion_receipt(tampered) == (
        False,
        "receipt_sha256_mismatch",
    )


def test_integration_deletion_candidate_real_oracle(tmp_path: Path) -> None:
    legacy_file = _make_legacy_file(tmp_path)
    candidate = _make_candidate(legacy_file, tmp_path)
    deleter_calls: list[Any] = []

    def legacy_fn(x: int) -> int:
        # Deterministic CPU work so legacy is reliably slower than candidate
        acc = 0
        for i in range(400):
            acc += (x + i) & 1
        return x * 2 + (acc - acc)

    def candidate_fn(x: int) -> int:
        return x * 2

    def oracle_fn(_cand: Any) -> DifferentialOracleReport:
        return run_differential_oracle(
            legacy_fn,
            candidate_fn,
            recorded_vectors=list(range(DEFAULT_MIN_VECTORS)),
            min_vectors=DEFAULT_MIN_VECTORS,
        )

    def deleter_fn(cand: Any) -> dict[str, Any]:
        deleter_calls.append(cand)
        legacy_file.unlink()
        return {"status": "deleted"}

    receipt = promote_crystallized_artifact(
        candidate,
        oracle_fn,
        deleter_fn,
        ops_dir=tmp_path / "ops",
    )

    assert receipt.promoted is True
    assert receipt.reason == "promoted"
    assert receipt.deleter_invoked is True
    assert receipt.state is PromotionState.RETIRED_LEGACY
    assert receipt.total_vectors >= DEFAULT_MIN_VECTORS
    assert receipt.exact_matches == receipt.total_vectors
    assert receipt.mismatch_count == 0
    assert receipt.canonical_equivalence is True
    assert receipt.speedup_ratio > 1.0
    assert receipt.candidate_id == str(legacy_file)
    assert len(deleter_calls) == 1
    assert not legacy_file.exists()
    assert verify_shadow_promotion_receipt(receipt) == (True, "verified")
