"""OURO05 3-Arena League Runner and Anytime-Valid E-Value Contrast Aggregator.

Executes all five benchmark arms across the three Ouroboros arenas
(``oss_polyglot``, ``ghost_studio_ui``, ``hidden_physics``), runs the
two-wave hidden-physics inheritance experiment, evaluates paired sequential
betting-martingale e-value contrasts via
:class:`fractalpus.arena_v2.evalue_gate_v2.PairedBettingMartingale`, and
optionally records a ``DecisionContractV1`` / ``DecisionEffectV1`` activation
event in the capability ledger.

Pure Python 3.10+ standard library + internal ``fractalpus`` and sibling arena
imports (``python -I`` safe).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Any

from fractalpus.arena_v2.evalue_gate_v2 import PairedBettingMartingale
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
)
from fractalpus.octopus_ledger.emitter import (
    VALID_PROVENANCES,
    normalize_provenance,
    record_organ_activation,
)
from fractalpus.tablets_federated.signing import (
    TabletKeyring,
    TabletTrustPolicy,
)

SCHEMA_VERSION = "1.0"
LEAGUE_ORGAN_ID = "benchmarks.ouroboros_3arena.league_runner"
LEAGUE_CONSUMER_ID = "fractalpus.arena_v2.promotion_gate"
ARM_IDS: tuple[str, ...] = (
    "A_cold_single_shot",
    "B_fractalpus_full",
    "C_static_prompt",
    "D_genius_capsule_transplant",
    "E_wiped_baseline",
)
ARENA_IDS: tuple[str, ...] = (
    "oss_polyglot",
    "ghost_studio_ui",
    "hidden_physics",
)

_ARENA_KEY_IDS: dict[str, str] = {
    "oss_polyglot": "ouro05-oss",
    "ghost_studio_ui": "ouro05-ghost",
    "hidden_physics": "ouro05-physics",
}

__all__ = [
    "ARENA_IDS",
    "ARM_IDS",
    "LEAGUE_CONSUMER_ID",
    "LEAGUE_ORGAN_ID",
    "SCHEMA_VERSION",
    "compute_evalue_contrast",
    "evaluate_league_promotion",
    "main",
    "record_league_decision_effect",
    "run_3arena_league",
]


def _validate_alpha(alpha: float) -> float:
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)):
        raise ValueError(f"alpha must be a finite float in (0, 1), got {alpha!r}")
    alpha_f = float(alpha)
    if not math.isfinite(alpha_f) or not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
    return alpha_f


def _build_synthetic_keyring(seed: int) -> tuple[TabletKeyring, TabletTrustPolicy]:
    """Construct a deterministic HMAC-SHA256 keyring with zero static secrets."""
    hmac_keys: dict[str, bytes] = {}
    key_ids = tuple(_ARENA_KEY_IDS.values())
    for key_id in key_ids:
        material = f"ouro05-synthetic:{seed}:{key_id}".encode("utf-8")
        hmac_keys[key_id] = hashlib.sha256(material).digest()
    keyring = TabletKeyring(hmac_keys=hmac_keys)
    trust_policy = TabletTrustPolicy(trusted_key_ids=key_ids)
    return keyring, trust_policy


def _extract_task_score(entry: Any) -> float:
    if isinstance(entry, Mapping):
        if "score" in entry:
            raw_score = entry["score"]
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                raise ValueError(
                    f"Task score must be a finite number, got {raw_score!r}"
                )
            score = float(raw_score)
            if not math.isfinite(score):
                raise ValueError(f"Task score must be finite, got {raw_score!r}")
            return score
        if "passed" in entry:
            return 1.0 if entry["passed"] else 0.0
        raise ValueError(f"Task mapping missing 'score' field: {entry!r}")
    if isinstance(entry, bool) or not isinstance(entry, (int, float)):
        raise ValueError(f"Task score must be a finite number, got {entry!r}")
    score = float(entry)
    if not math.isfinite(score):
        raise ValueError(f"Task score must be finite, got {entry!r}")
    return score


def _extract_mapping_scores_by_id(tasks: Any, *, label: str) -> dict[str, float]:
    if isinstance(tasks, (str, bytes, bytearray)) or not isinstance(tasks, Sequence):
        raise ValueError(
            f"{label} must be a non-empty sequence of task mappings, "
            f"got {type(tasks).__name__}"
        )
    if len(tasks) == 0:
        raise ValueError(f"{label} must be a non-empty sequence of task mappings")
    by_id: dict[str, float] = {}
    for idx, task in enumerate(tasks):
        if not isinstance(task, Mapping):
            raise ValueError(
                f"{label}[{idx}] must be a mapping with a non-empty 'task_id', "
                f"got {type(task).__name__}"
            )
        raw_task_id = task.get("task_id")
        if not isinstance(raw_task_id, str):
            raise ValueError(
                f"{label}[{idx}] must have a non-empty string 'task_id', "
                f"got {raw_task_id!r}"
            )
        task_id = raw_task_id.strip()
        if not task_id:
            raise ValueError(f"{label}[{idx}] has blank 'task_id'")
        if task_id in by_id:
            raise ValueError(f"{label} contains duplicate task_id {task_id!r}")
        by_id[task_id] = _extract_task_score(task)
    return by_id


def _extract_task_scores_by_id(
    arena_arm_result: Mapping[str, Any],
    *,
    label: str = "arena_arm_result.tasks",
) -> dict[str, float]:
    return _extract_mapping_scores_by_id(arena_arm_result.get("tasks"), label=label)


def _pair_task_score_maps(
    treat_map: Mapping[str, float],
    base_map: Mapping[str, float],
    *,
    label: str,
) -> tuple[list[float], list[float]]:
    if not treat_map or not base_map:
        raise ValueError(
            f"{label} requires non-empty task score maps "
            f"(got {len(treat_map)} treatment, {len(base_map)} baseline)"
        )
    treat_ids = set(treat_map)
    base_ids = set(base_map)
    if treat_ids != base_ids:
        missing_in_treat = sorted(base_ids - treat_ids)
        extra_in_treat = sorted(treat_ids - base_ids)
        raise ValueError(
            f"{label} task_id mismatch: "
            f"missing_in_treatment={missing_in_treat!r}, "
            f"extra_in_treatment={extra_in_treat!r}"
        )
    ordered_ids = sorted(treat_ids)
    return (
        [treat_map[task_id] for task_id in ordered_ids],
        [base_map[task_id] for task_id in ordered_ids],
    )


def _align_arm_scores(
    arenas: Mapping[str, Mapping[str, Any]],
    treatment_arm: str,
    baseline_arm: str,
) -> tuple[list[float], list[float]]:
    treatment_scores: list[float] = []
    baseline_scores: list[float] = []
    for arena_id in ARENA_IDS:
        arena_arms = arenas[arena_id]["arms"]
        treat_map = _extract_task_scores_by_id(
            arena_arms[treatment_arm],
            label=f"{arena_id}.{treatment_arm}.tasks",
        )
        base_map = _extract_task_scores_by_id(
            arena_arms[baseline_arm],
            label=f"{arena_id}.{baseline_arm}.tasks",
        )
        paired_treat, paired_base = _pair_task_score_maps(
            treat_map,
            base_map,
            label=f"{arena_id}:{treatment_arm}-vs-{baseline_arm}",
        )
        treatment_scores.extend(paired_treat)
        baseline_scores.extend(paired_base)
    return treatment_scores, baseline_scores


def _extract_two_wave_scores(
    two_wave: Mapping[str, Any],
) -> tuple[list[float], list[float]]:
    inh_map = _extract_mapping_scores_by_id(
        two_wave.get("tasks_inherited"),
        label="two_wave.tasks_inherited",
    )
    wip_map = _extract_mapping_scores_by_id(
        two_wave.get("tasks_wiped"),
        label="two_wave.tasks_wiped",
    )
    return _pair_task_score_maps(
        inh_map,
        wip_map,
        label="two_wave:inherited-vs-wiped",
    )


def compute_evalue_contrast(
    name: str,
    treatment_scores: Sequence[float],
    baseline_scores: Sequence[float],
    *,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Compute a paired betting-martingale e-value contrast (treatment vs baseline).

    Uses :class:`PairedBettingMartingale` with ``direction="higher_is_better"``,
    passing ``baseline_val`` first and ``treatment_val`` second to ``update``.
    """
    alpha_f = _validate_alpha(alpha)
    treat_list = [float(x) for x in treatment_scores]
    base_list = [float(x) for x in baseline_scores]
    if not treat_list or not base_list:
        raise ValueError(f"Contrast {name!r} requires non-empty score sequences")
    if len(treat_list) != len(base_list):
        raise ValueError(
            f"Contrast {name!r} requires equal-length sequences "
            f"(got {len(treat_list)} vs {len(base_list)})"
        )

    martingale = PairedBettingMartingale(
        direction="higher_is_better",
        alpha=alpha_f,
        margin=0.0,
        regression_tolerance=0.0,
    )
    for base_val, treat_val in zip(base_list, treat_list):
        martingale.update(base_val, treat_val)

    n = len(treat_list)
    mean_treatment = sum(treat_list) / n
    mean_baseline = sum(base_list) / n
    threshold = 1.0 / alpha_f
    return {
        "name": name,
        "n": n,
        "alpha": alpha_f,
        "threshold": threshold,
        "mean_treatment": mean_treatment,
        "mean_baseline": mean_baseline,
        "mean_delta": mean_treatment - mean_baseline,
        "e_value": martingale.e_promote,
        "e_promote": martingale.e_promote,
        "e_regress": martingale.e_regress,
        "rejected_null": martingale.e_promote >= threshold,
        "confidence_sequence": martingale.confidence_sequence.to_dict(),
        "sign_e_process": martingale.sign_e_process.to_dict(),
        "trajectory": [dict(step) for step in martingale.trajectory],
    }


