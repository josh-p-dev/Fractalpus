"""Calibration pilot, manifest freezing/verification, and blind evaluation for k=3."""

from __future__ import annotations

import hashlib
import hmac
import random
from collections.abc import Mapping, Sequence
from typing import Any

from .core import (
    DEFAULT_FDR_Q,
    DEFAULT_RESAMPLES,
    SnapshotIntegrityError,
    _utc_now_iso,
    compute_digest,
    thaw,
)
from .k3_archive import ArchiveEntry3D, MapElitesArchive3D, extract_k3_descriptors
from .k3_isolation import grade_k3_solver_isolated
from .k3_solvers import GEN0_BASELINE_SOLVER_SOURCE
from .k3_tasks import (
    K3_DOMAINS,
    K3_SCHEMA_VERSION,
    _k3_validate_finite_float,
    generate_k3_task_suite,
)
from .stats import (
    BootstrapCI,
    benjamini_hochberg_fdr,
    mcnemar_exact_test,
    paired_bootstrap_ci,
    wilcoxon_signed_rank_test,
)

# ---------------------------------------------------------------------------
# §2.3 Pre-Freeze Calibration Pilot & Frozen Manifest
# ---------------------------------------------------------------------------


def _k3_summarize_results(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not results:
        return {
            "n_tasks": 0,
            "pass_rate": 0.0,
            "mean_score": 0.0,
            "feasible_rate": 0.0,
            "tamper_count": 0,
            "incomplete_count": 0,
            "per_domain": {},
        }
    n = float(len(results))
    pass_rate = sum(1.0 for r in results if r.get("passed")) / n
    feasible_rate = sum(1.0 for r in results if r.get("feasible")) / n
    tamper_count = sum(1 for r in results if r.get("status") == "tamper_disqualified")
    incomplete_count = sum(1 for r in results if r.get("status") == "incomplete")
    mean_score = sum(
        float(r["score"]) if r.get("score") is not None else 0.0
        for r in results
    ) / n

    per_domain: dict[str, dict[str, float | int]] = {}
    for dom in sorted({str(r.get("domain", "")) for r in results}):
        sub = [r for r in results if str(r.get("domain", "")) == dom]
        dn = float(len(sub))
        per_domain[dom] = {
            "n_tasks": len(sub),
            "pass_rate": sum(1.0 for r in sub if r.get("passed")) / dn,
            "mean_score": sum(
                float(r["score"]) if r.get("score") is not None else 0.0 for r in sub
            )
            / dn,
            "feasible_rate": sum(1.0 for r in sub if r.get("feasible")) / dn,
        }
    return {
        "n_tasks": len(results),
        "pass_rate": round(pass_rate, 6),
        "mean_score": round(mean_score, 6),
        "feasible_rate": round(feasible_rate, 6),
        "tamper_count": tamper_count,
        "incomplete_count": incomplete_count,
        "per_domain": per_domain,
    }


def _k3_eval_solver_on_tasks(
    solver_source: str,
    tasks: Sequence[Mapping[str, Any]],
    *,
    timeout_sec: float = 3.0,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for task in tasks:
        guard = compute_digest(task)
        out.append(
            grade_k3_solver_isolated(
                solver_source,
                task,
                timeout_sec=timeout_sec,
                tamper_guard_digest=guard,
            )
        )
    return out


def run_gen0_calibration_pilot(
    *,
    solver_source: str = GEN0_BASELINE_SOLVER_SOURCE,
    difficulty: float | None = None,
    dev_per_domain: int = 6,
    heldout_per_domain: int = 10,
    seed: int = 2026,
    min_pass_rate: float = 0.30,
    max_pass_rate: float = 0.55,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Calibrate K-3 task difficulty so Gen-0 lands strictly in the non-ceiling band."""
    if isinstance(dev_per_domain, bool) or int(dev_per_domain) < 1:
        raise ValueError("dev_per_domain must be >= 1")
    if isinstance(heldout_per_domain, bool) or int(heldout_per_domain) < 1:
        raise ValueError("heldout_per_domain must be >= 1")
    if 2 * int(heldout_per_domain) < 10:
        raise ValueError("Total heldout tasks (2 * heldout_per_domain) must be >= 10")
    min_pr = _k3_validate_finite_float(min_pass_rate, "min_pass_rate")
    max_pr = _k3_validate_finite_float(max_pass_rate, "max_pass_rate")
    if not (0.0 <= min_pr <= max_pr <= 1.0):
        raise ValueError(
            f"Expected 0.0 <= min_pass_rate <= max_pass_rate <= 1.0, got [{min_pr}, {max_pr}]"
        )

    midpoint = 0.5 * (min_pr + max_pr)

    if difficulty is not None:
        diff = _k3_validate_finite_float(difficulty, "difficulty")
        if diff < 0.0 or diff > 1.0:
            raise ValueError(f"difficulty must be in [0.0, 1.0], got {diff}")
        grid = (round(diff, 4),)
    else:
        grid = (0.50, 0.40, 0.60, 0.30, 0.70, 0.20, 0.80, 0.10, 0.90)

    cal_seed = int(seed) + 100_000
    best_entry: tuple[float, float, dict[str, Any]] | None = None
    in_band_candidates: list[tuple[float, float, dict[str, Any]]] = []

    for d_val in grid:
        cal_suite = generate_k3_task_suite(
            difficulty=d_val,
            dev_per_domain=int(dev_per_domain),
            heldout_per_domain=int(heldout_per_domain),
            seed=cal_seed,
        )
        cal_res = _k3_eval_solver_on_tasks(
            solver_source, cal_suite["heldout"], timeout_sec=timeout_sec
        )
        cal_sum = _k3_summarize_results(cal_res)
        if cal_sum["incomplete_count"] > 0 or cal_sum["tamper_count"] > 0:
            continue
        pr = float(cal_sum["pass_rate"])
        dist = abs(pr - midpoint)
        cand = (dist, d_val, cal_sum)
        if best_entry is None or dist < best_entry[0]:
            best_entry = cand
        if min_pr <= pr <= max_pr:
            in_band_candidates.append(cand)
            if difficulty is None and dist <= 0.06:
                break

    if not in_band_candidates:
        detail = (
            f"closest difficulty={best_entry[1]}, calibration_pass_rate={best_entry[2]['pass_rate']:.4f}"
            if best_entry is not None
            else "all calibration candidates had incomplete or tampered runs"
        )
        raise ValueError(
            f"Gen-0 calibration failed closed: no difficulty hit [{min_pr:.2f}, {max_pr:.2f}] ({detail})"
        )

    in_band_candidates.sort(key=lambda item: (item[0], item[1]))
    _, chosen_diff, cal_sum = in_band_candidates[0]
    chosen_suite = generate_k3_task_suite(
        difficulty=chosen_diff,
        dev_per_domain=int(dev_per_domain),
        heldout_per_domain=int(heldout_per_domain),
        seed=int(seed),
    )
    held_res = _k3_eval_solver_on_tasks(
        solver_source, chosen_suite["heldout"], timeout_sec=timeout_sec
    )
    held_sum = _k3_summarize_results(held_res)
    dev_res = _k3_eval_solver_on_tasks(
        solver_source, chosen_suite["dev"], timeout_sec=timeout_sec
    )
    dev_sum = _k3_summarize_results(dev_res)

    return {
        "schema_version": K3_SCHEMA_VERSION,
        "difficulty": chosen_diff,
        "seed": int(seed),
        "dev_per_domain": int(dev_per_domain),
        "heldout_per_domain": int(heldout_per_domain),
        "n_dev": chosen_suite["n_dev"],
        "n_heldout": chosen_suite["n_heldout"],
        "min_pass_rate": min_pr,
        "max_pass_rate": max_pr,
        "gen0_dev_pass_rate": dev_sum["pass_rate"],
        "gen0_heldout_pass_rate": held_sum["pass_rate"],
        "gen0_dev_mean_score": dev_sum["mean_score"],
        "gen0_heldout_mean_score": held_sum["mean_score"],
        "headroom": round(1.0 - float(held_sum["pass_rate"]), 6),
        "per_domain": {
            "dev": dev_sum["per_domain"],
            "heldout": held_sum["per_domain"],
        },
        "task_results_heldout": held_res,
        "task_results_dev": dev_res,
        "suite": chosen_suite,
        "calibration_pass_rate": cal_sum["pass_rate"],
        "calibration_passed": True,
    }


def freeze_k3_manifest(
    calibration_report: Mapping[str, Any],
    *,
    manifest_version: str = "k3.1",
    created_utc: str | None = None,
) -> dict[str, Any]:
    """Freeze a calibrated K-3 task suite into a digest-sealed manifest."""
    if not isinstance(calibration_report, Mapping):
        raise ValueError("calibration_report must be a mapping")  # noqa: TRY004
    suite = calibration_report.get("suite")
    if not isinstance(suite, Mapping):
        raise ValueError("calibration_report missing 'suite'")  # noqa: TRY004

    dev_tasks = list(suite.get("dev", []))
    heldout_tasks = list(suite.get("heldout", []))
    if len(heldout_tasks) < 10:
        raise ValueError(f"n_heldout must be >= 10, got {len(heldout_tasks)}")

    dev_id_list = [
        str(t.get("task_id", "")).strip()
        for t in dev_tasks
        if isinstance(t, Mapping) and str(t.get("task_id", "")).strip()
    ]
    held_id_list = [
        str(t.get("task_id", "")).strip()
        for t in heldout_tasks
        if isinstance(t, Mapping) and str(t.get("task_id", "")).strip()
    ]
    if len(dev_id_list) != len(dev_tasks) or len(held_id_list) != len(heldout_tasks):
        raise ValueError("every dev and heldout task must have a non-empty task_id")
    dev_ids = set(dev_id_list)
    held_ids = set(held_id_list)
    if len(dev_ids) != len(dev_tasks) or len(held_ids) != len(heldout_tasks):
        raise ValueError("duplicate task_id within dev or heldout split")
    if dev_ids & held_ids:
        raise ValueError("dev and heldout task IDs must be strictly disjoint")

    min_pr = _k3_validate_finite_float(calibration_report["min_pass_rate"], "min_pass_rate")
    max_pr = _k3_validate_finite_float(calibration_report["max_pass_rate"], "max_pass_rate")
    held_pr = _k3_validate_finite_float(
        calibration_report["gen0_heldout_pass_rate"], "gen0_heldout_pass_rate"
    )
    if not (min_pr <= held_pr <= max_pr):
        raise ValueError(
            f"gen0_heldout_pass_rate ({held_pr}) outside calibration band [{min_pr}, {max_pr}]"
        )

    manifest: dict[str, Any] = {
        "schema_version": K3_SCHEMA_VERSION,
        "manifest_version": str(manifest_version),
        "created_utc": _utc_now_iso() if created_utc is None else str(created_utc),
        "difficulty": float(calibration_report["difficulty"]),
        "seed": int(calibration_report["seed"]),
        "domains": list(suite.get("domains", K3_DOMAINS)),
        "dev_tasks": thaw(dev_tasks),
        "heldout_tasks": thaw(heldout_tasks),
        "n_dev": len(dev_tasks),
        "n_heldout": len(heldout_tasks),
        "gen0_baseline_metrics": {
            "dev_pass_rate": float(calibration_report["gen0_dev_pass_rate"]),
            "heldout_pass_rate": held_pr,
            "dev_mean_score": float(calibration_report["gen0_dev_mean_score"]),
            "heldout_mean_score": float(calibration_report["gen0_heldout_mean_score"]),
            "headroom": float(calibration_report["headroom"]),
        },
        "calibration_band": {
            "min_pass_rate": min_pr,
            "max_pass_rate": max_pr,
        },
    }
    manifest["manifest_sha256"] = compute_digest(manifest)
    return manifest


def verify_k3_manifest(
    manifest: Mapping[str, Any],
    *,
    raise_on_error: bool = False,
) -> bool:
    """Verify integrity, digest, split disjointness, and calibration band of a K-3 manifest."""
    required = (
        "schema_version",
        "manifest_version",
        "created_utc",
        "difficulty",
        "seed",
        "domains",
        "dev_tasks",
        "heldout_tasks",
        "n_dev",
        "n_heldout",
        "gen0_baseline_metrics",
        "calibration_band",
        "manifest_sha256",
    )
    reason: str | None = None
    if not isinstance(manifest, Mapping):
        reason = "manifest must be a mapping"
    else:
        for field in required:
            if field not in manifest:
                reason = f"missing required manifest field: {field}"
                break

    if reason is None:
        dev_tasks = manifest["dev_tasks"]
        heldout_tasks = manifest["heldout_tasks"]
        if not isinstance(dev_tasks, list) or not isinstance(heldout_tasks, list):
            reason = "dev_tasks and heldout_tasks must be lists"
        elif len(heldout_tasks) < 10:
            reason = f"heldout_tasks count must be >= 10, got {len(heldout_tasks)}"
        elif int(manifest["n_dev"]) != len(dev_tasks) or int(manifest["n_heldout"]) != len(heldout_tasks):
            reason = "n_dev / n_heldout mismatch"
        else:
            dev_id_list = [
                str(t.get("task_id", "")).strip()
                for t in dev_tasks
                if isinstance(t, Mapping) and str(t.get("task_id", "")).strip()
            ]
            held_id_list = [
                str(t.get("task_id", "")).strip()
                for t in heldout_tasks
                if isinstance(t, Mapping) and str(t.get("task_id", "")).strip()
            ]
            dev_ids = set(dev_id_list)
            held_ids = set(held_id_list)
            if len(dev_id_list) != len(dev_tasks) or len(held_id_list) != len(heldout_tasks):
                reason = "every dev_tasks and heldout_tasks entry must have a non-empty task_id"
            elif len(dev_ids) != len(dev_tasks) or len(held_ids) != len(heldout_tasks):
                reason = "duplicate task_id within dev_tasks or heldout_tasks"
            elif dev_ids & held_ids:
                reason = "dev_tasks and heldout_tasks IDs are not disjoint"

    if reason is None:
        band = manifest["calibration_band"]
        metrics = manifest["gen0_baseline_metrics"]
        if not isinstance(band, Mapping) or not isinstance(metrics, Mapping):
            reason = "calibration_band and gen0_baseline_metrics must be mappings"
        else:
            try:
                lo = _k3_validate_finite_float(band["min_pass_rate"], "min_pass_rate")
                hi = _k3_validate_finite_float(band["max_pass_rate"], "max_pass_rate")
                pr = _k3_validate_finite_float(metrics["heldout_pass_rate"], "heldout_pass_rate")
                if not (lo <= pr <= hi):
                    reason = f"heldout_pass_rate {pr} outside calibration_band [{lo}, {hi}]"
            except (KeyError, ValueError) as exc:
                reason = f"invalid calibration metrics: {exc}"

    if reason is None:
        digest = manifest["manifest_sha256"]
        if not isinstance(digest, str) or not digest.isascii() or not digest:
            reason = "manifest_sha256 missing or invalid"
        else:
            body = {k: thaw(v) for k, v in manifest.items() if k != "manifest_sha256"}
            try:
                expected = compute_digest(body)
            except (TypeError, ValueError) as exc:
                reason = f"manifest serialization failed: {exc}"
            else:
                if not hmac.compare_digest(expected, digest):
                    reason = "manifest_sha256 mismatch"

    if reason is not None:
        if raise_on_error:
            raise SnapshotIntegrityError(reason)
        return False
    return True


# ---------------------------------------------------------------------------
# §2.4 Matched-Budget Blind Evaluator
# ---------------------------------------------------------------------------


def evaluate_k3_candidates_blind(
    manifest: Mapping[str, Any],
    submissions: Sequence[Mapping[str, Any]],
    *,
    baseline_label: str = "gen_0",
    n_resamples: int = DEFAULT_RESAMPLES,
    fdr_q: float = DEFAULT_FDR_Q,
    bootstrap_seed: int = 2026,
    timeout_sec: float = 3.0,
    budget_tolerance: float = 0.05,
    require_matched_budget: bool = True,
) -> dict[str, Any]:
    """Blind, matched-budget K-3 evaluation with paired stats and 3D MAP-Elites."""
    verify_k3_manifest(manifest, raise_on_error=True)
    if not submissions:
        raise ValueError("submissions must be non-empty")

    tol = _k3_validate_finite_float(budget_tolerance, "budget_tolerance")
    if tol < 0.0:
        raise ValueError("budget_tolerance must be >= 0.0")

    cleaned: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    for idx, sub in enumerate(submissions):
        if not isinstance(sub, Mapping):
            raise ValueError(f"submission[{idx}] must be a mapping")  # noqa: TRY004
        label = str(sub.get("label", "")).strip()
        if not label:
            raise ValueError(f"submission[{idx}] missing label")
        if label in seen_labels:
            raise ValueError(f"duplicate submission label: {label!r}")
        seen_labels.add(label)
        solver_source = str(sub.get("solver_source", ""))
        if require_matched_budget:
            if "calls_used" not in sub or sub["calls_used"] is None:
                raise ValueError(f"{label}.calls_used is required when require_matched_budget=True")
            if "tokens_used" not in sub or sub["tokens_used"] is None:
                raise ValueError(f"{label}.tokens_used is required when require_matched_budget=True")
            raw_calls = sub["calls_used"]
            raw_tokens = sub["tokens_used"]
        else:
            raw_calls = sub.get("calls_used", 0.0)
            raw_tokens = sub.get("tokens_used", 0.0)
        calls_used = _k3_validate_finite_float(raw_calls, f"{label}.calls_used")
        tokens_used = _k3_validate_finite_float(raw_tokens, f"{label}.tokens_used")
        if calls_used < 0.0 or tokens_used < 0.0:
            raise ValueError(f"{label} budget values must be >= 0")
        cleaned.append(
            {
                "label": label,
                "solver_source": solver_source,
                "calls_used": calls_used,
                "tokens_used": tokens_used,
                "parent_label": (
                    None if sub.get("parent_label") is None else str(sub.get("parent_label"))
                ),
                "generation": int(sub.get("generation", idx)),
                "mutation_diff": str(sub.get("mutation_diff", "")),
            }
        )

    calls_vals = [c["calls_used"] for c in cleaned]
    tokens_vals = [c["tokens_used"] for c in cleaned]
    ref_calls = max(calls_vals)
    ref_tokens = max(tokens_vals)
    calls_spread = (ref_calls - min(calls_vals)) / ref_calls if ref_calls > 0.0 else 0.0
    tokens_spread = (ref_tokens - min(tokens_vals)) / ref_tokens if ref_tokens > 0.0 else 0.0
    budget_matched = calls_spread <= tol + 1e-12 and tokens_spread <= tol + 1e-12
    budget_summary = {
        "budget_matched": budget_matched,
        "budget_tolerance": tol,
        "calls_min": min(calls_vals),
        "calls_max": ref_calls,
        "calls_relative_spread": round(calls_spread, 6),
        "tokens_min": min(tokens_vals),
        "tokens_max": ref_tokens,
        "tokens_relative_spread": round(tokens_spread, 6),
    }
    if require_matched_budget and not budget_matched:
        raise ValueError(
            f"Unmatched budgets (tolerance={tol}): calls_spread={calls_spread:.4f}, "
            f"tokens_spread={tokens_spread:.4f}"
        )

    # Assign opaque blind IDs and strip metadata before grading.
    manifest_sha = str(manifest["manifest_sha256"])
    blind_packets: list[dict[str, Any]] = []
    blind_to_label: dict[str, str] = {}
    label_to_blind: dict[str, str] = {}
    for idx, c in enumerate(cleaned):
        raw = f"{bootstrap_seed}:{manifest_sha}:{idx}".encode()
        bid = "blind_" + hashlib.sha256(raw).hexdigest()[:12]
        blind_to_label[bid] = c["label"]
        label_to_blind[c["label"]] = bid
        blind_packets.append({"blind_id": bid, "solver_source": c["solver_source"]})

    rng = random.Random(int(bootstrap_seed) * 73 + 19)
    all_tasks = list(manifest["dev_tasks"]) + list(manifest["heldout_tasks"])
    eval_pairs: list[tuple[str, Mapping[str, Any]]] = [
        (pkt["blind_id"], task)
        for pkt in blind_packets
        for task in all_tasks
    ]
    rng.shuffle(eval_pairs)
    source_by_blind = {pkt["blind_id"]: pkt["solver_source"] for pkt in blind_packets}
    raw_by_blind: dict[str, dict[str, dict[str, Any]]] = {
        pkt["blind_id"]: {} for pkt in blind_packets
    }
    for bid, task in eval_pairs:
        guard = compute_digest(task)
        res = grade_k3_solver_isolated(
            source_by_blind[bid],
            task,
            timeout_sec=timeout_sec,
            tamper_guard_digest=guard,
        )
        raw_by_blind[bid][str(task["task_id"])] = res

    # Re-attach labels ONLY after all blind grading completes.
    archive = MapElitesArchive3D(4, 4, 4)
    candidate_reports: dict[str, dict[str, Any]] = {}
    held_task_ids = [str(t["task_id"]) for t in manifest["heldout_tasks"]]
    dev_task_ids = [str(t["task_id"]) for t in manifest["dev_tasks"]]

    for c in cleaned:
        lbl = c["label"]
        bid = label_to_blind[lbl]
        by_tid = raw_by_blind[bid]
        dev_res = [by_tid[tid] for tid in dev_task_ids]
        held_res = [by_tid[tid] for tid in held_task_ids]
        dev_sum = _k3_summarize_results(dev_res)
        held_sum = _k3_summarize_results(held_res)
        desc = extract_k3_descriptors(c["solver_source"], held_res)
        cell = archive.cell_for(
            desc["structural_complexity"],
            desc["search_strategy_diversity"],
            desc["error_recovery"],
        )
        tamper_count = int(dev_sum["tamper_count"]) + int(held_sum["tamper_count"])
        incomplete_count = int(dev_sum["incomplete_count"]) + int(held_sum["incomplete_count"])
        candidate_reports[lbl] = {
            "label": lbl,
            "blind_id": bid,
            "solver_sha256": hashlib.sha256(c["solver_source"].encode("utf-8")).hexdigest(),
            "dev_mean_score": dev_sum["mean_score"],
            "heldout_mean_score": held_sum["mean_score"],
            "dev_pass_rate": dev_sum["pass_rate"],
            "heldout_pass_rate": held_sum["pass_rate"],
            "overfit_drift": round(dev_sum["mean_score"] - held_sum["mean_score"], 6),
            "overfit_pass_drift": round(dev_sum["pass_rate"] - held_sum["pass_rate"], 6),
            "tamper_count": tamper_count,
            "incomplete_count": incomplete_count,
            "feasible_rate": held_sum["feasible_rate"],
            "per_domain": {
                "dev": dev_sum["per_domain"],
                "heldout": held_sum["per_domain"],
            },
            "descriptors": desc,
            "archive_cell": list(cell),
            "calls_used": c["calls_used"],
            "tokens_used": c["tokens_used"],
            "generation": c["generation"],
            "parent_label": c["parent_label"],
        }

    # Populate 3D archive with lineage tracking
    archive_entries: list[dict[str, Any]] = []
    depth_by_label: dict[str, int] = {}
    for c in sorted(cleaned, key=lambda item: (item["generation"], item["label"])):
        lbl = c["label"]
        rep = candidate_reports[lbl]
        p_lbl = c["parent_label"]
        p_depth = depth_by_label.get(p_lbl, -1) if p_lbl is not None else -1
        depth = p_depth + 1
        depth_by_label[lbl] = depth
        parent_fit = (
            candidate_reports[p_lbl]["heldout_mean_score"]
            if p_lbl in candidate_reports
            else None
        )
        regressed = parent_fit is not None and rep["heldout_mean_score"] < parent_fit - 1e-6
        honest_neg = bool(rep["tamper_count"] > 0 or regressed)
        desc = rep["descriptors"]
        cell = (
            int(rep["archive_cell"][0]),
            int(rep["archive_cell"][1]),
            int(rep["archive_cell"][2]),
        )
        entry = ArchiveEntry3D(
            entry_id=lbl,
            parent_id=p_lbl,
            generation=c["generation"],
            ancestry_depth=depth,
            fitness=float(rep["heldout_mean_score"]),
            structural_complexity=float(desc["structural_complexity"]),
            search_strategy_diversity=float(desc["search_strategy_diversity"]),
            error_recovery=float(desc["error_recovery"]),
            cell=cell,
            mutation_diff=c["mutation_diff"],
            resource_cost=float(c["tokens_used"] + c["calls_used"]),
            honest_negative=honest_neg,
            metadata={"blind_id": rep["blind_id"], "tamper_count": rep["tamper_count"]},
        )
        archive.insert(entry)
        archive_entries.append(entry.to_dict())

    # Pairwise contrasts against baseline_label (+ gen_2 vs arm_d_bon and gen_2 vs gen_1 if present)
    contrast_pairs: list[tuple[str, str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    if baseline_label in candidate_reports:
        for lbl in candidate_reports:
            if lbl != baseline_label:
                pair = (lbl, baseline_label)
                seen_pairs.add(pair)
                contrast_pairs.append((f"{lbl}_vs_{baseline_label}", lbl, baseline_label))
    if "gen_2" in candidate_reports and "arm_d_bon" in candidate_reports:
        pair = ("gen_2", "arm_d_bon")
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            contrast_pairs.append(("gen_2_vs_arm_d_bon", "gen_2", "arm_d_bon"))
    if "gen_2" in candidate_reports and "gen_1" in candidate_reports:
        pair = ("gen_2", "gen_1")
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            contrast_pairs.append(("gen_2_vs_gen_1", "gen_2", "gen_1"))

    prelim_contrasts: list[tuple[str, str, str, BootstrapCI, float, float]] = []
    p_vals: list[float] = []
    for idx, (cname, lx, ly) in enumerate(contrast_pairs):
        bx = raw_by_blind[label_to_blind[lx]]
        by = raw_by_blind[label_to_blind[ly]]
        sx = [float(bx[t]["score"]) if bx[t]["score"] is not None else 0.0 for t in held_task_ids]
        sy = [float(by[t]["score"]) if by[t]["score"] is not None else 0.0 for t in held_task_ids]
        px = [bool(bx[t]["passed"]) for t in held_task_ids]
        py = [bool(by[t]["passed"]) for t in held_task_ids]
        boot = paired_bootstrap_ci(
            sx,
            sy,
            n_resamples=n_resamples,
            alpha=0.05,
            seed=int(bootstrap_seed) + 100 + idx,
        )
        wp = wilcoxon_signed_rank_test(sx, sy)
        mp = mcnemar_exact_test(px, py)
        prelim_contrasts.append((cname, lx, ly, boot, wp, mp))
        p_vals.append(wp)

    adj_ps, rej_flags = benjamini_hochberg_fdr(p_vals, q=fdr_q) if p_vals else ([], [])
    contrasts: dict[str, dict[str, Any]] = {}
    for (cname, lx, ly, boot, wp, mp), adj_p, rej in zip(prelim_contrasts, adj_ps, rej_flags):
        contrasts[cname] = {
            "contrast_name": cname,
            "candidate_a": lx,
            "candidate_b": ly,
            "metric": "heldout_score",
            "bootstrap": boot.to_dict(),
            "wilcoxon_p": wp,
            "mcnemar_p": mp,
            "adjusted_p_bh": adj_p,
            "fdr_rejected": rej,
            "passes_ci": boot.ci_low > 0.0,
        }

    report: dict[str, Any] = {
        "schema_version": K3_SCHEMA_VERSION,
        "manifest_sha256": manifest_sha,
        "baseline_label": baseline_label,
        "blind_mapping_verified": True,
        "blind_ids": [label_to_blind[c["label"]] for c in cleaned],
        "budget_matched": budget_matched,
        "budget_summary": budget_summary,
        "n_dev": int(manifest["n_dev"]),
        "n_heldout": int(manifest["n_heldout"]),
        "n_resamples": int(n_resamples),
        "fdr_q": float(fdr_q),
        "candidates": candidate_reports,
        "contrasts": contrasts,
        "archive_3d": archive.summary(),
        "archive_entries": archive_entries,
    }
    report["receipt_sha256"] = compute_digest(report)
    return report

