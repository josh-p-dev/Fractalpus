"""Organ probe: Holdout Arena & Shift Budgets."""

from __future__ import annotations

from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _find_repo_file,
    _has_nonempty_match,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
    _syntax_check_file,
)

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


@register_organ_probe(
    id="holdout_arena_shift_budgets",
    name="Holdout Arena & Shift Budgets",
    required=True,
    optional_until_merged=False,
    order=90,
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
        errs: list[str] = []
        for p in (gate_path, arena_path):
            assert p is not None
            ok, err = _syntax_check_file(p)
            if not ok:
                errs.append(f"{p.name}: {err}")
        if errs:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", f"Syntax error(s): {'; '.join(errs)}.", {"errors": errs})
        else:
            l2_v = None
            l2 = _make_level("pass", "holdout_gate.py and arena/singularity_arena.py compile cleanly.", {})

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