def _aggregate_arms(
    arenas: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    aggregated: dict[str, dict[str, Any]] = {}
    arena_count = float(len(ARENA_IDS))
    for arm_id in ARM_IDS:
        arm_results = [arenas[arena_id]["arms"][arm_id] for arena_id in ARENA_IDS]
        aggregated[arm_id] = {
            "arm_id": arm_id,
            "pass_rate": sum(float(r["pass_rate"]) for r in arm_results) / arena_count,
            "mean_score": sum(float(r["mean_score"]) for r in arm_results) / arena_count,
            "total_cost_usd": sum(float(r["total_cost_usd"]) for r in arm_results),
            "total_latency_ms": sum(float(r["total_latency_ms"]) for r in arm_results),
            "cerebellum_demotion_rate": (
                sum(float(r["cerebellum_demotion_rate"]) for r in arm_results)
                / arena_count
            ),
            "arena_scores": {
                arena_id: float(arenas[arena_id]["arms"][arm_id]["mean_score"])
                for arena_id in ARENA_IDS
            },
        }
    return aggregated


def _execute_league_in_root(
    root: Path,
    *,
    seed: int,
    canonical_prov: str,
    alpha_f: float,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, Any],
    dict[str, Any],
]:
    from . import ghost_studio_arena, hidden_physics_arena, oss_arena

    keyring, trust_policy = _build_synthetic_keyring(seed)
    capsules: dict[str, Any] = {
        "oss_polyglot": oss_arena.build_oss_arena_capsule(
            keyring, key_id=_ARENA_KEY_IDS["oss_polyglot"]
        ),
        "ghost_studio_ui": ghost_studio_arena.build_ghost_studio_capsule(
            keyring, key_id=_ARENA_KEY_IDS["ghost_studio_ui"]
        ),
        "hidden_physics": hidden_physics_arena.build_hidden_physics_capsule(
            keyring, key_id=_ARENA_KEY_IDS["hidden_physics"], seed=seed
        ),
    }
    arena_modules = {
        "oss_polyglot": oss_arena,
        "ghost_studio_ui": ghost_studio_arena,
        "hidden_physics": hidden_physics_arena,
    }

    arenas: dict[str, dict[str, Any]] = {}
    for arena_id in ARENA_IDS:
        mod = arena_modules[arena_id]
        capsule = capsules[arena_id]
        arena_arms: dict[str, Any] = {}
        for arm_id in ARM_IDS:
            arm_dir = root / arena_id / arm_id
            arm_dir.mkdir(parents=True, exist_ok=True)
            arena_arms[arm_id] = mod.run_arena(
                arm_id,
                workspace_root=arm_dir,
                capsule=capsule,
                trust_policy=trust_policy,
                keyring=keyring,
                seed=seed,
                provenance=canonical_prov,
            )
        arenas[arena_id] = {
            "arena_id": arena_id,
            "capsule_id": getattr(capsule, "capsule_id", None),
            "arms": arena_arms,
        }

    two_wave_dir = root / "hidden_physics" / "two_wave_experiment"
    two_wave_dir.mkdir(parents=True, exist_ok=True)
    two_wave = hidden_physics_arena.run_two_wave_experiment(
        two_wave_dir,
        keyring=keyring,
        key_id=_ARENA_KEY_IDS["hidden_physics"],
        seed=seed,
        provenance=canonical_prov,
    )
    arenas["hidden_physics"]["two_wave_experiment"] = two_wave

    arms = _aggregate_arms(arenas)

    ba_treat, ba_base = _align_arm_scores(
        arenas, "B_fractalpus_full", "A_cold_single_shot"
    )
    be_treat, be_base = _align_arm_scores(
        arenas, "B_fractalpus_full", "E_wiped_baseline"
    )
    da_treat, da_base = _align_arm_scores(
        arenas, "D_genius_capsule_transplant", "A_cold_single_shot"
    )
    inh_scores, wip_scores = _extract_two_wave_scores(two_wave)

    contrasts: dict[str, dict[str, Any]] = {
        "B-A": compute_evalue_contrast("B-A", ba_treat, ba_base, alpha=alpha_f),
        "B-E": compute_evalue_contrast("B-E", be_treat, be_base, alpha=alpha_f),
        "D-A": compute_evalue_contrast("D-A", da_treat, da_base, alpha=alpha_f),
        "Inherited-Wiped": compute_evalue_contrast(
            "Inherited-Wiped", inh_scores, wip_scores, alpha=alpha_f
        ),
    }

    summary: dict[str, Any] = {
        "arm_a_oss_score": float(
            arenas["oss_polyglot"]["arms"]["A_cold_single_shot"]["mean_score"]
        ),
        "arm_d_transplant_score": float(
            arenas["oss_polyglot"]["arms"]["D_genius_capsule_transplant"]["mean_score"]
        ),
        "ghost_cerebellum_demotion_rate": float(
            arenas["ghost_studio_ui"]["arms"]["D_genius_capsule_transplant"][
                "cerebellum_demotion_rate"
            ]
        ),
        "wave2_inherited_score": float(two_wave["wave2_inherited_score"]),
        "wave2_wiped_score": float(two_wave["wave2_wiped_score"]),
    }

    return arms, arenas, contrasts, summary, two_wave


