"""Cold-start priors and discounted contextual specialization bandit (L3).

Depends only on stdlib, L0 (``_storage``, ``constants``), L1 (``_helpers``,
``policy``), and L2 (``models``).
"""

from __future__ import annotations

import json
import math
import os
import random
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ._helpers import (
    _as_float,
    _as_str_tuple,
    _clamp,
    _clamp_rationale,
    _local_fit_score,
    _utc_now_iso,
)
from ._storage import (
    _get_path_lock,
    _iter_resilient_jsonl,
)
from .bai_racing import (
    DEFAULT_BAI_ALPHA,
    DEFAULT_BAI_RHO,
    NormalMixtureBAIRacer,
    format_bai_arm_key,
)
from .constants import (
    _STALE_STATUSES,
    _VALID_BANDIT_ALGORITHMS,
)
from .models import (
    BanditArmStateV1,
    ColdStartPrior,
    RankedSpecializationComboV1,
    RoleOutcomeEventV1,
    RoleScorecardV1,
)
from .policy import (
    _normalize_cost_provenance,
    _normalize_tier_key,
    _resolve_effective_banned_policy,
    is_model_or_tier_banned,
)

_SUPPORTED_BANDIT_ALGORITHMS: frozenset[str] = frozenset(_VALID_BANDIT_ALGORITHMS) | {"bai_race"}

# ---------------------------------------------------------------------------
# Cold-Start Priors & Contextual Specialization Bandit
# ---------------------------------------------------------------------------


def default_cold_start_priors() -> tuple[ColdStartPrior, ...]:
    """Return informative Beta cold-start priors for canonical org roles and tiers."""
    return (
        ColdStartPrior(
            role="builder",
            model_tier="worker",
            task_family="*",
            alpha=3.0,
            beta=1.5,
            expected_cost_usd=0.025,
            rationale="Default leaf author prior at worker tier.",
        ),
        ColdStartPrior(
            role="builder",
            model_tier="l3",
            task_family="*",
            alpha=3.5,
            beta=1.5,
            expected_cost_usd=0.045,
            rationale="Moderate-complexity author prior at l3 tier.",
        ),
        ColdStartPrior(
            role="builder",
            model_tier="l2",
            task_family="*",
            alpha=4.0,
            beta=1.5,
            expected_cost_usd=0.08,
            rationale="Higher-assurance feature author prior at l2 tier.",
        ),
        ColdStartPrior(
            role="verifier",
            model_tier="worker",
            task_family="*",
            alpha=3.0,
            beta=1.5,
            expected_cost_usd=0.02,
            rationale="Independent verification prior at worker tier.",
        ),
        ColdStartPrior(
            role="verifier",
            model_tier="l3",
            task_family="*",
            alpha=3.8,
            beta=1.2,
            expected_cost_usd=0.04,
            rationale="Higher-rigor verification prior at l3 tier.",
        ),
        ColdStartPrior(
            role="skeptic",
            model_tier="worker",
            task_family="*",
            alpha=2.8,
            beta=1.4,
            expected_cost_usd=0.02,
            rationale="Adversarial falsification prior at worker tier.",
        ),
        ColdStartPrior(
            role="skeptic",
            model_tier="l3",
            task_family="*",
            alpha=3.5,
            beta=1.3,
            expected_cost_usd=0.04,
            rationale="Deep skeptic audit prior at l3 tier.",
        ),
        ColdStartPrior(
            role="researcher",
            model_tier="worker",
            task_family="*",
            alpha=3.0,
            beta=1.5,
            expected_cost_usd=0.018,
            rationale="Parallel scout/research prior at worker tier.",
        ),
        ColdStartPrior(
            role="chief_of_staff",
            model_tier="worker",
            task_family="*",
            alpha=3.2,
            beta=1.3,
            expected_cost_usd=0.015,
            rationale="Scoped ops delegation prior at worker tier.",
        ),
        ColdStartPrior(
            role="coordinator",
            model_tier="l2",
            task_family="*",
            alpha=3.2,
            beta=1.5,
            expected_cost_usd=0.06,
            rationale="Feature coordinator generalist prior at l2 tier.",
        ),
        ColdStartPrior(
            role="coordinator",
            model_tier="l1",
            task_family="*",
            alpha=3.5,
            beta=1.5,
            expected_cost_usd=0.09,
            rationale="Domain lead coordinator prior at l1 tier.",
        ),
        ColdStartPrior(
            role="coordinator",
            model_tier="l0",
            task_family="*",
            alpha=3.8,
            beta=1.4,
            expected_cost_usd=0.14,
            rationale="Portfolio coordinator prior at l0 tier.",
        ),
        ColdStartPrior(
            role="reviewer",
            model_tier="l3",
            task_family="*",
            alpha=3.3,
            beta=1.4,
            expected_cost_usd=0.04,
            rationale="Code review prior at l3 tier.",
        ),
        ColdStartPrior(
            role="debugger",
            model_tier="l3",
            task_family="*",
            alpha=3.0,
            beta=1.5,
            expected_cost_usd=0.045,
            rationale="Root-cause debugging prior at l3 tier.",
        ),
        ColdStartPrior(
            role="security_auditor",
            model_tier="l2",
            task_family="*",
            alpha=3.4,
            beta=1.3,
            expected_cost_usd=0.075,
            rationale="Security audit prior at l2 tier.",
        ),
    )


