"""Experiment matrix runner for Ghost Hands hardware input experiments."""

from __future__ import annotations

import argparse
import json
import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import ExperimentResult, sign_receipt
from .exp_a_windows_synthetic_pointer import run_exp_a_windows_synthetic_pointer
from .exp_b_multiseat_gpu_scaling import run_exp_b_multiseat_gpu_scaling
from .exp_c_native_preemption_harness import run_exp_c_native_preemption_harness

_STATUS_RANK: dict[str, int] = {
    "live_verified": 3,
    "unit_verified": 2,
    "partial": 1,
    "falsified": 0,
}


def _score_candidate(result: ExperimentResult) -> tuple[int, int, int, float]:
    """Rank an experiment result by status, zero-interference, GPU, and measured Hz."""
    status_score = _STATUS_RANK.get(result.status, 0)
    zero_interference = 1 if result.desktop1_interference_count == 0 else 0
    gpu_score = 1 if result.gpu_available else 0
    return (status_score, zero_interference, gpu_score, float(result.measured_hz))


def _recommend_for_plane(
    results: list[ExperimentResult],
    plane_key: str,
) -> dict[str, Any]:
    """Select the best measured experiment for a given execution plane."""
    plane_matches = [r for r in results if r.plane == plane_key]
    pool = plane_matches if plane_matches else results
    best = max(pool, key=_score_candidate)
    eligible = best.status in {"live_verified", "unit_verified"} and best.desktop1_interference_count == 0
    return {
        "recommended_experiment_id": best.experiment_id if eligible else None,
        "status": best.status,
        "desktop1_interference_count": best.desktop1_interference_count,
        "measured_hz": best.measured_hz,
        "gpu_available": best.gpu_available,
        "rationale": (
            f"Selected {best.experiment_id} (status={best.status}, "
            f"interference={best.desktop1_interference_count}, "
            f"hz={best.measured_hz:.1f}, gpu={best.gpu_available})."
            if eligible
            else (
                f"No eligible winner yet for {plane_key}; top candidate "
                f"{best.experiment_id} has status={best.status}, "
                f"interference={best.desktop1_interference_count}."
            )
        ),
    }


def run_experiment_matrix(
    output_dir: Path | None = None,
    live: bool = True,
    seat_targets: list[int] | None = None,
    graveyard_path: Path | None = None,
) -> dict[str, Any]:
    """Run Exp A, Exp B, and Exp C, then write and return a signed matrix receipt."""
    exp_a = run_exp_a_windows_synthetic_pointer(
        live=live,
        graveyard_path=graveyard_path,
    )
    exp_b = run_exp_b_multiseat_gpu_scaling(
        live=live,
        seat_targets=seat_targets,
        graveyard_path=graveyard_path,
    )
    exp_c = run_exp_c_native_preemption_harness(
        live=live,
        graveyard_path=graveyard_path,
    )

    results = [exp_a, exp_b, exp_c]
    falsifications: list[dict[str, Any]] = []
    for result in results:
        falsifications.extend(result.falsifications)

    winner_recommendations: dict[str, dict[str, Any]] = {
        "windows_native_plane": _recommend_for_plane(results, "windows_native_plane"),
        "isolated_multiseat_plane": _recommend_for_plane(results, "isolated_multiseat_plane"),
        "human_cooperative_plane": _recommend_for_plane(results, "human_cooperative_plane"),
    }

    receipt: dict[str, Any] = {
        "schema_version": "1.0.0",
        "mode": "live" if live else "dry",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "host_os": platform.platform(),
        "experiments": {
            exp_a.experiment_id: exp_a.to_dict(),
            exp_b.experiment_id: exp_b.to_dict(),
            exp_c.experiment_id: exp_c.to_dict(),
        },
        "winner_recommendations": winner_recommendations,
        "falsifications": falsifications,
    }
    receipt["receipt_sha256"] = sign_receipt(receipt)

    target_dir = output_dir if output_dir is not None else Path(".ops") / "captures"
    target_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = target_dir / "hw_experiment_matrix_receipt.json"
    receipt_path.write_text(
        json.dumps(receipt, indent=2, sort_keys=True, default=str),
        encoding="utf-8",
    )
    return receipt


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the Ghost Hands hardware input experiment matrix.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--live",
        action="store_true",
        default=True,
        help="Run live hardware probes (default).",
    )
    mode_group.add_argument(
        "--dry",
        action="store_true",
        help="Run unit/dry verification without live OS injection.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory to write hw_experiment_matrix_receipt.json.",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = _parse_args()
    is_live = not args.dry
    matrix_receipt = run_experiment_matrix(
        output_dir=args.output_dir,
        live=is_live,
    )
    print(json.dumps(matrix_receipt, indent=2, sort_keys=True, default=str))
