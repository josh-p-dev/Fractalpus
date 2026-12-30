"""L3 calibration validation, experiment manifest freezing, report rendering, and live eval."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .budget import BudgetSpec, BudgetUsage, _require_positive_int
from .constants import (
    CALIBRATION_BAND_HIGH,
    CALIBRATION_BAND_LOW,
    L3_LIVE_TOPOLOGIES,
    L3_SCHEMA_VERSION,
    MIN_CALIBRATION_TASKS_PER_REGIME,
    REGIME_LABELS,
    REGIMES,
)
from .l3_sandbox import evaluate_code_submission_blind
from .l3_tasks import _canonical_json_sha256
from .statistics import _apply_bh_fdr_to_kill_pivot, evaluate_kill_pivot


def validate_calibration_band(
    pilot_results: dict[str, Sequence[Any]],
    *,
    low: float = CALIBRATION_BAND_LOW,
    high: float = CALIBRATION_BAND_HIGH,
    min_n: int = MIN_CALIBRATION_TASKS_PER_REGIME,
) -> dict[str, Any]:
    """Validate pilot pass rates fall inside the calibrated [low, high] band."""
    if isinstance(low, bool) or isinstance(high, bool) or not (0.0 <= float(low) < float(high) <= 1.0):
        raise ValueError(f"Invalid calibration band: low={low}, high={high}")
    _require_positive_int(min_n, "min_n")

    regimes_out: dict[str, dict[str, Any]] = {}
    all_ok = True
    for regime in REGIMES:
        outcomes = list(pilot_results.get(regime, ()))
        n = len(outcomes)
        n_pass = sum(
            1
            for x in outcomes
            if (bool(x.get("passed", False)) if isinstance(x, dict) else bool(x))
        )
        pass_rate = round(n_pass / n, 6) if n > 0 else 0.0
        if n < min_n:
            diagnosis = "insufficient_n"
            in_band = False
            delta = 0
        elif pass_rate < low:
            diagnosis = "floor_effect"
            in_band = False
            delta = -1
        elif pass_rate > high:
            diagnosis = "ceiling_effect"
            in_band = False
            delta = 1
        else:
            diagnosis = "in_band"
            in_band = True
            delta = 0
        if not in_band:
            all_ok = False
        regimes_out[regime] = {
            "n": n,
            "passed": n_pass,
            "n_pass": n_pass,
            "pass_rate": pass_rate,
            "diagnosis": diagnosis,
            "in_band": in_band,
            "recommended_difficulty_delta": delta,
        }

    return {
        "regimes": regimes_out,
        "all_regimes_calibrated": all_ok,
        "band": [float(low), float(high)],
        "min_n": int(min_n),
    }


def _manifest_hash_payload(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": manifest["schema_version"],
        "seed": manifest["seed"],
        "budget_spec": manifest["budget_spec"],
        "difficulty_by_regime": manifest["difficulty_by_regime"],
        "tasks_by_regime": manifest["tasks_by_regime"],
        "included_regimes": manifest.get("included_regimes", list(manifest["tasks_by_regime"].keys())),
        "excluded_regimes": manifest.get("excluded_regimes", {}),
    }


def freeze_experiment_manifest(
    tasks_by_regime: dict[str, list[dict[str, Any]]],
    calibration_summary: dict[str, Any],
    budget_spec: BudgetSpec,
    *,
    regimes: Sequence[str] | None = None,
    seed: int = 42,
    metadata: dict[str, Any] | None = None,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """Freeze a calibrated L-3 experiment manifest with canonical SHA-256."""
    if not isinstance(calibration_summary, dict):
        raise ValueError("Cannot freeze manifest: calibration_summary must be a dict")  # noqa: TRY004
    if not isinstance(budget_spec, BudgetSpec):
        raise ValueError("budget_spec must be a BudgetSpec instance")  # noqa: TRY004

    selected_regimes = list(regimes) if regimes is not None else list(tasks_by_regime.keys())
    if not selected_regimes:
        raise ValueError("Cannot freeze manifest: at least one regime must be selected")

    all_cal = bool(calibration_summary.get("all_regimes_calibrated"))
    cal_regimes = calibration_summary.get("regimes", {})
    if not isinstance(cal_regimes, dict):
        cal_regimes = {}

    for regime in selected_regimes:
        if regime not in REGIMES:
            raise ValueError(f"Unknown regime {regime!r}; expected one of {REGIMES}")
        items = tasks_by_regime.get(regime)
        if not isinstance(items, list) or not items:
            raise ValueError(f"tasks_by_regime[{regime!r}] must be a non-empty list")
        entry = cal_regimes.get(regime)
        reg_cal = bool(entry.get("calibrated") or entry.get("in_band")) if isinstance(entry, dict) else False
        if not (all_cal or reg_cal):
            raise ValueError(f"Cannot freeze manifest: regime {regime!r} is not calibrated")

    filtered_tasks = {r: tasks_by_regime[r] for r in selected_regimes}
    excluded_regimes: dict[str, Any] = {}
    for r in REGIMES:
        if r not in selected_regimes:
            diag = cal_regimes.get(r)
            excluded_regimes[r] = dict(diag) if isinstance(diag, dict) else {"reason": "not_selected"}

    difficulty_by_regime: dict[str, Any] = {}
    for regime in selected_regimes:
        diffs = sorted({int(t["difficulty"]) for t in filtered_tasks[regime]})
        difficulty_by_regime[regime] = diffs[0] if len(diffs) == 1 else diffs

    manifest_core: dict[str, Any] = {
        "schema_version": L3_SCHEMA_VERSION,
        "seed": int(seed),
        "budget_spec": budget_spec.to_dict(),
        "difficulty_by_regime": difficulty_by_regime,
        "tasks_by_regime": filtered_tasks,
        "included_regimes": selected_regimes,
        "excluded_regimes": excluded_regimes,
    }
    manifest_sha = _canonical_json_sha256(manifest_core)
    manifest: dict[str, Any] = dict(manifest_core)
    manifest["calibration_summary"] = calibration_summary
    manifest["metadata"] = dict(metadata) if isinstance(metadata, dict) else {}
    manifest["manifest_sha256"] = manifest_sha

    if out_path is not None:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(manifest, indent=2, allow_nan=False), encoding="utf-8")

    return manifest


def verify_manifest_integrity(manifest: dict[str, Any]) -> dict[str, Any]:
    """Verify canonical SHA-256 integrity of a frozen L-3 manifest."""
    expected = manifest.get("manifest_sha256") if isinstance(manifest, dict) else None
    try:
        core = _manifest_hash_payload(manifest)
        computed = _canonical_json_sha256(core)
    except (KeyError, TypeError, ValueError):
        return {
            "valid": False,
            "tamper_detected": True,
            "expected_sha256": expected,
            "computed_sha256": None,
        }
    valid = isinstance(expected, str) and expected == computed
    return {
        "valid": valid,
        "tamper_detected": not valid,
        "expected_sha256": expected,
        "computed_sha256": computed,
    }


def _render_l3_report_md(report: dict[str, Any]) -> str:
    lines = [
        "# Epic L-3 Live Topology Arena Evaluation Report",
        "",
        f"- Schema version: `{report['schema_version']}`",
        f"- Manifest SHA-256: `{report['manifest_sha256']}`",
        f"- Seed: `{report['seed']}`",
        f"- All budgets compliant: `{report['all_budgets_compliant']}`",
        f"- Single-agent zero coordination tokens: `{report['single_agent_zero_coord']}`",
        "",
    ]
    for regime, topo_map in report["arena_results"].items():
        lines.extend([
            f"## Regime {regime} ({REGIME_LABELS.get(regime, regime)})",
            "",
            "| Topology | n | pass@1 | mean_score | mean_tokens | coord_share | token_mult | minority_pres |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for topo, m in topo_map.items():
            mp_rate = m["minority_hypothesis_preservation_rate"]
            mp_str = f"{mp_rate:.3f}" if mp_rate is not None else "N/A"
            lines.append(
                f"| `{topo}` | {m['n_tasks']} | {m['pass_at_1']:.3f} | {m['mean_score']:.3f} | "
                f"{m['mean_tokens_used']:.1f} | {m['coord_token_share']:.3f} | "
                f"{m['token_multiplier_vs_single']:.3f} | {mp_str} |"
            )
        lines.append("")
    return "\n".join(lines)


def evaluate_live_arena_trials(
    manifest: dict[str, Any],
    trial_records: Sequence[dict[str, Any]],
    *,
    seed: int = 42,
    out_dir: str | Path | None = None,
    timeout_s: float = 10.0,
    fdr_q: float = 0.05,
    expected_model: str | None = None,
) -> dict[str, Any]:
    """Verify manifest integrity, budget compliance, and score live trial records blindly."""
    integrity = verify_manifest_integrity(manifest)
    if integrity["tamper_detected"]:
        raise ValueError("Manifest integrity verification failed (tamper_detected=True)")

    spec = BudgetSpec(**manifest["budget_spec"])
    task_index: dict[str, dict[str, Any]] = {}
    for regime, tasks in manifest["tasks_by_regime"].items():
        for task in tasks:
            task_index[task["task_id"]] = task

    seen_keys: set[tuple[str, str, str]] = set()
    trial_evals: list[dict[str, Any]] = []
    by_regime_topo: dict[str, dict[str, list[dict[str, Any]]]] = {}

    for idx, trial in enumerate(trial_records):
        trial_model = trial.get("model")
        if expected_model is not None and trial_model != expected_model:
            raise ValueError(
                f"Trial {idx}: model provenance mismatch (expected {expected_model!r}, got {trial_model!r})"
            )
        topology = str(trial.get("topology") or trial.get("arm_id") or "")
        if topology not in L3_LIVE_TOPOLOGIES:
            raise ValueError(f"Trial {idx}: invalid topology {topology!r}; expected one of {L3_LIVE_TOPOLOGIES}")
        task_id = str(trial.get("task_id", ""))
        if task_id not in task_index:
            raise ValueError(f"Trial {idx}: unknown task_id {task_id!r}")
        task = task_index[task_id]
        regime = task["regime"]
        usage = BudgetUsage(**trial["budget_usage"])
        usage.assert_within(spec)
        if topology == "strong_single_agent" and usage.coordination_tokens != 0:
            raise ValueError(
                f"Trial {idx}: strong_single_agent must have coordination_tokens == 0, got {usage.coordination_tokens}"
            )
        dedup_key = (regime, topology, task_id)
        if dedup_key in seen_keys:
            raise ValueError(f"Duplicate trial record for {dedup_key}")
        seen_keys.add(dedup_key)

        blind_eval = evaluate_code_submission_blind(
            task,
            {"files": trial.get("files", {})},
            timeout_s=timeout_s,
        )
        raw_mp = trial.get("minority_preserved")
        minority_preserved: bool | None = None if raw_mp is None else bool(raw_mp)
        record = {
            "regime": regime,
            "topology": topology,
            "task_id": task_id,
            "model": trial_model,
            "budget_usage": usage.to_dict(),
            "evaluation": blind_eval,
            "minority_preserved": minority_preserved,
        }
        trial_evals.append(record)
        by_regime_topo.setdefault(regime, {}).setdefault(topology, []).append(record)

    # Validate matched task sets across topologies within each regime present.
    for regime, topo_map in by_regime_topo.items():
        task_sets = {topo: {r["task_id"] for r in recs} for topo, recs in topo_map.items()}
        expected_set = next(iter(task_sets.values()))
        for topo, tset in task_sets.items():
            if tset != expected_set:
                raise ValueError(
                    f"Regime {regime}: unmatched task_id set for topology {topo!r}"
                )

    arena_results: dict[str, dict[str, dict[str, Any]]] = {}
    kill_pivot_summary: dict[str, dict[str, Any]] = {}
    all_topologies_seen: set[str] = set()

    for regime in sorted(by_regime_topo.keys()):
        topo_map = by_regime_topo[regime]
        single_mean_tokens: float | None = None
        if "strong_single_agent" in topo_map:
            s_recs = topo_map["strong_single_agent"]
            single_mean_tokens = sum(r["budget_usage"]["tokens_used"] for r in s_recs) / len(s_recs)

        regime_res: dict[str, dict[str, Any]] = {}
        ordered_outcomes: dict[str, list[int]] = {}
        for topo in sorted(topo_map.keys()):
            all_topologies_seen.add(topo)
            recs = sorted(topo_map[topo], key=lambda r: r["task_id"])
            n = len(recs)
            outcomes = [1 if r["evaluation"]["passed"] else 0 for r in recs]
            ordered_outcomes[topo] = outcomes
            total_tok = sum(r["budget_usage"]["tokens_used"] for r in recs)
            total_coord = sum(r["budget_usage"]["coordination_tokens"] for r in recs)
            mean_tok = total_tok / n
            mean_coord = total_coord / n
            mean_wall = sum(r["budget_usage"]["wall_clock_s"] for r in recs) / n
            mean_tools = sum(r["budget_usage"]["tool_calls"] for r in recs) / n
            mean_score = sum(r["evaluation"]["score"] for r in recs) / n
            pass_at_1 = sum(outcomes) / n
            tok_mult = (mean_tok / single_mean_tokens) if (single_mean_tokens and single_mean_tokens > 0) else 0.0
            arm_entry: dict[str, Any] = {
                "n_tasks": n,
                "pass_at_1": round(pass_at_1, 6),
                "mean_score": round(mean_score, 6),
                "mean_tokens_used": round(mean_tok, 6),
                "mean_coordination_tokens": round(mean_coord, 6),
                "coord_token_share": round((total_coord / total_tok) if total_tok > 0 else 0.0, 6),
                "token_multiplier_vs_single": round(tok_mult, 6),
                "mean_wall_clock_s": round(mean_wall, 6),
                "mean_tool_calls": round(mean_tools, 6),
                "budget_compliant": True,
            }
            if regime == "R3":
                observed_mp = [r["minority_preserved"] for r in recs if r["minority_preserved"] is not None]
                mp_rate: float | None = (
                    round(sum(1 for v in observed_mp if v) / len(observed_mp), 6)
                    if observed_mp
                    else None
                )
                arm_entry["minority_hypothesis_preservation_rate"] = mp_rate
                arm_entry["minority_preservation_observed_n"] = len(observed_mp)
                arm_entry["minority_preservation_missing_n"] = n - len(observed_mp)
            else:
                arm_entry["minority_hypothesis_preservation_rate"] = 0.0
            regime_res[topo] = arm_entry
        arena_results[regime] = regime_res

        if "matched_budget_best_of_n" in ordered_outcomes:
            base_out = ordered_outcomes["matched_budget_best_of_n"]
            kp_map: dict[str, Any] = {}
            for topo, out_vec in ordered_outcomes.items():
                if topo == "matched_budget_best_of_n":
                    continue
                kp_map[topo] = evaluate_kill_pivot(
                    out_vec,
                    base_out,
                    min_delta=0.05,
                    alpha=0.05,
                    seed=seed,
                )
            kill_pivot_summary[regime] = kp_map

    missing_coverage: dict[str, dict[str, list[str]]] = {}
    for regime, tasks in manifest["tasks_by_regime"].items():
        expected_ids = {t["task_id"] for t in tasks}
        for topo in L3_LIVE_TOPOLOGIES:
            seen_ids = {r["task_id"] for r in by_regime_topo.get(regime, {}).get(topo, [])}
            missing_ids = sorted(expected_ids - seen_ids)
            if missing_ids:
                missing_coverage.setdefault(regime, {})[topo] = missing_ids

    cohort_complete = len(missing_coverage) == 0 and len(manifest["tasks_by_regime"]) > 0
    verdict_withheld = not cohort_complete
    fdr_by_regime: dict[str, dict[str, Any]] = {}
    if verdict_withheld:
        kill_pivot_summary = {}
    else:
        for r in sorted(kill_pivot_summary.keys()):
            fdr_by_regime[r] = _apply_bh_fdr_to_kill_pivot(kill_pivot_summary[r], fdr_q=fdr_q)

    fdr_summary: dict[str, Any] = {
        "fdr_q": float(fdr_q),
        "method": "benjamini_hochberg",
        "by_regime": fdr_by_regime,
    }

    regimes_report: dict[str, dict[str, Any]] = {
        r: {
            "regime_label": REGIME_LABELS[r],
            "arms": arena_results[r],
            "verdict": (
                {}
                if verdict_withheld
                else (
                    {topo: kp["status"] for topo, kp in kill_pivot_summary[r].items()}
                    if r in kill_pivot_summary
                    else {}
                )
            ),
        }
        for r in sorted(arena_results.keys())
    }

    report: dict[str, Any] = {
        "schema_version": L3_SCHEMA_VERSION,
        "manifest_sha256": integrity["expected_sha256"],
        "integrity": integrity,
        "seed": int(seed),
        "budget_spec": spec.to_dict(),
        "topologies": sorted(all_topologies_seen),
        "regimes": regimes_report,
        "arena_results": arena_results,
        "kill_pivot_summary": kill_pivot_summary,
        "fdr_summary": fdr_summary,
        "trial_evaluations": trial_evals,
        "cohort_complete": cohort_complete,
        "verdict_withheld": verdict_withheld,
        "missing_coverage": missing_coverage,
        "all_budgets_compliant": bool(trial_evals) and cohort_complete,
        "single_agent_zero_coord": True,
    }
    if expected_model is not None:
        report["expected_model"] = expected_model

    if out_dir is not None:
        dest_dir = Path(out_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        json_path = dest_dir / "evaluation_report.json"
        md_path = dest_dir / "evaluation_report.md"
        receipts_path = dest_dir / "receipts_sha256.json"
        json_bytes = json.dumps(report, indent=2, allow_nan=False).encode("utf-8")
        md_bytes = _render_l3_report_md(report).encode("utf-8")
        json_path.write_bytes(json_bytes)
        md_path.write_bytes(md_bytes)
        receipts = {
            "manifest_sha256": integrity["expected_sha256"],
            "evaluation_report.json": hashlib.sha256(json_bytes).hexdigest(),
            "evaluation_report.md": hashlib.sha256(md_bytes).hexdigest(),
        }
        receipts_path.write_text(json.dumps(receipts, indent=2, allow_nan=False), encoding="utf-8")

    return report
