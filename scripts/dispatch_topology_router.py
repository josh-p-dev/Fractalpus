#!/usr/bin/env python3
"""Dispatch-Time Topology Router & Calibration Ledger (Addendum V / #368 / #1227).

Pure-stdlib CLI tool for:
  1. `predict`: Recommend `flat_dag_successor`, `fractalpus_4tier`, or `heterarchy`
     using ONLY dispatch-time features, with transparent `prediction_overhead_ms`,
     `sample_size_honesty`, and strict zero-leakage validation.
  2. `record`: Append a blind-eval race outcome record to an explicit JSONL ledger,
     refusing post-hoc outcome fields inside dispatch-time `features`.
  3. `evaluate`: Compute hit rate, average regret (seconds vs oracle winner), and
     per-topology win counts across recorded races in an explicit JSONL ledger.

No historical race outcomes are hardcoded or seeded inside this module.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

TOPOLOGIES: tuple[str, ...] = (
    "flat_dag_successor",
    "fractalpus_4tier",
    "heterarchy",
)

ALLOWED_FEATURE_FIELDS: frozenset[str] = frozenset(
    {
        "files",
        "shared_contracts",
        "prior_art_hit",
        "estimated_steps",
        "risk",
    }
)

FORBIDDEN_LEAKAGE_FIELDS: frozenset[str] = frozenset(
    {
        "elapsed_seconds",
        "winner",
        "rank",
        "outcomes",
        "pass_rate",
        "regret_seconds",
        "actual_topology",
        "duration_seconds",
        "latency_seconds",
        "oracle_winner",
        "oracle_elapsed_seconds",
        "score",
        "scores",
        "metrics",
        "results",
        "race_outcomes",
    }
)

VALID_RISKS: frozenset[str] = frozenset({"low", "medium", "high"})
MIN_CALIBRATED_SAMPLES = 10


class LeakageError(ValueError):
    """Raised when post-hoc outcome fields leak into dispatch-time features."""


def _validate_features(features: dict[str, Any], *, context: str) -> dict[str, Any]:
    """Strictly validate dispatch-time features and reject post-hoc leakage."""
    if not isinstance(features, dict):
        raise LeakageError(f"{context}: features must be a JSON object")

    leaked = sorted(k for k in features if k in FORBIDDEN_LEAKAGE_FIELDS)
    if leaked:
        raise LeakageError(
            f"{context}: zero-leakage violation; forbidden post-hoc fields in features: {leaked}"
        )

    unknown = sorted(k for k in features if k not in ALLOWED_FEATURE_FIELDS)
    if unknown:
        raise LeakageError(
            f"{context}: unexpected feature fields: {unknown}; allowed: {sorted(ALLOWED_FEATURE_FIELDS)}"
        )

    files = int(features.get("files", 1))
    shared_contracts = int(features.get("shared_contracts", 0))
    prior_art_hit = bool(features.get("prior_art_hit", False))
    estimated_steps = int(features.get("estimated_steps", 10))
    risk = str(features.get("risk", "low")).lower()

    if files < 0:
        raise ValueError(f"{context}: files must be >= 0, got {files}")
    if shared_contracts < 0:
        raise ValueError(f"{context}: shared_contracts must be >= 0, got {shared_contracts}")
    if estimated_steps < 0:
        raise ValueError(f"{context}: estimated_steps must be >= 0, got {estimated_steps}")
    if risk not in VALID_RISKS:
        raise ValueError(f"{context}: risk must be one of {sorted(VALID_RISKS)}, got {risk!r}")

    return {
        "files": files,
        "shared_contracts": shared_contracts,
        "prior_art_hit": prior_art_hit,
        "estimated_steps": estimated_steps,
        "risk": risk,
    }


def _sample_size_honesty(sample_count: int) -> str:
    if sample_count < MIN_CALIBRATED_SAMPLES:
        return "low_confidence_few_samples"
    return "calibrated_sufficient_samples"


def load_ledger(ledger_path: Path | None) -> list[dict[str, Any]]:
    """Load recorded race outcomes from an explicit JSONL ledger path."""
    if ledger_path is None or not ledger_path.exists():
        return []
    records: list[dict[str, Any]] = []
    with ledger_path.open("r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in ledger {ledger_path}:{lineno}: {exc}") from exc
            if not isinstance(rec, dict):
                raise ValueError(f"Ledger record at {ledger_path}:{lineno} must be a JSON object")
            records.append(rec)
    return records


def _extract_outcome_map(outcomes: Any) -> dict[str, dict[str, Any]]:
    """Normalize outcomes list or dict into {topology: {elapsed_seconds, passed, rank}}."""
    out: dict[str, dict[str, Any]] = {}
    if isinstance(outcomes, dict):
        for topo, val in outcomes.items():
            if topo not in TOPOLOGIES:
                raise ValueError(f"Unknown topology in outcomes: {topo!r}")
            if isinstance(val, (int, float)):
                out[topo] = {"elapsed_seconds": float(val), "passed": True}
            elif isinstance(val, dict):
                if "elapsed_seconds" not in val:
                    raise ValueError(f"Outcome for {topo!r} missing 'elapsed_seconds'")
                out[topo] = {
                    "elapsed_seconds": float(val["elapsed_seconds"]),
                    "passed": bool(val.get("passed", True)),
                }
            else:
                raise ValueError(f"Invalid outcome value for {topo!r}: {val!r}")
    elif isinstance(outcomes, list):
        for item in outcomes:
            if not isinstance(item, dict) or "topology" not in item or "elapsed_seconds" not in item:
                raise ValueError(f"Invalid outcome entry: {item!r}")
            topo = str(item["topology"])
            if topo not in TOPOLOGIES:
                raise ValueError(f"Unknown topology in outcomes: {topo!r}")
            out[topo] = {
                "elapsed_seconds": float(item["elapsed_seconds"]),
                "passed": bool(item.get("passed", True)),
            }
    else:
        raise ValueError("outcomes must be a dict or list of outcome objects")

    if not out:
        raise ValueError("outcomes must not be empty")
    return out


def _oracle_winner(outcome_map: dict[str, dict[str, Any]]) -> tuple[str, float]:
    """Return (winner_topology, elapsed_seconds) preferring passing entries."""
    passing = [(t, v["elapsed_seconds"]) for t, v in outcome_map.items() if v.get("passed", True)]
    pool = passing if passing else [(t, v["elapsed_seconds"]) for t, v in outcome_map.items()]
    return min(pool, key=lambda pair: (pair[1], pair[0]))


def _compute_win_rates(records: list[dict[str, Any]]) -> dict[str, float]:
    wins = {t: 0 for t in TOPOLOGIES}
    total = 0
    for rec in records:
        outcomes = rec.get("outcomes")
        if not outcomes:
            continue
        omap = _extract_outcome_map(outcomes)
        winner, _ = _oracle_winner(omap)
        wins[winner] += 1
        total += 1
    if total == 0:
        return {t: 0.0 for t in TOPOLOGIES}
    return {t: wins[t] / total for t in TOPOLOGIES}


def predict_topology(
    features: dict[str, Any],
    *,
    ledger_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Predict the best topology using ONLY dispatch-time features."""
    t0 = time.perf_counter()
    clean = _validate_features(features, context="predict")
    records = ledger_records if ledger_records is not None else []
    sample_count = len(records)
    honesty = _sample_size_honesty(sample_count)

    files = clean["files"]
    shared = clean["shared_contracts"]
    prior_art = clean["prior_art_hit"]
    steps = clean["estimated_steps"]
    risk = clean["risk"]

    # Deterministic, transparent rule hierarchy.
    if files <= 2 and shared == 0 and risk == "low":
        chosen = "flat_dag_successor"
        base_confidence = 0.78
        rule_id = "rule_low_coupling_flat"
        rationale = (
            f"{rule_id}: files={files} (<=2), shared_contracts={shared} (==0), risk={risk} "
            "favors minimal coordination overhead via flat_dag_successor."
        )
    elif shared >= 3 or (files >= 6 and shared >= 2):
        if risk == "high" or steps >= 40:
            chosen = "fractalpus_4tier"
            base_confidence = 0.74
            rule_id = "rule_high_coupling_high_risk_4tier"
            rationale = (
                f"{rule_id}: files={files}, shared_contracts={shared}, risk={risk}, "
                f"estimated_steps={steps} favors structured tier verification via fractalpus_4tier."
            )
        else:
            chosen = "heterarchy"
            base_confidence = 0.72
            rule_id = "rule_high_coupling_peer_heterarchy"
            rationale = (
                f"{rule_id}: files={files}, shared_contracts={shared}, risk={risk} "
                "favors peer coordination across coupled contracts via heterarchy."
            )
    elif shared >= 2 and risk != "high":
        chosen = "heterarchy"
        base_confidence = 0.65
        rule_id = "rule_multi_contract_heterarchy"
        rationale = (
            f"{rule_id}: shared_contracts={shared} (>=2) with risk={risk} "
            "favors heterarchy for cross-contract alignment."
        )
    elif risk == "high" or (files >= 4 and not prior_art) or steps >= 25:
        chosen = "fractalpus_4tier"
        base_confidence = 0.68
        rule_id = "rule_moderate_risk_or_scope_4tier"
        rationale = (
            f"{rule_id}: files={files}, prior_art_hit={prior_art}, risk={risk}, "
            f"estimated_steps={steps} favors fractalpus_4tier."
        )
    elif shared >= 1 and files >= 2 and risk == "medium":
        chosen = "fractalpus_4tier"
        base_confidence = 0.64
        rule_id = "rule_coupled_medium_risk_4tier"
        rationale = (
            f"{rule_id}: files={files} (>=2), shared_contracts={shared} (>=1), risk={risk} "
            "favors structured tier verification via fractalpus_4tier over flat_dag_successor."
        )
    else:
        chosen = "flat_dag_successor"
        base_confidence = 0.66 if prior_art else 0.60
        rule_id = "rule_default_low_overhead_flat"
        rationale = (
            f"{rule_id}: files={files}, shared_contracts={shared}, prior_art_hit={prior_art}, "
            f"estimated_steps={steps} favors flat_dag_successor."
        )

    # Calibrate confidence only when ledger has sufficient real outcomes.
    confidence = base_confidence
    if sample_count >= MIN_CALIBRATED_SAMPLES:
        win_rates = _compute_win_rates(records)
        emp = win_rates.get(chosen, 0.0)
        confidence = round(min(0.99, max(0.30, 0.6 * base_confidence + 0.4 * emp)), 4)
        rationale += (
            f" Calibrated against {sample_count} ledger races "
            f"(empirical win rate for {chosen}: {emp:.2%})."
        )
    else:
        confidence = round(min(0.65, base_confidence), 4)
        rationale += f" Ledger has {sample_count} (<{MIN_CALIBRATED_SAMPLES}) real races: {honesty}."

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "topology": chosen,
        "confidence": confidence,
        "rule_id": rule_id,
        "rationale": rationale,
        "prediction_overhead_ms": round(elapsed_ms, 4),
        "sample_size_honesty": honesty,
        "ledger_sample_count": sample_count,
        "features": clean,
    }


