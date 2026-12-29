"""Mathematical & behavioral falsification tests for Frontier F1.2 Active VOI."""

from __future__ import annotations

import json
import math
from pathlib import Path
import random
from typing import Any

import pytest

from fractalpus.voi_planner import (
    ActiveExperimentDesigner,
    AllocationDecision,
    ConformalRiskOracleProtocol,
    DEFAULT_PROBE_MENU,
    ExperimentStepReceipt,
    ObservationResult,
    ProbeValuation,
    SequentialExperimentPlanReceipt,
    VerificationProbe,
    VoIScoutAllocator,
)


class _StubConformalOracle:
    """Minimal protocol-compatible oracle implementing ConformalRiskOracleProtocol."""

    def __init__(
        self,
        *,
        tau: float = 0.35,
        alpha: float = 0.1,
        delta: float = 0.05,
        log_wealth: float = 0.0,
        safe_log_wealth: float = 0.0,
        e_value: float = 1.0,
        alarm_triggered: bool = False,
        safe_certified: bool = False,
        regime_id: int = 0,
        step_count: int = 0,
        abstention_width: float = 0.0,
        alarm_on_step: int | None = None,
        safe_on_step: int | None = None,
    ) -> None:
        self._base: dict[str, Any] = {
            "tau": tau,
            "alpha": alpha,
            "delta": delta,
            "log_wealth": log_wealth,
            "safe_log_wealth": safe_log_wealth,
            "e_value": e_value,
            "alarm_triggered": alarm_triggered,
            "safe_certified": safe_certified,
            "regime_id": regime_id,
            "step_count": step_count,
            "abstention_width": abstention_width,
        }
        self._alarm_on_step = alarm_on_step
        self._safe_on_step = safe_on_step
        self.updates: list[dict[str, Any]] = []

    def get_stratum(self, domain: str) -> dict[str, Any]:
        _ = domain
        return dict(self._base)

    def update(
        self,
        domain: str,
        loss: float,
        *,
        propensity: float = 1.0,
        observed: bool = True,
    ) -> dict[str, Any]:
        self._base["step_count"] += 1
        self.updates.append(
            {
                "domain": domain,
                "loss": loss,
                "propensity": propensity,
                "observed": observed,
            }
        )
        step = self._base["step_count"]
        if self._alarm_on_step is not None and step >= self._alarm_on_step:
            self._base["alarm_triggered"] = True
            self._base["log_wealth"] = 4.5
        if self._safe_on_step is not None and step >= self._safe_on_step:
            self._base["safe_certified"] = True
            self._base["safe_log_wealth"] = 4.5
        return dict(self._base)


def _realized_utility_per_dollar_ms(
    *,
    has_defect: bool,
    recommended_decision: str,
    failure_loss_usd: float,
    criticality: float,
    irreversibility: float,
    total_cost_usd: float,
    total_latency_ms: float,
    latency_weight: float = 1e-5,
) -> float:
    l_fail = failure_loss_usd * criticality * irreversibility
    l_block = min(l_fail * 0.5, failure_loss_usd * 0.25)
    avoided_defect_loss = l_fail if (has_defect and recommended_decision == "hold") else 0.0
    defect_penalty = l_fail if (has_defect and recommended_decision != "hold") else 0.0
    false_positive_loss = l_block if ((not has_defect) and recommended_decision == "hold") else 0.0
    latency_penalty = total_latency_ms * latency_weight
    net_utility = (
        avoided_defect_loss
        - defect_penalty
        - false_positive_loss
        - total_cost_usd
        - latency_penalty
    )
    denom = max((total_cost_usd + 1e-6) * (total_latency_ms + 1.0), 1e-12)
    return net_utility / denom


def _simulate_probe_outcome(
    rng: random.Random,
    probe: VerificationProbe,
    has_defect: bool,
) -> bool:
    if has_defect:
        return rng.random() < probe.sensitivity
    return rng.random() >= probe.specificity


