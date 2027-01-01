"""DE-2 (#8475): Live confirmatory execution, e >= 20 receipt, and holdout isolation tests."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from benchmarks.ouroboros_3arena import hidden_physics_arena as hpa
from benchmarks.ouroboros_3arena import league_runner as lr


def test_confirmatory_gate_receipt_live_vs_exploratory() -> None:
    """Live mode stamps confirmatory only when e_value >= 20; exploratory otherwise."""
    high_contrasts = {
        "B-A": {"e_value": 24.5, "threshold": 20.0, "rejected_null": True, "n": 30},
    }
    conf = lr.build_confirmatory_receipt(
        contrasts=high_contrasts,
        mode="live",
        dry_run=False,
        provenance="live_execution",
        seed=7,
    )
    assert conf["classification"] == "confirmatory"
    assert conf["provenance"] == "live_verified"
    assert conf["dry_run_guarded"] is False
    assert conf["e_value"] == pytest.approx(24.5)
    ok, reason = lr.verify_confirmatory_receipt(conf)
    assert ok, reason

    low_contrasts = {
        "B-A": {"e_value": 3.2, "threshold": 20.0, "rejected_null": False, "n": 10},
    }
    expl = lr.build_confirmatory_receipt(
        contrasts=low_contrasts,
        mode="live",
        dry_run=False,
        provenance="live_execution",
        seed=7,
    )
    assert expl["classification"] == "exploratory"
    assert expl["provenance"] == "live_verified"
    assert expl["dry_run_guarded"] is False
    ok_low, reason_low = lr.verify_confirmatory_receipt(expl)
    assert ok_low, reason_low


def test_dry_run_guard_refuses_confirmatory_even_with_high_e_value(
    tmp_path: Path,
) -> None:
    """Dry-run mode must cap classification and provenance at dry_run_only."""
    synthetic_high = {
        "B-A": {"e_value": 10_000.0, "threshold": 20.0, "rejected_null": True, "n": 50},
    }
    receipt = lr.build_confirmatory_receipt(
        contrasts=synthetic_high,
        mode="dry_run",
        dry_run=True,
        provenance="live_execution",
        seed=99,
    )
    assert receipt["classification"] == "dry_run_only"
    assert receipt["provenance"] == "dry_run_only"
    assert receipt["dry_run_guarded"] is True

    receipt_path = tmp_path / "receipt.json"
    rc = lr.main(
        [
            "--dry-run",
            "--no-ledger",
            "--seed",
            "42",
            "--workspace-root",
            str(tmp_path / "ws"),
            "--receipt-out",
            str(receipt_path),
        ]
    )
    assert rc == 0
    written = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert written["classification"] == "dry_run_only"
    assert written["provenance"] == "dry_run_only"
    assert written["dry_run_guarded"] is True
    ok, reason = lr.verify_confirmatory_receipt(written)
    assert ok, reason


def test_adversarial_coin_flip_never_triggers_confirmatory() -> None:
    """Deterministic 50/50 coin-flip outcomes stay bounded well below e=20."""
    for seed in (1, 7, 13, 42, 101):
        rng = random.Random(seed)
        acc = lr.SequentialEValueAccumulator(threshold=lr.CONFIRMATORY_E_THRESHOLD)
        for _ in range(200):
            acc.update_outcome(rng.random() < 0.5, null_prob=0.5, alt_prob=0.75)
        assert acc.e_value < lr.CONFIRMATORY_E_THRESHOLD
        assert acc.is_confirmatory is False


def test_tamper_evident_receipt_rejects_mutations() -> None:
    """Mutating e_value, classification, or provenance breaks receipt verification."""
    key = b"test-hmac-key"
    base = lr.build_confirmatory_receipt(
        contrasts={
            "B-A": {"e_value": 25.0, "threshold": 20.0, "rejected_null": True, "n": 30}
        },
        mode="live",
        dry_run=False,
        provenance="live_execution",
        seed=11,
        hmac_key=key,
    )
    assert lr.verify_confirmatory_receipt(base, hmac_key=key)[0] is True

    for field, bad_value in (
        ("e_value", 999.0),
        ("classification", "exploratory"),
        ("provenance", "synthetic_test"),
    ):
        tampered = dict(base)
        tampered[field] = bad_value
        ok, reason = lr.verify_confirmatory_receipt(tampered, hmac_key=key)
        assert ok is False, f"mutation of {field} was not rejected"
        assert "mismatch" in reason


def test_deterministic_holdout_seed_isolation(tmp_path: Path) -> None:
    """Holdout workspace hides ground truth and accurately grades submissions."""
    s1 = hpa.derive_holdout_seed(42)
    s2 = hpa.derive_holdout_seed(42)
    assert s1 == s2
    assert s1 != 42

    solver_dir = tmp_path / "solver"
    session = hpa.create_isolated_holdout_workspace(solver_dir, base_seed=42)
    assert session.holdout_seed == s1
    assert len(session.task_ids) > 0

    forbidden_keys = ("wave1_params", "expected", "ground_truth", "holdout_seed")
    seed_str = str(session.holdout_seed)
    for path in solver_dir.rglob("*"):
        if path.is_file():
            raw = path.read_text(encoding="utf-8")
            assert seed_str not in raw
            for key in forbidden_keys:
                assert f'"{key}"' not in raw

    # A bogus solution must fail grading.
    first_task = session.task_ids[0]
    bad = session.evaluate_submission(first_task, {"bogus": 123})
    assert bad["passed"] is False

    # Workspace evaluation with missing solution.json fails cleanly.
    ws_res = session.evaluate_workspace(solver_dir)
    assert ws_res["pass_rate"] == 0.0
