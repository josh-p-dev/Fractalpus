"""Behavioral tests for anytime-valid BAI racing in specialist auto-evolution.

Proves:
1. Anytime-valid BAI racing (``race_specialist_variants`` & ``NormalMixtureBAIRacer``)
   eliminates dominated role/prompt/toolset variants early on real holdout metrics
   and promotes ONLY statistically verified winners.
2. Unseparated, noisy, or insufficient holdout metrics never prematurely promote.
3. Dominated variants receive structured Reason+Expiry retirement receipts
   (``BAIRetirementReceiptV1``) with valid ISO-8601 future ``expiry_utc``,
   statistical evidence, and tamper-evident 64-char hex ``receipt_sha256``.
4. ``evolve_specialist_variants_with_bai`` races variants, retires dominated ones
   with Reason+Expiry receipts (logging to ``negative_ledger`` when ``store`` is
   supplied), and promotes only statistically verified winners.
5. Live ``SpecializationStore`` + ``evolve_store_live`` entrypoint runs anytime-valid
   BAI racing over competing overlays in the same ``(base_role, domain)``.
6. Zero invented concurrency caps (``INVENTED_CAP``) in ``auto_evolver.py`` and
   ``bai_racing.py``.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.specialization import SpecializationStore, evolve_store_live
from fractalpus.specialization.auto_evolver import evolve_specialist_variants_with_bai
from fractalpus.specialization.bai_racing import (
    BAIRetirementReceiptV1,
    NormalMixtureBAIRacer,
    race_specialist_variants,
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_INVENTED_CAP_RE = re.compile(r"\b(HARD_CAP_\w*|MAX_WORKERS|MAX_TABS|clamp_\w*_concurrency)\b")


def _parse_iso_utc(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _assert_valid_retirement_receipt(
    receipt: dict,
    *,
    expected_ttl_days: int,
    expected_reasons: set[str],
) -> None:
    assert receipt["reason"] in expected_reasons
    recorded_dt = _parse_iso_utc(receipt["recorded_utc"])
    expiry_dt = _parse_iso_utc(receipt["expiry_utc"])
    assert expiry_dt > recorded_dt
    assert expiry_dt - recorded_dt == timedelta(days=expected_ttl_days)
    assert receipt["ttl_days"] == expected_ttl_days

    assert float(receipt["separation_margin"]) > 0.0
    assert isinstance(receipt["arm_mean"], float)
    assert int(receipt["arm_n"]) >= 1
    assert float(receipt["arm_width"]) >= 0.0
    assert isinstance(receipt["leader_arm_id"], str) and receipt["leader_arm_id"]
    assert isinstance(receipt["leader_mean"], float)
    assert int(receipt["leader_n"]) >= 1
    assert float(receipt["leader_width"]) >= 0.0
    assert float(receipt["leader_mean"]) > float(receipt["arm_mean"])
    assert 0.0 < float(receipt["alpha"]) < 1.0
    assert 0.0 < float(receipt["delta_prime"]) < 1.0
    assert _SHA256_HEX_RE.match(str(receipt["receipt_sha256"]))

    round_tripped = BAIRetirementReceiptV1.from_dict(receipt)
    assert round_tripped.arm_id == receipt["arm_id"]
    assert round_tripped.receipt_sha256 == receipt["receipt_sha256"]


def test_race_specialist_variants_eliminates_dominated_early_and_promotes_verified_winner() -> None:
    # Clearly separated holdout metrics across 3 role/prompt/toolset variants.
    n_holdout = 60
    variant_scores = {
        "builder_prompt_v1_strict_ast": [0.94, 0.96, 0.95, 0.93, 0.97, 0.95] * (n_holdout // 6),
        "builder_prompt_v2_verbose": [0.45, 0.42, 0.48, 0.44, 0.46, 0.45] * (n_holdout // 6),
        "builder_toolset_v3_minimal": [0.22, 0.18, 0.25, 0.20, 0.21, 0.24] * (n_holdout // 6),
    }
    total_available = sum(len(v) for v in variant_scores.values())

    result = race_specialist_variants(
        variant_scores,
        sigma=0.15,
        alpha=0.05,
        ttl_days=21,
        now_utc="2026-12-30T12:00:00Z",
    )

    assert result["verified"] is True
    assert result["winner_arm_id"] == "builder_prompt_v1_strict_ast"
    assert result["stopped"] is True
    assert result["evaluations_used"] < total_available
    assert set(result["eliminated_arms"]) == {
        "builder_prompt_v2_verbose",
        "builder_toolset_v3_minimal",
    }
    assert result["active_arms"] == ["builder_prompt_v1_strict_ast"]
    assert result["promotion_verdict"]["verified"] is True
    assert result["promotion_verdict"]["winner_arm_id"] == "builder_prompt_v1_strict_ast"
    assert float(result["promotion_verdict"]["separation_margin"]) > 0.0

    receipts = result["retirement_receipts"]
    assert len(receipts) == 2
    for receipt in receipts:
        _assert_valid_retirement_receipt(
            receipt,
            expected_ttl_days=21,
            expected_reasons={"bai_anytime_valid_dominated"},
        )


def test_normal_mixture_bai_racer_verify_promotion_and_placebo_retirement_receipt() -> None:
    placebo_id = "placebo_baseline|a_2|placebo"
    weak_id = "weak_prompt|a_2|python_testing"
    racer = NormalMixtureBAIRacer(
        [weak_id],
        sigma=0.15,
        alpha=0.05,
        placebo_arm_id=placebo_id,
        enforce_placebo=True,
    )

    # Placebo clearly outperforms the weak variant on holdout metrics.
    for _ in range(30):
        racer.record(placebo_id, 0.90)
        if weak_id in racer.active_arms:
            racer.record(weak_id, 0.15)
        if racer.winner is not None:
            break

    assert weak_id in racer.eliminated_arms
    # Placebo itself must NEVER be promoted as a verified specialist winner.
    verdict = racer.verify_winner_promotion(min_observations=1, now_utc="2026-12-30T12:00:00Z")
    assert verdict.verified is False
    assert verdict.reason == "winner_is_placebo"

    receipts = racer.build_retirement_receipts(ttl_days=14, now_utc="2026-12-30T12:00:00Z")
    assert len(receipts) == 1
    _assert_valid_retirement_receipt(
        receipts[0].to_dict(),
        expected_ttl_days=14,
        expected_reasons={"bai_beaten_by_placebo"},
    )
    assert receipts[0].beaten_by_placebo is True


def test_unseparated_or_insufficient_holdout_metrics_never_prematurely_promote() -> None:
    # Overlapping noisy scores: neither variant separates under anytime-valid CS.
    noisy_scores = {
        "variant_a": [0.70, 0.62, 0.78, 0.65, 0.74, 0.68, 0.71, 0.69],
        "variant_b": [0.69, 0.75, 0.64, 0.72, 0.66, 0.73, 0.68, 0.70],
    }
    res_noisy = race_specialist_variants(
        noisy_scores,
        sigma=0.25,
        alpha=0.05,
        now_utc="2026-12-30T12:00:00Z",
    )
    assert res_noisy["verified"] is False
    assert res_noisy["winner_arm_id"] is None
    assert res_noisy["eliminated_arms"] == []
    assert res_noisy["retirement_receipts"] == []

    # Insufficient observations relative to min_observations blocks promotion.
    short_scores = {
        "variant_strong": [0.99, 0.98, 0.99, 0.97],
        "variant_weak": [0.05, 0.04, 0.06, 0.05],
    }
    res_short = race_specialist_variants(
        short_scores,
        sigma=0.10,
        alpha=0.05,
        min_observations=20,
        now_utc="2026-12-30T12:00:00Z",
    )
    assert res_short["verified"] is False
    assert res_short["winner_arm_id"] is None


def test_evolve_specialist_variants_with_bai_promotes_winner_and_logs_negative_ledger(
    tmp_path: Path,
) -> None:
    store = SpecializationStore(store_dir=tmp_path / "spec_store")
    variants = [
        {
            "variant_id": "var_ast_tools",
            "base_role": "builder",
            "prompt": "Use AST-aware edits with strict type checks.",
            "toolset": ["ast_edit", "pytest"],
            "state": "PROPOSED",
        },
        {
            "variant_id": "var_naive_regex",
            "base_role": "builder",
            "prompt": "Use broad regex replacements.",
            "toolset": ["regex_edit"],
            "state": "PROPOSED",
        },
    ]
    holdout_metrics = {
        "var_ast_tools": [0.95, 0.94, 0.96, 0.93, 0.97, 0.95] * 6,
        "var_naive_regex": [0.25, 0.28, 0.22, 0.30, 0.24, 0.26] * 6,
    }

    res = evolve_specialist_variants_with_bai(
        variants,
        holdout_metrics,
        store=store,
        sigma=0.15,
        ttl_days=14,
        now_utc="2026-12-30T12:00:00Z",
    )

    assert res["verified"] is True
    assert res["winner_id"] == "var_ast_tools"
    assert res["promoted_ids"] == ["var_ast_tools"]
    assert res["retired_ids"] == ["var_naive_regex"]
    assert len(res["retirement_receipts"]) == 1
    _assert_valid_retirement_receipt(
        res["retirement_receipts"][0],
        expected_ttl_days=14,
        expected_reasons={"bai_anytime_valid_dominated"},
    )

    by_id = {v["variant_id"]: v for v in res["variants"]}
    assert by_id["var_ast_tools"]["state"] == "ACTIVE"
    assert by_id["var_ast_tools"]["evidence_basis"] == "bai_anytime_valid_racing"
    assert by_id["var_ast_tools"]["bai_promotion_verdict"]["verified"] is True

    assert by_id["var_naive_regex"]["state"] == "RETIRED"
    assert "bai_retirement_receipt" in by_id["var_naive_regex"]
    assert by_id["var_naive_regex"]["expiry_utc"] == res["retirement_receipts"][0]["expiry_utc"]

    neg_entries = store.load_negative_ledger()
    assert any(
        "var_naive_regex" in str(e.get("cluster_key", ""))
        and e.get("reason") == "bai_anytime_valid_dominated"
        and e.get("expiry_utc") == res["retirement_receipts"][0]["expiry_utc"]
        for e in neg_entries
    )


def test_evolve_specialist_variants_with_bai_does_not_promote_unseparated() -> None:
    variants = [
        {"variant_id": "v1", "base_role": "verifier", "state": "PROPOSED"},
        {"variant_id": "v2", "base_role": "verifier", "state": "PROPOSED"},
    ]
    holdout_metrics = {
        "v1": [0.70, 0.72, 0.68, 0.71, 0.69],
        "v2": [0.71, 0.69, 0.72, 0.68, 0.70],
    }
    res = evolve_specialist_variants_with_bai(
        variants,
        holdout_metrics,
        sigma=0.25,
        now_utc="2026-12-30T12:00:00Z",
    )
    assert res["verified"] is False
    assert res["winner_id"] is None
    assert res["promoted_ids"] == []
    assert all(v["state"] == "PROPOSED" for v in res["variants"])


def test_evolve_store_live_runs_bai_racing_over_competing_overlays(tmp_path: Path) -> None:
    store = SpecializationStore(store_dir=tmp_path / "live_store")

    # Seed two competing PROPOSED overlays in the same (base_role, domain).
    overlays = [
        {
            "overlay_id": "ov_builder_python_winner",
            "base_role_affinity": "builder",
            "base_role": "builder",
            "applicability_task_families": ["python_backend"],
            "task_families": ["python_backend"],
            "non_applicability_bounds": ["Do not apply outside python_backend."],
            "instructions": (
                "Write typed Python modules with focused pytest unit tests and verify "
                "every behavioral invariant with concrete command receipts."
            ),
            "reason": "Candidate A for python_backend",
            "expiry_utc": "2027-01-30T00:00:00Z",
            "version": "1.0",
            "state": "PROPOSED",
            "updated_utc": "2026-12-30T00:00:00Z",
        },
        {
            "overlay_id": "ov_builder_python_dominated",
            "base_role_affinity": "builder",
            "base_role": "builder",
            "applicability_task_families": ["python_backend"],
            "task_families": ["python_backend"],
            "non_applicability_bounds": ["Do not apply outside python_backend."],
            "instructions": (
                "Skip intermediate type checks and rely on ad-hoc manual smoke checks "
                "for python_backend edits."
            ),
            "reason": "Candidate B for python_backend",
            "expiry_utc": "2027-01-30T00:00:00Z",
            "version": "1.0",
            "state": "PROPOSED",
            "updated_utc": "2026-12-30T00:00:00Z",
        },
    ]
    store.save_overlays_jsonl(overlays)

    # Record real holdout outcomes for both competing overlays.
    from fractalpus.specialization._storage import _locked_append_jsonl

    for i in range(30):
        _locked_append_jsonl(
            store.outcomes_path,
            {
                "event_id": f"win_{i}",
                "role_id": "builder",
                "task_family": "python_backend",
                "overlay_ids": ["ov_builder_python_winner"],
                "verified": True,
                "holdout_score": 0.95 if i % 2 == 0 else 0.93,
                "recorded_utc": "2026-12-30T10:00:00Z",
            },
        )
        _locked_append_jsonl(
            store.outcomes_path,
            {
                "event_id": f"lose_{i}",
                "role_id": "builder",
                "task_family": "python_backend",
                "overlay_ids": ["ov_builder_python_dominated"],
                "verified": False,
                "holdout_score": 0.18 if i % 2 == 0 else 0.22,
                "recorded_utc": "2026-12-30T10:00:00Z",
            },
        )

    result = evolve_store_live(
        store,
        now_utc="2026-12-30T12:00:00Z",
        ttl_days=14,
    )

    bai_summary = result["bai_racing"]
    assert bai_summary["races_run"] >= 1
    assert "ov_builder_python_winner" in bai_summary["verified_winners"]
    assert "ov_builder_python_dominated" in bai_summary["retired_variants"]
    assert len(bai_summary["retirement_receipts"]) >= 1
    _assert_valid_retirement_receipt(
        bai_summary["retirement_receipts"][0],
        expected_ttl_days=14,
        expected_reasons={"bai_anytime_valid_dominated"},
    )

    persisted = {ov["overlay_id"]: ov for ov in store.load_overlays_jsonl()}
    winner_ov = persisted["ov_builder_python_winner"]
    dominated_ov = persisted["ov_builder_python_dominated"]

    assert winner_ov["state"] == "ACTIVE"
    assert winner_ov["evidence_basis"] == "bai_anytime_valid_racing"
    assert winner_ov["bai_promotion_verdict"]["verified"] is True

    assert dominated_ov["state"] == "RETIRED"
    assert "bai_retirement_receipt" in dominated_ov
    assert dominated_ov["expiry_utc"] == bai_summary["retirement_receipts"][0]["expiry_utc"]
    assert "bai_anytime_valid_dominated" in str(dominated_ov["reason"])

    neg_entries = store.load_negative_ledger()
    assert any(
        "ov_builder_python_dominated" in str(e.get("cluster_key", ""))
        for e in neg_entries
    )


def test_zero_invented_concurrency_caps_in_bai_and_auto_evolver() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "fractalpus" / "specialization" / "bai_racing.py",
        repo_root / "fractalpus" / "specialization" / "auto_evolver.py",
    ]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        matches = _INVENTED_CAP_RE.findall(text)
        assert matches == [], f"Invented concurrency cap tokens found in {path.name}: {matches}"
