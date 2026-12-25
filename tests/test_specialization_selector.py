"""Unit tests for fractalpus.topology_ledger and fractalpus.specialization_selector."""

from __future__ import annotations

import json
import math
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from fractalpus.specialization_selector import (
    DEFAULT_ABSTAIN_THRESHOLD,
    MAX_RATIONALE_CHARS,
    RoleOutcomeEventV1,
    RoleScorecardV1,
    SelectionCandidateV1,
    SelectionReceiptV1,
    SpecializationStore,
    compute_brier_score,
    compute_dylan_importance,
    compute_ece_10bin,
    select_specialist,
    wilson_ci_95,
)
from fractalpus.topology_ledger import (
    ALLOWED_FEATURE_FIELDS,
    FORBIDDEN_LEAKAGE_FIELDS,
    MIN_CALIBRATED_SAMPLES,
    TOPOLOGIES,
    VALID_RISKS,
    LeakageError,
    append_ledger_record,
    canonical_json_sha256,
    read_ledger_records,
    validate_dispatch_features,
    validate_ledger_file,
    verify_split_isolation,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_candidate_spec(
    role: str = "parser_specialist",
    *,
    overlay_ids: tuple[str, ...] = ("ov-parser",),
    task_families: tuple[str, ...] = ("parsing",),
    keywords: tuple[str, ...] = ("ast", "parser", "lexer", "grammar", "syntax", "token"),
    status: str = "active",
    non_applicability_bounds: tuple[str, ...] = (),
    base_prior: float = 0.65,
    native_agent_type: str = "self",
) -> dict[str, Any]:
    return {
        "role": role,
        "overlay_ids": list(overlay_ids),
        "task_families": list(task_families),
        "keywords": list(keywords),
        "tags": list(keywords),
        "status": status,
        "non_applicability_bounds": list(non_applicability_bounds),
        "base_prior": base_prior,
        "native_agent_type": native_agent_type,
        "prompt_sha256": "a" * 64,
    }


def _make_scorecard(
    role_id: str = "parser_specialist",
    *,
    task_family: str = "parsing",
    n_attempts: int = 20,
    n_verified: int = 16,
    mean_token_cost: float = 0.04,
    **extra: object,
) -> RoleScorecardV1:
    return RoleScorecardV1(
        role_id=role_id,
        task_family=task_family,
        n_attempts=n_attempts,
        n_verified=n_verified,
        mean_token_cost=mean_token_cost,
        **extra,
    )


def _make_selection_candidate(
    role: str = "parser_specialist",
    *,
    eligible: bool = True,
    reject_reason: str = "",
) -> SelectionCandidateV1:
    return SelectionCandidateV1(
        role=role,
        overlay_ids=("ov-parser",),
        fit_score=0.82,
        prior_outcome_score=0.75,
        dylan_importance=0.35,
        uncertainty=0.18,
        combined_score=0.80,
        eligible=eligible,
        reject_reason=reject_reason,
    )


# ---------------------------------------------------------------------------
# Constants & contract sanity
# ---------------------------------------------------------------------------


def test_module_constants() -> None:
    assert DEFAULT_ABSTAIN_THRESHOLD == 0.55
    assert MAX_RATIONALE_CHARS == 400
    assert MIN_CALIBRATED_SAMPLES == 10
    assert issubclass(LeakageError, ValueError)
    assert isinstance(TOPOLOGIES, (list, tuple, set, frozenset)) and len(TOPOLOGIES) > 0
    assert isinstance(ALLOWED_FEATURE_FIELDS, (set, frozenset)) and len(ALLOWED_FEATURE_FIELDS) > 0
    assert isinstance(FORBIDDEN_LEAKAGE_FIELDS, (set, frozenset))
    for field in ("winner", "elapsed_seconds", "merged", "first_pass_ci", "rework_rounds", "reward_scalar"):
        assert field in FORBIDDEN_LEAKAGE_FIELDS
    assert isinstance(VALID_RISKS, (set, frozenset, list, tuple)) and len(VALID_RISKS) > 0


# ---------------------------------------------------------------------------
# topology_ledger tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "forbidden_key",
    ["winner", "elapsed_seconds", "merged", "first_pass_ci", "rework_rounds", "reward_scalar"],
)
def test_validate_dispatch_features_rejects_forbidden_top_level(forbidden_key: str) -> None:
    with pytest.raises(LeakageError):
        validate_dispatch_features({"files": 2, forbidden_key: "leaked"}, context="predict")


