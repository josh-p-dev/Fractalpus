"""Organ probe cell: Think With Portals & Physics-Not-Wishes Skill Reflexes."""

from __future__ import annotations

from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _find_repo_file,
    _has_nonempty_match,
    _is_nonempty_file,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
    _syntax_check_file,
)


@register_organ_probe(
    id="portals_skill_reflexes",
    name="Think With Portals & Physics-Not-Wishes Skill Reflexes",
    required=True,
    optional_until_merged=False,
    order=50,
)
def audit_portals_skill_reflexes(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    portal_path = _find_repo_file(repo_root, package_root, "fractalpus/portal_composer.py")
    hook_path = _find_repo_file(repo_root, package_root, "hooks/session_start.py")

    missing = [
        name
        for name, p in (
            ("fractalpus/portal_composer.py", portal_path),
            ("hooks/session_start.py", hook_path),
        )
        if p is None
    ]
    if missing:
        l1 = _make_level("fail", f"Missing file(s): {', '.join(missing)}.", {"missing": missing})
        l2 = _make_level("fail", f"Cannot verify portal/reflex runtime; missing: {', '.join(missing)}.", {"missing": missing})
        l1_verdict: str | None = "HALF_WIRED"
        l2_verdict: str | None = "HALF_WIRED"
    else:
        l1 = _make_level("pass", "portal_composer.py and hooks/session_start.py present.", {})
        l1_verdict = None
        errs: list[str] = []
        for p in (portal_path, hook_path):
            assert p is not None
            ok, err = _syntax_check_file(p)
            if not ok:
                errs.append(f"{p.name}: {err}")
        if errs:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", f"Syntax error(s): {'; '.join(errs)}.", {"errors": errs})
        else:
            l2_verdict = None
            l2 = _make_level("pass", "portal_composer.py and hooks/session_start.py compile cleanly.", {})

    l3 = _l3_level_from_shared(init_res)

    ops = repo_root / ".ops"
    receipts: list[str] = []
    if _has_nonempty_match(ops / "pheromones", "*"):
        receipts.append("pheromones/")
    if _is_nonempty_file(ops / "cognitive_traces.jsonl"):
        receipts.append("cognitive_traces.jsonl")
    receipts.extend(_has_nonempty_match(ops, "portal*"))
    receipts.extend(_has_nonempty_match(ops, "skill_reflex*"))

    if receipts:
        l4 = _make_level("pass", f"Found portal/reflex receipt(s): {', '.join(receipts)}.", {"files": receipts})
    else:
        l4 = _make_level("missing", "No .ops/pheromones/, cognitive_traces.jsonl, portal*, or skill_reflex* receipts.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_verdict,
        l2_verdict=l2_verdict,
        l3_verdict="HALF_WIRED",
    )
