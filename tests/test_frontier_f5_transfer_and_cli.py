"""Red-team behavioral tests for Frontier F5 Cross-Project Transfer & CLI.

Covers:
1. Closed-airlock noninterference (bit-identical output and never touching project_b_records).
2. Open-airlock differential privacy, k-anonymity suppression, raw-field stripping,
   deterministic seed reproducibility, PrivacyBudgetLedger atomicity, and validation.
3. Fail-closed secret token and machine-local path rejection on export and import
   (including tampered digest and recomputed-digest bypass attempts).
4. Tempered prior import (rho <= rho_max < 1), dry_run zero-write guarantee, and live
   Reason+Expiry edge + ReopenRadarRegistry deferral.
5. Live CLI subprocess roundtrip for `fractalpus frontier-belief-swarm`.

All synthetic secrets and paths are constructed dynamically so no bare secrets or
machine-local paths appear in source.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.consolidation.cross_project_transfer import (
    AirlockPrivacyError,
    PrivacyBudgetExceededError,
    PrivacyBudgetLedger,
    export_knowledge_capsule,
    import_knowledge_capsule,
)
from fractalpus.consolidation.supersession_graph import BeliefSupersessionGraph
from fractalpus.reopen_radar.registry import ReopenRadarRegistry

REPO_ROOT = Path(__file__).resolve().parent.parent


def _synthetic_secret() -> str:
    return "ghp_" + "A" * 24


def _synthetic_windows_path() -> str:
    return "C:" + "\\Users\\someone\\secret.py"


def _synthetic_posix_path() -> str:
    return "/" + "home/someone/.env"


def _project_a_records() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for idx in range(6):
        records.append(
            {
                "pattern_key": "pattern_alpha",
                "kind": "routing_heuristic",
                "score": 0.8 + (idx % 3) * 0.05,
                "factor_key": "factor_sharp",
                "prior_prob": [0.9, 0.1],
                "calibration_key": "cal_latency",
                "calibration_value": 0.72,
                "raw_code": "def internal_fn(): return 42",
                "file_path": _synthetic_windows_path(),
                "secret": _synthetic_secret(),
                "prompt": "internal system prompt",
                "content": "private buffer contents",
            }
        )
    for idx in range(6):
        records.append(
            {
                "pattern_key": "pattern_low_conf",
                "kind": "fallback_rule",
                "score": 0.25 + (idx % 2) * 0.02,
                "factor_key": "factor_balanced",
                "prior_prob": 0.6,
            }
        )
    return records


def _recompute_capsule_sha256(payload: dict[str, Any]) -> str:
    unsigned = {k: v for k, v in payload.items() if k != "capsule_sha256"}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class _PoisonedProjectBRecords:
    """Sentinel that fails loudly if iterated, measured, indexed, or truth-tested."""

    def __iter__(self) -> Any:
        raise AssertionError("project_b_records must not be iterated when airlock_open=False")

    def __len__(self) -> int:
        raise AssertionError("project_b_records must not be measured when airlock_open=False")

    def __getitem__(self, index: Any) -> Any:
        raise AssertionError("project_b_records must not be indexed when airlock_open=False")

    def __bool__(self) -> bool:
        raise AssertionError("project_b_records must not be truth-tested when airlock_open=False")


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "fractalpus.cli", "frontier-belief-swarm", *args]
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. Closed-Airlock Noninterference
# ---------------------------------------------------------------------------


class TestClosedAirlockNoninterference:
    def test_empty_vs_heavily_perturbed_project_b_are_bit_identical(self) -> None:
        project_a = _project_a_records()
        perturbed_b = [
            {
                "pattern_key": f"b_leak_{i}",
                "kind": "adversarial",
                "score": 0.99,
                "factor_key": "factor_sharp",
                "prior_prob": [0.01, 0.99],
                "calibration_key": "cal_latency",
                "calibration_value": 0.01,
                "raw_code": "os.system('echo leak')",
                "file_path": _synthetic_posix_path(),
                "secret": _synthetic_secret(),
            }
            for i in range(12)
        ]

        cap_empty = export_knowledge_capsule(
            project_a,
            project_b_records=(),
            airlock_open=False,
            k_anonymity=5,
            seed=42,
        )
        cap_perturbed = export_knowledge_capsule(
            project_a,
            project_b_records=perturbed_b,
            airlock_open=False,
            k_anonymity=5,
            seed=42,
        )

        assert cap_empty.airlock_mode == "closed"
        assert cap_perturbed.airlock_mode == "closed"
        assert cap_empty.capsule_sha256 == cap_perturbed.capsule_sha256
        assert cap_empty.to_dict() == cap_perturbed.to_dict()
        assert cap_empty.verify_digest() is True

    def test_closed_airlock_never_touches_project_b_sentinel(self) -> None:
        cap = export_knowledge_capsule(
            _project_a_records(),
            project_b_records=_PoisonedProjectBRecords(),  # type: ignore[arg-type]
            airlock_open=False,
            k_anonymity=5,
            seed=7,
        )
        assert cap.airlock_mode == "closed"
        assert cap.verify_digest() is True


# ---------------------------------------------------------------------------
# 2. Open-Airlock DP + k-Anonymity + Budget
# ---------------------------------------------------------------------------


class TestOpenAirlockDPAndBudget:
    def test_k_anonymity_drops_small_buckets_and_preserves_large_ones(self) -> None:
        project_a = [
            {
                "pattern_key": "rare_pattern",
                "kind": "edge_case",
                "score": 0.9,
                "factor_key": "rare_factor",
                "prior_prob": [0.7, 0.3],
            }
            for _ in range(3)
        ]
        project_b = [
            {
                "pattern_key": "shared_pattern",
                "kind": "stable",
                "score": 0.75,
                "factor_key": "shared_factor",
                "prior_prob": [0.8, 0.2],
                "calibration_key": "shared_cal",
                "calibration_value": 0.65,
                "raw_code": "secret_impl()",
                "file_path": _synthetic_windows_path(),
                "secret": _synthetic_secret(),
                "prompt": "do not leak",
                "content": "private text",
            }
            for _ in range(6)
        ]

        cap = export_knowledge_capsule(
            project_a,
            project_b_records=project_b,
            airlock_open=True,
            k_anonymity=5,
            epsilon_count=1.0,
            epsilon_mean=1.0,
            seed=123,
        )

        assert cap.airlock_mode == "open"
        assert cap.suppressed_count > 0

        pattern_keys = {p["pattern_key"] for p in cap.patterns}
        assert "shared_pattern" in pattern_keys
        assert "rare_pattern" not in pattern_keys
        assert "shared_factor" in cap.factor_priors
        assert "rare_factor" not in cap.factor_priors
        assert math.isclose(sum(cap.factor_priors["shared_factor"]), 1.0, abs_tol=1e-6)

        serialized = json.dumps(cap.to_dict(), sort_keys=True)
        for forbidden_field in ("raw_code", "file_path", "secret", "prompt", "content"):
            assert f'"{forbidden_field}"' not in serialized

    def test_deterministic_seed_reproducibility_and_noise_variation(self) -> None:
        records = _project_a_records()
        cap_s1_a = export_knowledge_capsule(
            records,
            airlock_open=True,
            k_anonymity=5,
            epsilon_count=0.5,
            epsilon_mean=0.5,
            seed=99,
        )
        cap_s1_b = export_knowledge_capsule(
            records,
            airlock_open=True,
            k_anonymity=5,
            epsilon_count=0.5,
            epsilon_mean=0.5,
            seed=99,
        )
        cap_s2 = export_knowledge_capsule(
            records,
            airlock_open=True,
            k_anonymity=5,
            epsilon_count=0.5,
            epsilon_mean=0.5,
            seed=100,
        )

        assert cap_s1_a.capsule_sha256 == cap_s1_b.capsule_sha256
        assert cap_s1_a.to_dict() == cap_s1_b.to_dict()
        assert cap_s1_a.capsule_sha256 != cap_s2.capsule_sha256

    def test_privacy_budget_ledger_atomic_consume_and_overflow(self) -> None:
        ledger = PrivacyBudgetLedger(max_epsilon=3.0)
        assert math.isclose(ledger.remaining(), 3.0, abs_tol=1e-12)

        rem = ledger.consume(1.25)
        assert math.isclose(rem, 1.75, abs_tol=1e-12)
        assert math.isclose(ledger.spent_epsilon, 1.25, abs_tol=1e-12)

        with pytest.raises(PrivacyBudgetExceededError):
            ledger.consume(2.0)

        # Spent epsilon must remain untouched after overflow rejection.
        assert math.isclose(ledger.spent_epsilon, 1.25, abs_tol=1e-12)
        assert math.isclose(ledger.remaining(), 1.75, abs_tol=1e-12)

        # Export charges epsilon_count + epsilon_mean atomically.
        export_knowledge_capsule(
            _project_a_records(),
            airlock_open=False,
            k_anonymity=5,
            epsilon_count=0.5,
            epsilon_mean=0.5,
            budget_ledger=ledger,
        )
        assert math.isclose(ledger.spent_epsilon, 2.25, abs_tol=1e-12)

        with pytest.raises(PrivacyBudgetExceededError):
            export_knowledge_capsule(
                _project_a_records(),
                airlock_open=False,
                k_anonymity=5,
                epsilon_count=0.5,
                epsilon_mean=0.5,
                budget_ledger=ledger,
            )
        assert math.isclose(ledger.spent_epsilon, 2.25, abs_tol=1e-12)

    @pytest.mark.parametrize(
        ("k_anonymity", "epsilon_count", "epsilon_mean"),
        [
            (0, 1.0, 1.0),
            (-3, 1.0, 1.0),
            (5, 0.0, 1.0),
            (5, -0.5, 1.0),
            (5, 1.0, 0.0),
            (5, 1.0, -1.0),
        ],
    )
    def test_invalid_export_parameters_raise_value_error(
        self, k_anonymity: int, epsilon_count: float, epsilon_mean: float
    ) -> None:
        with pytest.raises(ValueError):
            export_knowledge_capsule(
                _project_a_records(),
                k_anonymity=k_anonymity,
                epsilon_count=epsilon_count,
                epsilon_mean=epsilon_mean,
            )

    @pytest.mark.parametrize(
        ("max_epsilon", "spent_epsilon"),
        [(0.0, 0.0), (-1.0, 0.0), (1.0, -0.1)],
    )
    def test_invalid_ledger_parameters_raise_value_error(
        self, max_epsilon: float, spent_epsilon: float
    ) -> None:
        with pytest.raises(ValueError):
            PrivacyBudgetLedger(max_epsilon=max_epsilon, spent_epsilon=spent_epsilon)


# ---------------------------------------------------------------------------
# 3. Fail-Closed Secret & Local-Path Rejection
# ---------------------------------------------------------------------------


class TestFailClosedPrivacyRejection:
    @pytest.mark.parametrize(
        "field_name",
        ["pattern_key", "kind", "factor_key", "calibration_key"],
    )
    def test_export_rejects_secret_token_in_identifier_fields(self, field_name: str) -> None:
        records = [
            {
                "pattern_key": "safe_pattern",
                "kind": "safe_kind",
                "score": 0.7,
                "factor_key": "safe_factor",
                "prior_prob": [0.5, 0.5],
                "calibration_key": "safe_cal",
                "calibration_value": 0.5,
            }
            for _ in range(5)
        ]
        records[0][field_name] = _synthetic_secret()

        with pytest.raises(AirlockPrivacyError):
            export_knowledge_capsule(records, k_anonymity=5)

    @pytest.mark.parametrize("path_factory", [_synthetic_windows_path, _synthetic_posix_path])
    def test_export_rejects_local_paths_in_identifier_fields(
        self, path_factory: Any
    ) -> None:
        records = [
            {
                "pattern_key": path_factory(),
                "kind": "safe_kind",
                "score": 0.7,
            }
            for _ in range(5)
        ]
        with pytest.raises(AirlockPrivacyError):
            export_knowledge_capsule(records, k_anonymity=5)

    def test_import_rejects_tampered_digest(self) -> None:
        cap = export_knowledge_capsule(_project_a_records(), k_anonymity=5, seed=42)
        tampered = cap.to_dict()
        tampered["capsule_sha256"] = "0" * 64

        with pytest.raises(AirlockPrivacyError):
            import_knowledge_capsule(tampered, rho=0.35, rho_max=0.5)

    @pytest.mark.parametrize(
        "bad_value_factory",
        [_synthetic_secret, _synthetic_windows_path, _synthetic_posix_path],
    )
    def test_import_rejects_secret_or_path_even_with_recomputed_digest(
        self, bad_value_factory: Any
    ) -> None:
        cap = export_knowledge_capsule(_project_a_records(), k_anonymity=5, seed=42)
        payload = cap.to_dict()
        payload["patterns"][0]["pattern_key"] = bad_value_factory()
        payload["capsule_sha256"] = _recompute_capsule_sha256(payload)

        with pytest.raises(AirlockPrivacyError):
            import_knowledge_capsule(payload, rho=0.35, rho_max=0.5)


# ---------------------------------------------------------------------------
# 4. Tempered Prior Import
# ---------------------------------------------------------------------------


class TestTemperedPriorImport:
    @pytest.mark.parametrize(
        ("rho", "rho_max"),
        [
            (0.0, 0.5),
            (-0.1, 0.5),
            (0.6, 0.5),
            (1.0, 1.0),
            (0.5, 1.0),
            (1.2, 1.5),
        ],
    )
    def test_invalid_tempering_bounds_raise_value_error(
        self, rho: float, rho_max: float
    ) -> None:
        cap = export_knowledge_capsule(_project_a_records(), k_anonymity=5, seed=42)
        with pytest.raises(ValueError):
            import_knowledge_capsule(cap, rho=rho, rho_max=rho_max)

    def test_tempered_priors_sum_to_one_and_soften_sharp_distribution(self) -> None:
        cap = export_knowledge_capsule(_project_a_records(), k_anonymity=5, seed=42)
        result = import_knowledge_capsule(cap, rho=0.35, rho_max=0.5, dry_run=True)

        assert result["ok"] is True
        tempered = result["tempered_priors"]
        assert "factor_sharp" in tempered

        raw_dist = cap.factor_priors["factor_sharp"]
        tempered_dist = tempered["factor_sharp"]
        assert math.isclose(sum(tempered_dist), 1.0, abs_tol=1e-6)
        assert max(tempered_dist) < max(raw_dist)

    def test_dry_run_writes_nothing_to_graph_or_radar(self, tmp_path: Path) -> None:
        cap = export_knowledge_capsule(_project_a_records(), k_anonymity=5, seed=42)
        dag_path = tmp_path / "dag.jsonl"
        radar_path = tmp_path / "radar.jsonl"

        graph = BeliefSupersessionGraph(dag_path)
        registry = ReopenRadarRegistry(radar_path)

        result = import_knowledge_capsule(
            cap,
            rho=0.35,
            rho_max=0.5,
            supersession_graph=graph,
            radar_registry=registry,
            low_confidence_threshold=0.6,
            dry_run=True,
        )

        assert result["ok"] is True
        assert result["dry_run"] is True
        assert not dag_path.exists()
        assert not radar_path.exists()
        assert len(result["would_log_provenance"]) >= 1
        assert len(result["deferred_low_confidence"]) >= 1

    def test_live_import_writes_edge_and_defers_low_confidence_pattern(
        self, tmp_path: Path
    ) -> None:
        cap = export_knowledge_capsule(_project_a_records(), k_anonymity=5, seed=42)
        dag_path = tmp_path / "dag.jsonl"
        radar_path = tmp_path / "radar.jsonl"

        graph = BeliefSupersessionGraph(dag_path)
        registry = ReopenRadarRegistry(radar_path)

        result = import_knowledge_capsule(
            cap,
            rho=0.35,
            rho_max=0.5,
            supersession_graph=graph,
            radar_registry=registry,
            low_confidence_threshold=0.6,
            expiry_days=30,
            dry_run=False,
        )

        assert result["ok"] is True
        assert result["dry_run"] is False
        assert dag_path.exists()
        assert radar_path.exists()

        loaded = graph.load()
        assert len(loaded.edges) == 1
        edge = loaded.edges[0]
        assert edge.reason == "tempered_cross_project_transfer_prior"
        assert edge.evidence_digest == cap.capsule_sha256
        assert edge.expiry_utc

        dormant = registry.list_dormant()
        assert len(dormant) >= 1
        assert any("pattern_low_conf" in h.hypothesis_id for h in dormant)


# ---------------------------------------------------------------------------
# 5. Live CLI Roundtrip
# ---------------------------------------------------------------------------


class TestFrontierBeliefSwarmCLI:
    def test_status_lists_all_four_organs(self) -> None:
        proc = _run_cli("status", "--json")
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        data = json.loads(proc.stdout)
        assert data["ok"] is True
        organs = data["organs"]
        for expected in (
            "belief_dag",
            "bayesian_bridge",
            "swarm_thermodynamics",
            "cross_project_transfer",
        ):
            assert expected in organs

    def test_export_and_import_capsule_dry_run_roundtrip(self, tmp_path: Path) -> None:
        records_file = tmp_path / "records.json"
        capsule_file = tmp_path / "capsule.json"
        records_file.write_text(json.dumps(_project_a_records()), encoding="utf-8")

        export_proc = _run_cli(
            "export-capsule",
            "--records-file",
            str(records_file),
            "--out",
            str(capsule_file),
            "--k-anonymity",
            "5",
            "--seed",
            "42",
            "--json",
        )
        assert export_proc.returncode == 0, f"stderr={export_proc.stderr}\nstdout={export_proc.stdout}"
        assert capsule_file.is_file()
        exported = json.loads(export_proc.stdout)
        assert exported["ok"] is True

        import_proc = _run_cli(
            "import-capsule",
            "--capsule-file",
            str(capsule_file),
            "--rho",
            "0.35",
            "--rho-max",
            "0.5",
            "--dry-run",
            "--json",
        )
        assert import_proc.returncode == 0, f"stderr={import_proc.stderr}\nstdout={import_proc.stdout}"
        imported = json.loads(import_proc.stdout)
        assert imported["ok"] is True
        assert imported["dry_run"] is True
        for dist in imported["tempered_priors"].values():
            assert math.isclose(sum(dist), 1.0, abs_tol=1e-6)

    def test_verify_passes_with_required_invariant_fields(self) -> None:
        proc = _run_cli("verify", "--json", "--fail-on-violation", "--seed", "42")
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        data = json.loads(proc.stdout)
        assert data["ok"] is True
        assert data["all_passed"] is True
        invariants = data["invariants"]
        assert len(invariants) == 3

        required_fields = {"name", "status", "passed", "observed", "threshold", "seed", "evidence_hash"}
        by_name: dict[str, dict[str, Any]] = {}
        for inv in invariants:
            assert required_fields.issubset(inv.keys())
            assert inv["status"] == "passed", f"Invariant {inv['name']} was not passed: {inv}"
            assert inv["passed"] is True
            assert isinstance(inv["observed"], dict)
            ev_hash = inv["evidence_hash"]
            assert isinstance(ev_hash, str) and len(ev_hash) == 64
            int(ev_hash, 16)
            by_name[inv["name"]] = inv

        expected_names = {
            "closed_airlock_noninterference",
            "exact_tree_subgraph_convergence",
            "swarm_thermodynamics_stationary_balance",
        }
        assert set(by_name.keys()) == expected_names

        nonint = by_name["closed_airlock_noninterference"]
        assert nonint["observed"]["observed_delta"] == 0

        tree = by_name["exact_tree_subgraph_convergence"]
        assert tree["observed"]["tree_converged"] is True
        assert tree["observed"]["max_abs_err"] < 1e-4
        assert tree["observed"]["extreme_nan_count"] == 0
        assert tree["observed"]["oscillatory_converged"] is False
        assert tree["observed"]["oscillatory_fallback"] == "conservative_prior"

        thermo = by_name["swarm_thermodynamics_stationary_balance"]
        assert thermo["observed"]["helmholtz_residual"] < 1e-9
        assert thermo["observed"]["min_prob"] >= thermo["observed"]["floor_bound"] - 1e-12
        assert thermo["observed"]["temp_after_collapse"] > thermo["observed"]["temp_before"]
        assert thermo["observed"]["temp_after_repel_spike"] > thermo["observed"]["temp_after_collapse"]
        assert thermo["observed"]["monotonic_heat"] is True

    def test_verify_negative_seed_exits_2(self) -> None:
        proc = _run_cli("verify", "--json", "--fail-on-violation", "--seed", "-1")
        assert proc.returncode == 2, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    def test_infer_cli_roundtrip(self) -> None:
        graph_payload = {
            "variables": [
                {"var_id": "r", "cardinality": 2, "prior_log_potentials": [-0.7, -0.3]},
                {"var_id": "a", "cardinality": 2},
            ],
            "factors": [
                {
                    "factor_id": "f_ra",
                    "scope": ["r", "a"],
                    "log_potentials": [0.8, -0.2, -0.3, 1.1],
                    "kind": "table",
                }
            ],
        }
        proc = _run_cli(
            "infer",
            "--graph-json",
            json.dumps(graph_payload),
            "--mode",
            "sum_product",
            "--damping",
            "0.5",
            "--max-iter",
            "50",
            "--json",
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        data = json.loads(proc.stdout)
        assert data["ok"] is True
        res = data["result"]
        assert res["schema_version"] == "BeliefInferenceReceiptV1"
        assert res["converged"] is True
        assert set(res["marginals"].keys()) == {"r", "a"}
        for probs in res["marginals"].values():
            assert math.isclose(sum(probs), 1.0, abs_tol=1e-6)

    def test_thermo_route_and_tick_cli_roundtrip(self) -> None:
        arms_payload = [
            {
                "arm_id": "arm_a",
                "scope": "scope/a",
                "pheromone_strength": 3.0,
                "energy_cost": 0.5,
            },
            {
                "arm_id": "arm_b",
                "scope": "scope/b",
                "pheromone_strength": 0.5,
                "energy_cost": 1.0,
            },
        ]
        route_proc = _run_cli(
            "thermo-route",
            "--arms-json",
            json.dumps(arms_payload),
            "--temperature",
            "1.0",
            "--exploration-floor",
            "0.05",
            "--seed",
            "42",
            "--json",
        )
        assert route_proc.returncode == 0, f"stderr={route_proc.stderr}\nstdout={route_proc.stdout}"
        route_data = json.loads(route_proc.stdout)
        assert route_data["ok"] is True
        route_res = route_data["result"]
        assert route_res["schema_version"] == "ThermoRouteReceiptV1"
        assert route_res["selected_arm"] in ("arm_a", "arm_b")
        assert math.isclose(sum(route_res["probabilities"].values()), 1.0, abs_tol=1e-9)

        tick_proc = _run_cli(
            "thermo-tick",
            "--arms-json",
            json.dumps(arms_payload),
            "--temperature",
            "1.0",
            "--repel-spike",
            "1.5",
            "--json",
        )
        assert tick_proc.returncode == 0, f"stderr={tick_proc.stderr}\nstdout={tick_proc.stdout}"
        tick_data = json.loads(tick_proc.stdout)
        assert tick_data["ok"] is True
        tick_res = tick_data["result"]
        assert tick_res["schema_version"] == "ThermoTickReceiptV1"
        assert tick_res["new_temperature"] > tick_res["previous_temperature"]
        assert tick_res["action"] == "heat"

    def test_bridge_reopen_cli_roundtrip(self) -> None:
        priors_payload = {"belief_old": 0.8, "belief_new": 0.7}
        proc = _run_cli(
            "bridge-reopen",
            "--priors-json",
            json.dumps(priors_payload),
            "--contradicted",
            "--threshold",
            "0.6",
            "--json",
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        data = json.loads(proc.stdout)
        assert data["ok"] is True
        res = data["result"]
        assert res["schema_version"] == "BayesianReopenBridgeReceiptV1"
        assert res["inference_receipt"]["schema_version"] == "BeliefInferenceReceiptV1"
        assert sorted(res["contradicted_beliefs"]) == ["belief_new", "belief_old"]
