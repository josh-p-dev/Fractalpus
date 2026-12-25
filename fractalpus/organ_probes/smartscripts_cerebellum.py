"""Organ probe: Procedural Cerebellum / SmartScripts."""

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
    id="smartscripts_cerebellum",
    name="Procedural Cerebellum / SmartScripts",
    required=True,
    optional_until_merged=False,
    order=70,
)
def audit_smartscripts_cerebellum(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    ss_runtime = _find_repo_file(repo_root, package_root, "fractalpus/smartscripts/runtime.py")
    doctor_path = _find_repo_file(repo_root, package_root, "fractalpus/doctor.py")

    if ss_runtime is None:
        l1 = _make_level("fail", "Missing fractalpus/smartscripts/runtime.py.", {})
        l1_v: str | None = "HALF_WIRED"
        l2_v: str | None = "HALF_WIRED"
        l2 = _make_level("fail", "Cannot verify SmartScripts runtime; runtime.py missing.", {})
    else:
        doctor_mentions = False
        if doctor_path is not None:
            try:
                doctor_mentions = "smartscript" in doctor_path.read_text(encoding="utf-8", errors="replace").lower()
            except OSError:
                doctor_mentions = False
        if doctor_mentions:
            l1 = _make_level("pass", "SmartScripts package present and referenced in fractalpus/doctor.py.", {"doctor_mentions": True})
            l1_v = None
        else:
            l1 = _make_level("fail", "fractalpus/doctor.py does not reference smartscript checks.", {"doctor_mentions": False})
            l1_v = "HALF_WIRED"

        ok, err = _syntax_check_file(ss_runtime)
        if not ok:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", f"smartscripts/runtime.py syntax error: {err}", {})
        else:
            l2_v = None
            l2 = _make_level("pass", "fractalpus/smartscripts/runtime.py compiles cleanly.", {"file": str(ss_runtime)})

    l3 = _l3_level_from_shared(init_res)
    ss_hits = _has_nonempty_match(repo_root / ".ops" / "smartscripts", "*")
    if ss_hits:
        l4 = _make_level("pass", f"Found {len(ss_hits)} SmartScript receipt(s) in .ops/smartscripts/.", {"files": ss_hits[:10]})
    else:
        l4 = _make_level("missing", "No non-empty files in .ops/smartscripts/.", {"files": []})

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