def _bayes_update(prior: float, probe: VerificationProbe, observed_defect: bool) -> float:
    p = max(1e-6, min(1.0 - 1e-6, prior))
    s = probe.sensitivity
    c = probe.specificity
    if observed_defect:
        denom = p * s + (1.0 - p) * (1.0 - c)
        return (p * s) / max(denom, 1e-12)
    denom = p * (1.0 - s) + (1.0 - p) * c
    return (p * (1.0 - s)) / max(denom, 1e-12)


# ---------------------------------------------------------------------------
# 1. Realized Holdout VOI Dominance
# ---------------------------------------------------------------------------


def test_active_voi_dominates_uniform_and_random_baselines_on_holdout() -> None:
    rng = random.Random(20261228)
    n_scenarios = 50
    failure_loss_usd = 100.0
    latency_weight = 1e-5
    tau = 0.65
    risk_ceiling = 1.0 - tau

    active_scores: list[float] = []
    uniform_scores: list[float] = []
    random_scores: list[float] = []

    for idx in range(n_scenarios):
        prior = rng.uniform(0.08, 0.92)
        criticality = rng.uniform(0.6, 2.5)
        irreversibility = rng.uniform(0.6, 2.5)
        has_defect = rng.random() < prior

        # Vary probe reliability slightly per scenario
        probes = tuple(
            VerificationProbe(
                probe_id=p.probe_id,
                cost_usd=p.cost_usd,
                latency_ms=p.latency_ms,
                sensitivity=max(0.55, min(0.99, p.sensitivity + rng.uniform(-0.04, 0.03))),
                specificity=max(0.55, min(0.99, p.specificity + rng.uniform(-0.04, 0.03))),
                domain=f"holdout_{idx}",
            )
            for p in DEFAULT_PROBE_MENU
        )

        # Pre-sample deterministic probe outcomes for paired comparison
        outcome_map = {
            p.probe_id: _simulate_probe_outcome(rng, p, has_defect) for p in probes
        }

        # (a) ActiveExperimentDesigner
        oracle = _StubConformalOracle(tau=tau)
        designer = ActiveExperimentDesigner(
            probes=probes,
            conformal_crc=oracle,
            latency_weight_usd_per_ms=latency_weight,
            failure_loss_usd=failure_loss_usd,
            criticality=criticality,
            irreversibility=irreversibility,
        )
        receipt = designer.run_sequential_plan(
            prior,
            lambda probe, m=outcome_map: m[probe.probe_id],
            domain=f"holdout_{idx}",
        )
        active_scores.append(
            _realized_utility_per_dollar_ms(
                has_defect=has_defect,
                recommended_decision=receipt.recommended_decision,
                failure_loss_usd=failure_loss_usd,
                criticality=criticality,
                irreversibility=irreversibility,
                total_cost_usd=receipt.total_cost_usd,
                total_latency_ms=receipt.total_latency_ms,
                latency_weight=latency_weight,
            )
        )

        # (b) Uniform-all-verify baseline
        u_risk = prior
        u_cost = 0.0
        u_latency = 0.0
        for p in probes:
            u_cost += p.cost_usd
            u_latency += p.latency_ms
            u_risk = _bayes_update(u_risk, p, outcome_map[p.probe_id])
        u_decision = "hold" if u_risk >= risk_ceiling else "act"
        uniform_scores.append(
            _realized_utility_per_dollar_ms(
                has_defect=has_defect,
                recommended_decision=u_decision,
                failure_loss_usd=failure_loss_usd,
                criticality=criticality,
                irreversibility=irreversibility,
                total_cost_usd=u_cost,
                total_latency_ms=u_latency,
                latency_weight=latency_weight,
            )
        )

        # (c) Random-probe baseline (random order & subset)
        r_probes = list(probes)
        rng.shuffle(r_probes)
        k = rng.randint(1, len(r_probes))
        r_risk = prior
        r_cost = 0.0
        r_latency = 0.0
        for p in r_probes[:k]:
            r_cost += p.cost_usd
            r_latency += p.latency_ms
            r_risk = _bayes_update(r_risk, p, outcome_map[p.probe_id])
        r_decision = "hold" if r_risk >= risk_ceiling else "act"
        random_scores.append(
            _realized_utility_per_dollar_ms(
                has_defect=has_defect,
                recommended_decision=r_decision,
                failure_loss_usd=failure_loss_usd,
                criticality=criticality,
                irreversibility=irreversibility,
                total_cost_usd=r_cost,
                total_latency_ms=r_latency,
                latency_weight=latency_weight,
            )
        )

    mean_active = sum(active_scores) / len(active_scores)
    mean_uniform = sum(uniform_scores) / len(uniform_scores)
    mean_random = sum(random_scores) / len(random_scores)

    assert mean_active > mean_uniform, (
        f"Expected ActiveExperimentDesigner ({mean_active:.4f}) > "
        f"uniform-all-verify ({mean_uniform:.4f})"
    )
    assert mean_active > mean_random, (
        f"Expected ActiveExperimentDesigner ({mean_active:.4f}) > "
        f"random-probe baseline ({mean_random:.4f})"
    )