def test_validate_dispatch_features_rejects_forbidden_nested_dict_and_list() -> None:
    with pytest.raises(LeakageError):
        validate_dispatch_features(
            {"meta": {"nested": {"winner": "agent_a"}}},
            context="predict",
            allow_extra=True,
        )
    with pytest.raises(LeakageError):
        validate_dispatch_features(
            {"items": [{"ok": True}, {"elapsed_seconds": 12.3}]},
            context="predict",
            allow_extra=True,
        )


def test_verify_split_isolation_detects_overlap_and_passes_disjoint() -> None:
    train = [
        {"task_id": "t1", "ticket_id": "k1", "signature": "sig-1"},
        {"task_id": "t2", "ticket_id": "k2", "signature": "sig-2"},
    ]
    disjoint_holdout = [
        {"task_id": "t3", "ticket_id": "k3", "signature": "sig-3"},
    ]
    ok, overlaps = verify_split_isolation(train, disjoint_holdout)
    assert ok is True
    assert overlaps == []

    for key, val in (("task_id", "t1"), ("ticket_id", "k2"), ("signature", "sig-1")):
        holdout = [{"task_id": "t99", "ticket_id": "k99", "signature": "sig-99", key: val}]
        ok, overlaps = verify_split_isolation(train, holdout)
        assert ok is False
        assert len(overlaps) > 0


