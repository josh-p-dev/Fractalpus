"""Brier score, ECE, Prelec BTS scoring, and peer-audit calibration benchmark."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from typing import Any

from .budget import _derive_rng


def compute_brier_score(predicted_prob: float, outcome: bool | float) -> float:
    """Compute squared Brier error ``(p - y)^2`` rounded to 6 decimals."""
    if isinstance(predicted_prob, bool) or not isinstance(predicted_prob, (int, float)):
        raise ValueError("predicted_prob must be numeric")  # noqa: TRY004
    p = float(predicted_prob)
    if not math.isfinite(p) or p < 0.0 or p > 1.0:
        raise ValueError("predicted_prob must be finite and in [0.0, 1.0]")
    if isinstance(outcome, bool):
        y = 1.0 if outcome else 0.0
    elif isinstance(outcome, (int, float)):
        y = float(outcome)
    else:
        raise ValueError("outcome must be boolean or numeric in [0.0, 1.0]")  # noqa: TRY004
    if not math.isfinite(y) or y < 0.0 or y > 1.0:
        raise ValueError("outcome must be finite and in [0.0, 1.0]")
    return round((p - y) ** 2, 6)


def compute_ece(
    probs: Sequence[float],
    outcomes: Sequence[int],
    n_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error (ECE) in [0.0, 1.0]."""
    if not probs or len(probs) != len(outcomes):
        raise ValueError("probs and outcomes must be non-empty and equal length")
    if isinstance(n_bins, bool) or not isinstance(n_bins, int) or n_bins < 1:
        raise ValueError("n_bins must be an integer >= 1")
    n = len(probs)
    bins: list[list[tuple[float, float]]] = [[] for _ in range(n_bins)]
    for raw_p, raw_y in zip(probs, outcomes):
        if isinstance(raw_p, bool) or not isinstance(raw_p, (int, float)):
            raise ValueError("probs entries must be numeric")  # noqa: TRY004
        p = float(raw_p)
        if not math.isfinite(p) or p < 0.0 or p > 1.0:
            raise ValueError("probs entries must be finite and in [0.0, 1.0]")
        if isinstance(raw_y, bool):
            y = 1.0 if raw_y else 0.0
        elif isinstance(raw_y, (int, float)):
            y = float(raw_y)
        else:
            raise ValueError("outcomes entries must be bool or numeric in [0.0, 1.0]")  # noqa: TRY004
        if not math.isfinite(y) or y < 0.0 or y > 1.0:
            raise ValueError("outcomes entries must be finite and in [0.0, 1.0]")
        bin_idx = min(n_bins - 1, int(p * n_bins))
        bins[bin_idx].append((p, y))
    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_p = sum(p for p, _ in bucket) / len(bucket)
        avg_y = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_p - avg_y)
    return round(float(min(1.0, max(0.0, ece))), 6)


def compute_bts_scores(
    reports: Sequence[int],
    predictions: Sequence[float],
    alpha: float = 1.0,
) -> list[float]:
    """Compute Prelec Bayesian Truth Serum (information + prediction) scores."""
    if len(reports) != len(predictions):
        raise ValueError("reports and predictions must have equal length")
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not math.isfinite(alpha) or alpha < 0.0:
        raise ValueError("alpha must be finite and >= 0.0")
    n = len(reports)
    if n == 0:
        return []
    eps = 1e-4
    clean_reports: list[int] = []
    clean_preds: list[float] = []
    for r, p in zip(reports, predictions):
        if isinstance(r, bool) or r not in (0, 1):
            raise ValueError(f"Each report must be 0 or 1, got {r!r}")
        if isinstance(p, bool) or not isinstance(p, (int, float)):
            raise ValueError(f"Each prediction must be numeric, got {p!r}")  # noqa: TRY004
        pf = float(p)
        if not math.isfinite(pf) or pf < 0.0 or pf > 1.0:
            raise ValueError(f"Each prediction must be finite in [0.0, 1.0], got {p!r}")
        clean_reports.append(int(r))
        clean_preds.append(min(1.0 - eps, max(eps, pf)))
    if n == 1:
        return [0.0]

    x_bar = min(1.0 - eps, max(eps, sum(clean_reports) / n))
    y_bar_1 = math.exp(sum(math.log(p) for p in clean_preds) / n)
    y_bar_0 = math.exp(sum(math.log(1.0 - p) for p in clean_preds) / n)
    y_bar_1 = min(1.0 - eps, max(eps, y_bar_1))
    y_bar_0 = min(1.0 - eps, max(eps, y_bar_0))

    scores: list[float] = []
    for r, p in zip(clean_reports, clean_preds):
        info_score = math.log(x_bar / y_bar_1) if r == 1 else math.log((1.0 - x_bar) / y_bar_0)
        pred_score = float(alpha) * (
            x_bar * math.log(p / x_bar) + (1.0 - x_bar) * math.log((1.0 - p) / (1.0 - x_bar))
        )
        scores.append(round(info_score + pred_score, 6))
    return scores


