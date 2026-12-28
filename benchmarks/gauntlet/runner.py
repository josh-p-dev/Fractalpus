"""3-Arena External Gauntlet orchestrator, paired cohort aggregator, and CLI."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys
import time
from typing import Any

from .arenas import (
    run_polyglot_arena,
    run_repo_transfer_arena,
    run_visual_actuation_arena,
)
from .contracts import (
    ARENA_IDS,
    ARENA_POLYGLOT_CODING,
    ARENA_REPO_TRANSFER,
    ARENA_VISUAL_ACTUATION,
    COHORT_BASELINE,
    COHORT_TREATMENT,
    GAUNTLET_RECEIPT_SCHEMA,
    GENESIS_SHA256,
    ArenaTaskResult,
    GauntletReceiptV1,
    compute_chain_sha256,
    read_receipt_jsonl,
    verify_receipt_chain,
    write_receipt_jsonl,
)


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 6) if values else 0.0


def _summarize_cohort(items: Sequence[ArenaTaskResult]) -> dict[str, float]:
    return {
        "n": float(len(items)),
        "quality": _mean([r.metrics.quality for r in items]),
        "latency_s": _mean([r.metrics.latency_s for r in items]),
        "cost_usd": round(sum(r.metrics.cost_usd for r in items), 8),
        "success_rate": _mean([r.metrics.success_rate for r in items]),
        "pass_at_1": _mean([r.metrics.pass_at_1 for r in items]),
        "intervention_credit": _mean([r.metrics.intervention_credit for r in items]),
    }


def compute_paired_summary(results: Sequence[ArenaTaskResult]) -> dict[str, Any]:
    """Compute per-arena and overall paired ``(quality, latency_s, cost_usd, success_rate)`` stats."""
    by_arena: dict[str, dict[str, Any]] = {}
    arena_order = sorted({r.arena_id for r in results})

    for arena_id in arena_order:
        arena_items = [r for r in results if r.arena_id == arena_id]
        base_items = [r for r in arena_items if r.cohort == COHORT_BASELINE]
        treat_items = [r for r in arena_items if r.cohort == COHORT_TREATMENT]
        base_s = _summarize_cohort(base_items)
        treat_s = _summarize_cohort(treat_items)
        by_arena[arena_id] = {
            COHORT_BASELINE: base_s,
            COHORT_TREATMENT: treat_s,
            "delta": {
                "quality": round(treat_s["quality"] - base_s["quality"], 6),
                "latency_s": round(treat_s["latency_s"] - base_s["latency_s"], 6),
                "cost_usd": round(treat_s["cost_usd"] - base_s["cost_usd"], 8),
                "success_rate": round(treat_s["success_rate"] - base_s["success_rate"], 6),
                "pass_at_1": round(treat_s["pass_at_1"] - base_s["pass_at_1"], 6),
                "intervention_credit": round(
                    treat_s["intervention_credit"] - base_s["intervention_credit"], 6
                ),
            },
        }

    all_base = [r for r in results if r.cohort == COHORT_BASELINE]
    all_treat = [r for r in results if r.cohort == COHORT_TREATMENT]
    overall_base = _summarize_cohort(all_base)
    overall_treat = _summarize_cohort(all_treat)

    return {
        "arenas": by_arena,
        "overall": {
            COHORT_BASELINE: overall_base,
            COHORT_TREATMENT: overall_treat,
            "delta": {
                "quality": round(overall_treat["quality"] - overall_base["quality"], 6),
                "latency_s": round(overall_treat["latency_s"] - overall_base["latency_s"], 6),
                "cost_usd": round(overall_treat["cost_usd"] - overall_base["cost_usd"], 8),
                "success_rate": round(
                    overall_treat["success_rate"] - overall_base["success_rate"], 6
                ),
                "pass_at_1": round(overall_treat["pass_at_1"] - overall_base["pass_at_1"], 6),
                "intervention_credit": round(
                    overall_treat["intervention_credit"] - overall_base["intervention_credit"], 6
                ),
            },
        },
    }


def run_gauntlet(
    *,
    arenas: Sequence[str] = ARENA_IDS,
    seed: int = 42,
    mode: str = "local",
    output_jsonl: str | Path | None = None,
    append_jsonl: bool = False,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Execute selected arenas with blind grading and emit ``GauntletReceiptV1`` JSONL."""
    if mode not in {"local", "offline", "live"}:
        raise ValueError(f"Unsupported mode {mode!r}; expected 'local', 'offline', or 'live'")
    effective_mode = "local" if mode == "offline" else mode
    selected = tuple(arenas)
    if not selected:
        raise ValueError("arenas must be non-empty")
    unknown = [a for a in selected if a not in ARENA_IDS]
    if unknown:
        raise ValueError(f"Unknown arena(s): {unknown!r}; valid={ARENA_IDS!r}")

    rid = run_id or f"gauntlet-s{seed}-{effective_mode}"
    t0 = time.perf_counter()
    results: list[ArenaTaskResult] = []

    for arena_id in selected:
        if arena_id == ARENA_POLYGLOT_CODING:
            results.extend(run_polyglot_arena(seed=seed, mode=effective_mode))
        elif arena_id == ARENA_VISUAL_ACTUATION:
            results.extend(run_visual_actuation_arena(seed=seed, mode=effective_mode))
        elif arena_id == ARENA_REPO_TRANSFER:
            results.extend(run_repo_transfer_arena(seed=seed, mode=effective_mode))

    prev_hash = GENESIS_SHA256
    receipts: list[GauntletReceiptV1] = []
    for idx, res in enumerate(results):
        receipt = GauntletReceiptV1.build(
            run_id=rid,
            index=idx,
            result=res,
            prev_sha256=prev_hash,
        )
        receipts.append(receipt)
        prev_hash = receipt.receipt_sha256

    chain_ok, chain_err = verify_receipt_chain(receipts)
    if not chain_ok:
        raise RuntimeError(f"Receipt chain integrity check failed: {chain_err}")

    if output_jsonl is not None:
        write_receipt_jsonl(output_jsonl, receipts, append=append_jsonl)

    wall_time_s = round(time.perf_counter() - t0, 6)
    summary = compute_paired_summary(results)
    any_live_verified = any(r.live_verified for r in results)

    return {
        "schema_version": GAUNTLET_RECEIPT_SCHEMA,
        "run_id": rid,
        "seed": seed,
        "mode": mode,
        "live_verified": any_live_verified,
        "wall_time_s": wall_time_s,
        "receipt_count": len(receipts),
        "chain_sha256": compute_chain_sha256([r.receipt_sha256 for r in receipts]),
        "chain_verified": chain_ok,
        "summary": summary,
        "output_jsonl": str(output_jsonl) if output_jsonl is not None else None,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="gauntlet",
        description="3-Arena External Gauntlet Harness (Polyglot, Visual Actuation, Repo Transfer)",
    )
    parser.add_argument(
        "--arenas",
        default=",".join(ARENA_IDS),
        help=f"Comma-separated arena list (default: {','.join(ARENA_IDS)}).",
    )
    parser.add_argument("--seed", type=int, default=42, help="Deterministic seed.")
    parser.add_argument(
        "--mode",
        choices=("local", "offline", "live"),
        default="local",
        help="Execution mode: deterministic local/offline fixtures or live LLM/CUL.",
    )
    parser.add_argument(
        "--output-jsonl",
        type=Path,
        default=None,
        help="Optional path to emit GauntletReceiptV1 JSONL receipts.",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to emit summary JSON report.",
    )
    parser.add_argument(
        "--verify-jsonl",
        type=Path,
        default=None,
        help="Verify an existing GauntletReceiptV1 JSONL file and exit 0/1.",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.verify_jsonl is not None:
        rows = read_receipt_jsonl(args.verify_jsonl)
        ok, err = verify_receipt_chain(rows)
        payload = {"verified": ok, "count": len(rows), "error": err}
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0 if ok else 1

    arenas = tuple(a.strip() for a in str(args.arenas).split(",") if a.strip())
    report = run_gauntlet(
        arenas=arenas,
        seed=args.seed,
        mode=args.mode,
        output_jsonl=args.output_jsonl,
    )
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
