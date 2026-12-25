"""Organ probe cell: Emergent Specialization Overlays & Cracked Squads."""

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
    id="specialization_overlays",
    name="Emergent Specialization Overlays & Cracked Squads",
    required=True,
    optional_until_merged=False,
    order=40,
)
def audit_specialization_overlays(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    sel_path = _find_repo_file(repo_root, package_root, "fractalpus/specialization_selector.py")
    bus_path = _find_repo_file(repo_root, package_root, "scripts/org_bus.py")

    if sel_path is None:
        l1 = _make_level("fail", "Missing fractalpus/specialization_selector.py.", {})
        l1_verdict: str | None = "HALF_WIRED"
    else:
        l1 = _make_level("pass", "fractalpus/specialization_selector.py present.", {"file": str(sel_path)})
        l1_verdict = None

    l2_verdict: str | None = None
    if sel_path is None or bus_path is None:
        l2_verdict = "HALF_WIRED"
        l2 = _make_level("fail", "Missing specialization_selector.py or scripts/org_bus.py.", {})
    else:
        ok, err = _syntax_check_file(sel_path)
        if not ok:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", f"specialization_selector.py syntax error: {err}", {})
        else:
            try:
                bus_text = bus_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                bus_text = ""
                l2_verdict = "HALF_WIRED"
                l2 = _make_level("fail", f"Could not read scripts/org_bus.py: {exc}", {})
            else:
                if "specialization_selector" in bus_text:
                    l2 = _make_level(
                        "pass",
                        "specialization_selector.py compiles and is wired into scripts/org_bus.py.",
                        {"referenced_in_org_bus": True},
                    )
                else:
                    l2_verdict = "HALF_WIRED"
                    l2 = _make_level(
                        "fail",
                        "specialization_selector is not referenced in scripts/org_bus.py default launch path.",
                        {"referenced_in_org_bus": False},
                    )

    l3 = _l3_level_from_shared(init_res)
    spec_hits = _has_nonempty_match(repo_root / ".ops" / "specialization", "*.jsonl")
    if spec_hits:
        l4 = _make_level("pass", f"Found specialization receipt(s): {', '.join(spec_hits)}.", {"files": spec_hits})
    else:
        l4 = _make_level("missing", "No non-empty .ops/specialization/*.jsonl receipts.", {"files": []})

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
