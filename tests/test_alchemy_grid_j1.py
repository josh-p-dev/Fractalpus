"""Tests for Epic J-1 (#366): AlchemyGrid-N benchmark & verification harness.

Covers:
1. World determinism & physical/algebraic invariants (I1/I2/I3), tech tree, successor shifts.
2. Artifact schema v1.0, canonical hashing, safe micro-DSL (9 ops), anti-self-certification.
3. Decoupled read-only Control-Standard Calibrator (admission, HMAC receipts, tamper rejection).
4. Bounded inheritance packing (BUDGET_TIERS, control modes) & memory-wipe isolation.
5. Statistical harness (bootstrap CI, exact/MC sign-flip permutation, Holm-Bonferroni, ablation).
6. End-to-end self-test & CLI determinism.
7. Static AST security and stdlib-only purity check on benchmarks/alchemy_grid.py.
"""

from __future__ import annotations

import ast
import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks import alchemy_grid as ag  # noqa: E402

MODULE_PATH = REPO_ROOT / "benchmarks" / "alchemy_grid.py"

EXPECTED_SHIFT_TYPES = ("phase_threshold", "catalyst_inversion", "modulus_shift")
EXPECTED_BUDGET_TIERS = (512, 2048, 8192)
ALL_DSL_OPS = (
    "react",
    "sweep_phase",
    "check_commutativity",
    "measure_conservation",
    "assert_eq",
    "assert_neq",
    "assert_regime_flip",
    "assert_gt",
    "assert_lt",
)


def _find_catalyst_pair(world: ag.AlchemyWorld, theta: float) -> tuple[str, str]:
    cat_el = world.catalyst_set[0]
    other_el = next(el for el in ag.ELEMENTS if el != cat_el)
    if world.react(cat_el, other_el, theta) != world.react(other_el, cat_el, theta):
        return cat_el, other_el
    for i, a in enumerate(ag.ELEMENTS):
        for b in ag.ELEMENTS[i + 1 :]:
            if world.react(a, b, theta) != world.react(b, a, theta):
                return a, b
    pytest.fail(f"No catalyst-active non-commutative pair found in world seed={world.seed}")


