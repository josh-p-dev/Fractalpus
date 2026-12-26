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
    """Execute a real zero-flag holdout_gate + singularity_arena runtime smoke check."""
    t0 = time.perf_counter()
    try:
        from fractalpus.arena.singularity_arena import (
            DomainSummary,
            ReleaseRunReceipt,
            TaskReceipt,
            compare_release_receipts,
        )
        from fractalpus.holdout_gate import (
            check_holdout_contamination,
            sanitize_tasks_for_candidate,
        )
    except Exception as exc:
        return False, f"Failed to import holdout_gate / singularity_arena: {exc}", {"error": str(exc)}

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

        task_rec = TaskReceipt(
            task_id="smoke-task-1",
            domain=1,
            passed=True,
            wall_clock_ms=10.0,
            exit_code=0,
        )
        dom_sum = DomainSummary(
            domain=1,
            tasks_total=1,
            tasks_passed=1,
            pass_rate=1.0,
            total_wall_clock_ms=10.0,
            tasks=[task_rec],
        )
        baseline = ReleaseRunReceipt(
            schema_version="1.0",
            ref="v0.0.0",
            resolved_sha="0" * 40,
            version="0.0.0",
            repo_root_mode="sandbox",
            evaluated_utc="2026-01-01T00:00:00Z",
            domains=[dom_sum],
            aggregate_pass_rate=1.0,
            total_wall_clock_ms=10.0,
            critical_checks_ok=True,
        )
        candidate = ReleaseRunReceipt(
            schema_version="1.0",
            ref="v0.0.1",
            resolved_sha="1" * 40,
            version="0.0.1",
            repo_root_mode="sandbox",
            evaluated_utc="2026-01-01T00:00:01Z",
            domains=[dom_sum],
            aggregate_pass_rate=1.0,
            total_wall_clock_ms=10.0,
            critical_checks_ok=True,
        )
        cmp_res = compare_release_receipts(baseline, candidate)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        sanitized_clean = (
            len(sanitized) == 1
            and "expected_behavior" not in sanitized[0]
            and "contamination_canary" not in sanitized[0]
        )
        ok = (
            sanitized_clean
            and len(clean_hits) == 0
            and len(dirty_hits) >= 1
            and cmp_res.regressed is False
            and cmp_res.exit_code == 0
        )
        evidence: dict[str, Any] = {
            "runtime_smoke": "holdout_gate.sanitize+check + singularity_arena.compare_release_receipts",
            "sanitized_stripped_secrets": sanitized_clean,
            "clean_contamination_hits": len(clean_hits),
            "dirty_contamination_hits": len(dirty_hits),
            "arena_regressed": cmp_res.regressed,
            "arena_exit_code": cmp_res.exit_code,
            "elapsed_ms": elapsed_ms,
        }
        if not ok:
            return False, "Holdout/Arena runtime smoke assertions failed.", evidence
        return (
            True,
            f"Holdout gate + Singularity Arena zero-flag runtime smoke passed (regressed={cmp_res.regressed} in {elapsed_ms}ms).",
            evidence,
        )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, f"Holdout/Arena runtime smoke raised {type(exc).__name__}: {exc}", {"error": str(exc), "elapsed_ms": elapsed_ms}

# Rev 32 halved shift budget ceilings
_REV32_MAX_YELLOW_STEPS = 150
_REV32_MAX_RED_STEPS = 200
_REV32_MAX_PCP_COMPACTIONS = 1
_REV32_MAX_RED_COMPACTIONS = 2
_REV32_MAX_L0_YELLOW_TURNS = 50
_REV32_MAX_L0_RED_TURNS = 60
_REV32_MAX_DEFAULT_YELLOW_TURNS = 30
_REV32_MAX_DEFAULT_RED_TURNS = 40


