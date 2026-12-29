"""Active bus-cell bridge for the Honest 24-Cluster FOOM Crucible Harness.

Exposes live report-summary loading (with SHA-256 tamper verification) and
paired verdict evaluation backed by ``fractalpus.crucible_24``. Consumed by
``fractalpus.commute_copilot`` so commute briefings honestly report the latest
Crucible-24 verdict whenever ``.ops/crucible_24/latest_report.json`` exists.

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.crucible_24 import (
    CRUCIBLE_24_SCHEMA_VERSION,
    DEFAULT_ALPHA,
    DEFAULT_Z_95,
    VERDICT_INSUFFICIENT_EVIDENCE,
    compute_sequential_e_values,
    evaluate_crucible_verdict,
    wilson_interval,
)

LATEST_REPORT_REL = Path(".ops") / "crucible_24" / "latest_report.json"

__all__ = [
    "CRUCIBLE_24_SCHEMA_VERSION",
    "LATEST_REPORT_REL",
    "evaluate_crucible24_outcomes",
    "format_crucible24_spoken_summary",
    "load_latest_crucible24_summary",
]


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_latest_crucible24_summary(
    repo_root: str | Path = ".",
    *,
    report_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Load and SHA-256 verify the latest Crucible-24 report summary, if present.

    Honesty contract:
      - Returns ``None`` when no report file exists.
      - Never marks a synthetic dry-run as ``live_verified=True``.
      - Never reports ``VERIFIED_WIN`` for a non-live report or tampered digest.
    """
    target = (
        Path(report_path).resolve()
        if report_path is not None
        else Path(repo_root).resolve() / LATEST_REPORT_REL
    )
    if not target.is_file():
        return None

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "schema_version": "",
            "execution_mode": "unknown",
            "receipt_kind": "corrupt_report",
            "is_dry_run": True,
            "live_verified": False,
            "verdict": VERDICT_INSUFFICIENT_EVIDENCE,
            "verdict_reason": f"Failed to parse Crucible-24 report ({type(exc).__name__}).",
            "simulated_signal": None,
            "integrity_verified": False,
            "clusters_evaluated": 0,
            "budget_parity_ok": False,
            "prune_overhead": False,
            "report_path": str(target),
        }

    if not isinstance(raw, Mapping):
        return None

    recorded_sha = str(raw.get("report_sha256") or "")
    body = {k: v for k, v in raw.items() if k != "report_sha256"}
    integrity_verified = bool(recorded_sha) and (_canonical_sha256(body) == recorded_sha)

    execution_mode = str(raw.get("execution_mode") or "dry_run")
    is_dry_run = bool(raw.get("is_dry_run", execution_mode != "live")) or execution_mode != "live"
    live_verified = (not is_dry_run) and bool(raw.get("live_verified", False)) and integrity_verified
    reported_verdict = str(raw.get("verdict") or VERDICT_INSUFFICIENT_EVIDENCE)

    if is_dry_run or not integrity_verified:
        effective_verdict = VERDICT_INSUFFICIENT_EVIDENCE
    else:
        effective_verdict = reported_verdict

    w_treat = raw.get("wilson_treatment")
    w_base = raw.get("wilson_baseline")
    treat_rate = float(w_treat["rate"]) if isinstance(w_treat, Mapping) and "rate" in w_treat else None
    base_rate = float(w_base["rate"]) if isinstance(w_base, Mapping) and "rate" in w_base else None

    return {
        "schema_version": str(raw.get("schema_version") or ""),
        "execution_mode": execution_mode,
        "receipt_kind": str(raw.get("receipt_kind") or ""),
        "is_dry_run": is_dry_run,
        "live_verified": live_verified,
        "verdict": effective_verdict,
        "verdict_reason": str(raw.get("verdict_reason") or ""),
        "simulated_signal": raw.get("simulated_signal"),
        "integrity_verified": integrity_verified,
        "clusters_evaluated": int(raw.get("clusters_evaluated") or 0),
        "e_value_win": float(raw.get("e_value_win") or 0.0),
        "e_value_loss": float(raw.get("e_value_loss") or 0.0),
        "e_value_threshold": float(raw.get("e_value_threshold") or 0.0),
        "wilson_treatment_rate": treat_rate,
        "wilson_baseline_rate": base_rate,
        "budget_parity_ok": bool(raw.get("budget_parity_ok", False)),
        "prune_overhead": bool(raw.get("prune_overhead", False)),
        "report_path": str(target),
    }


def evaluate_crucible24_outcomes(
    treatment_outcomes: Sequence[bool],
    baseline_outcomes: Sequence[bool],
    *,
    execution_mode: str = "live",
    budget_parity_ok: bool = True,
    alpha: float = DEFAULT_ALPHA,
    p_alt: float = 0.75,
    z: float = DEFAULT_Z_95,
) -> dict[str, Any]:
    """Compute Wilson CIs, sequential e-values, and verdict for paired outcomes."""
    if len(treatment_outcomes) != len(baseline_outcomes):
        raise ValueError("treatment_outcomes and baseline_outcomes must have equal length")
    total = len(treatment_outcomes)
    w_treat = wilson_interval(sum(bool(x) for x in treatment_outcomes), total, z=z)
    w_base = wilson_interval(sum(bool(x) for x in baseline_outcomes), total, z=z)
    e_values = compute_sequential_e_values(
        treatment_outcomes,
        baseline_outcomes,
        alpha=alpha,
        p_alt=p_alt,
    )
    verdict = evaluate_crucible_verdict(
        execution_mode=execution_mode,
        budget_parity_ok=budget_parity_ok,
        wilson_treatment=w_treat,
        wilson_baseline=w_base,
        e_values=e_values,
    )
    return {
        "schema_version": CRUCIBLE_24_SCHEMA_VERSION,
        "wilson_treatment": w_treat.to_dict(),
        "wilson_baseline": w_base.to_dict(),
        "e_values": e_values.to_dict(),
        "verdict": verdict.to_dict(),
    }


def format_crucible24_spoken_summary(summary: Mapping[str, Any]) -> str:
    """Format an honest spoken sentence describing a Crucible-24 summary."""
    verdict = str(summary.get("verdict") or VERDICT_INSUFFICIENT_EVIDENCE)
    clusters = int(summary.get("clusters_evaluated") or 0)
    is_dry_run = bool(summary.get("is_dry_run", True))
    integrity_ok = bool(summary.get("integrity_verified", False))

    if not integrity_ok:
        return (
            "Crucible 24 benchmark report failed integrity verification and cannot "
            "be used to claim a verified win."
        )
    if is_dry_run:
        sim = summary.get("simulated_signal") or verdict
        return (
            f"Crucible 24 latest run is a synthetic dry run across {clusters} clusters. "
            f"Verdict stays {verdict}; simulated signal was {sim}."
        )
    return (
        f"Crucible 24 live benchmark across {clusters} clusters reports verdict {verdict}."
    )