def _classification_metrics(
    preds: Sequence[int],
    probs: Sequence[float],
    labels: Sequence[int],
) -> dict[str, float]:
    tp = sum(1 for p, y in zip(preds, labels) if p == 1 and y == 1)
    fp = sum(1 for p, y in zip(preds, labels) if p == 1 and y == 0)
    fn = sum(1 for p, y in zip(preds, labels) if p == 0 and y == 1)
    tn = sum(1 for p, y in zip(preds, labels) if p == 0 and y == 0)
    n = len(labels)
    accuracy = (tp + tn) / n
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    brier = sum(compute_brier_score(p, y) for p, y in zip(probs, labels)) / n
    ece = compute_ece(probs, labels, n_bins=10)
    return {
        "accuracy": round(accuracy, 6),
        "precision": round(precision, 6),
        "recall": round(recall, 6),
        "f1": round(f1, 6),
        "brier": round(brier, 6),
        "ece": round(ece, 6),
    }


def _simulate_reviewer(
    archetype: str,
    defect_type: str,
    has_defect: int,
    rng: random.Random,
    shared_blind_spot_miss: bool,
) -> tuple[int, float, float]:
    """Return (binary_report, defect_probability, predicted_peer_report_rate)."""
    if archetype == "calibrated_cross_family":
        if has_defect:
            prob = rng.uniform(0.76, 0.94) if defect_type in ("P0", "P1") else rng.uniform(0.62, 0.84)
        else:
            prob = rng.uniform(0.06, 0.24)
        peer_pred = min(0.95, max(0.05, prob + rng.uniform(-0.08, 0.08)))
    elif archetype == "correlated_same_family":
        if has_defect and defect_type in ("P0", "P1") and shared_blind_spot_miss:
            # Correlated blind spot: misses defect and expects peers to miss it too.
            prob = rng.uniform(0.10, 0.26)
            peer_pred = rng.uniform(0.18, 0.34)
        elif has_defect:
            prob = rng.uniform(0.65, 0.88)
            peer_pred = rng.uniform(0.58, 0.78)
        else:
            prob = rng.uniform(0.10, 0.30)
            peer_pred = rng.uniform(0.18, 0.35)
    elif archetype == "rubber_stamper":
        # Almost always approves (misses real defects) with high overconfidence.
        prob = rng.uniform(0.04, 0.16)
        peer_pred = rng.uniform(0.12, 0.28)
    elif archetype == "nitpicker":
        # Almost always flags issues (high false-positive rate) with overconfidence.
        prob = rng.uniform(0.78, 0.96)
        peer_pred = rng.uniform(0.68, 0.88)
    else:
        raise ValueError(f"Unknown reviewer archetype: {archetype!r}")
    report = 1 if prob >= 0.5 else 0
    return report, round(prob, 6), round(peer_pred, 6)