# ---------------------------------------------------------------------------
# 2. Fused Anytime-Valid Stopping Rule
# ---------------------------------------------------------------------------


def test_fused_stopping_grapa_certified_block() -> None:
    oracle = _StubConformalOracle(tau=0.35, alarm_triggered=True, log_wealth=5.0)
    designer = ActiveExperimentDesigner(conformal_crc=oracle)

    should_stop, reason, decision = designer.should_stop(0.2, domain="block_test")
    assert should_stop is True
    assert reason == "grapa_certified_block"
    assert decision == "hold"

    receipt = designer.run_sequential_plan(
        0.2,
        lambda _probe: False,
        domain="block_test",
    )
    assert receipt.stop_reason == "grapa_certified_block"
    assert receipt.recommended_decision == "hold"
    assert receipt.steps == []


def test_fused_stopping_grapa_certified_act() -> None:
    oracle = _StubConformalOracle(tau=0.5, safe_certified=True, safe_log_wealth=5.0)
    designer = ActiveExperimentDesigner(conformal_crc=oracle)

    should_stop, reason, decision = designer.should_stop(0.15, domain="safe_test")
    assert should_stop is True
    assert reason == "grapa_certified_act"
    assert decision == "act"

    receipt = designer.run_sequential_plan(
        0.15,
        lambda _probe: False,
        domain="safe_test",
    )
    assert receipt.stop_reason == "grapa_certified_act"
    assert receipt.recommended_decision == "act"
    assert receipt.steps == []


def test_fused_stopping_marginal_voi_exhausted() -> None:
    expensive_weak = (
        VerificationProbe(
            probe_id="expensive_weak_probe",
            cost_usd=500.0,
            latency_ms=10_000.0,
            sensitivity=0.51,
            specificity=0.51,
        ),
    )
    oracle = _StubConformalOracle(tau=0.4)
    designer = ActiveExperimentDesigner(probes=expensive_weak, conformal_crc=oracle)

    should_stop, reason, decision = designer.should_stop(0.5, domain="voi_exhaust")
    assert should_stop is True
    assert reason == "marginal_voi_exhausted"
    assert decision in {"act", "hold"}

    receipt = designer.run_sequential_plan(
        0.5,
        lambda _probe: True,
        domain="voi_exhaust",
    )
    assert receipt.stop_reason == "marginal_voi_exhausted"
    assert receipt.steps == []


def test_fused_stopping_probe_menu_exhausted() -> None:
    cheap_strong = (
        VerificationProbe(
            probe_id="cheap_a",
            cost_usd=0.0001,
            latency_ms=5.0,
            sensitivity=0.88,
            specificity=0.90,
        ),
        VerificationProbe(
            probe_id="cheap_b",
            cost_usd=0.0002,
            latency_ms=8.0,
            sensitivity=0.85,
            specificity=0.88,
        ),
    )
    oracle = _StubConformalOracle(tau=0.4)
    designer = ActiveExperimentDesigner(probes=cheap_strong, conformal_crc=oracle)

    should_stop, reason, _ = designer.should_stop(
        0.5,
        domain="exhaust_test",
        exclude_ids={"cheap_a", "cheap_b"},
    )
    assert should_stop is True
    assert reason == "probe_menu_exhausted"

    receipt = designer.run_sequential_plan(
        0.5,
        lambda probe: probe.probe_id == "cheap_a",
        domain="exhaust_test",
    )
    assert receipt.stop_reason == "probe_menu_exhausted"
    assert len(receipt.steps) == 2