def record_outcome(
    ledger_path: Path,
    *,
    task_id: str,
    features: dict[str, Any],
    outcomes: Any,
    notes: str = "",
) -> dict[str, Any]:
    """Validate and append a blind-eval race outcome record to the JSONL ledger."""
    clean_features = _validate_features(features, context="record.features")
    outcome_map = _extract_outcome_map(outcomes)
    winner, winner_elapsed = _oracle_winner(outcome_map)

    ranked = sorted(
        outcome_map.items(),
        key=lambda kv: (0 if kv[1].get("passed", True) else 1, kv[1]["elapsed_seconds"], kv[0]),
    )
    outcomes_with_rank: dict[str, dict[str, Any]] = {}
    for rank_idx, (topo, info) in enumerate(ranked, start=1):
        outcomes_with_rank[topo] = {
            "elapsed_seconds": round(info["elapsed_seconds"], 4),
            "passed": bool(info.get("passed", True)),
            "rank": rank_idx,
        }

    entry: dict[str, Any] = {
        "task_id": task_id,
        "features": clean_features,
        "outcomes": outcomes_with_rank,
        "winner": winner,
        "oracle_elapsed_seconds": round(winner_elapsed, 4),
    }
    if notes:
        entry["notes"] = notes

    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def evaluate_ledger(ledger_path: Path) -> dict[str, Any]:
    """Evaluate router predictions against all recorded races in the JSONL ledger."""
    records = load_ledger(ledger_path)
    total = len(records)
    per_topology_wins = {t: 0 for t in TOPOLOGIES}
    hits = 0
    total_regret = 0.0
    evaluated: list[dict[str, Any]] = []

    for rec in records:
        task_id = str(rec.get("task_id", "unknown"))
        features = rec.get("features", {})
        outcome_map = _extract_outcome_map(rec["outcomes"])
        oracle_topo, oracle_elapsed = _oracle_winner(outcome_map)
        per_topology_wins[oracle_topo] += 1

        # Strictly use ONLY dispatch-time features (zero leakage).
        pred = predict_topology(features, ledger_records=[])
        pred_topo = pred["topology"]
        hit = pred_topo == oracle_topo
        if hit:
            hits += 1

        if pred_topo in outcome_map:
            pred_elapsed = outcome_map[pred_topo]["elapsed_seconds"]
            regret = max(0.0, pred_elapsed - oracle_elapsed)
        else:
            pred_elapsed = None
            regret = 0.0
        total_regret += regret

        evaluated.append(
            {
                "task_id": task_id,
                "predicted": pred_topo,
                "oracle_winner": oracle_topo,
                "hit": hit,
                "oracle_elapsed_seconds": round(oracle_elapsed, 4),
                "predicted_elapsed_seconds": (
                    round(pred_elapsed, 4) if pred_elapsed is not None else None
                ),
                "regret_seconds": round(regret, 4),
            }
        )

    return {
        "total_races": total,
        "hit_rate": round(hits / total, 4) if total > 0 else 0.0,
        "avg_regret_seconds": round(total_regret / total, 4) if total > 0 else 0.0,
        "per_topology_wins": per_topology_wins,
        "sample_size_honesty": _sample_size_honesty(total),
        "records_evaluated": evaluated,
    }


