"""Organ probe cell: Ghost Hands / MAX CUL."""

from __future__ import annotations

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
    id="ghost_hands_cul",
    name="Ghost Hands / MAX CUL",
    required=True,
    optional_until_merged=False,
    order=20,
)
def audit_ghost_hands_cul(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    shipped_cfg = ctx.shipped_cfg
    active_cfg = ctx.active_cfg
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    s_cul = shipped_cfg.get("cul") if isinstance(shipped_cfg.get("cul"), dict) else {}
    a_cul = active_cfg.get("cul") if isinstance(active_cfg.get("cul"), dict) else {}
    s_en = s_cul.get("enabled")
    a_en = a_cul.get("enabled")

    l1_verdict: str | None = None
    if s_en is False or a_en is False:
        l1_verdict = "FLAG_GATED"
        l1 = _make_level(
            "fail",
            f"cul.enabled must be True by default (shipped={s_en!r}, active={a_en!r}).",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )
    elif s_en is not True and a_en is not True:
        l1_verdict = "FLAG_GATED"
        l1 = _make_level(
            "fail",
            f"cul.enabled is missing or non-boolean True (shipped={s_en!r}, active={a_en!r}).",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )
    else:
        l1 = _make_level(
            "pass",
            "cul.enabled is True by default in shipped and active config.",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )

    gh_path = _find_repo_file(repo_root, package_root, "fractalpus/cul/ghost_hands.py")
    client_path = _find_repo_file(repo_root, package_root, "fractalpus/cul/culd_client.py")
    missing = [
        name
        for name, p in (
            ("fractalpus/cul/ghost_hands.py", gh_path),
            ("fractalpus/cul/culd_client.py", client_path),
        )
        if p is None
    ]
    if missing:
        l2_verdict: str | None = "HALF_WIRED"
        l2 = _make_level("fail", f"Missing CUL runtime file(s): {', '.join(missing)}.", {"missing": missing})
    else:
        errs: list[str] = []
        for p in (gh_path, client_path):
            assert p is not None
            ok, err = _syntax_check_file(p)
            if not ok:
                errs.append(f"{p.name}: {err}")
        if errs:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", f"CUL syntax check failed: {'; '.join(errs)}.", {"errors": errs})
        else:
            l2_verdict = None
            l2 = _make_level(
                "pass",
                "ghost_hands.py and culd_client.py exist and compile cleanly.",
                {"files": [str(gh_path), str(client_path)]},
            )

    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gen = res.get("generated_config") or {}
        gen_cul = gen.get("cul") if isinstance(gen.get("cul"), dict) else {}
        if gen_cul.get("enabled") is False:
            return _make_level("fail", "Downstream init disabled cul.enabled.", {"cul_enabled": False})
        return _make_level("pass", "Downstream init preserves cul.enabled default.", {"cul_enabled": gen_cul.get("enabled")})

    l3 = _l3_level_from_shared(init_res, _check_l3)

    ops = repo_root / ".ops"
    found = [p.name for p in (ops / "cul_outcomes.jsonl", ops / "ghost_hands_probe.json") if _is_nonempty_file(p)]
    if found:
        l4 = _make_level("pass", f"Found CUL receipt(s): {', '.join(found)}.", {"files": found})
    else:
        l4 = _make_level("missing", "No non-empty cul_outcomes.jsonl or ghost_hands_probe.json.", {"files": []})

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