# ---------------------------------------------------------------------------
# 3. Logged Selection Propensity & IPW Feed
# ---------------------------------------------------------------------------


def test_logged_selection_propensity_and_ipw_feed_exact_match() -> None:
    oracle = _StubConformalOracle(tau=0.4)
    designer = ActiveExperimentDesigner(conformal_crc=oracle)

    receipt = designer.run_sequential_plan(
        0.5,
        lambda probe: probe.probe_id == "hosted_jev_s1",
        domain="ipw_test",
    )
    assert len(receipt.steps) >= 1
    assert len(oracle.updates) == len(receipt.steps)

    for step, update in zip(receipt.steps, oracle.updates):
        assert 0.0 < step.selection_propensity <= 1.0
        assert update["propensity"] == pytest.approx(step.selection_propensity, rel=0.0, abs=1e-12)
        assert update["observed"] is True


def test_evaluate_probes_propensity_normalization_and_singleton() -> None:
    designer = ActiveExperimentDesigner(conformal_crc=_StubConformalOracle())
    vals = designer.evaluate_probes(0.5, domain="norm_test")
    assert len(vals) == len(DEFAULT_PROBE_MENU)
    assert all(isinstance(v, ProbeValuation) for v in vals)
    assert all(0.0 < v.selection_propensity <= 1.0 for v in vals)
    assert math.isclose(sum(v.selection_propensity for v in vals), 1.0, abs_tol=1e-9)

    single = (
        VerificationProbe(
            probe_id="only_one",
            cost_usd=0.001,
            latency_ms=10.0,
            sensitivity=0.8,
            specificity=0.9,
        ),
    )
    single_designer = ActiveExperimentDesigner(
        probes=single,
        conformal_crc=_StubConformalOracle(),
    )
    single_vals = single_designer.evaluate_probes(0.5, domain="singleton_test")
    assert len(single_vals) == 1
    assert single_vals[0].selection_propensity == 1.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"probe_id": "", "cost_usd": 0.01, "latency_ms": 1.0, "sensitivity": 0.8, "specificity": 0.8},
        {"probe_id": "   ", "cost_usd": 0.01, "latency_ms": 1.0, "sensitivity": 0.8, "specificity": 0.8},
        {"probe_id": "neg_cost", "cost_usd": -0.01, "latency_ms": 1.0, "sensitivity": 0.8, "specificity": 0.8},
        {"probe_id": "neg_lat", "cost_usd": 0.01, "latency_ms": -1.0, "sensitivity": 0.8, "specificity": 0.8},
        {"probe_id": "sens_0", "cost_usd": 0.01, "latency_ms": 1.0, "sensitivity": 0.0, "specificity": 0.8},
        {"probe_id": "sens_1", "cost_usd": 0.01, "latency_ms": 1.0, "sensitivity": 1.0, "specificity": 0.8},
        {"probe_id": "spec_0", "cost_usd": 0.01, "latency_ms": 1.0, "sensitivity": 0.8, "specificity": 0.0},
        {"probe_id": "spec_1", "cost_usd": 0.01, "latency_ms": 1.0, "sensitivity": 0.8, "specificity": 1.0},
        {"probe_id": "nan_cost", "cost_usd": float("nan"), "latency_ms": 1.0, "sensitivity": 0.8, "specificity": 0.8},
        {"probe_id": "inf_lat", "cost_usd": 0.01, "latency_ms": float("inf"), "sensitivity": 0.8, "specificity": 0.8},
        {"probe_id": "nan_sens", "cost_usd": 0.01, "latency_ms": 1.0, "sensitivity": float("nan"), "specificity": 0.8},
    ],
)
def test_verification_probe_rejects_invalid_inputs(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        VerificationProbe(**kwargs)


# ---------------------------------------------------------------------------
# 4. Custom Probe Extensibility & Zero Invented Caps
# ---------------------------------------------------------------------------


def test_custom_probe_extensibility_and_deterministic_signature() -> None:
    custom_probes = tuple(
        VerificationProbe(
            probe_id=f"custom_user_probe_{i:02d}",
            cost_usd=0.0001 * (i + 1),
            latency_ms=5.0 * (i + 1),
            sensitivity=0.60 + 0.01 * (i % 35),
            specificity=0.65 + 0.01 * ((i + 7) % 30),
            domain="extensibility",
        )
        for i in range(30)
    )
    designer = ActiveExperimentDesigner(
        probes=custom_probes,
        conformal_crc=_StubConformalOracle(tau=0.4),
    )
    vals = designer.evaluate_probes(0.5, domain="extensibility")
    assert len(vals) == 30
    assert math.isclose(sum(v.selection_propensity for v in vals), 1.0, abs_tol=1e-9)

    r1 = designer.run_sequential_plan(
        0.5,
        lambda p: p.probe_id.endswith("0"),
        domain="extensibility",
    )
    r2 = designer.run_sequential_plan(
        0.5,
        lambda p: p.probe_id.endswith("0"),
        domain="extensibility",
    )
    r3 = designer.run_sequential_plan(
        0.5,
        lambda p: p.probe_id.endswith("1"),
        domain="extensibility",
    )
    assert len(r1.signature) == 64
    assert all(ch in "0123456789abcdef" for ch in r1.signature)
    assert r1.signature == r2.signature
    assert r1.signature != r3.signature


# ---------------------------------------------------------------------------
# 5. Consumer Wiring & Live Ledger Activation
# ---------------------------------------------------------------------------


def test_allocator_consumer_wiring_and_live_ledger_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    allocator = VoIScoutAllocator([], use_jev=False, conformal_crc=_StubConformalOracle(tau=0.4))

    preview = allocator.design_verification_experiment(
        0.5,
        observe_fn=None,
        domain="scout_allocation",
        record_activation=True,
        ops_dir=tmp_path,
    )
    assert isinstance(preview, dict)

    receipt = allocator.design_verification_experiment(
        0.5,
        observe_fn=lambda _probe: False,
        domain="scout_allocation",
        record_activation=True,
        ops_dir=tmp_path,
    )
    assert isinstance(receipt, SequentialExperimentPlanReceipt)
    assert receipt.decision_contract.get("identified_consumer") == "voi_planner.allocator.VoIScoutAllocator"

    ledger_path = tmp_path / "capability_ledger.jsonl"
    assert ledger_path.exists()
    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 2
    for row in rows:
        assert row.get("provenance") == "live_execution"
        contract = (
            (row.get("detail") or {}).get("decision_contract")
            or row.get("decision_contract")
            or {}
        )
        assert contract.get("identified_consumer") == "voi_planner.allocator.VoIScoutAllocator"
        effect = (
            (row.get("detail") or {}).get("decision_effect")
            or row.get("decision_effect")
            or {}
        )
        if effect:
            assert effect.get("provenance") == "live_execution"


def test_allocator_default_selection_propensity_and_exports() -> None:
    decision = AllocationDecision(
        selected=[],
        skipped=[],
        should_stop=True,
        stop_reason="test",
        total_estimated_tokens=0,
        total_estimated_seconds=0.0,
        total_expected_voi=0.0,
        total_cost=0.0,
        calibration_mode="deterministic",
        jev_model="test-model",
        jev_pricing_basis="test",
    )
    assert decision.selection_propensity == 1.0
    assert decision.to_dict()["selection_propensity"] == 1.0

    obs = ObservationResult(
        target_id="t1",
        prior_risk_prob=0.5,
        posterior_risk_prob=0.4,
        prior_entropy_bits=1.0,
        posterior_entropy_bits=0.97,
        entropy_reduction_bits=0.03,
    )
    assert obs.selection_propensity == 1.0

    assert ConformalRiskOracleProtocol is not None
    assert ExperimentStepReceipt is not None


# ---------------------------------------------------------------------------
# 6. Standalone Protocol Fallback & Decision Envelope
# ---------------------------------------------------------------------------


def test_standalone_default_backend_and_decision_envelope() -> None:
    designer = ActiveExperimentDesigner()
    receipt = designer.run_sequential_plan(
        0.5,
        lambda _probe: False,
        domain="standalone_test",
    )
    assert receipt.conformal_backend in {
        "online_conformal_crc",
        "standalone_protocol_fallback",
    }
    assert receipt.decision_contract.get("schema_version") == "DecisionContractV1"
    assert receipt.decision_effect.get("schema_version") == "DecisionEffectV1"


def test_rising_conformal_tau_makes_designer_stricter_never_more_permissive() -> None:
    """Red-team regression: rising conformal tau must tighten gating, never loosen it."""
    from fractalpus.epistemic_calibration.online_conformal_crc import OnlineConformalCRC
    from fractalpus.voi_planner.active_experiment_designer import (
        _StandaloneConformalFallback,
    )

    crc = OnlineConformalCRC(alpha=0.1, delta=0.05, gamma=0.1, initial_tau=0.5)
    domain = "tau_monotonicity_redteam"
    designer = ActiveExperimentDesigner(probes=(), conformal_crc=crc)

    # At initial tau=0.5 -> risk_ceiling=0.5: risk_prob=0.30 is below ceiling -> "act".
    stop_init, reason_init, decision_init = designer.should_stop(0.30, domain=domain)
    assert stop_init is True
    assert reason_init == "probe_menu_exhausted"
    assert decision_init == "act"

    # Observe repeated defects; OnlineConformalCRC must drive tau monotonically upward toward 0.9+.
    tau_history = [float(crc.get_stratum(domain)["tau"])]
    for _ in range(8):
        crc.update(domain, loss=1.0, propensity=1.0, observed=True)
        tau_history.append(float(crc.get_stratum(domain)["tau"]))
    assert tau_history[-1] >= 0.9
    assert all(b >= a for a, b in zip(tau_history, tau_history[1:]))

    # Now with tau >= 0.9 (risk_ceiling <= 0.1), the same risk_prob=0.30 MUST hold,
    # and a 99% confirmed defect MUST NEVER recommend "act".
    stop_strict, _, decision_mid = designer.should_stop(0.30, domain=domain)
    assert stop_strict is True
    assert decision_mid == "hold"

    stop_defect, _, decision_defect = designer.should_stop(0.99, domain=domain)
    assert stop_defect is True
    assert decision_defect == "hold"

    # Even without GRAPA alarm, at tau=1.0 (risk_ceiling=0.0), designer fails closed to "hold".
    stub_max_tau = _StubConformalOracle(tau=1.0, alarm_triggered=False, safe_certified=True)
    strict_designer = ActiveExperimentDesigner(probes=(), conformal_crc=stub_max_tau)
    for probe_risk in (0.01, 0.50, 0.99):
        stop_max, reason_max, decision_max = strict_designer.should_stop(
            probe_risk, domain="max_tau_domain"
        )
        assert stop_max is True
        assert reason_max != "grapa_certified_act"
        assert decision_max == "hold"

    # Safe certification respects risk_ceiling = 1 - tau (at tau=0.9, risk_prob=0.25 must NOT act).
    stub_high_tau = _StubConformalOracle(tau=0.9, alarm_triggered=False, safe_certified=True)
    high_tau_designer = ActiveExperimentDesigner(probes=(), conformal_crc=stub_high_tau)
    _, reason_hi, decision_hi = high_tau_designer.should_stop(0.25, domain="hi_tau_domain")
    assert reason_hi != "grapa_certified_act"
    assert decision_hi == "hold"

    # _StandaloneConformalFallback must also raise tau when loss > alpha.
    fallback = _StandaloneConformalFallback(alpha=0.1, delta=0.05, initial_tau=0.5)
    tau_before = float(fallback.get_stratum("fb")["tau"])
    fallback.update("fb", loss=1.0, propensity=1.0, observed=True)
    tau_after = float(fallback.get_stratum("fb")["tau"])
    assert tau_after > tau_before
