"""Organ probe: Holdout Arena & Shift Budgets."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _find_repo_file,
    _has_nonempty_match,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)


def _run_holdout_arena_runtime_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag holdout_gate runtime smoke check (singularity_arena retired v5.5.0)."""
    t0 = time.perf_counter()
    try:
        from fractalpus.holdout_gate import (
            check_holdout_contamination,
            sanitize_tasks_for_candidate,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"Failed to import holdout_gate: {exc}", {"error": str(exc)}

    try:
        raw_tasks = [
            {
                "id": "smoke-task-1",
                "prompt": "Verify zero-flag holdout sanitization.",
                "expected_behavior": "secret expected behavior",
                "contamination_canary": "CANARY-SMOKE-999",
            }
        ]
        sanitized = sanitize_tasks_for_candidate(raw_tasks)
        clean_hits = check_holdout_contamination("clean candidate output", raw_tasks)
        dirty_hits = check_holdout_contamination("leaked CANARY-SMOKE-999 here", raw_tasks)
        ok = (
            bool(sanitized)
            and not clean_hits
            and bool(dirty_hits)
        )
        return (
            ok,
            "holdout_gate runtime smoke passed (singularity_arena retired v5.5.0)" if ok else "holdout_gate runtime smoke failed",
            {
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "arena_retired": True,
                "clean_hits": len(clean_hits),
                "dirty_hits": len(dirty_hits),
            },
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"holdout_gate runtime smoke error: {exc}", {"error": str(exc)}

def _check_shift_budgets(cfg: dict[str, Any], label: str) -> list[str]:
    """Validate shift_budgets behavioral invariants (no brittle Rev-64 cement ceilings)."""
    violations: list[str] = []
    sb = cfg.get("shift_budgets")
    if not isinstance(sb, dict):
        return [f"{label}: shift_budgets missing or not an object"]

    def _num(key: str) -> float | None:
        val = sb.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        return None

    y_ctx = _num("yellow_context_pct")
    r_ctx = _num("red_context_pct")
    if y_ctx is None or r_ctx is None or not (0.0 < y_ctx < r_ctx <= 0.95):
        violations.append(
            f"{label}.shift_budgets context_pct invariant violated: "
            f"yellow={y_ctx}, red={r_ctx} (expected 0 < yellow < red <= 0.95)"
        )

    for y_key, r_key in (
        ("yellow_turns", "red_turns"),
        ("yellow_steps", "red_steps"),
        ("yellow_transcript_mb", "red_transcript_mb"),
    ):
        yv, rv = _num(y_key), _num(r_key)
        if yv is not None and rv is not None and not (0.0 < yv < rv):
            violations.append(
                f"{label}.shift_budgets.{y_key}={yv} must be strictly less than {r_key}={rv}"
            )

    pcp_c = _num("pcp_rotation_compactions")
    red_c = _num("red_compactions")
    if pcp_c is not None and red_c is not None and not (0.0 < pcp_c <= red_c):
        violations.append(
            f"{label}.shift_budgets.pcp_rotation_compactions={pcp_c} must be in (0, red_compactions={red_c}]"
        )

    return violations


def dogfood_holdout_arena_shift_budgets(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run real zero-mock holdout_gate dogfood check (singularity_arena retired v5.5.0)."""
    t0 = time.perf_counter()
    smoke_ok, smoke_msg, smoke_ev = _run_holdout_arena_runtime_smoke()
    measured_ms = float(smoke_ev.get("elapsed_ms", 0.0) or 0.0)
    if measured_ms <= 0.0:
        measured_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    elapsed_ms = max(0.01, measured_ms)
    return {
        "ok": smoke_ok,
        "detail": smoke_msg,
        "elapsed_ms": elapsed_ms,
        "evidence": dict(smoke_ev),
    }


@register_organ_probe(
    id="holdout_arena_shift_budgets",
    name="Holdout Arena & Shift Budgets",
    required=True,
    optional_until_merged=False,
    order=90,
    dogfood_fn=dogfood_holdout_arena_shift_budgets,
)
def audit_holdout_arena_shift_budgets(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    shipped_cfg = ctx.shipped_cfg
    active_cfg = ctx.active_cfg
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    s_violations = _check_shift_budgets(shipped_cfg, "shipped")
    a_violations = _check_shift_budgets(active_cfg, "active")
    violations = s_violations + a_violations

    if violations:
        l1_v: str | None = "BYPASSED"
        l1 = _make_level(
            "fail",
            "Shift budgets violate behavioral invariants: " + "; ".join(violations),
            {"shift_budget_violations": violations},
        )
    else:
        l1_v = None
        l1 = _make_level(
            "pass",
            "Shipped and active shift_budgets satisfy behavioral invariants.",
            {"shift_budget_violations": []},
        )

    gate_path = _find_repo_file(repo_root, package_root, "fractalpus/holdout_gate.py")
    if gate_path is None:
        l2_v: str | None = "HALF_WIRED"
        l2 = _make_level(
            "fail",
            "Missing holdout_gate file: fractalpus/holdout_gate.py.",
            {"missing": ["fractalpus/holdout_gate.py"]},
        )
    else:
        smoke_ok, smoke_msg, smoke_ev = _run_holdout_arena_runtime_smoke()
        smoke_ev["files"] = [str(gate_path)]
        if not smoke_ok:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", smoke_msg, smoke_ev)
        else:
            l2_v = None
            l2 = _make_level("pass", smoke_msg, smoke_ev)

    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gen = res.get("generated_config") or {}
        g_violations = _check_shift_budgets(gen, "init")
        if g_violations:
            return _make_level(
                "fail",
                "Downstream init shift_budgets violate behavioral invariants: " + "; ".join(g_violations),
                {"shift_budget_violations": g_violations},
            )
        return _make_level("pass", "Downstream init shift_budgets satisfy behavioral invariants.", {})

    l3 = _l3_level_from_shared(init_res, _check_l3)

    ops = repo_root / ".ops"
    receipts: list[str] = []
    receipts.extend(_has_nonempty_match(ops, "*holdout*"))
    receipts.extend(_has_nonempty_match(ops, "*arena*"))
    if receipts:
        l4 = _make_level("pass", f"Found holdout/arena receipt(s): {', '.join(receipts)}.", {"files": receipts})
    else:
        l4 = _make_level("missing", "No non-empty holdout/arena receipts in .ops/.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_v,
        l2_verdict=l2_v,
        l3_verdict="HALF_WIRED",
    )
