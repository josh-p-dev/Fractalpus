"""Organ probe: Pre-PR / Immune Guards & Living Docs Parity."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _find_repo_file,
    _is_nonempty_file,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
    _syntax_check_file,
)


@register_organ_probe(
    id="immune_guards_living_docs",
    name="Pre-PR / Immune Guards & Living Docs Parity",
    required=True,
    optional_until_merged=False,
    order=80,
)
def audit_immune_guards_living_docs(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    required_files = (
        "scripts/check_public_hygiene.py",
        "scripts/borax_stub_audit.py",
        "hooks/guard_universal_safety.py",
        "scripts/check_release_parity.py",
        "scripts/sync_living_docs.py",
    )
    resolved: dict[str, Path] = {}
    missing: list[str] = []
    for rel in required_files:
        found = _find_repo_file(repo_root, package_root, rel)
        if found is None:
            missing.append(rel)
        else:
            resolved[rel] = found

    if missing:
        l1 = _make_level("fail", f"Missing immune guard / living docs file(s): {', '.join(missing)}.", {"missing": missing})
        l2 = _make_level("fail", f"Cannot verify guards; missing: {', '.join(missing)}.", {"missing": missing})
        l1_v: str | None = "HALF_WIRED"
        l2_v: str | None = "HALF_WIRED"
    else:
        l1 = _make_level("pass", "All 5 immune guard and living-docs scripts are present.", {"files": list(required_files)})
        l1_v = None
        errs: list[str] = []
        for rel, path in resolved.items():
            ok, err = _syntax_check_file(path)
            if not ok:
                errs.append(f"{rel}: {err}")
        if errs:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", f"Syntax error(s): {'; '.join(errs)}.", {"errors": errs})
        else:
            l2_v = None
            l2 = _make_level("pass", "All 5 immune guard and living-docs scripts compile cleanly.", {"checked": len(resolved)})

    l3 = _l3_level_from_shared(init_res)

    ops = repo_root / ".ops"
    receipt_names = ("wire_audit.jsonl", "observer_witnessed.jsonl", "tier_outcomes.jsonl")
    found_r = [name for name in receipt_names if _is_nonempty_file(ops / name)]
    if found_r:
        l4 = _make_level("pass", f"Found immune/observer receipt(s): {', '.join(found_r)}.", {"files": found_r})
    else:
        l4 = _make_level("missing", "No non-empty wire_audit.jsonl / observer_witnessed.jsonl / tier_outcomes.jsonl.", {"files": []})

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
