"""Behavioral edge tests for evolve_calibration and federated_tablets hardening."""

from __future__ import annotations

import math

import pytest

from fractalpus.evolve_calibration import (
    CalibrationStatus,
    CalibrationStore,
    OutcomeLabel,
    brier_score,
    check_saturation_confidence,
    ece_10bin,
    evaluate_paired_eprocess,
    fit_bradley_terry_elo,
    fit_irt_2pl,
)
from fractalpus.federated_tablets import (
    AirgapExportBlockedError,
    FederatedBundle,
    FederatedRegistry,
    HygieneViolationError,
    IntegrityError,
    PublisherKeyring,
    VerificationResult,
    assert_tablet_export_allowed,
    canonical_json_bytes,
    compute_bundle_id,
    scan_bundle_hygiene,
    verify_bundle_integrity,
    verify_downstream_activation_gate,
)


def _make_tablet_bundle(*, created_utc: str = "2026-01-01T00:00:00Z", expiry_utc: str = "2027-01-01T00:00:00Z") -> FederatedBundle:
    return FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="pub-test",
        reason="edge-test",
        created_utc=created_utc,
        expiry_utc=expiry_utc,
        scope_tags=("calibration",),
        payload={
            "rule_id": "rule-1",
            "statement": "Finite calibration bounds prevent NaN propagation.",
            "mechanism": "math.isfinite guards on inputs.",
            "counterexamples": [],
            "verifier_suite": [{"name": "finite_check"}],
            "domain_tags": ["calibration"],
        },
    )