def _compute_outcome_composite_reward(
    *,
    verified_pass: bool,
    ci_passed: bool,
    first_pass_merge: bool,
    independent_verifier_passed: bool,
    utilized_behavior_verified: bool,
    rework_cycles: float,
    overhead_steps: float,
    token_cost_usd: float,
) -> float:
    """Compute an honest composite outcome reward in [0.0, 1.0].

    Unconsumed overlays (``utilized_behavior_verified=False``) receive ``0.0``
    so unverified behavior is never credited as effective.
    """
    if not utilized_behavior_verified:
        return 0.0
    quality = (
        (0.45 if verified_pass else 0.0)
        + (0.20 if ci_passed else 0.0)
        + (0.20 if first_pass_merge else 0.0)
        + (0.15 if independent_verifier_passed else 0.0)
    )
    rework_pen = min(0.25, 0.08 * max(0.0, _as_float(rework_cycles, 0.0)))
    step_pen = min(0.15, 0.01 * max(0.0, _as_float(overhead_steps, 0.0) - 2.0))
    cost_pen = min(0.15, 0.50 * max(0.0, _as_float(token_cost_usd, 0.0)))
    return _clamp(quality - rework_pen - step_pen - cost_pen, 0.0, 1.0)


def _extract_ledger_reward(record: Mapping[str, Any]) -> float | None:
    """Extract an outcome reward in [0, 1] from a routing_ledger record, or None if pre-dispatch."""
    has_numeric_reward = any(
        isinstance(record.get(k), (int, float))
        and not isinstance(record.get(k), bool)
        and math.isfinite(float(record[k]))
        for k in ("reward", "reward_scalar")
    )
    if has_numeric_reward:
        if record.get("utilized_behavior_verified") is not True:
            return 0.0
        for key in ("reward", "reward_scalar"):
            val = record.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                return _clamp(float(val), 0.0, 1.0)

    status_val = record.get("status")
    status_ok: bool | None = None
    if isinstance(status_val, str):
        status_low = status_val.strip().lower()
        if status_low in (
            "completed",
            "complete",
            "passed",
            "pass",
            "success",
            "done",
            "merged",
            "verified",
        ):
            status_ok = True
        elif status_low in ("failed", "fail", "error", "aborted", "rejected"):
            status_ok = False

    has_outcome = (status_ok is not None) or any(
        k in record
        for k in (
            "pass_first_try",
            "verified_pass",
            "merged",
            "first_pass_ci",
            "ci_passed",
            "first_pass_merge",
            "independent_verifier_passed",
            "success",
            "outcome",
        )
    )
    if not has_outcome:
        return None

    outcome_val = record.get("outcome")
    outcome_ok: bool | None = None
    if isinstance(outcome_val, bool):
        outcome_ok = outcome_val
    elif isinstance(outcome_val, str):
        low = outcome_val.strip().lower()
        if low in ("pass", "passed", "ok", "success", "merged", "verified", "win", "completed", "complete", "done"):
            outcome_ok = True
        elif low in ("fail", "failed", "error", "rejected", "aborted", "rework", "loss"):
            outcome_ok = False

    def _bool_or(key: str, default: bool) -> bool:
        val = record.get(key)
        return val if isinstance(val, bool) else default

    if outcome_ok is not None:
        base_ok = outcome_ok
    elif status_ok is not None:
        base_ok = status_ok
    elif isinstance(record.get("pass_first_try"), bool):
        base_ok = bool(record["pass_first_try"])
    else:
        base_ok = (
            _bool_or("verified_pass", False)
            or _bool_or("merged", False)
            or _bool_or("success", False)
        )
    verified = _bool_or("verified_pass", base_ok)
    ci_ok = _bool_or("ci_passed", _bool_or("first_pass_ci", base_ok))
    first_pass = _bool_or(
        "first_pass_merge",
        _bool_or("pass_first_try", _bool_or("merged", base_ok)),
    )
    indep = _bool_or("independent_verifier_passed", base_ok)
    utilized = record.get("utilized_behavior_verified") is True
    rework = _as_float(record.get("rework_cycles", record.get("rework_rounds")), 0.0)
    steps = _as_float(record.get("coordination_overhead_steps", record.get("steps")), 0.0)
    cost = max(
        0.0,
        _as_float(
            record.get("token_cost_usd", record.get("cost_usd", record.get("actual_usd"))),
            0.0,
        ),
    )
    return _compute_outcome_composite_reward(
        verified_pass=verified,
        ci_passed=ci_ok,
        first_pass_merge=first_pass,
        independent_verifier_passed=indep,
        utilized_behavior_verified=utilized,
        rework_cycles=rework,
        overhead_steps=steps,
        token_cost_usd=cost,
    )


