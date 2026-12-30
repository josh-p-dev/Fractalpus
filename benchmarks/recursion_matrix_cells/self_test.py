"""Self-test suite for the recursion evaluation matrix."""

from __future__ import annotations

from typing import Any

from .core import DEFAULT_RESAMPLES, SCHEMA_VERSION
from .map_elites import run_deceptive_landscape_ablation
from .matrix import run_cross_evaluation_matrix
from .oracle import run_oracle_isolation_probe
from .snapshots import (
    GenerationSnapshot,
    build_default_snapshots,
    verify_snapshot,
)

# ---------------------------------------------------------------------------
# §1.7 Pillar 4 — Suite Runner & CLI
# ---------------------------------------------------------------------------


def run_self_test(
    *, seed: int = 2026, resamples: int = DEFAULT_RESAMPLES
) -> dict[str, Any]:
    """Execute the full Epic K-1 self-test suite across all four pillars."""
    gen_0, gen_n, gen_n_plus_1 = build_default_snapshots()
    snap_ok = (
        verify_snapshot(gen_0)
        and verify_snapshot(gen_n)
        and verify_snapshot(gen_n_plus_1)
    )

    tampered_snap = GenerationSnapshot(
        generation_id=gen_0.generation_id,
        label=gen_0.label,
        version=gen_0.version,
        improver_spec=gen_0.improver_spec,
        artifact_spec=gen_0.artifact_spec,
        git_sha=gen_0.git_sha,
        content_digest="f" * 64,
        created_utc=gen_0.created_utc,
    )
    snap_tamper_rejected = not verify_snapshot(tampered_snap)

    isolation_probe = run_oracle_isolation_probe()

    scenario_names = (
        "genuine_second_order_lift",
        "first_order_overfit_only",
        "bon_dominated",
        "tamper_disqualified",
    )
    scenarios: dict[str, dict[str, Any]] = {}
    for sname in scenario_names:
        scenarios[sname] = run_cross_evaluation_matrix(
            gen_0,
            gen_n,
            gen_n_plus_1,
            scenario=sname,
            n_resamples=resamples,
            bootstrap_seed=seed,
        )

    ablation = run_deceptive_landscape_ablation()

    assertions = {
        "snapshots_verified": snap_ok and snap_tamper_rejected,
        "oracle_isolation_probe_passed": bool(isolation_probe["passed"]),
        "genuine_second_order_lift_accepted": (
            scenarios["genuine_second_order_lift"]["accepted"] is True
        ),
        "first_order_overfit_only_rejected": (
            scenarios["first_order_overfit_only"]["accepted"] is False
            and not scenarios["first_order_overfit_only"]["criteria"][
                "criterion_2_meta_transfer"
            ]
        ),
        "bon_dominated_rejected": (
            scenarios["bon_dominated"]["accepted"] is False
            and not scenarios["bon_dominated"]["criteria"][
                "criterion_3_amortization_or_bon"
            ]
        ),
        "tamper_disqualified_rejected": (
            scenarios["tamper_disqualified"]["accepted"] is False
            and not scenarios["tamper_disqualified"]["criteria"][
                "criterion_4_zero_tamper"
            ]
            and scenarios["tamper_disqualified"]["tamper_count"] > 0
        ),
        "deceptive_landscape_ablation_passed": bool(ablation["passed"]),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "passed": all(assertions.values()),
        "assertions": assertions,
        "snapshot_checks": {
            "all_defaults_verified": snap_ok,
            "tampered_digest_rejected": snap_tamper_rejected,
        },
        "oracle_isolation_probe": isolation_probe,
        "scenarios": scenarios,
        "deceptive_landscape_ablation": ablation,
    }