def _load_json_arg(raw: str) -> Any:
    if raw == "-":
        return json.loads(sys.stdin.read())
    if raw.startswith("@"):
        return json.loads(Path(raw[1:]).read_text(encoding="utf-8"))
    return json.loads(raw)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dispatch_topology_router",
        description="Dispatch-Time Topology Router & Calibration Ledger (pure stdlib).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pred = sub.add_parser("predict", help="Predict topology from dispatch-time features only.")
    p_pred.add_argument("--files", type=int, default=1, help="Number of files in scope.")
    p_pred.add_argument(
        "--shared-contracts", type=int, default=0, help="Number of shared contracts/interfaces."
    )
    p_pred.add_argument(
        "--prior-art-hit", action="store_true", help="Whether prior art was found."
    )
    p_pred.add_argument(
        "--estimated-steps", type=int, default=10, help="Estimated implementation steps."
    )
    p_pred.add_argument(
        "--risk", choices=sorted(VALID_RISKS), default="low", help="Risk level."
    )
    p_pred.add_argument(
        "--features-json",
        type=str,
        default=None,
        help="Optional JSON object (or @path / -) of dispatch-time features.",
    )
    p_pred.add_argument(
        "--ledger", type=Path, default=None, help="Optional JSONL ledger of real race outcomes."
    )
    p_pred.add_argument("--json", action="store_true", help="Pretty-print JSON output.")

    p_rec = sub.add_parser("record", help="Append a race outcome record to a JSONL ledger.")
    p_rec.add_argument("--ledger", type=Path, required=True, help="Path to JSONL ledger.")
    p_rec.add_argument("--task-id", type=str, required=True, help="Race task/issue identifier.")
    p_rec.add_argument(
        "--features-json",
        type=str,
        required=True,
        help="JSON object (or @path / -) of dispatch-time features.",
    )
    p_rec.add_argument(
        "--outcomes-json",
        type=str,
        required=True,
        help="JSON dict or list (or @path / -) of topology elapsed_seconds outcomes.",
    )
    p_rec.add_argument("--notes", type=str, default="", help="Optional notes.")
    p_rec.add_argument("--json", action="store_true", help="Pretty-print JSON output.")

    p_eval = sub.add_parser("evaluate", help="Evaluate router against a JSONL ledger.")
    p_eval.add_argument("--ledger", type=Path, required=True, help="Path to JSONL ledger.")
    p_eval.add_argument("--json", action="store_true", help="Pretty-print JSON output.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "predict":
            if args.features_json is not None:
                raw_features = _load_json_arg(args.features_json)
            else:
                raw_features = {
                    "files": args.files,
                    "shared_contracts": args.shared_contracts,
                    "prior_art_hit": args.prior_art_hit,
                    "estimated_steps": args.estimated_steps,
                    "risk": args.risk,
                }
            records = load_ledger(args.ledger)
            result = predict_topology(raw_features, ledger_records=records)
            _emit(result, as_json=args.json)
            return 0

        if args.command == "record":
            features = _load_json_arg(args.features_json)
            outcomes = _load_json_arg(args.outcomes_json)
            entry = record_outcome(
                args.ledger,
                task_id=args.task_id,
                features=features,
                outcomes=outcomes,
                notes=args.notes,
            )
            _emit(entry, as_json=args.json)
            return 0

        if args.command == "evaluate":
            report = evaluate_ledger(args.ledger)
            _emit(report, as_json=args.json)
            return 0

    except (LeakageError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