def _generate_peer_audit_cohort(
    rng: random.Random,
    n_items: int,
    archetypes: tuple[str, ...],
) -> tuple[
    list[int],
    dict[str, int],
    dict[str, list[tuple[int, float, float]]],
    list[list[int]],
    list[list[float]],
]:
    """Generate a stratified peer-audit cohort with 4 primary archetypes + correlated cohort."""
    defect_types: list[str] = []
    n_p0 = max(1, round(0.20 * n_items))
    n_p1 = max(1, round(0.20 * n_items))
    n_p2 = max(1, round(0.15 * n_items))
    n_clean = n_items - (n_p0 + n_p1 + n_p2)
    defect_types.extend(["P0"] * n_p0)
    defect_types.extend(["P1"] * n_p1)
    defect_types.extend(["P2"] * n_p2)
    defect_types.extend(["clean"] * n_clean)
    rng.shuffle(defect_types)
    labels = [0 if dt == "clean" else 1 for dt in defect_types]

    obs_by_arch: dict[str, list[tuple[int, float, float]]] = {a: [] for a in archetypes}
    correlated_cohort_reports: list[list[int]] = []
    correlated_cohort_preds: list[list[float]] = []

    for dt, y in zip(defect_types, labels):
        blind_spot = (dt in ("P0", "P1")) and (rng.random() < 0.78)
        for arch in archetypes:
            obs_by_arch[arch].append(_simulate_reviewer(arch, dt, y, rng, blind_spot))
        c_reports: list[int] = []
        c_preds: list[float] = []
        for _ in range(3):
            r, _, peer_p = _simulate_reviewer("correlated_same_family", dt, y, rng, blind_spot)
            c_reports.append(r)
            c_preds.append(peer_p)
        correlated_cohort_reports.append(c_reports)
        correlated_cohort_preds.append(c_preds)

    dist = {"P0": n_p0, "P1": n_p1, "P2": n_p2, "clean": n_clean}
    return labels, dist, obs_by_arch, correlated_cohort_reports, correlated_cohort_preds


def _aggregate_raw_bts(
    vote_vec: Sequence[int],
    pred_vec: Sequence[float],
    prob_vec: Sequence[float],
) -> tuple[float, int]:
    """Score reviewers with raw Prelec BTS and return shifted-weight consensus."""
    bts_vec = compute_bts_scores(vote_vec, pred_vec)
    pos_w = [max(0.01, sc - min(bts_vec) + 0.05) for sc in bts_vec]
    w_sum = sum(pos_w)
    p = min(1.0, max(0.0, sum(w * pv for w, pv in zip(pos_w, prob_vec)) / w_sum))
    return p, (1 if p >= 0.5 else 0)