class TestEvolveCalibrationEdges:
    def test_evaluate_paired_eprocess_rejects_invalid_params(self) -> None:
        outcomes = [(True, False, False)] * 3
        for bad_alpha in (0.0, 1.0, -0.1, float("nan"), float("inf"), True):
            with pytest.raises(ValueError):
                evaluate_paired_eprocess(outcomes, alpha=bad_alpha)  # type: ignore[arg-type]
        for bad_p1 in (0.5, 1.0, 0.2, float("nan"), float("inf"), False):
            with pytest.raises(ValueError):
                evaluate_paired_eprocess(outcomes, p1=bad_p1)  # type: ignore[arg-type]

    def test_evaluate_paired_eprocess_happy_path(self) -> None:
        verdict = evaluate_paired_eprocess([(True, False, False)] * 12)
        assert math.isfinite(verdict.e_value)
        assert math.isfinite(verdict.demotion_e_value)
        assert math.isfinite(verdict.p_anytime)
        assert verdict.wins == 12
        assert verdict.losses == 0

    def test_fit_irt_2pl_rejects_non_finite_and_invalid_hyperparams(self) -> None:
        obs = [("a1", "s1", 1.0), ("a2", "s1", 0.0)]
        with pytest.raises(ValueError):
            fit_irt_2pl([("a1", "s1", float("nan"))])
        with pytest.raises(ValueError):
            fit_irt_2pl([("a1", "s1", float("inf"))])
        with pytest.raises(ValueError):
            fit_irt_2pl([("a1", "s1", 1.5)])
        with pytest.raises(ValueError):
            fit_irt_2pl([("a1", "s1", -0.1)])
        with pytest.raises(ValueError):
            fit_irt_2pl(obs, max_iter=0)
        with pytest.raises(ValueError):
            fit_irt_2pl(obs, max_iter=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            fit_irt_2pl(obs, tol=float("nan"))
        with pytest.raises(ValueError):
            fit_irt_2pl(obs, lr=0.0)
        with pytest.raises(ValueError):
            fit_irt_2pl(obs, l2_reg=-0.01)
        with pytest.raises(ValueError):
            fit_irt_2pl(obs, min_discrimination=2.0, max_discrimination=1.0)

    def test_fit_irt_2pl_happy_path(self) -> None:
        res = fit_irt_2pl(
            [
                ("strong", "easy", True),
                ("strong", "hard", True),
                ("weak", "easy", True),
                ("weak", "hard", False),
            ]
        )
        assert res.arm_abilities["strong"] > res.arm_abilities["weak"]
        assert all(math.isfinite(v) for v in res.arm_abilities.values())
        assert all(math.isfinite(v) for v in res.suite_difficulties.values())
        assert all(math.isfinite(v) for v in res.suite_discriminations.values())

    def test_fit_bradley_terry_elo_rejects_bad_scores_and_params(self) -> None:
        with pytest.raises(ValueError):
            fit_bradley_terry_elo([("a", "b", float("nan"))])
        with pytest.raises(ValueError):
            fit_bradley_terry_elo([("a", "b", float("inf"))])
        with pytest.raises(ValueError):
            fit_bradley_terry_elo([("a", "b", 1.2)])
        with pytest.raises(ValueError):
            fit_bradley_terry_elo([("a", "b", -0.2)])
        with pytest.raises(ValueError):
            fit_bradley_terry_elo([("a", "b", True)])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            fit_bradley_terry_elo([("a", "b")], max_iter=0)
        with pytest.raises(ValueError):
            fit_bradley_terry_elo([("a", "b")], scale=0.0)
        with pytest.raises(ValueError):
            fit_bradley_terry_elo([("a", "b")], base_elo=float("nan"))

    def test_fit_bradley_terry_elo_happy_path(self) -> None:
        res = fit_bradley_terry_elo([("a", "b"), ("a", "b"), ("b", "a", 0.5)])
        assert res.ratings["a"] > res.ratings["b"]
        assert all(math.isfinite(v) for v in res.ratings.values())

    def test_check_saturation_confidence_rejects_nan_and_bool(self) -> None:
        with pytest.raises(ValueError):
            check_saturation_confidence(True, 10)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            check_saturation_confidence(5, False)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            check_saturation_confidence(5, 10, threshold=float("nan"))
        with pytest.raises(ValueError):
            check_saturation_confidence(5, 10, threshold=1.5)
        with pytest.raises(ValueError):
            check_saturation_confidence(5, 10, discrimination=float("nan"))
        with pytest.raises(ValueError):
            check_saturation_confidence(5, 10, min_discrimination=-0.1)

    def test_check_saturation_confidence_happy_path(self) -> None:
        res = check_saturation_confidence(98, 100, threshold=0.90)
        assert res.saturated is True
        assert res.rate_saturated is True
        assert 0.0 <= res.wilson_lower <= res.wilson_upper <= 1.0

    def test_brier_and_ece_reject_non_finite(self) -> None:
        with pytest.raises(ValueError):
            brier_score([float("nan")], [1])
        with pytest.raises(ValueError):
            ece_10bin([float("inf")], [1])

    def test_calibration_store_flags_nan_suspicious(self, tmp_path) -> None:
        store = CalibrationStore(tmp_path / "cal.jsonl", min_samples=2)
        rec = store.record("eval-1", "out", float("nan"), OutcomeLabel.TP)
        assert rec.status == CalibrationStatus.SUSPICIOUS
        assert store.load_records(include_suspicious=False) == []
        loaded = store.load_records(include_suspicious=True)
        assert len(loaded) == 1
        assert math.isnan(loaded[0].confidence)


class TestFederatedTabletsEdges:
    def test_canonical_json_rejects_nan(self) -> None:
        with pytest.raises(IntegrityError):
            canonical_json_bytes({"score": float("nan")})

    def test_compute_bundle_id_deterministic(self) -> None:
        assert compute_bundle_id({"b": 2, "a": 1}) == compute_bundle_id({"a": 1, "b": 2})

    def test_tampered_bundle_id_rejected(self) -> None:
        bundle = _make_tablet_bundle()
        bundle.payload["statement"] = "tampered"
        with pytest.raises(IntegrityError, match="bundle_id mismatch"):
            verify_bundle_integrity(bundle)

    def test_signature_roundtrip_and_tamper_rejection(self) -> None:
        keyring = PublisherKeyring({"k1": b"super-secret-test-key"})
        bundle = _make_tablet_bundle()
        signed = keyring.sign_bundle(bundle, "k1")
        verify_bundle_integrity(signed, keyring=keyring, require_signature=True)
        assert keyring.verify_signature(signed) is True

        wrong_keyring = PublisherKeyring({"k1": b"different-test-key"})
        assert wrong_keyring.verify_signature(signed) is False
        with pytest.raises(IntegrityError):
            verify_bundle_integrity(signed, keyring=wrong_keyring, require_signature=True)

    def test_airgap_export_gate_fails_closed(self) -> None:
        with pytest.raises(AirgapExportBlockedError):
            assert_tablet_export_allowed({})
        with pytest.raises(AirgapExportBlockedError):
            assert_tablet_export_allowed(
                {"privacy": {"airgap_mode": True}, "federated_tablets": {"export_enabled": True}}
            )
        assert_tablet_export_allowed({"federated_tablets": {"export_enabled": True}})

    def test_hygiene_scan_blocks_local_path(self) -> None:
        fake_path = "C" + ":\\" + "Users" + "\\" + "alice" + "\\secret.txt"
        violations = scan_bundle_hygiene({"note": fake_path})
        assert any(v.code == "windows_local_path" for v in violations)

        bundle = _make_tablet_bundle()
        bundle.payload["statement"] = fake_path
        registry = FederatedRegistry()
        with pytest.raises(HygieneViolationError):
            registry.import_bundle(bundle.to_dict())

    def test_registry_supersession_and_happy_path(self) -> None:
        def _ok_verifier(b: FederatedBundle) -> VerificationResult:
            return VerificationResult(passed=True, witness={"rule": b.payload["rule_id"]})

        registry = FederatedRegistry(tablet_verifier=_ok_verifier)
        b1 = _make_tablet_bundle()
        rec1 = registry.import_bundle(b1, now_utc="2026-06-01T00:00:00Z")
        assert rec1.trust_tier == "locally_verified"

        b2 = FederatedBundle.create(
            artifact_type="knowledge_tablet",
            publisher_id="pub-test",
            reason="update",
            created_utc="2026-02-01T00:00:00Z",
            expiry_utc="2027-02-01T00:00:00Z",
            scope_tags=("calibration",),
            supersedes_bundle_id=b1.bundle_id,
            payload=b1.payload,
        )
        rec2 = registry.import_bundle(b2, now_utc="2026-06-01T00:00:00Z")
        assert rec2.trust_tier == "locally_verified"
        assert registry.get_record(b1.bundle_id).trust_tier == "superseded"  # type: ignore[union-attr]

    def test_activation_gate_rejects_invalid_now_utc_and_nan_witness(self) -> None:
        bundle = _make_tablet_bundle()
        receipt = verify_downstream_activation_gate(
            bundle,
            now_utc="not-a-timestamp",
            enforce_latency_budget=False,
        )
        assert receipt.allowed is False
        assert any(v["code"] == "invalid_now_utc" for v in receipt.violations)

        bundle_with_bad_witness = bundle.to_dict()
        bundle_with_bad_witness["ast_witnesses"] = [
            {
                "body": {"op": "const", "value": 1.0},
                "env": {},
                "expected": float("nan"),
                "tol": 1e-6,
            }
        ]
        # Re-hash isn't even needed to confirm the witness violation fires fail-closed.
        receipt2 = verify_downstream_activation_gate(
            bundle_with_bad_witness,
            now_utc="2026-06-01T00:00:00Z",
            enforce_latency_budget=False,
        )
        assert receipt2.allowed is False
        assert any(
            v["code"]
            in (
                "invalid_witness_expected",
                "invalid_witness_tolerance",
                "witness_replay_failed",
                "integrity_error",
            )
            for v in receipt2.violations
        )
