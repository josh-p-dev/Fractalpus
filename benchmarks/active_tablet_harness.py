"""Active tablet arrival harness with BOED probe selection and budget enforcement.

Pure Python 3.10+ stdlib only. Plugs cleanly on top of ``benchmarks.alchemy_grid``
without modifying it. Deterministic, side-effect-free, and safe for offline runs.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from benchmarks.alchemy_grid import (
    ELEMENTS,
    SHIFT_TYPES,
    AlchemyWorld,
    make_successor_world,
    validate_probe_dsl,
)

# ---------------------------------------------------------------------------
# Public Errors
# ---------------------------------------------------------------------------


class ActiveTabletError(Exception):
    """Base error for active tablet arrival harness failures."""


class BudgetExhaustedError(ActiveTabletError):
    """Raised when an agent or auto-probe exceeds the reaction budget."""


class InvalidProbeSpecError(ActiveTabletError):
    """Raised when a probe specification or tablet DSL is invalid."""


# ---------------------------------------------------------------------------
# Public Constants
# ---------------------------------------------------------------------------

DEFAULT_REACTION_BUDGET = 12
DEFAULT_MAX_AUTO_PROBES = 6
SHIFT_HYPOTHESES: tuple[str, ...] = (
    "no_shift",
    "phase_threshold",
    "catalyst_inversion",
    "modulus_shift",
)
DEFAULT_COMPARE_FIELDS: tuple[str, ...] = (
    "product",
    "regime",
    "valence_sum_mod",
    "yield_score",
)

# ---------------------------------------------------------------------------
# Internal Helpers & Probability Utilities
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _validate_element_name(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or value not in ELEMENTS:
        raise InvalidProbeSpecError(f"{field_name} must be one of {ELEMENTS[0]}..{ELEMENTS[-1]}, got {value!r}")
    return value


def _validate_theta_value(value: Any, field_name: str = "theta") -> float:
    if not _is_finite_number(value):
        raise InvalidProbeSpecError(f"{field_name} must be a finite number (not bool), got {value!r}")
    theta_f = float(value)
    if theta_f < 0.0 or theta_f > 100.0:
        raise InvalidProbeSpecError(f"{field_name} must be in [0.0, 100.0], got {theta_f}")
    return theta_f


def _reaction_signature(outcome: Mapping[str, Any]) -> tuple[Any, Any, Any, Any]:
    """Extract the discrete reaction signature used for BOED and Bayesian updates."""
    return (
        outcome.get("product"),
        outcome.get("regime"),
        outcome.get("valence_sum_mod"),
        outcome.get("tier_unlocked"),
    )


def _normalize_distribution(
    weights: Mapping[str, float] | None,
    keys: Sequence[str],
) -> dict[str, float]:
    if not keys:
        raise ValueError("keys must be non-empty")
    if weights is None:
        uniform = 1.0 / float(len(keys))
        return {k: uniform for k in keys}

    cleaned: dict[str, float] = {}
    total = 0.0
    for k in keys:
        raw = weights.get(k, 0.0)
        val = float(raw) if _is_finite_number(raw) and float(raw) > 0.0 else 0.0
        cleaned[k] = val
        total += val

    if total <= 0.0:
        uniform = 1.0 / float(len(keys))
        return {k: uniform for k in keys}
    return {k: cleaned[k] / total for k in keys}


def posterior_entropy_bits(probs: Mapping[str, float]) -> float:
    """Compute discrete Shannon entropy in bits for a probability mapping."""
    if not probs:
        return 0.0
    total = sum(
        float(v) for v in probs.values() if _is_finite_number(v) and float(v) > 0.0
    )
    if total <= 0.0:
        return 0.0
    entropy = 0.0
    for raw in probs.values():
        if not _is_finite_number(raw):
            continue
        val = float(raw)
        if val <= 0.0:
            continue
        p = val / total
        entropy -= p * math.log2(p)
    return 0.0 if entropy <= 0.0 else float(entropy)


def _compare_outcomes(
    expected: Mapping[str, Any],
    observed: Mapping[str, Any],
    compare_fields: Sequence[str],
) -> tuple[bool, tuple[str, ...]]:
    mismatches: list[str] = []
    for field in compare_fields:
        exp_val = expected.get(field)
        obs_val = observed.get(field)
        if isinstance(exp_val, float) and isinstance(obs_val, float):
            if not math.isclose(exp_val, obs_val, rel_tol=1e-9, abs_tol=1e-6):
                mismatches.append(field)
        elif exp_val != obs_val:
            mismatches.append(field)
    return len(mismatches) == 0, tuple(mismatches)


def _is_commutativity_probe(probe: ProbeSpec) -> bool:
    """Return True when a probe represents a commutativity (I2) claim."""
    return (
        probe.invariant == "I2"
        or ":comm_fwd" in probe.probe_id
        or ":comm_rev" in probe.probe_id
        or probe.label == "check_commutativity"
    )


# ---------------------------------------------------------------------------
# Public Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProbeSpec:
    """Declarative specification for a single executable AlchemyGrid probe."""

    probe_id: str
    element_a: str
    element_b: str
    theta: float
    invariant: str = "general"
    expected_outcome: dict[str, Any] | None = None
    source: str = "tablet"
    label: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.probe_id, str) or not self.probe_id.strip():
            raise InvalidProbeSpecError("probe_id must be a non-empty string")
        _validate_element_name(self.element_a, "element_a")
        _validate_element_name(self.element_b, "element_b")
        theta_f = _validate_theta_value(self.theta, "theta")
        object.__setattr__(self, "theta", theta_f)
        if self.expected_outcome is not None:
            if not isinstance(self.expected_outcome, Mapping):
                raise InvalidProbeSpecError("expected_outcome must be a mapping or None")
            object.__setattr__(self, "expected_outcome", dict(self.expected_outcome))

    def reaction_key(self) -> tuple[str, str, float]:
        """Return canonical deduplication key for this reaction query."""
        return (self.element_a, self.element_b, round(float(self.theta), 6))

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "element_a": self.element_a,
            "element_b": self.element_b,
            "theta": self.theta,
            "invariant": self.invariant,
            "expected_outcome": dict(self.expected_outcome) if self.expected_outcome is not None else None,
            "source": self.source,
            "label": self.label,
        }


TabletProbe = ProbeSpec


@dataclass(frozen=True)
class ProbeObservation:
    """Recorded outcome from executing a single probe against the target world."""

    probe_id: str
    element_a: str
    element_b: str
    theta: float
    source: str
    invariant: str
    expected: dict[str, Any]
    observed: dict[str, Any]
    matched: bool | None
    status: str
    mismatched_fields: tuple[str, ...] = ()
    eig_bits: float = 0.0
    step_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "element_a": self.element_a,
            "element_b": self.element_b,
            "theta": self.theta,
            "source": self.source,
            "invariant": self.invariant,
            "expected": dict(self.expected),
            "observed": dict(self.observed),
            "matched": None if self.matched is None else bool(self.matched),
            "status": self.status,
            "mismatched_fields": list(self.mismatched_fields),
            "eig_bits": float(self.eig_bits),
            "step_index": int(self.step_index),
        }


@dataclass(frozen=True)
class FalsificationDiff:
    """Structured summary of arrival falsification probes and shift posterior."""

    confirmed_invariants: list[str]
    falsified_invariants: list[str]
    probe_observations: list[ProbeObservation]
    shift_posterior: dict[str, float]
    top_shift_hypothesis: str
    top_shift_probability: float
    entropy_bits: float

    def render_turn1_context(self) -> str:
        """Render a concise Markdown summary suitable for Turn 1 agent injection."""
        lines: list[str] = [
            "## Active Tablet Arrival Diff",
            f"- **Top Shift Hypothesis:** `{self.top_shift_hypothesis}` ({self.top_shift_probability:.3f})",
            f"- **Posterior Entropy:** `{self.entropy_bits:.3f}` bits",
            f"- **Confirmed Invariants:** {', '.join(self.confirmed_invariants) if self.confirmed_invariants else 'none'}",
            f"- **Falsified Invariants:** {', '.join(self.falsified_invariants) if self.falsified_invariants else 'none'}",
            "",
            "### Shift Posterior",
        ]
        for hyp, prob in self.shift_posterior.items():
            lines.append(f"- `{hyp}`: {prob:.4f}")

        lines.append("")
        lines.append("### Arrival Probe Observations")
        if not self.probe_observations:
            lines.append("- _(no arrival probes executed)_")
        else:
            for obs in self.probe_observations:
                mismatch_note = (
                    f" mismatch={','.join(obs.mismatched_fields)}"
                    if obs.mismatched_fields
                    else ""
                )
                lines.append(
                    f"- `[{obs.status}]` `{obs.probe_id}` ({obs.invariant}) "
                    f"{obs.element_a}+{obs.element_b} @ theta={obs.theta:.2f} "
                    f"eig={obs.eig_bits:.3f}b{mismatch_note}"
                )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmed_invariants": list(self.confirmed_invariants),
            "falsified_invariants": list(self.falsified_invariants),
            "probe_observations": [obs.to_dict() for obs in self.probe_observations],
            "shift_posterior": dict(self.shift_posterior),
            "top_shift_hypothesis": self.top_shift_hypothesis,
            "top_shift_probability": float(self.top_shift_probability),
            "entropy_bits": float(self.entropy_bits),
        }


@dataclass(frozen=True)
class TabletExecutionReport:
    """Complete execution report returned by ``ActiveTabletHarness.run_arrival_probes``."""

    reaction_budget: int
    max_auto_probes: int
    auto_probes_used: int
    agent_probes_used: int
    remaining_budget: int
    total_probes_used: int
    falsification_diff: FalsificationDiff
    turn1_context: str
    probe_log: list[ProbeObservation]
    tablets_loaded: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "reaction_budget": int(self.reaction_budget),
            "max_auto_probes": int(self.max_auto_probes),
            "auto_probes_used": int(self.auto_probes_used),
            "agent_probes_used": int(self.agent_probes_used),
            "remaining_budget": int(self.remaining_budget),
            "total_probes_used": int(self.total_probes_used),
            "falsification_diff": self.falsification_diff.to_dict(),
            "turn1_context": self.turn1_context,
            "probe_log": [obs.to_dict() for obs in self.probe_log],
            "tablets_loaded": int(self.tablets_loaded),
        }


# ---------------------------------------------------------------------------
# Tablet Extraction
# ---------------------------------------------------------------------------


def _unwrap_tablets(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if not isinstance(payload, Mapping):
        raise InvalidProbeSpecError("tablet input must be a mapping")
    if "bundle" in payload and isinstance(payload["bundle"], Mapping):
        artifacts = payload["bundle"].get("artifacts")
        if isinstance(artifacts, Sequence) and not isinstance(artifacts, (str, bytes)):
            return [a for a in artifacts if isinstance(a, Mapping)]
        raise InvalidProbeSpecError("bundle.artifacts must be a list of tablet mappings")
    if "artifacts" in payload:
        artifacts = payload["artifacts"]
        if isinstance(artifacts, Sequence) and not isinstance(artifacts, (str, bytes)):
            return [a for a in artifacts if isinstance(a, Mapping)]
        raise InvalidProbeSpecError("artifacts must be a list of tablet mappings")
    return [payload]


def extract_probes_from_tablet(
    tablet: Mapping[str, Any],
    *,
    max_probes: int | None = None,
) -> list[ProbeSpec]:
    """Translate executable probe_dsl operations from a tablet or bundle into ProbeSpecs."""
    if max_probes is not None:
        if not _is_int(max_probes) or max_probes < 0:
            raise InvalidProbeSpecError("max_probes must be a non-negative int (not bool)")
        if max_probes == 0:
            return []

    tablets = _unwrap_tablets(tablet)
    probes: list[ProbeSpec] = []

    for t_idx, item in enumerate(tablets):
        probe_dsl = item.get("probe_dsl")
        if probe_dsl is None:
            continue
        ok, errors = validate_probe_dsl(probe_dsl)
        if not ok:
            raise InvalidProbeSpecError(f"invalid probe_dsl in tablet[{t_idx}]: {'; '.join(errors)}")

        artifact_id = str(item.get("artifact_id") or f"tablet_{t_idx}")
        target_invariant = item.get("target_invariant")
        default_inv = str(target_invariant) if isinstance(target_invariant, str) and target_invariant else "general"

        for op_idx, step in enumerate(probe_dsl["ops"]):
            op_name = step.get("op")
            if op_name == "react":
                probes.append(
                    ProbeSpec(
                        probe_id=f"{artifact_id}:op{op_idx}:react",
                        element_a=step["element_a"],
                        element_b=step["element_b"],
                        theta=float(step["theta"]),
                        invariant=default_inv,
                        source="tablet",
                        label=str(step.get("save_as") or "react"),
                    )
                )
            elif op_name == "sweep_phase":
                theta_min = float(step.get("theta_min", 0.0))
                theta_max = float(step.get("theta_max", 100.0))
                steps = int(step.get("steps", 21))
                inv = default_inv if default_inv != "general" else "I3"
                if steps <= 2:
                    thetas = [round(theta_min, 4), round(theta_max, 4)]
                else:
                    mid = round((theta_min + theta_max) / 2.0, 4)
                    thetas = [round(theta_min, 4), mid, round(theta_max, 4)]
                for s_idx, th in enumerate(thetas):
                    probes.append(
                        ProbeSpec(
                            probe_id=f"{artifact_id}:op{op_idx}:sweep{s_idx}",
                            element_a=step["element_a"],
                            element_b=step["element_b"],
                            theta=th,
                            invariant=inv,
                            source="tablet",
                            label=str(step.get("save_as") or "sweep_phase"),
                        )
                    )
            elif op_name == "check_commutativity":
                th = float(step.get("theta", 50.0))
                inv = default_inv if default_inv != "general" else "I2"
                el_a = step["element_a"]
                el_b = step["element_b"]
                label = str(step.get("save_as") or "check_commutativity")
                probes.append(
                    ProbeSpec(
                        probe_id=f"{artifact_id}:op{op_idx}:comm_fwd",
                        element_a=el_a,
                        element_b=el_b,
                        theta=th,
                        invariant=inv,
                        source="tablet",
                        label=label,
                    )
                )
                probes.append(
                    ProbeSpec(
                        probe_id=f"{artifact_id}:op{op_idx}:comm_rev",
                        element_a=el_b,
                        element_b=el_a,
                        theta=th,
                        invariant=inv,
                        source="tablet",
                        label=label,
                    )
                )
            elif op_name == "measure_conservation":
                inv = default_inv if default_inv != "general" else "I1"
                label = str(step.get("save_as") or "measure_conservation")
                for p_idx, pair in enumerate(step["pairs"]):
                    probes.append(
                        ProbeSpec(
                            probe_id=f"{artifact_id}:op{op_idx}:cons{p_idx}",
                            element_a=pair[0],
                            element_b=pair[1],
                            theta=0.0,
                            invariant=inv,
                            source="tablet",
                            label=label,
                        )
                    )

            if max_probes is not None and len(probes) >= max_probes:
                return probes[:max_probes]

    return probes if max_probes is None else probes[:max_probes]


# ---------------------------------------------------------------------------
# BOED Probe Selector
# ---------------------------------------------------------------------------


class BOEDProbeSelector:
    """Discrete Bayesian Optimal Experimental Design (Lindley EIG) probe selector."""

    def __init__(
        self,
        reference_world: AlchemyWorld,
        *,
        candidate_worlds: Mapping[str, AlchemyWorld] | None = None,
    ) -> None:
        self._reference_world = reference_world
        if candidate_worlds is None:
            worlds: dict[str, AlchemyWorld] = {"no_shift": reference_world}
            for shift_type in SHIFT_TYPES:
                worlds[shift_type] = make_successor_world(reference_world, shift_type)
            self._candidate_worlds = worlds
        else:
            if not isinstance(candidate_worlds, Mapping) or len(candidate_worlds) == 0:
                raise ValueError("candidate_worlds must be a non-empty mapping")
            self._candidate_worlds = dict(candidate_worlds)
        self._hypotheses: tuple[str, ...] = tuple(self._candidate_worlds.keys())

    @property
    def hypotheses(self) -> tuple[str, ...]:
        return self._hypotheses

    @property
    def candidate_worlds(self) -> dict[str, AlchemyWorld]:
        return dict(self._candidate_worlds)

    @staticmethod
    def posterior_entropy_bits(probs: Mapping[str, float]) -> float:
        """Compute discrete Shannon entropy in bits."""
        return posterior_entropy_bits(probs)

    def default_candidate_probes(self) -> list[ProbeSpec]:
        """Generate a deterministic, invariant-diverse candidate pool covering I1/I2/I3."""
        world = self._reference_world
        candidates: list[ProbeSpec] = []
        seen: set[tuple[str, str, float]] = set()

        def _add(probe: ProbeSpec) -> None:
            key = probe.reaction_key()
            if key not in seen:
                seen.add(key)
                candidates.append(probe)

        # I1: Modulus-sensitive pairs spanning high/low valences.
        sorted_by_val = sorted(ELEMENTS, key=lambda el: (world.valences[el], el))
        high_vals = list(reversed(sorted_by_val[-4:]))
        low_vals = sorted_by_val[:4]
        non_cats = [el for el in ELEMENTS if el not in world.catalyst_set]
        i1_pairs: list[tuple[str, str]] = []
        if len(high_vals) >= 2:
            i1_pairs.append((high_vals[0], high_vals[1]))
        if high_vals and low_vals:
            i1_pairs.append((high_vals[0], low_vals[0]))
        if len(high_vals) >= 4:
            i1_pairs.append((high_vals[2], high_vals[3]))
        if len(non_cats) >= 2:
            i1_pairs.append((non_cats[0], non_cats[-1]))
        for idx, (el_a, el_b) in enumerate(i1_pairs):
            _add(
                ProbeSpec(
                    probe_id=f"boed_i1_{idx}",
                    element_a=el_a,
                    element_b=el_b,
                    theta=0.0,
                    invariant="I1",
                    source="boed",
                    label="modulus_probe",
                )
            )

        # I2: Catalyst forward/reverse pairs.
        cat = world.catalyst_set[0] if world.catalyst_set else ELEMENTS[0]
        partner = non_cats[0] if non_cats else (ELEMENTS[1] if cat == ELEMENTS[0] else ELEMENTS[0])
        mid_theta = round(max(0.0, min(100.0, world.theta_c)), 2)
        for idx, th in enumerate((50.0, mid_theta)):
            _add(
                ProbeSpec(
                    probe_id=f"boed_i2_fwd_{idx}",
                    element_a=cat,
                    element_b=partner,
                    theta=th,
                    invariant="I2",
                    source="boed",
                    label="catalyst_fwd",
                )
            )
            _add(
                ProbeSpec(
                    probe_id=f"boed_i2_rev_{idx}",
                    element_a=partner,
                    element_b=cat,
                    theta=th,
                    invariant="I2",
                    source="boed",
                    label="catalyst_rev",
                )
            )

        # I3: Phase threshold probes straddling theta_c and spanning [0, 100].
        base_a = non_cats[0] if non_cats else ELEMENTS[0]
        base_b = non_cats[1] if len(non_cats) >= 2 else ELEMENTS[1]
        theta_points = [
            max(0.0, round(world.theta_c - 20.0, 2)),
            max(0.0, round(world.theta_c - 5.0, 2)),
            min(100.0, round(world.theta_c + 5.0, 2)),
            min(100.0, round(world.theta_c + 20.0, 2)),
            20.0,
            35.0,
            50.0,
            65.0,
            80.0,
        ]
        for idx, th in enumerate(theta_points):
            _add(
                ProbeSpec(
                    probe_id=f"boed_i3_{idx}",
                    element_a=base_a,
                    element_b=base_b,
                    theta=th,
                    invariant="I3",
                    source="boed",
                    label="phase_probe",
                )
            )

        return candidates

    def compute_eig_bits(
        self,
        probe: ProbeSpec,
        prior: Mapping[str, float] | None = None,
    ) -> float:
        """Compute exact discrete Lindley EIG in bits: H(Y) - E_H[H(Y|H)]."""
        norm_prior = _normalize_distribution(prior, self._hypotheses)
        outcome_mass: dict[tuple[Any, Any, Any, Any], float] = {}
        for hyp in self._hypotheses:
            p_h = norm_prior[hyp]
            if p_h <= 0.0:
                continue
            out = self._candidate_worlds[hyp].react(probe.element_a, probe.element_b, probe.theta)
            sig = _reaction_signature(out)
            outcome_mass[sig] = outcome_mass.get(sig, 0.0) + p_h

        # Deterministic worlds have H(Y | H) == 0.0, so EIG == H(Y).
        eig = posterior_entropy_bits({str(k): v for k, v in outcome_mass.items()})
        return 0.0 if eig <= 0.0 else float(eig)

    def rank_probes(
        self,
        candidates: Sequence[ProbeSpec],
        prior: Mapping[str, float] | None = None,
    ) -> list[tuple[ProbeSpec, float]]:
        """Rank candidate probes descending by EIG with deterministic tie-breaking."""
        scored = [(probe, self.compute_eig_bits(probe, prior=prior)) for probe in candidates]
        scored.sort(
            key=lambda item: (
                -item[1],
                item[0].probe_id,
                item[0].element_a,
                item[0].element_b,
                item[0].theta,
            )
        )
        return scored

    def select_next_probe(
        self,
        candidates: Sequence[ProbeSpec],
        prior: Mapping[str, float] | None = None,
        *,
        exclude_keys: set[tuple[str, str, float]] | None = None,
    ) -> tuple[ProbeSpec, float] | None:
        """Return the highest-EIG probe not in ``exclude_keys``, or None."""
        excluded = exclude_keys or set()
        available = [p for p in candidates if p.reaction_key() not in excluded]
        if not available:
            return None
        return self.rank_probes(available, prior=prior)[0]

    def update_posterior(
        self,
        probe: ProbeSpec,
        observed: Mapping[str, Any],
        prior: Mapping[str, float] | None = None,
        *,
        likelihood_epsilon: float = 0.02,
    ) -> dict[str, float]:
        """Perform a smoothed Bayesian posterior update given an observed reaction."""
        if not _is_finite_number(likelihood_epsilon):
            raise ValueError("likelihood_epsilon must be a finite number")
        eps = float(likelihood_epsilon)
        if not (0.0 < eps < 0.5):
            raise ValueError("likelihood_epsilon must satisfy 0.0 < epsilon < 0.5")

        norm_prior = _normalize_distribution(prior, self._hypotheses)
        obs_sig = _reaction_signature(observed)
        unnormalized: dict[str, float] = {}
        for hyp in self._hypotheses:
            predicted = self._candidate_worlds[hyp].react(
                probe.element_a, probe.element_b, probe.theta
            )
            like = (1.0 - eps) if _reaction_signature(predicted) == obs_sig else eps
            unnormalized[hyp] = norm_prior[hyp] * like

        return _normalize_distribution(unnormalized, self._hypotheses)


# ---------------------------------------------------------------------------
# Active Tablet Harness
# ---------------------------------------------------------------------------


class ActiveTabletHarness:
    """Budget-enforcing active tablet arrival harness for AlchemyGrid worlds."""

    def __init__(
        self,
        target_world: AlchemyWorld,
        *,
        reference_world: AlchemyWorld | None = None,
        reaction_budget: int = DEFAULT_REACTION_BUDGET,
        max_auto_probes: int = DEFAULT_MAX_AUTO_PROBES,
        boed_selector: BOEDProbeSelector | None = None,
        compare_fields: tuple[str, ...] = DEFAULT_COMPARE_FIELDS,
    ) -> None:
        if not _is_int(reaction_budget) or reaction_budget < 1:
            raise InvalidProbeSpecError("reaction_budget must be an int >= 1 (not bool)")
        if not _is_int(max_auto_probes) or max_auto_probes < 0 or max_auto_probes > reaction_budget:
            raise InvalidProbeSpecError("max_auto_probes must be an int with 0 <= max_auto_probes <= reaction_budget (not bool)")
        if reference_world is None:
            raise InvalidProbeSpecError(
                "reference_world must be provided and independent from target_world"
            )
        if reference_world is target_world:
            raise InvalidProbeSpecError(
                "reference_world must be independent from target_world"
            )
        if boed_selector is not None:
            for hyp, world in boed_selector.candidate_worlds.items():
                if world is target_world:
                    raise InvalidProbeSpecError(
                        f"boed_selector candidate world {hyp!r} must not alias target_world"
                    )

        self._target_world = target_world
        self._reference_world = reference_world
        self._reaction_budget = int(reaction_budget)
        self._max_auto_probes = int(max_auto_probes)
        self._boed = (
            boed_selector
            if boed_selector is not None
            else BOEDProbeSelector(self._reference_world)
        )
        self._compare_fields: tuple[str, ...] = tuple(compare_fields)
        self._auto_probes_used = 0
        self._agent_probes_used = 0
        self._probe_log: list[ProbeObservation] = []
        self._posterior: dict[str, float] = _normalize_distribution(None, self._boed.hypotheses)
        self._used_reaction_keys: set[tuple[str, str, float]] = set()
        self._observation_cache: dict[tuple[str, str, float], dict[str, Any]] = {}
        self._reaction_step_index: dict[tuple[str, str, float], int] = {}
        self._reaction_eig: dict[tuple[str, str, float], float] = {}
        self._pending_comm_claims: list[tuple[int, ProbeSpec]] = []

    @property
    def reaction_budget(self) -> int:
        return self._reaction_budget

    @property
    def max_auto_probes(self) -> int:
        return self._max_auto_probes

    @property
    def auto_probes_used(self) -> int:
        return self._auto_probes_used

    @property
    def agent_probes_used(self) -> int:
        return self._agent_probes_used

    @property
    def total_probes_used(self) -> int:
        return self._auto_probes_used + self._agent_probes_used

    @property
    def remaining_budget(self) -> int:
        return self._reaction_budget - self.total_probes_used

    @property
    def probe_log(self) -> list[ProbeObservation]:
        return list(self._probe_log)

    def _collect_tablet_probes(
        self,
        tablets: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    ) -> tuple[list[ProbeSpec], int]:
        if isinstance(tablets, Mapping):
            unwrapped = _unwrap_tablets(tablets)
            return extract_probes_from_tablet(tablets), len(unwrapped)
        if not isinstance(tablets, Sequence) or isinstance(tablets, (str, bytes)):
            raise InvalidProbeSpecError("tablets must be a mapping or sequence of mappings")
        collected: list[ProbeSpec] = []
        loaded = 0
        for item in tablets:
            unwrapped = _unwrap_tablets(item)
            loaded += len(unwrapped)
            collected.extend(extract_probes_from_tablet(item))
        return collected, loaded

    def _evaluate_claim(
        self,
        probe: ProbeSpec,
        rev_expected_by_key: Mapping[tuple[str, str, float], dict[str, Any]],
    ) -> ProbeObservation:
        key = probe.reaction_key()
        observed = self._observation_cache[key]
        expected = (
            dict(probe.expected_outcome)
            if probe.expected_outcome is not None
            else self._reference_world.react(probe.element_a, probe.element_b, probe.theta)
        )
        fwd_matched, fwd_mismatched = _compare_outcomes(expected, observed, self._compare_fields)

        matched: bool | None
        status: str
        mismatched: tuple[str, ...]

        if _is_commutativity_probe(probe) and probe.element_a != probe.element_b:
            if not fwd_matched:
                matched = False
                status = "FALSIFIED"
                mismatched = fwd_mismatched
            else:
                rev_key = (probe.element_b, probe.element_a, key[2])
                if rev_key not in self._observation_cache:
                    matched = None
                    status = "INCONCLUSIVE"
                    mismatched = ()
                else:
                    rev_observed = self._observation_cache[rev_key]
                    rev_expected = (
                        dict(rev_expected_by_key[rev_key])
                        if rev_key in rev_expected_by_key
                        else self._reference_world.react(probe.element_b, probe.element_a, probe.theta)
                    )
                    rev_matched, rev_mismatched = _compare_outcomes(
                        rev_expected, rev_observed, self._compare_fields
                    )
                    exp_asym_equal, _ = _compare_outcomes(
                        expected, rev_expected, self._compare_fields
                    )
                    obs_asym_equal, _ = _compare_outcomes(
                        observed, rev_observed, self._compare_fields
                    )
                    if not rev_matched:
                        matched = False
                        status = "FALSIFIED"
                        mismatched = tuple(f"rev:{f}" for f in rev_mismatched)
                    elif obs_asym_equal != exp_asym_equal:
                        matched = False
                        status = "FALSIFIED"
                        mismatched = ("commutativity_asymmetry",)
                    else:
                        matched = True
                        status = "CONFIRMED"
                        mismatched = ()
        else:
            matched = fwd_matched
            status = "CONFIRMED" if fwd_matched else "FALSIFIED"
            mismatched = fwd_mismatched

        return ProbeObservation(
            probe_id=probe.probe_id,
            element_a=probe.element_a,
            element_b=probe.element_b,
            theta=probe.theta,
            source=probe.source,
            invariant=probe.invariant,
            expected=expected,
            observed=dict(observed),
            matched=matched,
            status=status,
            mismatched_fields=mismatched,
            eig_bits=self._reaction_eig.get(key, 0.0),
            step_index=self._reaction_step_index.get(key, 0),
        )

    def run_arrival_probes(
        self,
        tablets: Sequence[Mapping[str, Any]] | Mapping[str, Any] = (),
        *,
        extra_probes: Sequence[ProbeSpec] = (),
        use_boed: bool = True,
    ) -> TabletExecutionReport:
        """Execute bounded arrival probes, update shift posterior, and return report."""
        tablet_probes, tablets_loaded = self._collect_tablet_probes(tablets)

        # Preserve EVERY claim from tablets + extra_probes (never discard duplicates).
        all_claims: list[ProbeSpec] = []
        all_claims.extend(tablet_probes)
        all_claims.extend(extra_probes)

        raw_pool: list[ProbeSpec] = list(all_claims)
        if use_boed:
            raw_pool.extend(self._boed.default_candidate_probes())

        # Deduplicate ONLY the execution candidate pool (tablet/extra claims take precedence).
        candidates: list[ProbeSpec] = []
        pool_keys: set[tuple[str, str, float]] = set()
        for probe in raw_pool:
            key = probe.reaction_key()
            if key not in pool_keys:
                pool_keys.add(key)
                candidates.append(probe)

        remaining_auto = max(0, self._max_auto_probes - self._auto_probes_used)
        probe_limit = min(remaining_auto, self.remaining_budget)
        executed_probes: list[ProbeSpec] = []

        for _ in range(probe_limit):
            if self.total_probes_used >= self._reaction_budget:
                break
            if self._auto_probes_used >= self._max_auto_probes:
                break
            if use_boed:
                selected = self._boed.select_next_probe(
                    candidates,
                    prior=self._posterior,
                    exclude_keys=self._used_reaction_keys,
                )
                if selected is None:
                    break
                probe, eig_bits = selected
            else:
                probe = next(
                    (p for p in candidates if p.reaction_key() not in self._used_reaction_keys),
                    None,
                )
                if probe is None:
                    break
                eig_bits = self._boed.compute_eig_bits(probe, prior=self._posterior)

            key = probe.reaction_key()
            self._used_reaction_keys.add(key)
            observed = self._target_world.react(probe.element_a, probe.element_b, probe.theta)
            self._observation_cache[key] = dict(observed)
            step_index = self.total_probes_used
            self._reaction_step_index[key] = step_index
            self._reaction_eig[key] = eig_bits
            self._auto_probes_used += 1
            executed_probes.append(probe)
            self._posterior = self._boed.update_posterior(
                probe, observed, prior=self._posterior
            )

        # Map explicit reverse expectations from claims (first explicit expected_outcome per key).
        rev_expected_by_key: dict[tuple[str, str, float], dict[str, Any]] = {}
        for claim in all_claims:
            ckey = claim.reaction_key()
            if claim.expected_outcome is not None and ckey not in rev_expected_by_key:
                rev_expected_by_key[ckey] = dict(claim.expected_outcome)

        # Re-evaluate any previously INCONCLUSIVE commutativity claims whose reverse now executed.
        still_pending: list[tuple[int, ProbeSpec]] = []
        re_evaluated_observations: list[ProbeObservation] = []
        for log_idx, pending_probe in self._pending_comm_claims:
            pkey = pending_probe.reaction_key()
            rev_key = (pending_probe.element_b, pending_probe.element_a, pkey[2])
            if rev_key in self._observation_cache:
                updated_obs = self._evaluate_claim(pending_probe, rev_expected_by_key)
                self._probe_log[log_idx] = updated_obs
                re_evaluated_observations.append(updated_obs)
            else:
                still_pending.append((log_idx, pending_probe))
        self._pending_comm_claims = still_pending

        # Evaluate EVERY claim in all_claims whose reaction key is cached.
        run_observations: list[ProbeObservation] = list(re_evaluated_observations)
        covered_claim_keys: set[tuple[str, str, float]] = set()
        for claim in all_claims:
            ckey = claim.reaction_key()
            if ckey not in self._observation_cache:
                continue
            covered_claim_keys.add(ckey)
            obs = self._evaluate_claim(claim, rev_expected_by_key)
            log_idx = len(self._probe_log)
            self._probe_log.append(obs)
            run_observations.append(obs)
            if obs.status == "INCONCLUSIVE" and _is_commutativity_probe(claim):
                self._pending_comm_claims.append((log_idx, claim))

        # Also emit observations for BOED-only probes executed in this run.
        for probe in executed_probes:
            pkey = probe.reaction_key()
            if pkey in covered_claim_keys:
                continue
            obs = self._evaluate_claim(probe, rev_expected_by_key)
            log_idx = len(self._probe_log)
            self._probe_log.append(obs)
            run_observations.append(obs)
            if obs.status == "INCONCLUSIVE" and _is_commutativity_probe(probe):
                self._pending_comm_claims.append((log_idx, probe))

        falsified_set = {obs.invariant for obs in run_observations if obs.status == "FALSIFIED"}
        inconclusive_set = {
            obs.invariant for obs in run_observations if obs.status == "INCONCLUSIVE"
        }
        confirmed_set = {
            obs.invariant
            for obs in run_observations
            if obs.status == "CONFIRMED"
            and obs.invariant not in falsified_set
            and obs.invariant not in inconclusive_set
        }
        confirmed_invariants = sorted(confirmed_set)
        falsified_invariants = sorted(falsified_set)

        top_hyp = max(
            self._boed.hypotheses,
            key=lambda h: (self._posterior[h], h),
        )
        diff = FalsificationDiff(
            confirmed_invariants=confirmed_invariants,
            falsified_invariants=falsified_invariants,
            probe_observations=run_observations,
            shift_posterior=dict(self._posterior),
            top_shift_hypothesis=top_hyp,
            top_shift_probability=float(self._posterior[top_hyp]),
            entropy_bits=posterior_entropy_bits(self._posterior),
        )
        turn1_context = diff.render_turn1_context()
        return TabletExecutionReport(
            reaction_budget=self._reaction_budget,
            max_auto_probes=self._max_auto_probes,
            auto_probes_used=self._auto_probes_used,
            agent_probes_used=self._agent_probes_used,
            remaining_budget=self.remaining_budget,
            total_probes_used=self.total_probes_used,
            falsification_diff=diff,
            turn1_context=turn1_context,
            probe_log=list(self._probe_log),
            tablets_loaded=tablets_loaded,
        )

    def agent_probe(
        self,
        element_a: str,
        element_b: str,
        theta: float,
        *,
        label: str = "",
    ) -> dict[str, Any]:
        """Execute a single agent-initiated reaction, hard-enforcing reaction_budget."""
        if self.total_probes_used >= self._reaction_budget:
            raise BudgetExhaustedError(
                f"reaction budget exhausted ({self.total_probes_used}/{self._reaction_budget})"
            )
        _validate_element_name(element_a, "element_a")
        _validate_element_name(element_b, "element_b")
        theta_f = _validate_theta_value(theta, "theta")

        expected = self._reference_world.react(element_a, element_b, theta_f)
        observed = self._target_world.react(element_a, element_b, theta_f)
        matched, mismatched = _compare_outcomes(expected, observed, self._compare_fields)
        status = "CONFIRMED" if matched else "FALSIFIED"

        step_index = self.total_probes_used
        self._agent_probes_used += 1
        obs = ProbeObservation(
            probe_id=f"agent_{step_index}",
            element_a=element_a,
            element_b=element_b,
            theta=theta_f,
            source="agent",
            invariant="agent",
            expected=expected,
            observed=observed,
            matched=matched,
            status=status,
            mismatched_fields=mismatched,
            eig_bits=0.0,
            step_index=step_index,
        )
        self._probe_log.append(obs)
        return dict(observed)