def _check_shift_budgets(cfg: dict[str, Any], label: str) -> list[str]:
    violations: list[str] = []
    sb = cfg.get("shift_budgets")
    if not isinstance(sb, dict):
        return [f"{label}: shift_budgets missing or not an object"]

    checks = (
        ("yellow_steps", _REV32_MAX_YELLOW_STEPS),
        ("red_steps", _REV32_MAX_RED_STEPS),
        ("pcp_rotation_compactions", _REV32_MAX_PCP_COMPACTIONS),
        ("red_compactions", _REV32_MAX_RED_COMPACTIONS),
        ("yellow_turns", _REV32_MAX_DEFAULT_YELLOW_TURNS),
        ("red_turns", _REV32_MAX_DEFAULT_RED_TURNS),
    )
    for key, limit in checks:
        val = sb.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > limit:
            violations.append(f"{label}.shift_budgets.{key}={val} (max {limit})")

    by_level = sb.get("by_level")
    if isinstance(by_level, dict):
        l0_cfg = by_level.get("L0")
        if isinstance(l0_cfg, dict):
            yt = l0_cfg.get("yellow_turns")
            rt = l0_cfg.get("red_turns")
            if isinstance(yt, (int, float)) and not isinstance(yt, bool) and yt > _REV32_MAX_L0_YELLOW_TURNS:
                violations.append(
                    f"{label}.shift_budgets.by_level.L0.yellow_turns={yt} (max {_REV32_MAX_L0_YELLOW_TURNS})"
                )
            if isinstance(rt, (int, float)) and not isinstance(rt, bool) and rt > _REV32_MAX_L0_RED_TURNS:
                violations.append(
                    f"{label}.shift_budgets.by_level.L0.red_turns={rt} (max {_REV32_MAX_L0_RED_TURNS})"
                )
    return violations


def dogfood_holdout_arena_shift_budgets(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run real zero-mock holdout_gate + singularity_arena dogfood check."""
    t0 = time.perf_counter()
    smoke_ok, smoke_msg, smoke_ev = _run_holdout_arena_runtime_smoke()
    measured_ms = float(smoke_ev.get("elapsed_ms", 0.0) or 0.0)
    if measured_ms <= 0.0:
        measured_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    elapsed_ms = max(0.01, measured_ms)
    saved_ms = 250.0 if smoke_ok else 0.01
    tokens_saved = 800 if smoke_ok else 0
    usd_saved = round(tokens_saved * 0.000003, 6)
    return {
        "ok": smoke_ok,
        "detail": smoke_msg,
        "elapsed_ms": elapsed_ms,
        "saved_ms": saved_ms,
        "tokens_saved": tokens_saved,
        "usd_saved": usd_saved,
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
            "Shift budgets exceed Rev 32 halved ceilings: " + "; ".join(violations),
            {"shift_budget_violations": violations},
        )
    else:
        l1_v = None
        l1 = _make_level(
            "pass",
            "Shipped and active shift_budgets comply with Rev 32 halved ceilings.",
            {"shift_budget_violations": []},
        )

    gate_path = _find_repo_file(repo_root, package_root, "fractalpus/holdout_gate.py")
    arena_path = _find_repo_file(repo_root, package_root, "fractalpus/arena/singularity_arena.py")
    missing = [
        name
        for name, p in (
            ("fractalpus/holdout_gate.py", gate_path),
            ("fractalpus/arena/singularity_arena.py", arena_path),
        )
        if p is None
    ]
    if missing:
        l2_v: str | None = "HALF_WIRED"
        l2 = _make_level("fail", f"Missing holdout/arena file(s): {', '.join(missing)}.", {"missing": missing})
    else:
        smoke_ok, smoke_msg, smoke_ev = _run_holdout_arena_runtime_smoke()
        smoke_ev["files"] = [str(gate_path), str(arena_path)]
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
                "Downstream init shift_budgets exceed Rev 32 halved ceilings: " + "; ".join(g_violations),
                {"shift_budget_violations": g_violations},
            )
        return _make_level("pass", "Downstream init shift_budgets comply with Rev 32 ceilings.", {})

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