class ContextualSpecializationBandit:
    """Discounted Beta-Bernoulli contextual bandit for (role, overlay_ids, model_tier) selection."""

    def __init__(
        self,
        *,
        decay_gamma: float = 0.96,
        release_decay: float = 0.85,
        algorithm: str = "thompson",
        ucb_c: float = 1.25,
        seed: int | None = 42,
        cold_start_priors: Sequence[ColdStartPrior] | None = None,
        banned_models: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
        is_child: bool = True,
        release_version: str = "",
        cost_weight: float = 0.15,
        ops_dir: str | Path | None = None,
        routing_ledger_path: str | Path | None = None,
    ) -> None:
        gamma = _as_float(decay_gamma, -1.0)
        if not (0.0 < gamma <= 1.0):
            raise ValueError(f"decay_gamma must be in (0.0, 1.0], got {decay_gamma!r}")
        rel_dec = _as_float(release_decay, -1.0)
        if not (0.0 < rel_dec <= 1.0):
            raise ValueError(f"release_decay must be in (0.0, 1.0], got {release_decay!r}")
        algo = str(algorithm or "thompson").strip().lower()
        if algo not in _SUPPORTED_BANDIT_ALGORITHMS:
            raise ValueError(
                f"algorithm must be one of {sorted(_SUPPORTED_BANDIT_ALGORITHMS)}, got {algorithm!r}"
            )
        ucb_val = _as_float(ucb_c, -1.0)
        if ucb_val < 0.0:
            raise ValueError(f"ucb_c must be >= 0.0, got {ucb_c!r}")
        cw_val = _as_float(cost_weight, -1.0)
        if cw_val < 0.0:
            raise ValueError(f"cost_weight must be >= 0.0, got {cost_weight!r}")

        self.decay_gamma = float(gamma)
        self.release_decay = float(rel_dec)
        self.algorithm = algo
        self.ucb_c = float(ucb_val)
        self.seed = seed
        self._rng = random.Random(seed)
        self.priors: tuple[ColdStartPrior, ...] = (
            tuple(cold_start_priors)
            if cold_start_priors is not None
            else default_cold_start_priors()
        )
        self.banned_models: tuple[str, ...] | None = (
            tuple(str(s).strip().lower() for s in banned_models if str(s).strip())
            if banned_models is not None
            else None
        )
        self.config: dict[str, Any] | None = dict(config) if config is not None else None
        self.is_child = bool(is_child)
        self.release_version = str(release_version or "")
        self.cost_weight = float(cw_val)
        self.policy_mode: str = "active"
        self.routing_ledger_samples: int = 0
        self._arms: dict[str, BanditArmStateV1] = {}
        self._bai_racers: dict[tuple[str, str], NormalMixtureBAIRacer] = {}

        # Auto-hydrate from routing_ledger.jsonl when an explicit path or ops_dir is provided
        # (or FRACTALPUS_OPS_DIR is set in the environment).
        ledger_candidate: Path | None = None
        if routing_ledger_path is not None and str(routing_ledger_path).strip():
            ledger_candidate = Path(routing_ledger_path)
        elif ops_dir is not None and str(ops_dir).strip():
            ledger_candidate = Path(ops_dir) / "routing_ledger.jsonl"
        else:
            env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
            if env_ops:
                ledger_candidate = Path(env_ops) / "routing_ledger.jsonl"
        if ledger_candidate is not None and ledger_candidate.is_file():
            self.ingest_routing_ledger_jsonl(ledger_candidate)

    def register_dyad_race(
        self,
        *,
        position_slot: str = "a_2",
        task_family: str = "divergent",
        dyad_pair_ids: Sequence[str],
        sigma: float = 1.0,
        rho: float = DEFAULT_BAI_RHO,
        alpha: float = DEFAULT_BAI_ALPHA,
        epsilon: float = 0.0,
        placebo_pair_id: str | None = "+++++__+++++",
        negative_ledger_path: str | Path | None = None,
    ) -> NormalMixtureBAIRacer:
        """Create an ACTIVE-by-default NormalMixtureBAIRacer keyed by (persona_pair_id, position_slot, task_family)."""
        slot = str(position_slot or "").strip().lower()
        fam = str(task_family or "").strip().lower()
        arm_keys = [format_bai_arm_key(pid, slot, fam) for pid in dyad_pair_ids]
        placebo_key = format_bai_arm_key(placebo_pair_id, slot, fam) if placebo_pair_id else None
        racer = NormalMixtureBAIRacer(
            arm_keys,
            sigma=sigma,
            rho=rho,
            alpha=alpha,
            epsilon=epsilon,
            placebo_arm_id=placebo_key,
            negative_ledger_path=negative_ledger_path,
        )
        self._bai_racers[(slot, fam)] = racer
        return racer

    def observe_dyad_outcome(
        self,
        a1_code: str,
        a2_code: str,
        reward: float,
        *,
        position_slot: str = "a_2",
        task_family: str = "divergent",
        utilized_behavior_verified: bool = True,
        sigma: float = 1.0,
        rho: float = DEFAULT_BAI_RHO,
        alpha: float = DEFAULT_BAI_ALPHA,
        epsilon: float = 0.0,
        placebo_pair_id: str | None = "+++++__+++++",
        negative_ledger_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Observe a live dyadic persona outcome in the scoped NormalMixtureBAIRacer."""
        pair_id = f"{str(a1_code).strip()}__{str(a2_code).strip()}"
        slot = str(position_slot or "").strip().lower()
        fam = str(task_family or "").strip().lower()
        arm_key = format_bai_arm_key(pair_id, slot, fam)
        racer = self._bai_racers.get((slot, fam))
        if racer is None:
            racer = self.register_dyad_race(
                position_slot=slot,
                task_family=fam,
                dyad_pair_ids=[pair_id],
                sigma=sigma,
                rho=rho,
                alpha=alpha,
                epsilon=epsilon,
                placebo_pair_id=placebo_pair_id,
                negative_ledger_path=negative_ledger_path,
            )
        eff_reward = float(reward) if utilized_behavior_verified else 0.0
        return racer.record(arm_key, eff_reward)

    def select_active_dyad(
        self,
        *,
        position_slot: str = "a_2",
        task_family: str = "divergent",
    ) -> str | None:
        """Select strictly from non-eliminated ACTIVE arms in the scoped BAI racer."""
        slot = str(position_slot or "").strip().lower()
        fam = str(task_family or "").strip().lower()
        racer = self._bai_racers.get((slot, fam))
        if racer is None or not racer.active_arms:
            return None
        if racer.winner is not None:
            return racer.winner
        # Prefer least-sampled active arm to tighten confidence sequences, tie-break by mean.
        return min(
            racer.active_arms,
            key=lambda aid: (racer.arm_stats(aid)["n"], -racer.arm_stats(aid)["mean"]),
        )

    @staticmethod
    def arm_key(
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
    ) -> str:
        """Build a canonical deterministic key for a contextual specialization arm."""
        norm_role = str(role or "").strip().lower()
        norm_ov = ",".join(
            sorted({str(o).strip().lower() for o in _as_str_tuple(overlay_ids) if str(o).strip()})
        )
        norm_tier = _normalize_tier_key(model_tier) if model_tier else ""
        norm_fam = str(task_family or "*").strip().lower() or "*"
        return f"{norm_role}|[{norm_ov}]|{norm_tier}|{norm_fam}"

    def _matching_prior(
        self,
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
    ) -> ColdStartPrior | None:
        norm_role = str(role or "").strip().lower()
        norm_ovs = {str(o).strip().lower() for o in _as_str_tuple(overlay_ids) if str(o).strip()}
        norm_tier = _normalize_tier_key(model_tier) if model_tier else ""
        norm_fam = str(task_family or "*").strip().lower() or "*"

        best: ColdStartPrior | None = None
        best_spec = -1
        for prior in self.priors:
            if str(prior.role or "").strip().lower() != norm_role:
                continue
            spec = 0
            p_ov = str(prior.overlay_id or "").strip().lower()
            if p_ov:
                if p_ov not in norm_ovs:
                    continue
                spec += 4
            p_tier = _normalize_tier_key(prior.model_tier) if prior.model_tier else ""
            if p_tier:
                if p_tier != norm_tier:
                    continue
                spec += 2
            p_fam = str(prior.task_family or "*").strip().lower() or "*"
            if p_fam != "*":
                if p_fam != norm_fam:
                    continue
                spec += 1
            if spec > best_spec:
                best = prior
                best_spec = spec
        return best

    def _prior_params(
        self,
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
    ) -> tuple[float, float, float]:
        prior = self._matching_prior(role, overlay_ids, model_tier, task_family)
        if prior is None:
            return (1.0, 1.0, 0.0)
        return (
            max(1e-6, _as_float(prior.alpha, 1.0)),
            max(1e-6, _as_float(prior.beta, 1.0)),
            max(0.0, _as_float(prior.expected_cost_usd, 0.0)),
        )

    def get_arm_state(
        self,
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
    ) -> BanditArmStateV1:
        """Return current arm state or a cold-start state seeded from matching prior."""
        key = self.arm_key(role, overlay_ids, model_tier, task_family)
        existing = self._arms.get(key)
        if existing is not None:
            return existing
        p_alpha, p_beta, p_cost = self._prior_params(role, overlay_ids, model_tier, task_family)
        return BanditArmStateV1(
            arm_key=key,
            role=str(role or ""),
            overlay_ids=tuple(sorted({o for o in _as_str_tuple(overlay_ids)})),
            model_tier=_normalize_tier_key(model_tier) if model_tier else "",
            task_family=str(task_family or "*") or "*",
            alpha=round(p_alpha, 6),
            beta=round(p_beta, 6),
            n_observations=0,
            effective_n=0.0,
            reward_sum=0.0,
            mean_reward=round(p_alpha / (p_alpha + p_beta), 6),
            mean_cost_usd=round(p_cost, 6),
            cost_provenance="unmeasured",
            release_version=self.release_version,
            updated_utc="",
        )

    def observe(
        self,
        role: str,
        reward: float,
        *,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
        cost_usd: float = 0.0,
        cost_provenance: str = "unmeasured",
        release_version: str | None = None,
    ) -> BanditArmStateV1:
        """Update an arm's discounted Beta-Bernoulli posterior from an observed reward."""
        r = _clamp(_as_float(reward, 0.0), 0.0, 1.0)
        cost = max(0.0, _as_float(cost_usd, 0.0))
        norm_prov = _normalize_cost_provenance(cost_provenance, cost)
        key = self.arm_key(role, overlay_ids, model_tier, task_family)
        old = self.get_arm_state(role, overlay_ids, model_tier, task_family)
        p_alpha, p_beta, _p_cost = self._prior_params(role, overlay_ids, model_tier, task_family)

        g = self.decay_gamma
        new_alpha = p_alpha + g * max(0.0, old.alpha - p_alpha) + r
        new_beta = p_beta + g * max(0.0, old.beta - p_beta) + (1.0 - r)
        new_eff_n = g * old.effective_n + 1.0
        new_n = old.n_observations + 1
        new_reward_sum = g * old.reward_sum + r
        new_mean_reward = _clamp(new_reward_sum / max(new_eff_n, 1e-9), 0.0, 1.0)

        if old.n_observations == 0:
            new_mean_cost = cost
            eff_prov = norm_prov
        else:
            new_mean_cost = (g * old.effective_n * old.mean_cost_usd + cost) / max(new_eff_n, 1e-9)
            eff_prov = norm_prov if norm_prov != "unmeasured" else old.cost_provenance

        rel = self.release_version if release_version is None else str(release_version)
        updated = BanditArmStateV1(
            arm_key=key,
            role=old.role,
            overlay_ids=old.overlay_ids,
            model_tier=old.model_tier,
            task_family=old.task_family,
            alpha=round(new_alpha, 6),
            beta=round(new_beta, 6),
            n_observations=new_n,
            effective_n=round(new_eff_n, 6),
            reward_sum=round(new_reward_sum, 6),
            mean_reward=round(new_mean_reward, 6),
            mean_cost_usd=round(new_mean_cost, 6),
            cost_provenance=eff_prov,
            release_version=rel,
            updated_utc=_utc_now_iso(),
        )
        self._arms[key] = updated
        return updated

    def observe_outcome_event(
        self,
        event: RoleOutcomeEventV1 | Mapping[str, Any],
        *,
        model_tier: str = "",
        release_version: str | None = None,
    ) -> BanditArmStateV1:
        """Compute an honest composite reward from a RoleOutcomeEventV1 or dict and observe it."""
        if isinstance(event, RoleOutcomeEventV1):
            role = event.role_id
            overlay_ids = event.overlay_ids
            task_family = event.task_family or "*"
            verified_pass = bool(event.verified_pass)
            ci_passed = bool(event.ci_passed)
            first_pass_merge = bool(event.first_pass_merge)
            independent_verifier_passed = bool(event.independent_verifier_passed)
            utilized_behavior_verified = event.utilized_behavior_verified is True
            rework_cycles = event.rework_cycles
            overhead_steps = event.coordination_overhead_steps
            token_cost_usd = max(0.0, float(event.token_cost_usd))
            raw_prov: Any = "hosted_api_receipt" if token_cost_usd > 0.0 else "unmeasured"
            tier = model_tier or "worker"
        elif isinstance(event, Mapping):
            role = str(event.get("role_id") or event.get("role") or "")
            overlay_ids = _as_str_tuple(event.get("overlay_ids"))
            task_family = str(event.get("task_family") or "*") or "*"
            verified_pass = bool(event.get("verified_pass", False))
            ci_passed = bool(event.get("ci_passed", False))
            first_pass_merge = bool(event.get("first_pass_merge", False))
            independent_verifier_passed = bool(event.get("independent_verifier_passed", False))
            utilized_behavior_verified = event.get("utilized_behavior_verified") is True
            rework_cycles = _as_float(event.get("rework_cycles"), 0.0)
            overhead_steps = _as_float(
                event.get("coordination_overhead_steps", event.get("steps")), 0.0
            )
            token_cost_usd = max(
                0.0, _as_float(event.get("token_cost_usd", event.get("cost_usd")), 0.0)
            )
            raw_prov = event.get("cost_provenance")
            tier = model_tier or str(event.get("model_tier") or event.get("tier") or "worker")
        else:
            raise TypeError(
                f"Expected RoleOutcomeEventV1 or Mapping, got {type(event).__name__}"
            )

        reward = _compute_outcome_composite_reward(
            verified_pass=verified_pass,
            ci_passed=ci_passed,
            first_pass_merge=first_pass_merge,
            independent_verifier_passed=independent_verifier_passed,
            utilized_behavior_verified=utilized_behavior_verified,
            rework_cycles=rework_cycles,
            overhead_steps=overhead_steps,
            token_cost_usd=token_cost_usd,
        )
        provenance = _normalize_cost_provenance(raw_prov, token_cost_usd)
        return self.observe(
            role=role,
            reward=reward,
            overlay_ids=overlay_ids,
            model_tier=tier,
            task_family=task_family,
            cost_usd=token_cost_usd,
            cost_provenance=provenance,
            release_version=release_version,
        )

    def advance_release(
        self,
        new_release_version: str,
        *,
        decay_factor: float | None = None,
    ) -> dict[str, Any]:
        """Decay accumulated posterior evidence toward cold-start priors on release rollover."""
        factor = self.release_decay if decay_factor is None else _as_float(decay_factor, -1.0)
        if not (0.0 < factor <= 1.0):
            raise ValueError(f"decay_factor must be in (0.0, 1.0], got {factor!r}")
        previous_release = self.release_version
        self.release_version = str(new_release_version or "")
        now = _utc_now_iso()
        for key, arm in list(self._arms.items()):
            p_alpha, p_beta, _p_cost = self._prior_params(
                arm.role, arm.overlay_ids, arm.model_tier, arm.task_family
            )
            new_alpha = p_alpha + factor * max(0.0, arm.alpha - p_alpha)
            new_beta = p_beta + factor * max(0.0, arm.beta - p_beta)
            new_eff_n = factor * arm.effective_n
            new_reward_sum = factor * arm.reward_sum
            new_mean = (
                _clamp(new_reward_sum / new_eff_n, 0.0, 1.0)
                if new_eff_n > 1e-9
                else _clamp(new_alpha / (new_alpha + new_beta), 0.0, 1.0)
            )
            self._arms[key] = BanditArmStateV1(
                arm_key=arm.arm_key,
                role=arm.role,
                overlay_ids=arm.overlay_ids,
                model_tier=arm.model_tier,
                task_family=arm.task_family,
                alpha=round(new_alpha, 6),
                beta=round(new_beta, 6),
                n_observations=arm.n_observations,
                effective_n=round(new_eff_n, 6),
                reward_sum=round(new_reward_sum, 6),
                mean_reward=round(new_mean, 6),
                mean_cost_usd=arm.mean_cost_usd,
                cost_provenance=arm.cost_provenance,
                release_version=self.release_version,
                updated_utc=now,
            )
        return {
            "previous_release": previous_release,
            "new_release": self.release_version,
            "decay_factor": float(factor),
            "arms_decayed": len(self._arms),
        }

    def ingest_role_outcomes_jsonl(
        self,
        path: str | Path,
        *,
        default_model_tier: str = "worker",
        release_version: str | None = None,
    ) -> dict[str, int]:
        """Resiliently ingest RoleOutcomeEventV1 JSONL lines into bandit arm posteriors."""
        rows, malformed, missing = _iter_resilient_jsonl(Path(path))
        if missing:
            return {"ingested": 0, "skipped": 0, "malformed": 0, "missing_file": 1}
        ingested = 0
        skipped = 0
        for row in rows:
            role = str(row.get("role_id") or row.get("role") or "").strip()
            if not role:
                skipped += 1
                continue
            tier = str(row.get("model_tier") or row.get("tier") or default_model_tier)
            self.observe_outcome_event(row, model_tier=tier, release_version=release_version)
            ingested += 1
        return {
            "ingested": ingested,
            "skipped": skipped,
            "malformed": malformed,
            "missing_file": 0,
        }

    def ingest_routing_ledger_jsonl(
        self,
        path: str | Path,
        *,
        default_role: str = "builder",
        release_version: str | None = None,
    ) -> dict[str, int]:
        """Resiliently ingest routing_ledger.jsonl outcome records into bandit arm posteriors."""
        rows, malformed, missing = _iter_resilient_jsonl(Path(path))
        if missing:
            return {"ingested": 0, "skipped": 0, "malformed": 0, "missing_file": 1}
        ingested = 0
        skipped = 0
        for row in rows:
            if row.get("utilized_behavior_verified") is False:
                reward = 0.0
            else:
                reward = _extract_ledger_reward(row)
                if reward is None:
                    skipped += 1
                    continue
            role = str(
                row.get("role_id") or row.get("role") or row.get("chosen_role") or default_role
            ).strip()
            if not role:
                skipped += 1
                continue
            overlay_ids = _as_str_tuple(row.get("overlay_ids"))
            if not overlay_ids and row.get("overlay_id"):
                overlay_ids = _as_str_tuple((row.get("overlay_id"),))
            tier = str(
                row.get("model_tier")
                or row.get("actual_tier")
                or row.get("chosen_tier")
                or row.get("recommended_tier")
                or row.get("tier")
                or "worker"
            )
            family = (
                str(
                    row.get("semantic_task_family")
                    or row.get("task_family")
                    or row.get("family")
                    or "*"
                ).strip()
                or "*"
            )
            cost = max(
                0.0,
                _as_float(
                    row.get("token_cost_usd", row.get("cost_usd", row.get("actual_usd"))),
                    0.0,
                ),
            )
            prov = _normalize_cost_provenance(row.get("cost_provenance"), cost)
            self.observe(
                role=role,
                reward=reward,
                overlay_ids=overlay_ids,
                model_tier=tier,
                task_family=family,
                cost_usd=cost,
                cost_provenance=prov,
                release_version=release_version,
            )
            ingested += 1
        self.routing_ledger_samples += ingested
        return {
            "ingested": ingested,
            "skipped": skipped,
            "malformed": malformed,
            "missing_file": 0,
        }

    def score_combo(
        self,
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "worker",
        *,
        task_family: str = "*",
        fit_score: float = 0.5,
        resolved_model: str = "",
        algorithm: str | None = None,
        is_child: bool | None = None,
        banned_models: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> RankedSpecializationComboV1:
        """Score one (role, overlay_ids, model_tier) combo using Thompson, UCB, or hybrid."""
        eff_algo = str(algorithm or self.algorithm).strip().lower()
        if eff_algo not in _SUPPORTED_BANDIT_ALGORITHMS:
            raise ValueError(
                f"algorithm must be one of {sorted(_SUPPORTED_BANDIT_ALGORITHMS)}, got {algorithm!r}"
            )
        eff_config = config if config is not None else self.config
        eff_is_child = self.is_child if is_child is None else bool(is_child)
        eff_banned = self.banned_models if banned_models is None else banned_models

        policy = _resolve_effective_banned_policy(eff_config, is_child=eff_is_child)
        norm_tier = _normalize_tier_key(model_tier) if model_tier else "worker"
        tier_models: dict[str, str] = policy["tier_models"]
        explicit_model = str(resolved_model or "").strip()
        configured_tier_model = tier_models.get(norm_tier, "")
        eff_model = explicit_model or configured_tier_model

        eligible = True
        reject_reason = ""
        banned_tier, reason_tier = is_model_or_tier_banned(
            norm_tier,
            eff_banned,
            is_child=eff_is_child,
            config=eff_config,
        )
        if banned_tier:
            eligible = False
            reject_reason = reason_tier
        elif explicit_model and explicit_model != configured_tier_model:
            tier_allow = policy.get("allow_overrides_map", {}).get(norm_tier, ())
            banned_mod, reason_mod = is_model_or_tier_banned(
                explicit_model,
                eff_banned,
                allow_overrides=tier_allow,
                is_child=eff_is_child,
                config=eff_config,
            )
            if banned_mod:
                eligible = False
                reject_reason = reason_mod

        arm = self.get_arm_state(role, overlay_ids, norm_tier, task_family)
        alpha = max(1e-6, arm.alpha)
        beta = max(1e-6, arm.beta)
        total_ab = alpha + beta
        posterior_mean = _clamp(alpha / total_ab, 0.0, 1.0)
        variance = (alpha * beta) / ((total_ab * total_ab) * (total_ab + 1.0))
        uncertainty = _clamp(math.sqrt(max(0.0, variance)) * 2.0, 0.0, 1.0)

        g_a = self._rng.gammavariate(alpha, 1.0)
        g_b = self._rng.gammavariate(beta, 1.0)
        thompson_sample = (
            _clamp(g_a / (g_a + g_b), 0.0, 1.0) if (g_a + g_b) > 0.0 else posterior_mean
        )

        total_eff = max(1.0, sum(a.effective_n for a in self._arms.values()))
        bonus = self.ucb_c * math.sqrt(math.log(total_eff + 2.0) / (max(0.0, arm.effective_n) + 1.0))
        ucb_score = _clamp(posterior_mean + 0.25 * bonus, 0.0, 1.5)

        if eff_algo == "thompson":
            bandit_term = thompson_sample
        elif eff_algo == "ucb":
            bandit_term = min(1.0, ucb_score)
        else:
            bandit_term = 0.5 * thompson_sample + 0.5 * min(1.0, ucb_score)

        fit = _clamp(_as_float(fit_score, 0.5), 0.0, 1.0)
        cost_penalty = self.cost_weight * min(1.0, max(0.0, arm.mean_cost_usd) / 0.10)
        if eligible:
            score = _clamp(0.40 * fit + 0.60 * bandit_term - cost_penalty, 0.0, 1.0)
            rationale = (
                f"{eff_algo} score={score:.4f} (fit={fit:.3f}, mean={posterior_mean:.3f}, "
                f"ts={thompson_sample:.3f}, ucb={ucb_score:.3f}, n={arm.n_observations}, "
                f"tier={norm_tier}, cost_prov={arm.cost_provenance})"
            )
        else:
            score = 0.0
            rationale = f"Ineligible ({norm_tier}/{eff_model}): {reject_reason}"

        return RankedSpecializationComboV1(
            role=str(role or ""),
            overlay_ids=arm.overlay_ids,
            model_tier=norm_tier,
            resolved_model=eff_model,
            task_family=str(task_family or "*") or "*",
            score=round(score, 6),
            thompson_sample=round(thompson_sample, 6),
            ucb_score=round(ucb_score, 6),
            posterior_mean=round(posterior_mean, 6),
            epistemic_uncertainty=round(uncertainty, 6),
            expected_cost_usd=round(arm.mean_cost_usd, 6),
            cost_provenance=arm.cost_provenance,
            n_observations=arm.n_observations,
            effective_n=round(arm.effective_n, 6),
            eligible=eligible,
            reject_reason=reject_reason,
            rationale=_clamp_rationale(rationale),
        )

    def rank_combinations(
        self,
        combinations: Sequence[Mapping[str, Any]],
        *,
        task_family: str = "*",
        task_text: str = "",
        task_tags: Sequence[str] = (),
        algorithm: str | None = None,
        is_child: bool | None = None,
        banned_models: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
        include_ineligible: bool = True,
    ) -> list[RankedSpecializationComboV1]:
        """Rank a sequence of (role, overlay_ids, model_tier) candidate mappings."""
        combined_task_lower = " ".join([task_text, task_family, " ".join(task_tags)]).lower()
        task_tags_norm = {str(t).strip().lower() for t in task_tags if str(t).strip()}

        ranked: list[RankedSpecializationComboV1] = []
        for combo in combinations:
            role = str(combo.get("role", ""))
            overlay_ids = _as_str_tuple(combo.get("overlay_ids"))
            model_tier = str(combo.get("model_tier") or "worker")
            resolved_model = str(combo.get("resolved_model") or combo.get("model") or "")
            if "fit_score" in combo and combo["fit_score"] is not None:
                fit = _clamp(_as_float(combo["fit_score"], 0.5), 0.0, 1.0)
            elif task_text or task_tags:
                fit = _local_fit_score(
                    task_text=task_text,
                    task_family=task_family,
                    task_tags=task_tags,
                    candidate=combo,
                )
            else:
                fit = 0.5

            scored = self.score_combo(
                role=role,
                overlay_ids=overlay_ids,
                model_tier=model_tier,
                task_family=str(combo.get("task_family") or task_family or "*"),
                fit_score=fit,
                resolved_model=resolved_model,
                algorithm=algorithm,
                is_child=is_child,
                banned_models=banned_models,
                config=config,
            )

            status = str(combo.get("status", "active") or "active").strip().lower()
            extra_reject = ""
            if scored.eligible and status in _STALE_STATUSES:
                extra_reject = f"stale_overlay_status:{status}"
            if scored.eligible and not extra_reject:
                for bound in _as_str_tuple(combo.get("non_applicability_bounds")):
                    b_norm = bound.strip().lower()
                    if b_norm and (b_norm in combined_task_lower or b_norm in task_tags_norm):
                        extra_reject = f"non_applicability_violation:{bound}"
                        break

            if extra_reject:
                scored = RankedSpecializationComboV1(
                    role=scored.role,
                    overlay_ids=scored.overlay_ids,
                    model_tier=scored.model_tier,
                    resolved_model=scored.resolved_model,
                    task_family=scored.task_family,
                    score=0.0,
                    thompson_sample=scored.thompson_sample,
                    ucb_score=scored.ucb_score,
                    posterior_mean=scored.posterior_mean,
                    epistemic_uncertainty=scored.epistemic_uncertainty,
                    expected_cost_usd=scored.expected_cost_usd,
                    cost_provenance=scored.cost_provenance,
                    n_observations=scored.n_observations,
                    effective_n=scored.effective_n,
                    eligible=False,
                    reject_reason=extra_reject,
                    rationale=_clamp_rationale(f"Ineligible ({scored.model_tier}): {extra_reject}"),
                )

            if include_ineligible or scored.eligible:
                ranked.append(scored)

        ranked.sort(
            key=lambda c: (
                not c.eligible,
                -c.score,
                -c.posterior_mean,
                c.epistemic_uncertainty,
                c.expected_cost_usd,
                c.role,
                c.model_tier,
            )
        )
        return ranked

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "decay_gamma": self.decay_gamma,
            "release_decay": self.release_decay,
            "algorithm": self.algorithm,
            "ucb_c": self.ucb_c,
            "seed": self.seed,
            "is_child": self.is_child,
            "release_version": self.release_version,
            "cost_weight": self.cost_weight,
            "banned_models": list(self.banned_models) if self.banned_models is not None else None,
            "priors": [p.to_dict() for p in self.priors],
            "arms": {k: self._arms[k].to_dict() for k in sorted(self._arms.keys())},
            "policy_mode": self.policy_mode,
            "bai_racers": {
                f"{slot}|{fam}": racer.to_dict()
                for (slot, fam), racer in sorted(self._bai_racers.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextualSpecializationBandit:
        raw_priors = data.get("priors")
        priors = (
            tuple(
                p if isinstance(p, ColdStartPrior) else ColdStartPrior.from_dict(p)
                for p in raw_priors
                if isinstance(p, (ColdStartPrior, Mapping))
            )
            if isinstance(raw_priors, (list, tuple))
            else None
        )
        raw_banned = data.get("banned_models")
        banned = (
            tuple(str(s) for s in raw_banned if str(s).strip())
            if isinstance(raw_banned, (list, tuple))
            else None
        )
        raw_seed = data.get("seed", 42)
        seed = int(raw_seed) if isinstance(raw_seed, int) and not isinstance(raw_seed, bool) else None
        bandit = cls(
            decay_gamma=_as_float(data.get("decay_gamma"), 0.96),
            release_decay=_as_float(data.get("release_decay"), 0.85),
            algorithm=str(data.get("algorithm", "thompson")),
            ucb_c=_as_float(data.get("ucb_c"), 1.25),
            seed=seed,
            cold_start_priors=priors,
            banned_models=banned,
            is_child=bool(data.get("is_child", True)),
            release_version=str(data.get("release_version", "")),
            cost_weight=_as_float(data.get("cost_weight"), 0.15),
        )
        raw_arms = data.get("arms")
        if isinstance(raw_arms, Mapping):
            for key, state in raw_arms.items():
                if isinstance(state, Mapping):
                    arm = BanditArmStateV1.from_dict(state)
                    bandit._arms[str(key)] = arm
        raw_racers = data.get("bai_racers")
        if isinstance(raw_racers, Mapping):
            for rk, rdata in raw_racers.items():
                if isinstance(rdata, Mapping) and "|" in str(rk):
                    slot, fam = str(rk).split("|", 1)
                    bandit._bai_racers[(slot, fam)] = NormalMixtureBAIRacer.from_dict(rdata)
        return bandit

    def save(self, path: str | Path) -> Path:
        """Atomically persist bandit state to JSON."""
        target = Path(path)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        lock = _get_path_lock(target)
        with lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        return target

    @classmethod
    def load(cls, path: str | Path) -> ContextualSpecializationBandit:
        """Load persisted bandit state from JSON."""
        target = Path(path)
        lock = _get_path_lock(target)
        with lock:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, Mapping):
            raise ValueError(  # noqa: TRY004
                f"Expected JSON object in bandit state file {target}, got {type(raw).__name__}"
            )
        return cls.from_dict(raw)


def rank_role_overlay_tier_combos(
    task_text: str,
    task_family: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    model_tiers: Sequence[str] = ("worker", "l3", "l2"),
    bandit: ContextualSpecializationBandit | None = None,
    scorecards: Mapping[tuple[str, str, str], RoleScorecardV1] | None = None,
    task_tags: Sequence[str] = (),
    banned_models: Sequence[str] | None = None,
    config: Mapping[str, Any] | None = None,
    is_child: bool = True,
    algorithm: str | None = None,
) -> list[RankedSpecializationComboV1]:
    """Rank (role, overlay_ids, model_tier) combinations for a task fail-closed."""
    active_bandit = bandit
    if active_bandit is None:
        active_bandit = ContextualSpecializationBandit(
            algorithm=algorithm or "thompson",
            banned_models=banned_models,
            config=config,
            is_child=is_child,
        )
        if scorecards:
            for sc in scorecards.values():
                if sc.n_attempts <= 0:
                    continue
                rate = _clamp(sc.n_verified / sc.n_attempts, 0.0, 1.0)
                active_bandit.observe(
                    role=sc.role_id,
                    reward=rate,
                    model_tier="worker",
                    task_family=sc.task_family or task_family or "*",
                    cost_usd=max(0.0, sc.mean_token_cost),
                    cost_provenance="hosted_api_receipt" if sc.mean_token_cost > 0.0 else "unmeasured",
                )

    tiers = tuple(str(t).strip() for t in model_tiers if str(t).strip()) or ("worker",)
    expanded: list[dict[str, Any]] = []
    for cand in candidates:
        fit = _local_fit_score(
            task_text=task_text,
            task_family=task_family,
            task_tags=task_tags,
            candidate=cand,
        )
        explicit_tier = str(cand.get("model_tier") or "").strip()
        cand_tiers = (explicit_tier,) if (explicit_tier and not model_tiers) else tiers
        for tier in cand_tiers:
            entry = dict(cand)
            entry["model_tier"] = tier
            entry["fit_score"] = fit
            entry.setdefault("task_family", task_family or "*")
            expanded.append(entry)

    return active_bandit.rank_combinations(
        expanded,
        task_family=task_family or "*",
        task_text=task_text,
        task_tags=task_tags,
        algorithm=algorithm,
        is_child=is_child,
        banned_models=banned_models,
        config=config,
        include_ineligible=True,
    )


__all__ = [
    "ContextualSpecializationBandit",
    "default_cold_start_priors",
    "rank_role_overlay_tier_combos",
]