def test_ledger_append_read_validate_roundtrip(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.jsonl"
    rec1 = {"task_id": "t1", "features": {"files": 1}}
    rec2 = {"task_id": "t2", "features": {"files": 3}}

    out1 = append_ledger_record(ledger_path, rec1)
    out2 = append_ledger_record(ledger_path, rec2)
    assert isinstance(out1, dict)
    assert isinstance(out2, dict)

    loaded = read_ledger_records(ledger_path)
    assert len(loaded) == 2
    assert loaded[0]["task_id"] == "t1"
    assert loaded[1]["task_id"] == "t2"

    report = validate_ledger_file(ledger_path)
    assert report["ok"] is True
    assert report["count"] == 2
    assert report["errors"] == []


def test_ledger_malformed_json_reports_line_number(tmp_path: Path) -> None:
    ledger_path = tmp_path / "bad_ledger.jsonl"
    ledger_path.write_text('{"task_id": "t1"}\n{not valid json\n', encoding="utf-8")

    with pytest.raises(ValueError, match="2"):
        read_ledger_records(ledger_path)

    report = validate_ledger_file(ledger_path)
    assert report["ok"] is False
    assert len(report["errors"]) >= 1
    assert any("2" in err for err in report["errors"])


def test_canonical_json_sha256_is_key_order_invariant() -> None:
    h1 = canonical_json_sha256({"b": 2, "a": 1})
    h2 = canonical_json_sha256({"a": 1, "b": 2})
    assert h1 == h2
    assert len(h1) == 64


# ---------------------------------------------------------------------------
# DyLAN importance score tests
# ---------------------------------------------------------------------------


def test_dylan_importance_positive_negative_and_cost_efficiency() -> None:
    strong = _make_scorecard("strong", n_verified=18, n_attempts=20, mean_token_cost=0.05)
    weak = _make_scorecard("weak", n_verified=4, n_attempts=20, mean_token_cost=0.05)

    assert compute_dylan_importance(strong, baseline_pass_rate=0.5, baseline_cost_usd=0.05) > 0.0
    assert compute_dylan_importance(weak, baseline_pass_rate=0.5, baseline_cost_usd=0.05) < 0.0

    cheap = _make_scorecard("cheap", n_verified=16, n_attempts=20, mean_token_cost=0.02)
    pricey = _make_scorecard("pricey", n_verified=16, n_attempts=20, mean_token_cost=0.20)
    assert compute_dylan_importance(cheap, 0.5, 0.05) > compute_dylan_importance(pricey, 0.5, 0.05)


def test_dylan_importance_zero_cost_guard() -> None:
    zero_cost = _make_scorecard("free", n_verified=15, n_attempts=20, mean_token_cost=0.0)
    score = compute_dylan_importance(zero_cost, baseline_pass_rate=0.5, baseline_cost_usd=0.05)
    assert math.isfinite(score)


# ---------------------------------------------------------------------------
# Calibration metrics tests
# ---------------------------------------------------------------------------


def test_wilson_ci_95_bounds_and_monotonicity() -> None:
    assert wilson_ci_95(0, 0) == (0.0, 1.0)
    lo_all, hi_all = wilson_ci_95(10, 10)
    lo_none, hi_none = wilson_ci_95(0, 10)
    lo_mid, hi_mid = wilson_ci_95(5, 10)

    assert lo_all > 0.65 and hi_all == pytest.approx(1.0)
    assert lo_none == pytest.approx(0.0) and hi_none < 0.35
    assert lo_none < lo_mid < lo_all
    assert hi_none < hi_mid < hi_all


def test_compute_brier_score_values_and_bool_guard() -> None:
    perfect = [(1.0, True), (0.0, False)]
    worst = [(0.0, True), (1.0, False)]
    assert compute_brier_score(perfect) == pytest.approx(0.0)
    assert compute_brier_score(worst) == pytest.approx(1.0)

    with pytest.raises((TypeError, ValueError)):
        compute_brier_score([(0.5, 0.5)])  # type: ignore[list-item]


def test_compute_ece_10bin_values_and_bool_guard() -> None:
    exact = [(1.0, True), (0.0, False)]
    miscalibrated = [(0.9, False), (0.9, False), (0.1, True), (0.1, True)]
    assert compute_ece_10bin(exact) == pytest.approx(0.0)
    ece = compute_ece_10bin(miscalibrated)
    assert 0.0 < ece <= 1.0

    with pytest.raises((TypeError, ValueError)):
        compute_ece_10bin([(0.8, 0.5)])  # type: ignore[list-item]


# ---------------------------------------------------------------------------
# Live-Jev DI vs fallback telemetry tests
# ---------------------------------------------------------------------------


def test_jev_scorer_di_and_fallback_telemetry() -> None:
    candidates = [_make_candidate_spec("parser_specialist")]

    def working_scorer(_task_text: str, cand: dict[str, Any]) -> float:
        return 0.92 if cand.get("role") == "parser_specialist" else 0.20

    receipt_ok = select_specialist(
        task_text="Fix AST parser syntax error in lexer",
        task_family="parsing",
        candidates=candidates,
        jev_scorer=working_scorer,
        use_jev=True,
    )
    assert receipt_ok.scorer_backend == "jev_local"
    assert receipt_ok.fallback_reason == ""
    parser_cand = next(c for c in receipt_ok.candidates if c.role == "parser_specialist")
    assert parser_cand.fit_score == pytest.approx(0.92)

    def non_numeric_scorer(_task_text: str, _cand: dict[str, Any]) -> dict[str, float]:
        return {"parser_specialist": 0.92}

    receipt_bad_type = select_specialist(
        task_text="Fix AST parser syntax error in lexer",
        task_family="parsing",
        candidates=candidates,
        jev_scorer=non_numeric_scorer,
        use_jev=True,
    )
    assert receipt_bad_type.scorer_backend == "local_fallback"
    assert len(receipt_bad_type.fallback_reason) > 0

    def failing_scorer(*_args: object, **_kwargs: object) -> float:
        raise RuntimeError("jev backend unavailable")

    receipt_fail = select_specialist(
        task_text="Fix AST parser syntax error in lexer",
        task_family="parsing",
        candidates=candidates,
        jev_scorer=failing_scorer,
        use_jev=True,
    )
    assert receipt_fail.scorer_backend == "local_fallback"
    assert len(receipt_fail.fallback_reason) > 0

    receipt_offline = select_specialist(
        task_text="Fix AST parser syntax error in lexer",
        task_family="parsing",
        candidates=candidates,
        use_jev=False,
    )
    assert receipt_offline.scorer_backend == "local_fallback"
    assert len(receipt_offline.fallback_reason) > 0


# ---------------------------------------------------------------------------
# Negative controls: OOS abstention, wrong role, stale specialization
# ---------------------------------------------------------------------------


def test_oos_abstention_negative_control() -> None:
    candidates = [
        _make_candidate_spec(
            "parser_specialist",
            task_families=("parsing",),
            keywords=("ast", "parser", "lexer", "tokens"),
            base_prior=0.35,
        )
    ]
    receipt = select_specialist(
        task_text="Compose a quarterly marketing newsletter about ceramic pottery glazing",
        task_family="marketing",
        candidates=candidates,
        abstain_threshold=DEFAULT_ABSTAIN_THRESHOLD,
        generalist_role="coordinator",
    )
    assert receipt.abstained_to_generalist is True
    assert receipt.chosen_role == "coordinator"
    assert len(receipt.abstention_reason) > 0


def test_non_applicability_bounds_abstain_batch() -> None:
    candidates = [
        _make_candidate_spec(
            "sql_specialist",
            task_families=("database",),
            keywords=("sql", "schema", "query", "migration"),
            non_applicability_bounds=("binary", "video", "audio", "kubernetes", "terraform"),
        )
    ]
    oos_tasks = [
        "Transcode binary firmware image",
        "Render video frame pipeline",
        "Normalize audio waveform buffer",
        "Debug kubernetes ingress controller",
        "Refactor terraform state module",
    ]
    abstained = 0
    for text in oos_tasks:
        receipt = select_specialist(
            task_text=text,
            task_family="database",
            candidates=candidates,
            abstain_threshold=DEFAULT_ABSTAIN_THRESHOLD,
            generalist_role="coordinator",
        )
        if receipt.abstained_to_generalist:
            abstained += 1
    assert abstained / len(oos_tasks) >= 0.8


def test_wrong_role_scores_strictly_lower_than_matched_role() -> None:
    matched = _make_candidate_spec(
        "parser_specialist",
        task_families=("parsing",),
        keywords=("ast", "parser", "lexer", "tokens", "syntax", "grammar", "recursive", "descent"),
    )
    mismatched = _make_candidate_spec(
        "css_specialist",
        task_families=("styling",),
        keywords=("css", "flexbox", "grid", "layout", "typography", "animations"),
    )
    receipt = select_specialist(
        task_text="Fix AST parser token error in recursive descent grammar",
        task_family="parsing",
        candidates=[mismatched, matched],
        abstain_threshold=0.0,
    )
    assert receipt.chosen_role == "parser_specialist"
    scores = {c.role: c.combined_score for c in receipt.candidates}
    assert scores["parser_specialist"] > scores["css_specialist"]


def test_stale_specialization_is_ineligible_and_loses_or_abstains() -> None:
    stale = _make_candidate_spec("old_parser", status="superseded")
    expired = _make_candidate_spec("expired_parser", status="expired")
    active = _make_candidate_spec("active_parser", status="active")

    receipt_only_stale = select_specialist(
        task_text="Fix AST parser token error",
        task_family="parsing",
        candidates=[stale, expired],
        generalist_role="coordinator",
    )
    assert receipt_only_stale.abstained_to_generalist is True
    assert receipt_only_stale.chosen_role == "coordinator"
    assert all(not c.eligible for c in receipt_only_stale.candidates)

    receipt_with_active = select_specialist(
        task_text="Fix AST parser token error",
        task_family="parsing",
        candidates=[stale, expired, active],
        abstain_threshold=0.0,
    )
    assert receipt_with_active.chosen_role == "active_parser"
    by_role = {c.role: c for c in receipt_with_active.candidates}
    assert by_role["old_parser"].eligible is False
    assert by_role["expired_parser"].eligible is False
    assert by_role["active_parser"].eligible is True


# ---------------------------------------------------------------------------
# Rationale & prompt SHA256 invariants + zero leakage
# ---------------------------------------------------------------------------


def test_rationale_length_and_prompt_sha256_invariants() -> None:
    prompt_text = "System prompt for specialist dispatch v1.0"
    receipt = select_specialist(
        task_text="Fix AST parser token error " * 30,
        task_family="parsing",
        candidates=[_make_candidate_spec()],
        delivered_prompt_text=prompt_text,
    )
    assert len(receipt.rationale) <= MAX_RATIONALE_CHARS
    assert len(receipt.delivered_prompt_sha256) == 64


def test_select_specialist_zero_leakage_raises() -> None:
    with pytest.raises(LeakageError):
        select_specialist(
            task_text="Fix AST parser token error",
            task_family="parsing",
            candidates=[_make_candidate_spec()],
            task_features={"files": 2, "winner": "x"},
        )


# ---------------------------------------------------------------------------
# Frozen dataclass roundtrips & canonical_sha256 determinism
# ---------------------------------------------------------------------------


def test_dataclass_frozen_roundtrips_and_hashes() -> None:
    candidate = _make_selection_candidate()
    assert SelectionCandidateV1.from_dict(candidate.to_dict()) == candidate
    assert candidate.canonical_sha256() == SelectionCandidateV1.from_dict(candidate.to_dict()).canonical_sha256()
    with pytest.raises(FrozenInstanceError):
        candidate.role = "mutated"  # type: ignore[misc]

    scorecard = _make_scorecard()
    assert RoleScorecardV1.from_dict(scorecard.to_dict()) == scorecard
    assert scorecard.canonical_sha256() == RoleScorecardV1.from_dict(scorecard.to_dict()).canonical_sha256()

    receipt = select_specialist(
        task_text="Fix AST parser token error",
        task_family="parsing",
        candidates=[_make_candidate_spec()],
        outcome_link_id="link-1",
    )
    assert SelectionReceiptV1.from_dict(receipt.to_dict()) == receipt
    assert receipt.canonical_sha256() == SelectionReceiptV1.from_dict(receipt.to_dict()).canonical_sha256()

    event = RoleOutcomeEventV1(
        outcome_link_id="link-1",
        receipt_id=receipt.receipt_id,
        role_id="parser_specialist",
        task_family="parsing",
        verified_pass=True,
        token_cost_usd=0.03,
    )
    assert RoleOutcomeEventV1.from_dict(event.to_dict()) == event
    assert event.canonical_sha256() == RoleOutcomeEventV1.from_dict(event.to_dict()).canonical_sha256()


# ---------------------------------------------------------------------------
# Outcome ingestion loop & persistence across fresh SpecializationStore
# ---------------------------------------------------------------------------


def test_specialization_store_outcome_ingestion_persists_and_updates_posterior(tmp_path: Path) -> None:
    store_dir = tmp_path / "spec_store"
    store1 = SpecializationStore(store_dir)
    candidate = _make_candidate_spec("parser_specialist")

    receipt = select_specialist(
        task_text="Fix AST parser token error",
        task_family="parsing",
        candidates=[candidate],
        outcome_link_id="link-persist-1",
        abstain_threshold=0.0,
    )
    store1.record_selection_receipt(receipt)

    event = RoleOutcomeEventV1(
        outcome_link_id="link-persist-1",
        receipt_id=receipt.receipt_id,
        role_id="parser_specialist",
        task_family="parsing",
        verified_pass=True,
        first_pass_merge=True,
        ci_passed=True,
        independent_verifier_passed=True,
        token_cost_usd=0.02,
        predicted_confidence=receipt.confidence,
    )
    store1.ingest_outcome_event(event)

    # Fresh instance reloads persisted state from disk.
    store2 = SpecializationStore(store_dir)
    receipts = store2.load_receipts()
    outcomes = store2.load_outcomes()
    scorecards = store2.load_scorecards()

    assert len(receipts) == 1
    assert len(outcomes) == 1
    matching = [sc for sc in scorecards.values() if sc.role_id == "parser_specialist"]
    assert len(matching) == 1
    assert matching[0].n_attempts >= 1
    assert matching[0].n_verified >= 1

    # Verify JSON files written on disk are valid JSON.
    for path in store_dir.iterdir():
        if path.suffix == ".json":
            json.loads(path.read_text(encoding="utf-8"))

    next_receipt = select_specialist(
        task_text="Fix AST parser token error",
        task_family="parsing",
        candidates=[candidate],
        scorecards=scorecards,
        abstain_threshold=0.0,
    )
    assert next_receipt.chosen_role == "parser_specialist"


# ---------------------------------------------------------------------------
# P3A-05: Fail-closed SelectionReceiptV1 & SpecializationStore.load_receipts
# ---------------------------------------------------------------------------


def _valid_receipt_dict() -> dict[str, Any]:
    receipt = select_specialist(
        task_text="Fix AST parser token error",
        task_family="parsing",
        candidates=[_make_candidate_spec("parser_specialist")],
        outcome_link_id="link-valid-1",
        abstain_threshold=0.0,
    )
    return receipt.to_dict()


def test_selection_receipt_default_boundary_check_is_false_and_sha_present() -> None:
    bare = SelectionReceiptV1()
    assert bare.boundary_check_passed is False
    assert len(bare.receipt_sha256) == 64


def test_selection_receipt_from_dict_fail_closed_validation() -> None:
    # Empty dict and non-dict
    with pytest.raises(ValueError):
        SelectionReceiptV1.from_dict({})
    with pytest.raises(ValueError):
        SelectionReceiptV1.from_dict(None)  # type: ignore[arg-type]

    # Wrong schema_version
    bad_ver = _valid_receipt_dict()
    bad_ver["schema_version"] = "2.0"
    with pytest.raises(ValueError, match="schema_version"):
        SelectionReceiptV1.from_dict(bad_ver)

    # Missing receipt_sha256
    missing_sha = _valid_receipt_dict()
    del missing_sha["receipt_sha256"]
    with pytest.raises(ValueError, match="receipt_sha256"):
        SelectionReceiptV1.from_dict(missing_sha)

    # Tampered chosen_role
    tampered_role = _valid_receipt_dict()
    tampered_role["chosen_role"] = "forged_admin_role"
    with pytest.raises(ValueError, match="mismatch"):
        SelectionReceiptV1.from_dict(tampered_role)

    # Tampered confidence
    tampered_conf = _valid_receipt_dict()
    tampered_conf["confidence"] = 0.9999
    with pytest.raises(ValueError, match="mismatch"):
        SelectionReceiptV1.from_dict(tampered_conf)

    # Forged extra key
    extra_key = _valid_receipt_dict()
    extra_key["honesty_tier"] = "live_verified"
    with pytest.raises(ValueError, match="unknown"):
        SelectionReceiptV1.from_dict(extra_key)

    # Non-bool boundary_check_passed
    bad_bool = _valid_receipt_dict()
    bad_bool["boundary_check_passed"] = "true"
    with pytest.raises(ValueError, match="boundary_check_passed"):
        SelectionReceiptV1.from_dict(bad_bool)

    # NaN / out-of-range confidence
    for bad_conf in (math.nan, math.inf, -0.1, 1.5):
        bad_c = _valid_receipt_dict()
        bad_c["confidence"] = bad_conf
        with pytest.raises(ValueError, match="confidence"):
            SelectionReceiptV1.from_dict(bad_c)


def test_specialization_store_load_receipts_fails_closed(tmp_path: Path) -> None:
    store = SpecializationStore(tmp_path / "store")
    store.store_dir.mkdir(parents=True, exist_ok=True)

    # Corrupt JSONL
    store.receipts_path.write_text("{not json\n", encoding="utf-8")
    with pytest.raises(ValueError):
        store.load_receipts()

    # Unsigned (missing receipt_sha256)
    unsigned = _valid_receipt_dict()
    del unsigned["receipt_sha256"]
    store.receipts_path.write_text(json.dumps(unsigned) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="receipt_sha256"):
        store.load_receipts()

    # Tampered chosen_role
    tampered = _valid_receipt_dict()
    tampered["chosen_role"] = "tampered_role"
    store.receipts_path.write_text(json.dumps(tampered) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mismatch"):
        store.load_receipts()