def evaluate_league_promotion(
    contrasts: Mapping[str, Mapping[str, Any]],
    summary: Mapping[str, Any],
) -> bool:
    """Return True when league contrasts and summary satisfy promotion gates."""
    ba_rejected = bool(contrasts["B-A"]["rejected_null"])
    inh_wip_rejected = bool(contrasts["Inherited-Wiped"]["rejected_null"])
    return (
        ba_rejected
        and inh_wip_rejected
        and float(summary["arm_d_transplant_score"]) >= 0.90
        and float(summary["ghost_cerebellum_demotion_rate"]) > 0.0
    )


def record_league_decision_effect(
    contrasts: Mapping[str, Mapping[str, Any]],
    summary: Mapping[str, Any],
    *,
    seed: int,
    provenance: str,
    elapsed_ms: float = 0.0,
    repo_root: str | Path | None = None,
    record_ledger: bool = True,
) -> dict[str, Any]:
    """Evaluate league promotion and optionally record decision effect in ledger."""
    canonical_prov = normalize_provenance(provenance, strict=True)
    promoted = evaluate_league_promotion(contrasts, summary)
    before = "unverified_league"
    after = "verified_gauntlet_pass" if promoted else "unverified_league"
    changed = before != after

    decision_contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": LEAGUE_ORGAN_ID,
        "identified_consumer": LEAGUE_CONSUMER_ID,
        "activation_mechanism": "ouroboros_3arena_league_gate",
        "activation_mode": "default_on",
        "default_on": True,
        "provenance": canonical_prov,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "producer_id": LEAGUE_ORGAN_ID,
        "identified_consumer": LEAGUE_CONSUMER_ID,
        "provenance": canonical_prov,
        "behavioral_delta": {
            "changed": changed,
            "before": before,
            "after": after,
            "receipt_id": f"ouro05-league-seed-{seed}",
        },
    }

    decision_effect_recorded = False
    if record_ledger:
        ops_dir = (Path(repo_root) / ".ops") if repo_root is not None else None
        rec = record_organ_activation(
            LEAGUE_ORGAN_ID,
            phase="evaluation",
            invoked=True,
            effective=changed,
            latency_ms=elapsed_ms,
            detail={
                "seed": seed,
                "promoted": promoted,
                "summary": summary,
                "contrast_e_values": {k: v["e_value"] for k, v in contrasts.items()},
            },
            ops_dir=ops_dir,
            provenance=canonical_prov,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
        decision_effect_recorded = rec is not None

    return {
        "promoted": promoted,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
        "decision_effect_recorded": decision_effect_recorded,
    }


def run_3arena_league(
    *,
    workspace_root: str | Path | None = None,
    repo_root: str | Path | None = None,
    seed: int = 42,
    provenance: str = "synthetic_test",
    record_ledger: bool = True,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Run all 5 arms across the 3 Ouroboros arenas and aggregate e-value contrasts."""
    canonical_prov = normalize_provenance(provenance, strict=True)
    alpha_f = _validate_alpha(alpha)
    t0 = time.perf_counter()

    if workspace_root is None:
        with TemporaryDirectory(prefix="ouro05_league_") as tmp_dir:
            arms, arenas, contrasts, summary, _two_wave = _execute_league_in_root(
                Path(tmp_dir),
                seed=seed,
                canonical_prov=canonical_prov,
                alpha_f=alpha_f,
            )
    else:
        root = Path(workspace_root)
        root.mkdir(parents=True, exist_ok=True)
        arms, arenas, contrasts, summary, _two_wave = _execute_league_in_root(
            root,
            seed=seed,
            canonical_prov=canonical_prov,
            alpha_f=alpha_f,
        )

    total_elapsed_ms = (time.perf_counter() - t0) * 1000.0

    decision = record_league_decision_effect(
        contrasts,
        summary,
        seed=seed,
        provenance=canonical_prov,
        elapsed_ms=total_elapsed_ms,
        repo_root=repo_root,
        record_ledger=record_ledger,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "provenance": canonical_prov,
        "seed": seed,
        "arms": arms,
        "arenas": arenas,
        "contrasts": contrasts,
        "summary": summary,
        "decision_effect_recorded": decision["decision_effect_recorded"],
        "decision_contract": decision["decision_contract"],
        "decision_effect": decision["decision_effect"],
        "elapsed_ms": total_elapsed_ms,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="league_runner",
        description="Run the OURO05 3-arena benchmark league and emit e-value contrasts.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full league result as JSON to stdout.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic seed for synthetic keyring and hidden-physics arena.",
    )
    parser.add_argument(
        "--provenance",
        choices=VALID_PROVENANCES,
        default="synthetic_test",
        help="Canonical provenance tag for arena execution and ledger recording.",
    )
    parser.add_argument(
        "--workspace-root",
        default=None,
        help="Optional directory for per-arena/per-arm isolated workspaces.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional repository root whose .ops/ directory receives ledger records.",
    )
    parser.add_argument(
        "--no-ledger",
        action="store_true",
        help="Skip recording the activation event in capability_ledger.jsonl.",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=0.05,
        help="Significance level alpha in (0, 1) for e-value contrasts.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the OURO05 3-arena league runner."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = run_3arena_league(
        workspace_root=args.workspace_root,
        repo_root=args.repo_root,
        seed=args.seed,
        provenance=args.provenance,
        record_ledger=not args.no_ledger,
        alpha=args.alpha,
    )
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        summary = result["summary"]
        print(
            f"OURO05 3-Arena League (seed={result['seed']}, "
            f"provenance={result['provenance']}, "
            f"elapsed_ms={result['elapsed_ms']:.1f})"
        )
        print(
            f"  Arm A OSS={summary['arm_a_oss_score']:.3f} | "
            f"Arm D Transplant={summary['arm_d_transplant_score']:.3f} | "
            f"Ghost Demotion={summary['ghost_cerebellum_demotion_rate']:.3f}"
        )
        print(
            f"  Wave 2 Inherited={summary['wave2_inherited_score']:.3f} | "
            f"Wave 2 Wiped={summary['wave2_wiped_score']:.3f}"
        )
        for name, contrast in result["contrasts"].items():
            print(
                f"  Contrast {name}: mean_delta={contrast['mean_delta']:+.3f}, "
                f"e_value={contrast['e_value']:.3f} "
                f"(threshold={contrast['threshold']:.1f}, "
                f"rejected={contrast['rejected_null']})"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
