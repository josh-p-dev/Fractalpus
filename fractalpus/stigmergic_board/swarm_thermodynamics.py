"""Statistical-mechanics swarm thermodynamics controller for stigmergic routing.

Pure Python 3.10+ stdlib implementation composing cleanly over
``fractalpus.stigmergic_board.{board,pheromone,privacy}``.

Provides:
- Safety-filtered Gibbs/Boltzmann routing over candidate scopes with an
  exploration floor guaranteeing ``pi_i >= eps / |A|`` and ``sum(pi_i) == 1.0``.
- Shannon entropy and Helmholtz free-energy diagnostics.
- Adaptive annealing temperature control with deadband, cooling hysteresis,
  repel-spike reheating, and verified-win cooling.
- Bounded temperature-modulated evaporation (lambda) and reinforcement (alpha).
- Fail-closed verified-receipt reinforcement onto ``StigmergicBoard``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import random
import time
from typing import Any

from fractalpus.stigmergic_board.board import StigmergicBoard
from fractalpus.stigmergic_board.pheromone import normalize_scope
from fractalpus.stigmergic_board.privacy import PrivacyViolationError, validate_no_secrets

_ORGAN_ID = "fractalpus.stigmergic_board.swarm_thermodynamics"

__all__ = [
    "CandidateArm",
    "SwarmThermodynamicsController",
    "ThermoRouteReceipt",
    "ThermoState",
    "ThermoTickReceipt",
]


def _coerce_finite_float(name: str, value: Any) -> float:
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return numeric


def _coerce_non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer >= 0, got {value!r}")
    numeric = int(value)
    if numeric < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return numeric


def _emit_thermo_telemetry(
    *,
    action: str,
    board: StigmergicBoard | None,
    effective: bool,
    before: str,
    after: str,
    receipt_id: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """Fail-open telemetry emitter with DecisionContractV1 + DecisionEffectV1."""
    try:
        from fractalpus.rsi._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return
    except Exception:
        pass

    env_ops_dir = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    inferred_ops: Path | None = None
    if board is not None:
        try:
            inferred_ops = board._infer_ops_dir()
        except Exception:
            inferred_ops = None

    if not env_ops_dir and inferred_ops is None:
        return

    ops_target: str | Path = env_ops_dir if env_ops_dir else inferred_ops  # type: ignore[assignment]
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": "fractalpus.stigmergic_board.board",
        "activation_mechanism": (
            f"fractalpus/stigmergic_board/swarm_thermodynamics.py:"
            f"SwarmThermodynamicsController.{action}"
        ),
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            _ORGAN_ID,
            phase=f"swarm_thermodynamics:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail or {"action": action},
            ops_dir=ops_target,
        )
    except Exception:
        pass


@dataclass
class CandidateArm:
    """A candidate scope/arm evaluated by the thermodynamic routing policy."""

    arm_id: str
    scope: str
    pheromone_strength: float
    energy_cost: float
    repel_strength: float = 0.0
    safe: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ThermoState:
    """Mutable annealing state and hyperparameter bounds for the swarm controller."""

    temperature: float = 1.0
    t_min: float = 0.1
    t_max: float = 10.0
    h_target: float = 0.7
    kappa: float = 0.5
    deadband: float = 0.05
    exploration_floor: float = 0.05
    repel_heat_gain: float = 0.5
    cooling_hysteresis: float = 0.1
    lambda_min: float = 0.01
    lambda_max: float = 0.5
    alpha_min: float = 0.1
    alpha_max: float = 1.0
    tick_count: int = 0

    def __post_init__(self) -> None:
        self.temperature = _coerce_finite_float("temperature", self.temperature)
        self.t_min = _coerce_finite_float("t_min", self.t_min)
        self.t_max = _coerce_finite_float("t_max", self.t_max)
        self.h_target = _coerce_finite_float("h_target", self.h_target)
        self.kappa = _coerce_finite_float("kappa", self.kappa)
        self.deadband = _coerce_finite_float("deadband", self.deadband)
        self.exploration_floor = _coerce_finite_float("exploration_floor", self.exploration_floor)
        self.repel_heat_gain = _coerce_finite_float("repel_heat_gain", self.repel_heat_gain)
        self.cooling_hysteresis = _coerce_finite_float(
            "cooling_hysteresis", self.cooling_hysteresis
        )
        self.lambda_min = _coerce_finite_float("lambda_min", self.lambda_min)
        self.lambda_max = _coerce_finite_float("lambda_max", self.lambda_max)
        self.alpha_min = _coerce_finite_float("alpha_min", self.alpha_min)
        self.alpha_max = _coerce_finite_float("alpha_max", self.alpha_max)
        self.tick_count = _coerce_non_negative_int("tick_count", self.tick_count)

        if self.t_min <= 0.0:
            raise ValueError(f"t_min must be > 0, got {self.t_min!r}")
        if self.t_max < self.t_min:
            raise ValueError(f"t_max ({self.t_max!r}) must be >= t_min ({self.t_min!r})")
        if self.h_target < 0.0:
            raise ValueError(f"h_target must be >= 0, got {self.h_target!r}")
        if self.kappa < 0.0:
            raise ValueError(f"kappa must be >= 0, got {self.kappa!r}")
        if self.deadband < 0.0:
            raise ValueError(f"deadband must be >= 0, got {self.deadband!r}")
        if not (0.0 <= self.exploration_floor < 1.0):
            raise ValueError(
                f"exploration_floor must be in [0.0, 1.0), got {self.exploration_floor!r}"
            )
        if self.repel_heat_gain < 0.0:
            raise ValueError(f"repel_heat_gain must be >= 0, got {self.repel_heat_gain!r}")
        if self.cooling_hysteresis < 0.0:
            raise ValueError(
                f"cooling_hysteresis must be >= 0, got {self.cooling_hysteresis!r}"
            )
        if self.lambda_min < 0.0:
            raise ValueError(f"lambda_min must be >= 0, got {self.lambda_min!r}")
        if self.lambda_min > self.lambda_max:
            raise ValueError(
                f"lambda_min ({self.lambda_min!r}) must be <= lambda_max ({self.lambda_max!r})"
            )
        if self.alpha_min < 0.0:
            raise ValueError(f"alpha_min must be >= 0, got {self.alpha_min!r}")
        if self.alpha_min > self.alpha_max:
            raise ValueError(
                f"alpha_min ({self.alpha_min!r}) must be <= alpha_max ({self.alpha_max!r})"
            )

        self.temperature = min(self.t_max, max(self.t_min, self.temperature))

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": self.temperature,
            "t_min": self.t_min,
            "t_max": self.t_max,
            "h_target": self.h_target,
            "kappa": self.kappa,
            "deadband": self.deadband,
            "exploration_floor": self.exploration_floor,
            "repel_heat_gain": self.repel_heat_gain,
            "cooling_hysteresis": self.cooling_hysteresis,
            "lambda_min": self.lambda_min,
            "lambda_max": self.lambda_max,
            "alpha_min": self.alpha_min,
            "alpha_max": self.alpha_max,
            "tick_count": self.tick_count,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ThermoState:
        return cls(
            temperature=data.get("temperature", 1.0),
            t_min=data.get("t_min", 0.1),
            t_max=data.get("t_max", 10.0),
            h_target=data.get("h_target", 0.7),
            kappa=data.get("kappa", 0.5),
            deadband=data.get("deadband", 0.05),
            exploration_floor=data.get("exploration_floor", 0.05),
            repel_heat_gain=data.get("repel_heat_gain", 0.5),
            cooling_hysteresis=data.get("cooling_hysteresis", 0.1),
            lambda_min=data.get("lambda_min", 0.01),
            lambda_max=data.get("lambda_max", 0.5),
            alpha_min=data.get("alpha_min", 0.1),
            alpha_max=data.get("alpha_max", 1.0),
            tick_count=data.get("tick_count", 0),
        )


@dataclass
class ThermoRouteReceipt:
    """Receipt produced by a thermodynamic routing decision."""

    temperature: float
    probabilities: dict[str, float]
    selected_arm: str
    shannon_entropy: float
    expected_energy: float
    helmholtz_free_energy: float
    exploration_floor: float
    filtered_unsafe_arms: list[str]
    schema_version: str = "ThermoRouteReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "temperature": self.temperature,
            "probabilities": dict(self.probabilities),
            "selected_arm": self.selected_arm,
            "shannon_entropy": self.shannon_entropy,
            "expected_energy": self.expected_energy,
            "helmholtz_free_energy": self.helmholtz_free_energy,
            "exploration_floor": self.exploration_floor,
            "filtered_unsafe_arms": list(self.filtered_unsafe_arms),
        }


@dataclass
class ThermoTickReceipt:
    """Receipt produced by an adaptive annealing temperature controller tick."""

    previous_temperature: float
    new_temperature: float
    shannon_entropy: float
    target_entropy: float
    helmholtz_free_energy: float
    repel_spike: float
    evaporation_rate: float
    reinforcement_rate: float
    action: str
    deadband_active: bool
    schema_version: str = "ThermoTickReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "previous_temperature": self.previous_temperature,
            "new_temperature": self.new_temperature,
            "shannon_entropy": self.shannon_entropy,
            "target_entropy": self.target_entropy,
            "helmholtz_free_energy": self.helmholtz_free_energy,
            "repel_spike": self.repel_spike,
            "evaporation_rate": self.evaporation_rate,
            "reinforcement_rate": self.reinforcement_rate,
            "action": self.action,
            "deadband_active": self.deadband_active,
        }


def _filter_safe_candidates(
    candidates: Sequence[CandidateArm],
) -> tuple[list[CandidateArm], list[str]]:
    safe_arms: list[CandidateArm] = []
    filtered_unsafe_arms: list[str] = []
    for candidate in candidates:
        arm_id = str(candidate.arm_id)
        scope = str(candidate.scope)
        if not candidate.safe or not arm_id.strip() or not scope.strip():
            filtered_unsafe_arms.append(arm_id)
            continue
        try:
            validate_no_secrets(scope, arm_id)
        except PrivacyViolationError:
            filtered_unsafe_arms.append(arm_id)
            continue
        safe_arms.append(candidate)

    if not safe_arms:
        raise ValueError("No safe candidates available for thermodynamic routing")
    return safe_arms, filtered_unsafe_arms


def _compute_gibbs_distribution(
    safe_arms: Sequence[CandidateArm],
    temperature: float,
    exploration_floor: float,
) -> tuple[list[float], float, float, float]:
    """Compute Gibbs probabilities with exploration floor, entropy, energy, and free energy."""
    scores: list[float] = []
    energies: list[float] = []
    for c in safe_arms:
        tau_i = _coerce_finite_float("pheromone_strength", c.pheromone_strength)
        repel_raw = _coerce_finite_float("repel_strength", c.repel_strength)
        energy_i = _coerce_finite_float("energy_cost", c.energy_cost)
        repel_i = max(0.0, repel_raw)
        scores.append((tau_i - repel_i - energy_i) / temperature)
        energies.append(energy_i)

    max_s = max(scores)
    exps = [math.exp(s - max_s) for s in scores]
    denom = sum(exps)
    n_arms = len(safe_arms)
    eps = exploration_floor
    probs = [(1.0 - eps) * (e / denom) + (eps / n_arms) for e in exps]

    shannon_entropy = -sum(pi * math.log(pi) for pi in probs if pi > 0.0)
    expected_energy = sum(pi * energy_i for pi, energy_i in zip(probs, energies))
    helmholtz_free_energy = expected_energy - temperature * shannon_entropy
    return probs, shannon_entropy, expected_energy, helmholtz_free_energy


class SwarmThermodynamicsController:
    """Adaptive statistical-mechanics routing & annealing controller over StigmergicBoard."""

    def __init__(
        self,
        board: StigmergicBoard | None = None,
        state: ThermoState | None = None,
    ) -> None:
        self.board = board
        self.state = state if state is not None else ThermoState()

    def _normalized_temp(self, temperature: float | None = None) -> float:
        t_val = self.state.temperature if temperature is None else _coerce_finite_float(
            "temperature", temperature
        )
        span = max(self.state.t_max - self.state.t_min, 1e-9)
        return max(0.0, min(1.0, (t_val - self.state.t_min) / span))

    def evaporation_rate(self, temperature: float | None = None) -> float:
        u = self._normalized_temp(temperature)
        return self.state.lambda_min + u * (self.state.lambda_max - self.state.lambda_min)

    def reinforcement_rate(self, temperature: float | None = None) -> float:
        u = self._normalized_temp(temperature)
        return self.state.alpha_max - u * (self.state.alpha_max - self.state.alpha_min)

    def route(
        self,
        candidates: Sequence[CandidateArm],
        *,
        seed: int | None = None,
    ) -> ThermoRouteReceipt:
        safe_arms, filtered_unsafe_arms = _filter_safe_candidates(candidates)
        temp = self.state.temperature
        probs, entropy, expected_energy, free_energy = _compute_gibbs_distribution(
            safe_arms,
            temp,
            self.state.exploration_floor,
        )

        prob_map = {arm.arm_id: p for arm, p in zip(safe_arms, probs)}
        if seed is None:
            best_idx = 0
            best_prob = probs[0]
            for idx in range(1, len(probs)):
                if probs[idx] > best_prob:
                    best_prob = probs[idx]
                    best_idx = idx
            selected_arm = safe_arms[best_idx].arm_id
        else:
            rng = random.Random(seed)
            selected_arm = rng.choices([arm.arm_id for arm in safe_arms], weights=probs, k=1)[0]

        receipt = ThermoRouteReceipt(
            temperature=temp,
            probabilities=prob_map,
            selected_arm=selected_arm,
            shannon_entropy=entropy,
            expected_energy=expected_energy,
            helmholtz_free_energy=free_energy,
            exploration_floor=self.state.exploration_floor,
            filtered_unsafe_arms=filtered_unsafe_arms,
        )
        _emit_thermo_telemetry(
            action="route",
            board=self.board,
            effective=True,
            before=f"candidates:{len(safe_arms)}",
            after=f"selected:{selected_arm}",
            receipt_id=f"route:{selected_arm}:{temp:.6f}",
            detail={
                "action": "route",
                "selected_arm": selected_arm,
                "safe_count": len(safe_arms),
                "filtered_unsafe_count": len(filtered_unsafe_arms),
                "temperature": temp,
            },
        )
        return receipt

    def route_from_board(
        self,
        scopes: Sequence[str],
        *,
        energy_costs: Mapping[str, float] | None = None,
        seed: int | None = None,
    ) -> ThermoRouteReceipt:
        if self.board is None:
            raise ValueError("StigmergicBoard is required for route_from_board")

        lam = self.evaporation_rate()
        alpha = self.reinforcement_rate()
        now = time.time()
        costs = energy_costs or {}
        candidates: list[CandidateArm] = []

        for scope in scopes:
            raw_scope = str(scope)
            cost = float(costs.get(raw_scope, 0.0))
            if not raw_scope.strip():
                candidates.append(
                    CandidateArm(
                        arm_id=raw_scope,
                        scope=raw_scope,
                        pheromone_strength=0.0,
                        energy_cost=cost,
                        repel_strength=0.0,
                        safe=False,
                    )
                )
                continue
            try:
                validate_no_secrets(raw_scope)
            except PrivacyViolationError:
                candidates.append(
                    CandidateArm(
                        arm_id=raw_scope,
                        scope=raw_scope,
                        pheromone_strength=0.0,
                        energy_cost=cost,
                        repel_strength=0.0,
                        safe=False,
                    )
                )
                continue

            norm_scope = normalize_scope(raw_scope)
            if not norm_scope:
                candidates.append(
                    CandidateArm(
                        arm_id=raw_scope,
                        scope=raw_scope,
                        pheromone_strength=0.0,
                        energy_cost=cost,
                        repel_strength=0.0,
                        safe=False,
                    )
                )
                continue

            attract_hits = self.board.recall(
                norm_scope,
                kind="attract",
                min_strength=0.0,
                now=now,
                decay_lambda=lam,
                reinforce_alpha=alpha,
            )
            repel_hits = self.board.recall(
                norm_scope,
                kind="repel",
                min_strength=0.0,
                now=now,
                decay_lambda=lam,
                reinforce_alpha=alpha,
            )
            attract_sum = sum(
                ph.effective_strength(now, decay_lambda=lam, reinforce_alpha=alpha)
                for ph in attract_hits
            )
            repel_sum = sum(
                ph.effective_strength(now, decay_lambda=lam, reinforce_alpha=alpha)
                for ph in repel_hits
            )
            candidates.append(
                CandidateArm(
                    arm_id=norm_scope,
                    scope=norm_scope,
                    pheromone_strength=attract_sum,
                    energy_cost=cost,
                    repel_strength=repel_sum,
                    safe=True,
                )
            )

        return self.route(candidates, seed=seed)

    def tick(
        self,
        candidates: Sequence[CandidateArm],
        *,
        repel_spike: float = 0.0,
        verified_win: bool = False,
    ) -> ThermoTickReceipt:
        safe_arms, _ = _filter_safe_candidates(candidates)
        prev_t = self.state.temperature
        _, entropy, _, free_energy = _compute_gibbs_distribution(
            safe_arms,
            prev_t,
            self.state.exploration_floor,
        )

        spike = max(0.0, _coerce_finite_float("repel_spike", repel_spike))
        err = self.state.h_target - entropy

        if spike > 0.0:
            effective_drive = max(0.0, err) + self.state.repel_heat_gain * spike
            action = "heat"
            deadband_active = False
        elif verified_win:
            effective_drive = min(err, 0.0) - max(self.state.cooling_hysteresis, 0.25)
            action = "cool"
            deadband_active = False
        elif abs(err) <= self.state.deadband:
            effective_drive = 0.0
            action = "hold_deadband"
            deadband_active = True
        elif err > self.state.deadband:
            effective_drive = err
            action = "heat"
            deadband_active = False
        else:
            if abs(err) <= self.state.cooling_hysteresis:
                effective_drive = 0.0
                action = "hold_deadband"
                deadband_active = True
            else:
                effective_drive = -(abs(err) - self.state.cooling_hysteresis)
                action = "cool"
                deadband_active = False

        exp_arg = max(-700.0, min(700.0, self.state.kappa * effective_drive))
        new_t = min(self.state.t_max, max(self.state.t_min, prev_t * math.exp(exp_arg)))
        self.state.temperature = new_t
        self.state.tick_count += 1

        evap = self.evaporation_rate(new_t)
        reinf = self.reinforcement_rate(new_t)

        receipt = ThermoTickReceipt(
            previous_temperature=prev_t,
            new_temperature=new_t,
            shannon_entropy=entropy,
            target_entropy=self.state.h_target,
            helmholtz_free_energy=free_energy,
            repel_spike=spike,
            evaporation_rate=evap,
            reinforcement_rate=reinf,
            action=action,
            deadband_active=deadband_active,
        )
        _emit_thermo_telemetry(
            action="tick",
            board=self.board,
            effective=not deadband_active,
            before=f"T:{prev_t:.6f}",
            after=f"{action}:T:{new_t:.6f}",
            receipt_id=f"tick:{self.state.tick_count}:{action}",
            detail={
                "action": "tick",
                "thermo_action": action,
                "previous_temperature": prev_t,
                "new_temperature": new_t,
                "tick_count": self.state.tick_count,
            },
        )
        return receipt

    def reinforce_verified(
        self,
        *,
        scope: str,
        summary: str,
        receipt_id: str,
        verified: bool,
        author_cid: str = "",
        evidence: str = "",
    ) -> dict[str, Any]:
        if not verified:
            return {
                "accepted": False,
                "reinforced": False,
                "reason": "unverified_receipt_rejected",
                "receipt_id": receipt_id,
                "scope": scope,
            }
        if not str(receipt_id).strip():
            return {
                "accepted": False,
                "reinforced": False,
                "reason": "missing_receipt_id",
                "receipt_id": receipt_id,
                "scope": scope,
            }

        validate_no_secrets(scope, summary, receipt_id, evidence)
        norm_scope = normalize_scope(scope)
        alpha = self.reinforcement_rate()
        pheromone_id: str | None = None

        if self.board is not None:
            hits = self.board.recall(norm_scope, kind="attract", min_strength=0.0)
            existing = next((ph for ph in hits if ph.scope == norm_scope), None)
            if existing is not None:
                updated = self.board.reinforce(existing.pheromone_id, strength_boost=alpha)
                pheromone_id = (
                    updated.pheromone_id if updated is not None else existing.pheromone_id
                )
            else:
                created = self.board.post(
                    kind="attract",
                    scope=norm_scope,
                    summary=summary,
                    evidence=evidence or f"verified_receipt:{receipt_id}",
                    author_cid=author_cid,
                    strength=min(1.0, alpha),
                    tags=("verified_receipt", f"receipt:{receipt_id}"),
                )
                pheromone_id = created.pheromone_id

        _emit_thermo_telemetry(
            action="reinforce_verified",
            board=self.board,
            effective=True,
            before=f"scope:{norm_scope}",
            after=f"reinforced:{pheromone_id or 'noop'}",
            receipt_id=receipt_id,
            detail={
                "action": "reinforce_verified",
                "scope": norm_scope,
                "receipt_id": receipt_id,
                "pheromone_id": pheromone_id,
                "alpha": alpha,
            },
        )
        return {
            "accepted": True,
            "reinforced": True,
            "receipt_id": receipt_id,
            "scope": norm_scope,
            "alpha": alpha,
            "pheromone_id": pheromone_id,
        }
