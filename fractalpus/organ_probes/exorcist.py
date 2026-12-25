"""Organ probe: Exorcist (/exorcise)."""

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


@register_organ_probe(
    id="exorcist",
    name="Exorcist (/exorcise)",
    required=False,
    optional_until_merged=True,
    order=60,
)
def audit_exorcist(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    mod_path = _find_repo_file(repo_root, package_root, "fractalpus/exorcist.py")
    skill_path = _find_repo_file(repo_root, package_root, "skills/exorcise/SKILL.md")

    if mod_path is None and skill_path is None:
        return {
            "id": spec["id"],
            "name": spec["name"],
            "verdict": "OPTIONAL_UNMERGED",
            "required": bool(spec["required"]),
            "optional_until_merged": bool(spec["optional_until_merged"]),
            "levels": {
                "l1_config_default_on": _make_level("skip", "Optional organ not yet merged on branch.", {}),
                "l2_zero_flag_runtime": _make_level("skip", "Neither fractalpus/exorcist.py nor skills/exorcise/SKILL.md exists.", {}),
                "l3_downstream_init": _make_level("skip", "Skipped (optional_until_merged).", {}),
                "l4_ops_receipts": _make_level("skip", "Skipped (optional_until_merged).", {}),
            },
            "reason": "Optional organ exorcist (#1866) not yet merged on this branch.",
            "remediation": "",
        }

    missing = [
        name
        for name, p in (
            ("fractalpus/exorcist.py", mod_path),
            ("skills/exorcise/SKILL.md", skill_path),
        )
        if p is None
    ]
    if missing:
        l1 = _make_level("fail", f"Partial exorcist merge; missing: {', '.join(missing)}.", {"missing": missing})
        l2 = _make_level("fail", f"Missing: {', '.join(missing)}.", {"missing": missing})
        l1_v: str | None = "HALF_WIRED"
        l2_v: str | None = "HALF_WIRED"
    else:
        assert mod_path is not None
        l1 = _make_level("pass", "exorcist.py and skills/exorcise/SKILL.md both present.", {})
        l1_v = None
        ok, err = _syntax_check_file(mod_path)
        if not ok:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", f"exorcist.py syntax error: {err}", {})
        else:
            l2_v = None
            l2 = _make_level("pass", "exorcist.py compiles cleanly.", {})

    l3 = _l3_level_from_shared(init_res)
    exo_hits = _has_nonempty_match(repo_root / ".ops", "*exorcis*")
    if exo_hits:
        l4 = _make_level("pass", f"Found exorcist receipt(s): {', '.join(exo_hits)}.", {"files": exo_hits})
    else:
        l4 = _make_level("missing", "No exorcist receipts found in .ops/.", {"files": []})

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
