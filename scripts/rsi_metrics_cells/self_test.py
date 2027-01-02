"""Built-in unit self-test for scripts/rsi_metrics.py."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fractalpus.strangler_cells.rsi_metrics_helpers import _norm_level
from scripts.rsi_metrics_cells.common import _classify_model_tier
from scripts.rsi_metrics_cells.metrics import _compute_tree_depths
from scripts.rsi_metrics_cells.recommendations import (
    build_role_scorecards,
    recommend_role_overrides,
)
from scripts.rsi_metrics_cells.records import _apply_optional_telemetry, _new_record


def _run_self_test(main_fn: Callable[[list[str] | None], int] | None = None) -> int:
    # 1. Null-vs-0 telemetry extraction.
    r_null = _new_record("c-null")
    _apply_optional_telemetry(r_null, {"steps": 10})
    assert r_null["cost_usd"] is None and r_null["tokens"] is None

    r_zero = _new_record("c-zero")
    _apply_optional_telemetry(r_zero, {"cost_usd": 0.0, "tokens": 0})
    assert r_zero["cost_usd"] == 0.0 and r_zero["tokens"] == 0

    r_io = _new_record("c-io")
    _apply_optional_telemetry(r_io, {"input_tokens": 120, "output_tokens": 80, "cost_usd": 0.05})
    assert r_io["tokens"] == 200 and r_io["cost_usd"] == 0.05

    # 2. Scorecards + confidence + strict null-vs-0.
    sample_records: list[dict[str, Any]] = []
    for i in range(4):
        rec = _new_record(f"res-{i}")
        rec.update({
            "role": "researcher",
            "model": "mock-helium-medium",
            "status": "completed",
            "launch_utc": f"2026-12-19T0{i}:00:00Z",
            "completed_utc": f"2026-12-19T0{i}:02:00Z",
            "steps": 20,
            "compactions": 0.0,
        })
        sample_records.append(rec)
    low_rec = _new_record("arc-0")
    low_rec.update({"role": "architect", "model": "mock-neon-medium", "status": "completed"})
    sample_records.append(low_rec)

    scs = build_role_scorecards(sample_records, min_samples=3)
    assert scs["researcher"]["success_rate"] == 1.0
    assert scs["researcher"]["cost_usd"] == {"recorded": 0, "total": None, "mean": None}
    assert scs["researcher"]["tokens"] == {"recorded": 0, "total": None, "mean": None}
    assert scs["researcher"]["confidence"] == "medium"
    assert scs["researcher"]["recommended_tier"] == "worker"
    assert scs["architect"]["confidence"] == "low"

    # 3. Recommendation + banned-model enforcement.
    ro = recommend_role_overrides(scs, min_samples=3)
    assert ro["role_overrides"] == {"researcher": "worker"}
    assert ro["skipped_low_confidence"] == ["architect"]

    banned_card = {
        "builder": {
            "role": "builder",
            "sample_size": 5,
            "terminal_count": 5,
            "success_rate": 1.0,
            "recommended_tier": "gemini-4-carbon-high",
        },
        "verifier": {
            "role": "verifier",
            "sample_size": 5,
            "terminal_count": 5,
            "success_rate": 1.0,
            "recommended_tier": "worker",
        },
    }
    ro_ban = recommend_role_overrides(
        banned_card,
        min_samples=3,
        cfg={"models": {"worker": "mock-neon-high"}},
    )
    assert ro_ban["role_overrides"] == {}, ro_ban

    # 4. L3 normalization, tier classification & cycle-safe depth walk.
    assert _norm_level("l3") == "L3"
    assert _classify_model_tier("l3") == "l3"
    assert _classify_model_tier("l3_subagent") == "l3_subagent"
    assert _classify_model_tier("mock-helium-medium", level="L3") == "l3"
    assert _classify_model_tier("mock-helium-medium") == "worker"
    cyc_nodes = {
        "a": {**_new_record("a"), "level": "L1", "parent_conversation_id": "b"},
        "b": {**_new_record("b"), "level": "L2", "parent_conversation_id": "a"},
    }
    cyc_depths, cyc_count = _compute_tree_depths(cyc_nodes)
    assert cyc_count >= 1 and isinstance(cyc_depths["a"], int) and isinstance(cyc_depths["b"], int)

    # 5. --min-samples validation rejects < 1 with exit 2.
    if main_fn is not None:
        assert main_fn(["--min-samples", "0"]) == 2
    else:
        from scripts.rsi_metrics import main as _cli_main
        assert _cli_main(["--min-samples", "0"]) == 2
    print("PASS: rsi_metrics self-test verified (null-vs-0 cost/tokens, scorecards, role_overrides, banned-model guard, L3 depth/cycles, --min-samples).")
    return 0