def _make_valid_tablet(
    artifact_id: str = "tab-valid-001",
    kind: str = "executable_probe",
    principle: str = "Dual-substrate valence is conserved modulo modulus across phase flips.",
    confidence_bounds: tuple[float, float] = (0.1, 0.9),
    token_cost: int = 32,
    probe_dsl: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if probe_dsl is None:
        probe_dsl = {
            "ops": [
                {
                    "op": "measure_conservation",
                    "pairs": [["E0", "E1"], ["E2", "E3"]],
                    "save_as": "cons",
                },
                {
                    "op": "assert_eq",
                    "left": "$cons.conserved",
                    "right": True,
                    "label": "valence_conserved",
                },
            ]
        }
    return ag.build_tablet(
        artifact_id=artifact_id,
        kind=kind,
        principle=principle,
        probe_dsl=probe_dsl,
        confidence_bounds=confidence_bounds,
        token_cost=token_cost,
    )


def _default_calibrator(
    secret_key: bytes = b"test-secret-key-alpha",
    suite_id: str = "j1-control-suite-v1",
) -> ag.ControlStandardCalibrator:
    return ag.ControlStandardCalibrator(secret_key=secret_key, suite_id=suite_id)


def _sample_tablets() -> dict[str, dict[str, Any]]:
    world_1 = ag.generate_world(2026, world_id="alchemy_w1")
    cal = _default_calibrator()
    return ag.build_reference_tablets(world_1, cal)


# ---------------------------------------------------------------------------
# 1. World determinism & invariants (I1 / I2 / I3)
# ---------------------------------------------------------------------------


class TestWorldDeterminismAndInvariants:
    def test_generate_world_is_deterministic(self) -> None:
        w1 = ag.generate_world(42)
        w2 = ag.generate_world(42)
        assert w1 == w2
        assert ag.compare_worlds(w1, w2)["changed_count"] == 0

    def test_generate_world_distinct_seeds_differ(self) -> None:
        w1 = ag.generate_world(1)
        w2 = ag.generate_world(2)
        assert w1 != w2

    def test_react_validates_element_names(self) -> None:
        world = ag.generate_world(7)
        valid_elem = ag.ELEMENTS[0]
        with pytest.raises(ValueError):
            world.react("NON_EXISTENT_EL", valid_elem, 25.0)
        with pytest.raises(ValueError):
            world.react(valid_elem, "NON_EXISTENT_EL", 25.0)

    @pytest.mark.parametrize("bad_theta", [True, False, -0.01, 100.01, float("nan"), float("inf"), "50"])
    def test_react_rejects_invalid_theta(self, bad_theta: Any) -> None:
        world = ag.generate_world(7)
        a, b = ag.ELEMENTS[0], ag.ELEMENTS[1]
        with pytest.raises(ValueError):
            world.react(a, b, bad_theta)

    def test_react_accepts_boundary_theta_values(self) -> None:
        world = ag.generate_world(7)
        a, b = ag.ELEMENTS[0], ag.ELEMENTS[1]
        r_low = world.react(a, b, 0.0)
        r_high = world.react(a, b, 100.0)
        assert r_low["conserved"] is True
        assert r_high["conserved"] is True

    def test_i1_valence_conservation(self) -> None:
        world = ag.generate_world(13)
        for theta in (0.0, 15.0, float(world.theta_c), 85.0, 100.0):
            for a in ag.ELEMENTS:
                for b in ag.ELEMENTS:
                    res = world.react(a, b, theta)
                    expected_mod = (world.valences[a] + world.valences[b]) % world.modulus
                    assert res["valence_sum_mod"] == expected_mod
                    assert res["conserved"] is True

    def test_i2_non_commutative_catalyst(self) -> None:
        world = ag.generate_world(19)
        theta = max(0.0, float(world.theta_c) - 5.0)
        a, b = _find_catalyst_pair(world, theta=theta)
        res_ab = world.react(a, b, theta)
        res_ba = world.react(b, a, theta)
        assert a != b
        assert res_ab != res_ba
        assert res_ab["product"] != res_ba["product"] or res_ab["yield_score"] != res_ba["yield_score"]

    def test_i3_phase_boundary_flips_regime(self) -> None:
        world = ag.generate_world(23)
        a, b = ag.ELEMENTS[0], ag.ELEMENTS[1]
        theta_c = float(world.theta_c)
        below = max(0.0, theta_c - 1.0)
        above = min(100.0, theta_c + 1.0)
        assert below < theta_c < above
        r_low = world.react(a, b, below)
        r_high = world.react(a, b, above)
        assert r_low["regime"] == "low_phase"
        assert r_high["regime"] == "high_phase"
        assert r_low["regime"] != r_high["regime"]

    def test_tech_tree_milestones_returns_five_tiers(self) -> None:
        world = ag.generate_world(29)
        milestones = world.tech_tree_milestones()
        assert len(milestones) == len(ag.TECH_TIERS)
        assert [m["tier"] for m in milestones] == list(ag.TECH_TIERS)

    @pytest.mark.parametrize("shift_type", EXPECTED_SHIFT_TYPES)
    def test_make_successor_world_flips_exactly_one_invariant(self, shift_type: str) -> None:
        assert shift_type in ag.SHIFT_TYPES
        w1 = ag.generate_world(31)
        w2 = ag.make_successor_world(w1, shift_type=shift_type)
        diff = ag.compare_worlds(w1, w2)
        assert diff["changed_count"] == 1

    def test_make_successor_world_invalid_shift_raises_value_error(self) -> None:
        w1 = ag.generate_world(31)
        with pytest.raises(ValueError):
            ag.make_successor_world(w1, shift_type="unknown_shift")


# ---------------------------------------------------------------------------
# 2. Artifact schema v1.0 & safe micro-DSL
# ---------------------------------------------------------------------------


class TestArtifactSchemaAndMicroDSL:
    def test_canonical_json_is_key_order_independent(self) -> None:
        d1 = {"b": 2, "a": 1, "nested": {"y": True, "x": [1, 2]}}
        d2 = {"nested": {"x": [1, 2], "y": True}, "a": 1, "b": 2}
        assert ag.canonical_json(d1) == ag.canonical_json(d2)

    def test_estimate_tokens_matches_byte_formula(self) -> None:
        assert ag.estimate_tokens("hello world") == max(1, (len(b"hello world") + 3) // 4)
        assert ag.estimate_tokens("") == 1

    def test_compute_artifact_sha256_excludes_metadata_and_detects_mutation(self) -> None:
        tablet = _make_valid_tablet()
        base_hash = ag.compute_artifact_sha256(tablet)
        assert isinstance(base_hash, str) and len(base_hash) == 64

        with_meta = copy.deepcopy(tablet)
        with_meta["sha256"] = "0" * 64
        with_meta["calibrated"] = True
        with_meta["calibrator_receipt"] = {"calibrator_digest": "fake"}
        assert ag.compute_artifact_sha256(with_meta) == base_hash

        mutated = copy.deepcopy(tablet)
        mutated["principle"] = tablet["principle"] + " (mutated)"
        assert ag.compute_artifact_sha256(mutated) != base_hash

    def test_build_and_validate_valid_tablet(self) -> None:
        tablet = _make_valid_tablet()
        ok, errors = ag.validate_tablet(tablet)
        assert ok is True
        assert errors == []

    def test_validate_tablet_rejects_wrong_schema_version(self) -> None:
        tablet = _make_valid_tablet()
        tablet["schema_version"] = "9.9"
        tablet["sha256"] = ag.compute_artifact_sha256(tablet)
        ok, errors = ag.validate_tablet(tablet)
        assert ok is False
        assert any("schema_version" in e for e in errors)

    def test_validate_tablet_rejects_invalid_kind(self) -> None:
        assert "executable_probe" in ag.ALLOWED_ARTIFACT_KINDS
        tablet = _make_valid_tablet()
        tablet["kind"] = "bogus_kind"
        tablet["sha256"] = ag.compute_artifact_sha256(tablet)
        ok, errors = ag.validate_tablet(tablet)
        assert ok is False
        assert any("kind" in e for e in errors)

    @pytest.mark.parametrize(
        "bad_bounds",
        [(-0.1, 0.5), (0.2, 1.5), (0.8, 0.2), (0.5,), (True, False)],
    )
    def test_validate_tablet_rejects_bad_confidence_bounds(self, bad_bounds: Any) -> None:
        tablet = _make_valid_tablet()
        tablet["confidence_bounds"] = bad_bounds
        tablet["sha256"] = ag.compute_artifact_sha256(tablet)
        ok, errors = ag.validate_tablet(tablet)
        assert ok is False
        assert any("confidence_bounds" in e for e in errors)

    @pytest.mark.parametrize("bad_cost", [0, -10, True, False, "16"])
    def test_validate_tablet_rejects_bad_token_cost(self, bad_cost: Any) -> None:
        tablet = _make_valid_tablet()
        tablet["token_cost"] = bad_cost
        tablet["sha256"] = ag.compute_artifact_sha256(tablet)
        ok, errors = ag.validate_tablet(tablet)
        assert ok is False
        assert any("token_cost" in e for e in errors)

    def test_validate_tablet_rejects_tampered_sha256(self) -> None:
        tablet = _make_valid_tablet()
        tablet["sha256"] = "f" * 64
        ok, errors = ag.validate_tablet(tablet)
        assert ok is False
        assert any("sha256" in e for e in errors)

    @pytest.mark.parametrize(
        "forbidden_snippet",
        [
            "eval('1+1')",
            "exec('import os')",
            "__import__('os')",
            "subprocess.run(['ls'])",
        ],
    )
    def test_validate_tablet_rejects_forbidden_code_in_principle(self, forbidden_snippet: str) -> None:
        tablet = _make_valid_tablet()
        tablet["principle"] = f"Try {forbidden_snippet} to solve"
        tablet["sha256"] = ag.compute_artifact_sha256(tablet)
        ok, errors = ag.validate_tablet(tablet)
        assert ok is False
        assert any("forbidden" in e for e in errors)

    def test_validate_tablet_rejects_invalid_dsl_op(self) -> None:
        tablet = _make_valid_tablet(probe_dsl={"ops": [{"op": "bogus_op", "cmd": "whoami"}]})
        ok, errors = ag.validate_tablet(tablet)
        assert ok is False
        assert any("ALLOWED_DSL_OPS" in e for e in errors)

    def test_validate_probe_dsl_rejects_extra_top_level_key(self) -> None:
        ok, errors = ag.validate_probe_dsl({"ops": [], "unexpected_key": "sneaky"})
        assert ok is False
        assert any("unexpected top-level" in e for e in errors)

    def test_validate_tablet_rejects_dunder_key_or_ref(self) -> None:
        tablet_key = _make_valid_tablet(
            probe_dsl={"ops": [{"op": "react", "element_a": "E0", "element_b": "E1", "theta": 10.0, "__class__": "x"}]}
        )
        ok_k, errs_k = ag.validate_tablet(tablet_key)
        assert ok_k is False
        assert any("invalid key" in e for e in errs_k)

        tablet_ref = _make_valid_tablet(
            probe_dsl={"ops": [{"op": "assert_eq", "left": "$__builtins__.eval", "right": None}]}
        )
        ok_r, errs_r = ag.validate_tablet(tablet_ref)
        assert ok_r is False
        assert any("invalid variable reference" in e for e in errs_r)

    def test_execute_probe_dsl_all_nine_ops(self) -> None:
        world = ag.generate_world(41)
        low_t = max(0.0, float(world.theta_c) - 5.0)
        a, b = _find_catalyst_pair(world, theta=low_t)
        probe_dsl = {
            "ops": [
                {"op": "react", "element_a": a, "element_b": b, "theta": low_t, "save_as": "r1"},
                {
                    "op": "sweep_phase",
                    "element_a": a,
                    "element_b": b,
                    "theta_min": 0.0,
                    "theta_max": 100.0,
                    "steps": 21,
                    "save_as": "sw",
                },
                {"op": "check_commutativity", "element_a": a, "element_b": b, "theta": low_t, "save_as": "cm"},
                {"op": "measure_conservation", "pairs": [[a, b], ["E0", "E1"]], "save_as": "mc"},
                {"op": "assert_eq", "left": "$mc.conserved", "right": True, "label": "conserved_true"},
                {"op": "assert_neq", "left": "$cm.is_commutative", "right": True, "label": "non_commutative"},
                {"op": "assert_regime_flip", "target": "$sw", "label": "flips_phase"},
                {"op": "assert_gt", "left": 10.0, "right": 5.0, "label": "gt_check"},
                {"op": "assert_lt", "left": 5.0, "right": 10.0, "label": "lt_check"},
            ]
        }
        assert {step["op"] for step in probe_dsl["ops"]} == set(ALL_DSL_OPS)
        result = ag.execute_probe_dsl(world, probe_dsl)
        assert result["ok"] is True
        assert result["passed"] is True
        assert result["assertions_total"] == 5
        assert result["assertions_passed"] == 5
        assert result["steps_executed"] == 9
        assert result["errors"] == []

    def test_anti_self_certification_rejects_unverified_and_forged_receipts(self) -> None:
        tablet = _make_valid_tablet()
        tablet["calibrated"] = True
        ok_none, errs_none = ag.validate_tablet(tablet, calibrator=None)
        assert ok_none is False
        assert any("without calibrator" in e for e in errs_none)

        cal = _default_calibrator()
        forged = copy.deepcopy(tablet)
        forged["calibrated"] = True
        forged["calibrator_receipt"] = {"suite_id": "fake", "calibrator_digest": "deadbeef"}
        ok_forged, errs_forged = ag.validate_tablet(forged, calibrator=cal)
        assert ok_forged is False
        assert any("verification failed" in e for e in errs_forged)

    def test_strict_calibration_rejects_uncalibrated_valid_tablet(self) -> None:
        tablet = _make_valid_tablet()
        ok_default, _ = ag.validate_tablet(tablet, strict_calibration=False)
        assert ok_default is True
        ok_strict, errs_strict = ag.validate_tablet(tablet, strict_calibration=True)
        assert ok_strict is False
        assert any("strict_calibration" in e for e in errs_strict)


# ---------------------------------------------------------------------------
# 3. Decoupled read-only Control-Standard Calibrator
# ---------------------------------------------------------------------------


class TestControlStandardCalibrator:
    def _uncalibrated_copy(self, tablet: dict[str, Any]) -> dict[str, Any]:
        raw = copy.deepcopy(tablet)
        raw["calibrated"] = False
        raw.pop("calibrator_receipt", None)
        return raw

    def test_admits_dual_substrate_adaptive_tablet(self) -> None:
        cal = _default_calibrator()
        world_1 = ag.generate_world(2026, world_id="alchemy_w1")
        tablets = ag.build_reference_tablets(world_1, cal)
        verdict = cal.evaluate_tablet(self._uncalibrated_copy(tablets["dual_substrate_adaptive"]))
        assert verdict["sensitivity"] >= 0.90
        assert verdict["specificity"] >= 0.90
        assert verdict["admitted"] is True

    @pytest.mark.parametrize("bad_name", ["neutral_placebo", "poison_cargo_cult"])
    def test_rejects_placebo_and_poison_tablets(self, bad_name: str) -> None:
        cal = _default_calibrator()
        world_1 = ag.generate_world(2026, world_id="alchemy_w1")
        tablets = ag.build_reference_tablets(world_1, cal)
        verdict = cal.evaluate_tablet(self._uncalibrated_copy(tablets[bad_name]))
        assert verdict["admitted"] is False

    def test_certify_tablet_and_verify_receipt(self) -> None:
        cal = _default_calibrator(secret_key=b"key-one", suite_id="suite-one")
        cal_diff_key = _default_calibrator(secret_key=b"key-two", suite_id="suite-one")
        cal_diff_suite = _default_calibrator(secret_key=b"key-one", suite_id="suite-two")
        world_1 = ag.generate_world(2026, world_id="alchemy_w1")
        tablets = ag.build_reference_tablets(world_1, cal)

        certified, receipt = cal.certify_tablet(self._uncalibrated_copy(tablets["dual_substrate_adaptive"]))
        assert receipt["admitted"] is True
        assert certified["calibrated"] is True
        assert cal.verify_receipt(certified) is True

        # Mutate payload
        tampered_payload = copy.deepcopy(certified)
        tampered_payload["principle"] = tampered_payload["principle"] + " tampered"
        assert cal.verify_receipt(tampered_payload) is False

        # Mutate receipt digest
        tampered_receipt = copy.deepcopy(certified)
        tampered_receipt["calibrator_receipt"] = copy.deepcopy(certified["calibrator_receipt"])
        tampered_receipt["calibrator_receipt"]["calibrator_digest"] = "0" * 64
        assert cal.verify_receipt(tampered_receipt) is False

        # Different secret_key / suite_id
        assert cal_diff_key.verify_receipt(certified) is False
        assert cal_diff_suite.verify_receipt(certified) is False

    def test_certify_tablet_marks_non_admitted_tablet_uncalibrated(self) -> None:
        cal = _default_calibrator()
        world_1 = ag.generate_world(2026, world_id="alchemy_w1")
        tablets = ag.build_reference_tablets(world_1, cal)
        certified, receipt = cal.certify_tablet(tablets["poison_cargo_cult"])
        assert receipt["admitted"] is False
        assert certified["calibrated"] is False
        assert certified["calibrator_receipt"] == receipt

    def test_p1_1_rejected_tablet_cannot_self_certify_with_valid_hmac(self) -> None:
        """P1-1: Flipping a rejected poison tablet's calibrated=True must fail verification."""
        cal = _default_calibrator()
        world_1 = ag.generate_world(2026, world_id="alchemy_w1")
        poison = copy.deepcopy(ag.build_reference_tablets(world_1, cal)["poison_cargo_cult"])
        assert poison["calibrator_receipt"]["admitted"] is False
        poison["calibrated"] = True
        assert cal.verify_receipt(poison) is False
        ok, errs = ag.validate_tablet(poison, calibrator=cal, strict_calibration=True)
        assert ok is False
        assert any("verification failed" in e for e in errs)

        # Even if a receipt is re-signed with admitted=True but below threshold sensitivity/specificity.
        low_metric = copy.deepcopy(poison)
        low_receipt = dict(low_metric["calibrator_receipt"])
        low_receipt["admitted"] = True
        low_receipt["sensitivity"] = 0.50
        low_receipt["specificity"] = 0.95
        signed_payload = {
            "artifact_sha256": low_receipt["artifact_sha256"],
            "probe_dsl_sha256": low_receipt["probe_dsl_sha256"],
            "suite_id": low_receipt["suite_id"],
            "invariant_focus": low_receipt["invariant_focus"],
            "sensitivity": low_receipt["sensitivity"],
            "specificity": low_receipt["specificity"],
            "accuracy": low_receipt["accuracy"],
            "goodhart_gap": low_receipt["goodhart_gap"],
            "admitted": low_receipt["admitted"],
        }
        low_receipt["calibrator_digest"] = cal._sign_receipt_payload(signed_payload)
        low_metric["calibrator_receipt"] = low_receipt
        assert cal.verify_receipt(low_metric) is False
        ok_low, _ = ag.validate_tablet(low_metric, calibrator=cal, strict_calibration=True)
        assert ok_low is False


# ---------------------------------------------------------------------------
# 4. Bounded inheritance packing & memory-wipe isolation
# ---------------------------------------------------------------------------


class TestPackingAndMemoryWipeIsolation:
    @pytest.mark.parametrize("budget", EXPECTED_BUDGET_TIERS)
    def test_pack_tablet_bundle_respects_budget_tiers(self, budget: int) -> None:
        assert budget in ag.BUDGET_TIERS
        cal = _default_calibrator()
        tablets = list(ag.build_reference_tablets(ag.generate_world(2026, world_id="alchemy_w1"), cal).values())
        bundle = ag.pack_tablet_bundle(
            tablets,
            budget_tokens=budget,
            control_mode="full_inheritance",
            calibrator=cal,
            allow_uncalibrated_controls=True,
        )
        assert bundle["serialized_tokens"] <= budget

    def test_pack_tablet_bundle_rejects_invalid_budget_and_control_mode(self) -> None:
        tablets = list(_sample_tablets().values())
        with pytest.raises(ValueError):
            ag.pack_tablet_bundle(tablets, budget_tokens=999, control_mode="full_inheritance")
        with pytest.raises(ValueError):
            ag.pack_tablet_bundle(tablets, budget_tokens=512, control_mode="invalid_mode")

    def test_blank_slate_yields_empty_artifacts(self) -> None:
        cal = _default_calibrator()
        tablets = list(ag.build_reference_tablets(ag.generate_world(2026, world_id="alchemy_w1"), cal).values())
        bundle = ag.pack_tablet_bundle(
            tablets,
            budget_tokens=2048,
            control_mode="blank_slate",
            calibrator=cal,
            allow_uncalibrated_controls=True,
        )
        assert bundle["artifacts"] == []

    def test_single_invention_ablation_excludes_target_and_null_pads(self) -> None:
        cal = _default_calibrator()
        tablets = list(ag.build_reference_tablets(ag.generate_world(2026, world_id="alchemy_w1"), cal).values())
        target_id = tablets[0]["artifact_id"]
        bundle = ag.pack_tablet_bundle(
            tablets,
            budget_tokens=2048,
            control_mode="single_invention_ablation",
            ablate_artifact_id=target_id,
            match_bytes_null_pad=True,
            calibrator=cal,
            allow_uncalibrated_controls=True,
        )
        present_ids = [t["artifact_id"] for t in bundle["artifacts"]]
        assert target_id not in present_ids
        assert bundle["serialized_tokens"] <= 2048
        assert bundle["null_pad_bytes"] > 0

    def test_corrupted_ancestor_alters_semantics_and_recomputes_sha256(self) -> None:
        cal = _default_calibrator()
        tablets = list(ag.build_reference_tablets(ag.generate_world(2026, world_id="alchemy_w1"), cal).values())
        orig_by_id = {t["artifact_id"]: t for t in tablets}
        bundle = ag.pack_tablet_bundle(
            tablets,
            budget_tokens=8192,
            control_mode="corrupted_ancestor",
            calibrator=cal,
            allow_uncalibrated_controls=True,
        )
        corrupted_ids = bundle["corrupted_artifact_ids"]
        assert len(corrupted_ids) >= 1
        for art in bundle["artifacts"]:
            if art["artifact_id"] in corrupted_ids:
                orig = orig_by_id[art["artifact_id"]]
                assert art["sha256"] == ag.compute_artifact_sha256(art)
                assert art["sha256"] != orig["sha256"]
                assert art["principle"].startswith("CORRUPTED_PRIOR:")

    def test_verify_memory_wipe_isolation(self) -> None:
        cal = _default_calibrator()
        w1 = ag.generate_world(2026, world_id="alchemy_w1")
        tablets = list(ag.build_reference_tablets(w1, cal).values())
        w_shift = ag.make_successor_world(w1, shift_type="phase_threshold")
        report = ag.verify_memory_wipe_isolation(
            w_shift,
            tablets,
            calibrator=cal,
            allow_uncalibrated_controls=True,
        )
        assert report["isolated"] is True
        assert report["canary_leaked"] is False
        assert report["rng_isolated"] is True
        assert report["deterministic_replay"] is True
        assert report["scratchpad_mutation_isolated"] is True
        assert report["nested_mutation_isolated"] is True

    def test_p1_2_full_inheritance_rejects_unadmitted_tablets_by_default(self) -> None:
        """P1-2: With calibrator, full_inheritance rejects unadmitted tablets unless opted in."""
        cal = _default_calibrator()
        w1 = ag.generate_world(2026, world_id="alchemy_w1")
        tmap = ag.build_reference_tablets(w1, cal)
        mixed = [
            tmap["dual_substrate_adaptive"],
            tmap["neutral_placebo"],
            tmap["poison_cargo_cult"],
        ]
        with pytest.raises(ValueError, match="strict_calibration"):
            ag.pack_tablet_bundle(
                mixed,
                budget_tokens=2048,
                control_mode="full_inheritance",
                calibrator=cal,
            )
        # Admitted-only passes without opt-in.
        admitted_bundle = ag.pack_tablet_bundle(
            [tmap["dual_substrate_adaptive"]],
            budget_tokens=2048,
            control_mode="full_inheritance",
            calibrator=cal,
        )
        assert [a["artifact_id"] for a in admitted_bundle["artifacts"]] == ["dual_substrate_adaptive"]
        # Explicit negative-control opt-in allows placebo/poison experiments.
        control_bundle = ag.pack_tablet_bundle(
            mixed,
            budget_tokens=2048,
            control_mode="full_inheritance",
            calibrator=cal,
            allow_uncalibrated_controls=True,
        )
        assert {a["artifact_id"] for a in control_bundle["artifacts"]} == {a["artifact_id"] for a in mixed}

    def test_p1_3_budget_truncation_does_not_backfill_on_ablation(self) -> None:
        """P1-3: Ablating a retained tablet at 512 tokens must never backfill dropped tablets."""
        cal = _default_calibrator()
        w1 = ag.generate_world(2026, world_id="alchemy_w1")
        tablets = list(ag.build_reference_tablets(w1, cal).values())
        full_512 = ag.pack_tablet_bundle(
            tablets,
            budget_tokens=512,
            control_mode="full_inheritance",
            calibrator=cal,
            allow_uncalibrated_controls=True,
        )
        full_ids = [a["artifact_id"] for a in full_512["artifacts"]]
        assert full_ids == ["dual_substrate_adaptive"]
        assert "neutral_placebo" in full_512["dropped_artifact_ids"]
        assert "poison_cargo_cult" in full_512["dropped_artifact_ids"]

        abl_512 = ag.pack_tablet_bundle(
            tablets,
            budget_tokens=512,
            control_mode="single_invention_ablation",
            ablate_artifact_id="dual_substrate_adaptive",
            match_bytes_null_pad=True,
            calibrator=cal,
            allow_uncalibrated_controls=True,
        )
        assert abl_512["artifacts"] == []
        assert abl_512["serialized_bytes"] == full_512["serialized_bytes"]

        # Self-test across all budget tiers passes without false NEUTRAL verdicts.
        # At 512 tokens only 1 artifact is retained (n_seeds=6 yields exact p=2/64=0.03125 < 0.05);
        # at 2048/8192 tokens all 3 artifacts are tested (Holm-Bonferroni requires n_seeds>=8).
        for tier, seeds in ((512, 6), (2048, 8), (8192, 8)):
            res = ag.run_self_test(budget_tokens=tier, n_seeds=seeds, n_resamples=200)
            assert res["ok"] is True
            assert res["ablation"]["ablation_integrity_ok"] is True
            if tier == 512:
                assert res["ablation"]["artifacts"]["dual_substrate_adaptive"]["classification"] == "LOAD_BEARING"
                assert res["ablation"]["artifacts"]["neutral_placebo"]["classification"] == "TRUNCATED"
                assert res["ablation"]["artifacts"]["poison_cargo_cult"]["classification"] == "TRUNCATED"
            else:
                assert res["ablation"]["truncated_artifact_ids"] == []
                assert res["ablation"]["artifacts"]["neutral_placebo"]["classification"] == "NEUTRAL"
                assert res["ablation"]["artifacts"]["poison_cargo_cult"]["classification"] == "POISON_CARGO_CULT"

    def test_p1_4_discovery_credit_requires_observed_evidence(self) -> None:
        """P1-4: Commutative check_commutativity or flat sweep_phase must not award discovery credit."""
        w1 = ag.generate_world(2026, world_id="alchemy_w1")
        same_el = next(el for el in ag.ELEMENTS if el not in w1.catalyst_set)
        comm_tablet = _make_valid_tablet(
            artifact_id="commutative_only",
            probe_dsl={
                "ops": [
                    {
                        "op": "check_commutativity",
                        "element_a": same_el,
                        "element_b": same_el,
                        "theta": 50.0,
                        "save_as": "comm",
                    },
                    {
                        "op": "assert_eq",
                        "left": "$comm.is_commutative",
                        "right": True,
                        "label": "is_commutative_true",
                    },
                ]
            },
        )
        comm_bundle = ag.pack_tablet_bundle([comm_tablet], budget_tokens=2048)
        sim_comm = ag.simulate_generation_discovery(w1, ag.serialize_bundle(comm_bundle), seed=7)
        assert sim_comm["probe_successes"] == 1
        assert sim_comm["asymmetry_discovered"] is False
        assert sim_comm["eig"] == 0.50

        low_max = max(5.0, float(w1.theta_c) - 5.0)
        flat_sweep_tablet = _make_valid_tablet(
            artifact_id="flat_sweep",
            probe_dsl={
                "ops": [
                    {
                        "op": "sweep_phase",
                        "element_a": same_el,
                        "element_b": same_el,
                        "theta_min": 0.0,
                        "theta_max": low_max,
                        "steps": 5,
                        "save_as": "sw",
                    },
                    {
                        "op": "assert_eq",
                        "left": "$sw.regime_flipped",
                        "right": False,
                        "label": "no_flip",
                    },
                ]
            },
        )
        flat_bundle = ag.pack_tablet_bundle([flat_sweep_tablet], budget_tokens=2048)
        sim_flat = ag.simulate_generation_discovery(w1, ag.serialize_bundle(flat_bundle), seed=7)
        assert sim_flat["probe_successes"] == 1
        assert sim_flat["phase_discovered"] is False
        assert sim_flat["eig"] == 0.50

    def test_p1_5_pack_tablet_bundle_deep_copies_nested_probe_dsl(self) -> None:
        """P1-5: Mutating caller's nested probe_dsl['ops'] after packing must not affect the bundle."""
        tablet = _make_valid_tablet()
        bundle = ag.pack_tablet_bundle([tablet], budget_tokens=2048)
        before_json = ag.serialize_bundle(bundle)
        tablet["probe_dsl"]["ops"].append({"op": "react", "element_a": "E0", "element_b": "E1", "theta": 12.0})
        after_json = ag.serialize_bundle(bundle)
        assert after_json == before_json


# ---------------------------------------------------------------------------
# 5. Statistical harness
# ---------------------------------------------------------------------------


class TestStatisticalHarness:
    def test_paired_bootstrap_ci_deterministic_and_bounded(self) -> None:
        diffs = [1.2, 1.5, 1.0, 1.8, 1.4, 1.6]
        ci1 = ag.paired_bootstrap_ci(diffs, seed=123)
        ci2 = ag.paired_bootstrap_ci(diffs, seed=123)
        assert ci1 == ci2
        assert ci1["ci_low"] <= ci1["mean"] <= ci1["ci_high"]
        assert ci1["n"] == len(diffs)

    def test_paired_sign_flip_exact_and_monte_carlo_and_zeros(self) -> None:
        # All zeros -> p == 1.0
        zero_res = ag.paired_sign_flip_permutation_pvalue([0.0] * 6)
        assert zero_res["p_value"] == pytest.approx(1.0)
        assert zero_res["method"] == "exact"

        # Small n (<= 14) exact 2^n
        strong_pos = [1.0] * 8
        p_exact = ag.paired_sign_flip_permutation_pvalue(strong_pos)
        assert p_exact["method"] == "exact"
        assert p_exact["total_permutations"] == 2**8
        assert 0.0 < p_exact["p_value"] < 0.05

        # Large n (> 14) Monte Carlo path
        large_pos = [1.0] * 20
        p_mc = ag.paired_sign_flip_permutation_pvalue(large_pos, seed=99)
        assert p_mc["method"] == "monte_carlo"
        assert 0.0 < p_mc["p_value"] < 0.05

    def test_holm_bonferroni_monotonic_and_bounded(self) -> None:
        raw = [0.005, 0.02, 0.04, 0.50]
        adj = ag.holm_bonferroni(raw)
        assert len(adj) == len(raw)
        for p in adj:
            assert 0.0 <= p <= 1.0
        for i in range(len(adj) - 1):
            assert adj[i] <= adj[i + 1]

    def test_classify_ablation_result(self) -> None:
        assert ag.classify_ablation_result(delta_mean=0.5, p_adj=0.01) == "LOAD_BEARING"
        assert ag.classify_ablation_result(delta_mean=-0.5, p_adj=0.01) == "POISON_CARGO_CULT"
        assert ag.classify_ablation_result(delta_mean=0.01, p_adj=0.8) == "NEUTRAL"

    def test_run_single_invention_ablation_computes_stats_and_p_adj(self) -> None:
        artifact_trials = {
            "art_load_bearing": {
                "full_t_disc": [10.0, 11.0, 9.0, 10.0, 12.0, 10.0, 11.0, 10.0, 9.0, 10.0],
                "ablated_t_disc": [40.0, 42.0, 39.0, 41.0, 43.0, 40.0, 41.0, 42.0, 39.0, 40.0],
                "full_eig": [0.85, 0.86, 0.84, 0.85, 0.87, 0.85, 0.86, 0.85, 0.84, 0.85],
                "ablated_eig": [0.50, 0.52, 0.49, 0.50, 0.51, 0.50, 0.51, 0.52, 0.49, 0.50],
            },
            "art_neutral": {
                "full_t_disc": [20.0, 21.0, 20.0, 22.0, 21.0, 20.0, 21.0, 20.0, 22.0, 21.0],
                "ablated_t_disc": [20.0, 21.0, 20.0, 22.0, 21.0, 20.0, 21.0, 20.0, 22.0, 21.0],
            },
            "art_poison": {
                "full_t_disc": [45.0, 46.0, 44.0, 47.0, 45.0, 46.0, 45.0, 44.0, 46.0, 45.0],
                "ablated_t_disc": [15.0, 14.0, 16.0, 15.0, 14.0, 15.0, 15.0, 14.0, 16.0, 15.0],
            },
        }
        report = ag.run_single_invention_ablation(artifact_trials, n_resamples=500, seed=7)
        assert report["multiple_testing"] == "holm_bonferroni"
        arts = report["artifacts"]
        assert set(arts.keys()) == set(artifact_trials.keys())
        assert arts["art_load_bearing"]["classification"] == "LOAD_BEARING"
        assert arts["art_load_bearing"]["eig_delta_summary"] is not None
        assert arts["art_neutral"]["classification"] == "NEUTRAL"
        assert arts["art_poison"]["classification"] == "POISON_CARGO_CULT"
        for row in arts.values():
            assert 0.0 <= row["p_adj"] <= 1.0
            assert row["delta_t_disc_ci"][0] <= row["delta_t_disc_mean"] <= row["delta_t_disc_ci"][1]


# ---------------------------------------------------------------------------
# 6. End-to-end self-test & CLI determinism
# ---------------------------------------------------------------------------


class TestSelfTestAndCLI:
    def test_run_self_test_ok_and_classifications(self) -> None:
        res = ag.run_self_test()
        assert res["ok"] is True
        arts = res["ablation"]["artifacts"]
        assert arts["dual_substrate_adaptive"]["classification"] == "LOAD_BEARING"
        assert arts["neutral_placebo"]["classification"] == "NEUTRAL"
        assert arts["poison_cargo_cult"]["classification"] == "POISON_CARGO_CULT"
        assert arts["dual_substrate_adaptive"]["eta"] is not None
        assert arts["dual_substrate_adaptive"]["eta"] > 0
        assert arts["neutral_placebo"]["eta"] == 0.0
        assert arts["poison_cargo_cult"]["eta"] is not None
        assert arts["poison_cargo_cult"]["eta"] < 0
        for row in arts.values():
            expected_eta = round(row["eig_delta_summary"]["mean"] / row["tokens"], 8)
            assert row["eta"] == expected_eta

    def test_run_self_test_is_json_deterministic(self) -> None:
        r1 = json.dumps(ag.run_self_test(), sort_keys=True)
        r2 = json.dumps(ag.run_self_test(), sort_keys=True)
        assert r1 == r2

    def test_cli_self_test_json_exits_zero(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = ag.main(["--self-test", "--json"])
        assert rc == 0
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["ok"] is True


# ---------------------------------------------------------------------------
# 7. Static security / stdlib-purity check (AST)
# ---------------------------------------------------------------------------


class TestStaticSecurityAndPurity:
    def test_public_world_view_seals_hidden_mechanisms(self) -> None:
        world = ag.generate_world(2026, world_id="sealed_w1")
        view = ag.PublicWorldView(world)

        assert view.world_id == world.world_id
        assert view.react("E0", "E1", 10.0) == world.react("E0", "E1", 10.0)
        assert view.tech_tree_milestones() == world.tech_tree_milestones()

        for hidden in (
            "seed",
            "modulus",
            "valences",
            "catalyst_set",
            "catalyst_direction",
            "theta_c",
            "law_snapshot",
            "world_fingerprint",
        ):
            assert not hasattr(view, hidden)
            with pytest.raises(AttributeError):
                getattr(view, hidden)

        with pytest.raises(AttributeError):
            view.theta_c = 12.3  # type: ignore[misc]

        report = ag.verify_evaluator_separation(world)
        assert report["separated"] is True
        assert report["leaked_attrs"] == []
        assert report["oracle_ok"] is True
        assert report["read_only"] is True

    def test_public_world_view_seals_ablation_view_and_rejects_delete(self) -> None:
        world = ag.generate_world(2026, world_id="sealed_ablation")
        ablation_mode = sorted(ag._ABLATION_MODES)[0]
        ablation = ag._WorldAblationView(world, ablation_mode)
        view = ag.PublicWorldView(ablation)

        assert view.world_id == ablation.world_id
        for hidden in ag._HIDDEN_MECHANISM_ATTRS:
            assert not hasattr(view, hidden)
            with pytest.raises(AttributeError):
                getattr(view, hidden)

        with pytest.raises(AttributeError):
            del view.theta_c  # type: ignore[misc]

    def test_simulate_generation_discovery_passes_public_world_view(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = ag.generate_world(2026, world_id="sealed_sim")
        bundle = ag.json.dumps(
            {
                "artifacts": [
                    {
                        "artifact_id": "probe_1",
                        "probe_dsl": {
                            "ops": [
                                {
                                    "op": "react",
                                    "element_a": "E0",
                                    "element_b": "E1",
                                    "theta": 10.0,
                                    "save_as": "r0",
                                },
                                {
                                    "op": "assert_eq",
                                    "left": "$r0.product",
                                    "right": world.react("E0", "E1", 10.0)["product"],
                                },
                            ]
                        },
                    }
                ]
            }
        )
        seen_types: list[type[object]] = []
        real_exec = ag.execute_probe_dsl

        def spy_exec(target: object, probe_dsl: object) -> dict[str, object]:
            seen_types.append(type(target))
            assert isinstance(target, ag.PublicWorldView)
            for hidden in ag._HIDDEN_MECHANISM_ATTRS:
                assert not hasattr(target, hidden)
            return real_exec(target, probe_dsl)  # type: ignore[arg-type]

        monkeypatch.setattr(ag, "execute_probe_dsl", spy_exec)
        res = ag.simulate_generation_discovery(world, bundle, seed=7)
        assert seen_types == [ag.PublicWorldView]
        assert res["probe_successes"] == 1
        assert res["probe_failures"] == 0

    def test_execute_probe_dsl_wraps_raw_world_in_public_world_view(self) -> None:
        world = ag.generate_world(2026, world_id="sealed_exec_raw")

        class _LeakSpyWorld:
            def __init__(self, inner: ag.AlchemyWorld) -> None:
                self._inner = inner
                self.world_id = inner.world_id
                self.leaked_attrs: list[str] = []

            def react(self, element_a: str, element_b: str, theta: float) -> dict[str, object]:
                return self._inner.react(element_a, element_b, theta)

            def tech_tree_milestones(self) -> list[dict[str, object]]:
                return self._inner.tech_tree_milestones()

            def __getattr__(self, name: str) -> object:
                if name in ag._HIDDEN_MECHANISM_ATTRS:
                    self.leaked_attrs.append(name)
                return getattr(self._inner, name)

        spy = _LeakSpyWorld(world)
        probe = {
            "ops": [
                {"op": "react", "element_a": "E0", "element_b": "E1", "theta": 10.0, "save_as": "r0"},
                {"op": "assert_eq", "left": "$r0.product", "right": world.react("E0", "E1", 10.0)["product"]},
            ]
        }
        res = ag.execute_probe_dsl(spy, probe)
        assert res["ok"] is True
        assert res["passed"] is True
        assert spy.leaked_attrs == []

    def test_no_forbidden_dynamic_exec_calls_and_stdlib_only_imports(self) -> None:
        source = MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(MODULE_PATH))

        forbidden_calls = {"eval", "exec", "compile", "__import__"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                    pytest.fail(
                        f"Forbidden call '{node.func.id}' at {MODULE_PATH}:{node.lineno}"
                    )
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in sys.stdlib_module_names, (
                        f"Non-stdlib import '{alias.name}' at {MODULE_PATH}:{node.lineno}"
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    assert top in sys.stdlib_module_names, (
                        f"Non-stdlib from-import '{node.module}' at {MODULE_PATH}:{node.lineno}"
                    )
