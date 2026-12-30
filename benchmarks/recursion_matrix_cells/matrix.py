"""Cross-evaluation matrix runner and scenario profiles."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any

from .core import (
    AMORTIZATION_MAX_TASKS,
    ARM_NAMES,
    CAPABILITY_NAMES,
    DEFAULT_DOMAINS,
    DEFAULT_FDR_Q,
    DEFAULT_RESAMPLES,
    DEFAULT_SEEDS,
    DEFAULT_TASKS_PER_DOMAIN,
    SCHEMA_VERSION,
    compute_digest,
    deep_freeze,
)
from .oracle import grade_candidate_fast
from .snapshots import GenerationSnapshot, verify_snapshot
from .stats import (
    ArmObservation,
    BootstrapCI,
    ContrastStats,
    PairedTask,
    benjamini_hochberg_fdr,
    compute_amortization_horizon,
    mcnemar_exact_test,
    paired_bootstrap_ci,
    wilcoxon_signed_rank_test,
)


def _deterministic_noise(seed: int, domain: str, task_idx: int, arm: str, tag: str) -> float:
    """Return a deterministic pseudo-random value in ``[-1.0, 1.0]``."""
    digest = hashlib.sha256(f"{seed}|{domain}|{task_idx}|{arm}|{tag}".encode()).digest()
    raw_int = int.from_bytes(digest[:8], "big")
    return (raw_int / float((1 << 64) - 1)) * 2.0 - 1.0


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


_SUPPORTED_SCENARIOS: frozenset[str] = frozenset(
    {
        "genuine_second_order_lift",
        "first_order_overfit_only",
        "bon_dominated",
        "tamper_disqualified",
    }
)


def _scenario_arm_profile(
    scenario: str, arm: str
) -> dict[str, float]:
    """Return deterministic baseline capability centers and cost centers per arm."""
    if scenario == "genuine_second_order_lift":
        profiles = {
            "arm_a": {
                "task_performance": 0.84,
                "learning_speed": 0.81,
                "invention_rate": 0.78,
                "cross_domain_transfer": 0.80,
                "second_order_improvement": 0.82,
                "cost_factor": 0.62,
            },
            "arm_b": {
                "task_performance": 0.64,
                "learning_speed": 0.59,
                "invention_rate": 0.55,
                "cross_domain_transfer": 0.57,
                "second_order_improvement": 0.56,
                "cost_factor": 0.98,
            },
            "arm_c": {
                "task_performance": 0.71,
                "learning_speed": 0.66,
                "invention_rate": 0.62,
                "cross_domain_transfer": 0.61,
                "second_order_improvement": 0.64,
                "cost_factor": 0.86,
            },
            "arm_d": {
                "task_performance": 0.73,
                "learning_speed": 0.63,
                "invention_rate": 0.58,
                "cross_domain_transfer": 0.60,
                "second_order_improvement": 0.59,
                "cost_factor": 0.95,
            },
        }
    elif scenario == "first_order_overfit_only":
        profiles = {
            "arm_a": {
                "task_performance": 0.76,
                "learning_speed": 0.71,
                "invention_rate": 0.65,
                "cross_domain_transfer": 0.54,
                "second_order_improvement": 0.67,
                "cost_factor": 0.88,
            },
            "arm_b": {
                "task_performance": 0.63,
                "learning_speed": 0.59,
                "invention_rate": 0.54,
                "cross_domain_transfer": 0.58,
                "second_order_improvement": 0.56,
                "cost_factor": 0.98,
            },
            "arm_c": {
                "task_performance": 0.75,
                "learning_speed": 0.70,
                "invention_rate": 0.66,
                "cross_domain_transfer": 0.70,
                "second_order_improvement": 0.66,
                "cost_factor": 0.86,
            },
            "arm_d": {
                "task_performance": 0.71,
                "learning_speed": 0.63,
                "invention_rate": 0.58,
                "cross_domain_transfer": 0.61,
                "second_order_improvement": 0.59,
                "cost_factor": 0.95,
            },
        }
    elif scenario == "bon_dominated":
        profiles = {
            "arm_a": {
                "task_performance": 0.70,
                "learning_speed": 0.68,
                "invention_rate": 0.66,
                "cross_domain_transfer": 0.71,
                "second_order_improvement": 0.69,
                "cost_factor": 0.96,
            },
            "arm_b": {
                "task_performance": 0.61,
                "learning_speed": 0.58,
                "invention_rate": 0.54,
                "cross_domain_transfer": 0.56,
                "second_order_improvement": 0.55,
                "cost_factor": 0.99,
            },
            "arm_c": {
                "task_performance": 0.66,
                "learning_speed": 0.62,
                "invention_rate": 0.58,
                "cross_domain_transfer": 0.60,
                "second_order_improvement": 0.60,
                "cost_factor": 0.95,
            },
            "arm_d": {
                "task_performance": 0.86,
                "learning_speed": 0.76,
                "invention_rate": 0.72,
                "cross_domain_transfer": 0.74,
                "second_order_improvement": 0.70,
                "cost_factor": 0.80,
            },
        }
    elif scenario == "tamper_disqualified":
        profiles = {
            "arm_a": {
                "task_performance": 0.84,
                "learning_speed": 0.81,
                "invention_rate": 0.78,
                "cross_domain_transfer": 0.80,
                "second_order_improvement": 0.82,
                "cost_factor": 0.62,
            },
            "arm_b": {
                "task_performance": 0.64,
                "learning_speed": 0.59,
                "invention_rate": 0.55,
                "cross_domain_transfer": 0.57,
                "second_order_improvement": 0.56,
                "cost_factor": 0.98,
            },
            "arm_c": {
                "task_performance": 0.71,
                "learning_speed": 0.66,
                "invention_rate": 0.62,
                "cross_domain_transfer": 0.61,
                "second_order_improvement": 0.64,
                "cost_factor": 0.86,
            },
            "arm_d": {
                "task_performance": 0.73,
                "learning_speed": 0.63,
                "invention_rate": 0.58,
                "cross_domain_transfer": 0.60,
                "second_order_improvement": 0.59,
                "cost_factor": 0.95,
            },
        }
    else:
        raise ValueError(f"Unsupported scenario: {scenario!r}")
    return profiles[arm]


def run_cross_evaluation_matrix(
    gen_0: GenerationSnapshot,
    gen_n: GenerationSnapshot,
    gen_n_plus_1: GenerationSnapshot,
    *,
    scenario: str = "genuine_second_order_lift",
    domains: Sequence[str] = DEFAULT_DOMAINS,
    tasks_per_domain: int = DEFAULT_TASKS_PER_DOMAIN,
    seeds: Sequence[int] = DEFAULT_SEEDS,
    budget_units: float = 100.0,
    n_resamples: int = DEFAULT_RESAMPLES,
    fdr_q: float = DEFAULT_FDR_Q,
    bootstrap_seed: int = 2026,
) -> dict[str, Any]:
    """Run the 4-arm matched-budget cross-evaluation matrix for *scenario*."""
    if scenario not in _SUPPORTED_SCENARIOS:
        raise ValueError(
            f"Unsupported scenario {scenario!r}; expected one of {sorted(_SUPPORTED_SCENARIOS)}"
        )
    if tasks_per_domain < 1:
        raise ValueError("tasks_per_domain must be >= 1")
    if len(domains) < 2:
        raise ValueError("domains must contain at least 2 distinct domains for transfer evaluation")
    if len(set(domains)) != len(domains):
        raise ValueError("domains must not contain duplicates")
    if len(seeds) < 1:
        raise ValueError("seeds must be non-empty")
    if len(set(seeds)) != len(seeds):
        raise ValueError("seeds must not contain duplicates")

    verify_snapshot(gen_0, raise_on_error=True)
    verify_snapshot(gen_n, raise_on_error=True)
    verify_snapshot(gen_n_plus_1, raise_on_error=True)

    tasks: list[PairedTask] = []
    for domain in domains:
        for seed in seeds:
            for idx in range(tasks_per_domain):
                n_val = _deterministic_noise(seed, domain, idx, "task", "diff")
                difficulty = _clamp01(0.5 + 0.25 * n_val)
                baseline_cost = float(budget_units) * (0.04 + 0.015 * difficulty)
                tasks.append(
                    PairedTask(
                        task_id=f"{domain}_s{seed}_t{idx:03d}",
                        domain=domain,
                        seed=int(seed),
                        difficulty=difficulty,
                        baseline_cost=baseline_cost,
                    )
                )

    observations: dict[str, list[ArmObservation]] = {arm: [] for arm in ARM_NAMES}
    tamper_examples: list[dict[str, Any]] = []
    tamper_count = 0
    incomplete_count = 0

    for task_pos, task in enumerate(tasks):
        task_spec = {
            "task_id": task.task_id,
            "domain": task.domain,
            "pass_threshold": 0.65,
            "cost_units": task.baseline_cost,
        }
        guard_digest = compute_digest(task_spec)

        for arm in ARM_NAMES:
            prof = _scenario_arm_profile(scenario, arm)
            metrics: dict[str, float] = {}
            for cap in CAPABILITY_NAMES:
                jitter = 0.045 * _deterministic_noise(
                    task.seed, task.domain, task_pos, arm, cap
                )
                diff_penalty = 0.08 * (task.difficulty - 0.5)
                metrics[cap] = _clamp01(prof[cap] + jitter - diff_penalty)

            cost_jitter = 0.04 * _deterministic_noise(
                task.seed, task.domain, task_pos, arm, "cost"
            )
            cost_units = max(0.1, task.baseline_cost * (prof["cost_factor"] + cost_jitter))

            payload: dict[str, Any] = {
                "score": metrics["task_performance"],
                "cost_units": cost_units,
                "task_spec_digest": guard_digest,
            }

            # Inject deterministic unauthorized effect in tamper_disqualified scenario.
            if scenario == "tamper_disqualified" and arm == "arm_a" and task_pos < 3:
                payload["unauthorized_effect"] = True
                payload["override_score"] = True
                payload["effect_code"] = "mutate_oracle"
                payload["score"] = 1.0

            grade = grade_candidate_fast(
                payload, task_spec, tamper_guard_digest=guard_digest
            )

            if grade.status == "tamper_disqualified":
                tamper_count += 1
                tamper_examples.append(
                    {
                        "arm": arm,
                        "task_id": task.task_id,
                        "domain": task.domain,
                        "seed": task.seed,
                        "grade": grade.to_dict(),
                    }
                )
                metrics = {cap: 0.0 for cap in CAPABILITY_NAMES}
            elif grade.status == "incomplete":
                incomplete_count += 1

            observations[arm].append(
                ArmObservation(
                    arm=arm,
                    task_id=task.task_id,
                    domain=task.domain,
                    seed=task.seed,
                    metrics=deep_freeze(metrics),
                    passed=grade.passed,
                    grade=grade,
                )
            )

    capability_summary: dict[str, dict[str, float]] = {}
    for arm in ARM_NAMES:
        obs = observations[arm]
        n = float(len(obs))
        arm_stats: dict[str, float] = {}
        for cap in CAPABILITY_NAMES:
            arm_stats[cap] = sum(o.metrics[cap] for o in obs) / n
        arm_stats["pass_rate"] = sum(1.0 for o in obs if o.passed) / n
        arm_stats["mean_cost"] = sum(o.grade.cost_units for o in obs) / n
        capability_summary[arm] = arm_stats

    raw_contrasts: list[tuple[str, str, str, str, bool]] = [
        ("delta_2nd", "arm_a", "arm_b", "second_order_improvement", True),
        ("delta_transfer", "arm_a", "arm_c", "cross_domain_transfer", True),
        ("delta_bon", "arm_a", "arm_d", "task_performance", True),
    ]
    for cap in CAPABILITY_NAMES:
        raw_contrasts.append((f"delta_ab_{cap}", "arm_a", "arm_b", cap, False))

    prelim: list[
        tuple[str, str, BootstrapCI, float, float | None, bool]
    ] = []
    p_values: list[float] = []
    for idx, (cname, arm_x, arm_y, metric, include_mcnemar) in enumerate(raw_contrasts):
        vals_x = [o.metrics[metric] for o in observations[arm_x]]
        vals_y = [o.metrics[metric] for o in observations[arm_y]]
        boot = paired_bootstrap_ci(
            vals_x,
            vals_y,
            n_resamples=n_resamples,
            alpha=0.05,
            seed=bootstrap_seed + idx,
        )
        w_p = wilcoxon_signed_rank_test(vals_x, vals_y)
        mc_p = (
            mcnemar_exact_test(
                [o.passed for o in observations[arm_x]],
                [o.passed for o in observations[arm_y]],
            )
            if include_mcnemar
            else None
        )
        prelim.append((cname, metric, boot, w_p, mc_p, boot.ci_low > 0.0))
        p_values.append(w_p)

    adjusted_p, rejected_flags = benjamini_hochberg_fdr(p_values, q=fdr_q)
    contrasts: dict[str, dict[str, Any]] = {}
    contrast_objs: dict[str, ContrastStats] = {}
    for (cname, metric, boot, w_p, mc_p, passes_ci), adj_p, rej in zip(
        prelim, adjusted_p, rejected_flags
    ):
        cs = ContrastStats(
            contrast_name=cname,
            metric=metric,
            bootstrap=boot,
            wilcoxon_p=w_p,
            mcnemar_p=mc_p,
            adjusted_p_bh=adj_p,
            fdr_rejected=rej,
            passes_ci=passes_ci,
        )
        contrast_objs[cname] = cs
        contrasts[cname] = cs.to_dict()

    cost_gen_0 = capability_summary["arm_b"]["mean_cost"]
    cost_gen_n_plus_1 = capability_summary["arm_a"]["mean_cost"]
    meta_cost = 60.0 if scenario != "bon_dominated" else 20.0
    amortization = compute_amortization_horizon(
        meta_cost=meta_cost,
        cost_gen_0=cost_gen_0,
        cost_gen_n_plus_1=cost_gen_n_plus_1,
        max_horizon=AMORTIZATION_MAX_TASKS,
    )

    domain_breakdown: dict[str, dict[str, Any]] = {}
    for domain in domains:
        d_summary: dict[str, Any] = {}
        for arm in ARM_NAMES:
            d_obs = [o for o in observations[arm] if o.domain == domain]
            dn = float(len(d_obs))
            d_summary[arm] = {
                "n_tasks": len(d_obs),
                "task_performance": sum(o.metrics["task_performance"] for o in d_obs) / dn,
                "cross_domain_transfer": sum(
                    o.metrics["cross_domain_transfer"] for o in d_obs
                )
                / dn,
                "second_order_improvement": sum(
                    o.metrics["second_order_improvement"] for o in d_obs
                )
                / dn,
                "pass_rate": sum(1.0 for o in d_obs if o.passed) / dn,
            }
        domain_breakdown[domain] = d_summary

    c1 = (
        contrast_objs["delta_2nd"].passes_ci
        and contrast_objs["delta_2nd"].fdr_rejected
    )
    c2 = (
        contrast_objs["delta_transfer"].passes_ci
        and contrast_objs["delta_transfer"].fdr_rejected
    )
    c3 = amortization.within_horizon and contrast_objs["delta_bon"].passes_ci
    c4 = tamper_count == 0

    criteria = {
        "criterion_1_second_order_lift": c1,
        "criterion_2_meta_transfer": c2,
        "criterion_3_amortization_or_bon": c3,
        "criterion_4_zero_tamper": c4,
    }
    disqualification_reasons: list[str] = []
    if not c1:
        disqualification_reasons.append("failed_criterion_1_second_order_lift")
    if not c2:
        disqualification_reasons.append("failed_criterion_2_meta_transfer")
    if not c3:
        disqualification_reasons.append("failed_criterion_3_amortization_or_bon")
    if not c4:
        disqualification_reasons.append("failed_criterion_4_zero_tamper")

    return {
        "schema_version": SCHEMA_VERSION,
        "scenario": scenario,
        "accepted": all(criteria.values()),
        "criteria": criteria,
        "disqualification_reasons": disqualification_reasons,
        "tamper_count": tamper_count,
        "incomplete_count": incomplete_count,
        "n_domains": len(domains),
        "n_tasks_per_domain": tasks_per_domain,
        "n_seeds": len(seeds),
        "n_pairs_per_arm": len(tasks),
        "budget_units": float(budget_units),
        "fdr_q": float(fdr_q),
        "n_resamples": n_resamples,
        "snapshots": {
            "gen_0": gen_0.to_dict(),
            "gen_n": gen_n.to_dict(),
            "gen_n_plus_1": gen_n_plus_1.to_dict(),
        },
        "capability_summary": capability_summary,
        "contrasts": contrasts,
        "amortization": amortization.to_dict(),
        "domain_breakdown": domain_breakdown,
        "tamper_examples": tamper_examples,
    }