def run_peer_audit_benchmark(seed: int = 42, n_items: int = 60) -> dict[str, Any]:
    """Compare aggregation modes on a held-out cohort using frozen calibration weights.

    Reviewer reliability weights are fit on an independent seeded calibration
    cohort, then frozen and evaluated on the disjoint held-out evaluation cohort.
    All four primary aggregation modes consume identical reviewer observations.
    The correlated same-family failure mode is evaluated separately as its own
    named scenario.
    """
    if isinstance(n_items, bool) or not isinstance(n_items, int) or n_items < 12:
        raise ValueError("n_items must be an integer >= 12")
    archetypes = (
        "calibrated_cross_family",
        "correlated_same_family",
        "rubber_stamper",
        "nitpicker",
    )

    # Independent calibration cohort (disjoint RNG stream & items).
    cal_rng = _derive_rng(seed, "peer_audit_calibration")
    cal_labels, _, cal_obs, _, _ = _generate_peer_audit_cohort(cal_rng, n_items, archetypes)

    # Held-out evaluation cohort (disjoint RNG stream & items).
    eval_rng = _derive_rng(seed, "peer_audit_eval")
    labels, dist, obs_by_arch, correlated_cohort_reports, correlated_cohort_preds = (
        _generate_peer_audit_cohort(eval_rng, n_items, archetypes)
    )

    # Fit reviewer profiles & frozen weights strictly on the calibration cohort.
    bts_sum: dict[str, float] = {a: 0.0 for a in archetypes}
    for i in range(n_items):
        r_vec = [cal_obs[a][i][0] for a in archetypes]
        p_vec = [cal_obs[a][i][2] for a in archetypes]
        scores = compute_bts_scores(r_vec, p_vec)
        for arch, sc in zip(archetypes, scores):
            bts_sum[arch] += sc

    reviewer_profiles: dict[str, dict[str, float]] = {}
    brier_raw_weights: dict[str, float] = {}
    bts_brier_raw_weights: dict[str, float] = {}

    for arch in archetypes:
        arch_probs = [t[1] for t in cal_obs[arch]]
        arch_reports = [t[0] for t in cal_obs[arch]]
        mean_brier = sum(compute_brier_score(p, y) for p, y in zip(arch_probs, cal_labels)) / n_items
        ece = compute_ece(arch_probs, cal_labels, n_bins=10)
        mean_bts = bts_sum[arch] / n_items
        acc = sum(1 for r, y in zip(arch_reports, cal_labels) if r == y) / n_items
        reviewer_profiles[arch] = {
            "accuracy": round(acc, 6),
            "brier": round(mean_brier, 6),
            "ece": round(ece, 6),
            "mean_bts": round(mean_bts, 6),
        }
        # Strictly proper Brier reliability weight relative to coin-flip (0.25).
        brier_edge = max(0.0, 0.25 - mean_brier)
        brier_raw_weights[arch] = brier_edge ** 2
        # BTS+Brier calibration weight: Brier reliability gated by positive BTS/calibration.
        bts_gate = 1.0 / (1.0 + math.exp(-mean_bts))
        ece_penalty = max(0.05, 1.0 - ece)
        bts_brier_raw_weights[arch] = (brier_edge ** 2) * bts_gate * (ece_penalty ** 2)

    def _normalize(weights: dict[str, float]) -> dict[str, float]:
        total = sum(weights.values())
        if total <= 0.0:
            uniform = 1.0 / len(weights)
            return {k: round(uniform, 6) for k in weights}
        return {k: round(v / total, 6) for k, v in weights.items()}

    brier_weights = _normalize(brier_raw_weights)
    bts_brier_weights = _normalize(bts_brier_raw_weights)

    # All four modes evaluated on identical held-out reviewer observations.
    # Mode 1: unscored_majority (equal weight average of the 4 archetypes).
    maj_probs: list[float] = []
    maj_preds: list[int] = []
    for i in range(n_items):
        p = sum(obs_by_arch[a][i][1] for a in archetypes) / len(archetypes)
        maj_probs.append(p)
        maj_preds.append(1 if p >= 0.5 else 0)

    # Mode 2: raw_bts_vote (on the identical 4 archetypes).
    raw_bts_probs: list[float] = []
    raw_bts_preds: list[int] = []
    for i in range(n_items):
        vote_vec = [obs_by_arch[a][i][0] for a in archetypes]
        pred_vec = [obs_by_arch[a][i][2] for a in archetypes]
        prob_vec = [obs_by_arch[a][i][1] for a in archetypes]
        p, pred = _aggregate_raw_bts(vote_vec, pred_vec, prob_vec)
        raw_bts_probs.append(p)
        raw_bts_preds.append(pred)

    # Mode 3: brier_calibrated (frozen weights from calibration cohort).
    brier_probs: list[float] = []
    brier_preds: list[int] = []
    for i in range(n_items):
        p = sum(brier_weights[a] * obs_by_arch[a][i][1] for a in archetypes)
        brier_probs.append(min(1.0, max(0.0, p)))
        brier_preds.append(1 if p >= 0.5 else 0)

    # Mode 4: bts_brier_calibrated (frozen weights + abstention gating).
    bts_brier_probs: list[float] = []
    bts_brier_preds: list[int] = []
    for i in range(n_items):
        weighted_p = 0.0
        w_used = 0.0
        for arch in archetypes:
            w = bts_brier_weights[arch]
            if w < 0.08:
                continue
            weighted_p += w * obs_by_arch[arch][i][1]
            w_used += w
        if w_used <= 0.0:
            p = obs_by_arch["calibrated_cross_family"][i][1]
        else:
            p = weighted_p / w_used
        bts_brier_probs.append(min(1.0, max(0.0, p)))
        bts_brier_preds.append(1 if p >= 0.5 else 0)

    modes = {
        "unscored_majority": _classification_metrics(maj_preds, maj_probs, labels),
        "raw_bts_vote": _classification_metrics(raw_bts_preds, raw_bts_probs, labels),
        "brier_calibrated": _classification_metrics(brier_preds, brier_probs, labels),
        "bts_brier_calibrated": _classification_metrics(bts_brier_preds, bts_brier_probs, labels),
    }

    # Separate named scenario: 3 correlated same-family reviewers + 1 calibrated reviewer.
    corr_raw_bts_probs: list[float] = []
    corr_raw_bts_preds: list[int] = []
    for i in range(n_items):
        cal_r, cal_p, cal_pred = obs_by_arch["calibrated_cross_family"][i]
        vote_vec = correlated_cohort_reports[i] + [cal_r]
        pred_vec = correlated_cohort_preds[i] + [cal_pred]
        prob_vec = [0.22 if r == 0 else 0.78 for r in correlated_cohort_reports[i]] + [cal_p]
        p, pred = _aggregate_raw_bts(vote_vec, pred_vec, prob_vec)
        corr_raw_bts_probs.append(p)
        corr_raw_bts_preds.append(pred)
    correlated_raw_bts_scenario = _classification_metrics(
        corr_raw_bts_preds, corr_raw_bts_probs, labels
    )

    cal_w = bts_brier_weights["calibrated_cross_family"]
    rub_w = bts_brier_weights["rubber_stamper"]
    nit_w = bts_brier_weights["nitpicker"]

    correlated_breaks_raw = (
        correlated_raw_bts_scenario["f1"] < modes["bts_brier_calibrated"]["f1"]
        and correlated_raw_bts_scenario["accuracy"] < modes["bts_brier_calibrated"]["accuracy"]
    )
    rubber_suppressed = rub_w < cal_w and rub_w < 0.25
    nitpicker_suppressed = nit_w < cal_w and nit_w < 0.25
    superior_brier = (
        modes["bts_brier_calibrated"]["brier"] < modes["unscored_majority"]["brier"]
        and modes["bts_brier_calibrated"]["brier"] < modes["raw_bts_vote"]["brier"]
    )
    superior_ece = (
        modes["bts_brier_calibrated"]["ece"] < modes["unscored_majority"]["ece"]
        and modes["bts_brier_calibrated"]["ece"] < modes["raw_bts_vote"]["ece"]
    )
    superior_f1 = (
        modes["bts_brier_calibrated"]["f1"] > modes["unscored_majority"]["f1"]
        and modes["bts_brier_calibrated"]["f1"] > modes["raw_bts_vote"]["f1"]
    )

    passed = bool(
        correlated_breaks_raw
        and rubber_suppressed
        and nitpicker_suppressed
        and superior_brier
        and superior_ece
        and superior_f1
    )

    return {
        "seed": seed,
        "n_items": n_items,
        "calibration_cohort_size": n_items,
        "defect_distribution": dist,
        "reviewer_profiles": reviewer_profiles,
        "brier_weights": brier_weights,
        "reviewer_weights": bts_brier_weights,
        "modes": modes,
        "correlated_raw_bts_scenario": correlated_raw_bts_scenario,
        "correlated_same_family_breaks_raw_bts": correlated_breaks_raw,
        "rubber_stamper_suppressed": rubber_suppressed,
        "nitpicker_suppressed": nitpicker_suppressed,
        "passed": passed,
    }
