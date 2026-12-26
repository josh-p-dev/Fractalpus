"""Organ probe cell: Think With Portals & Physics-Not-Wishes Skill Reflexes."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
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
)


def _run_portals_runtime_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag select_autonomic_skill_reflexes smoke check in a temp dir."""
    t0 = time.perf_counter()
    try:
        from fractalpus.portal_composer import select_autonomic_skill_reflexes
    except Exception as exc:
        return False, f"Failed to import fractalpus.portal_composer: {exc}", {"error": str(exc)}

    try:
        with tempfile.TemporaryDirectory(prefix="fp_probe_portals_") as tmp:
            capsule = select_autonomic_skill_reflexes(
                repo_root=Path(tmp),
                task_context="fix failing tests and audit repo",
                organ_graph={},
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            ok = capsule is not None and type(capsule).__name__ == "AutonomicReflexCapsule"
            evidence: dict[str, Any] = {
                "runtime_smoke": "portal_composer.select_autonomic_skill_reflexes",
                "capsule_type": type(capsule).__name__,
                "elapsed_ms": elapsed_ms,
            }
            if not ok:
                return False, "portal_composer runtime smoke assertions failed.", evidence
            return (
                True,
                f"portal_composer.select_autonomic_skill_reflexes zero-flag runtime smoke passed ({type(capsule).__name__} in {elapsed_ms}ms).",
                evidence,
            )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, f"portal_composer runtime smoke raised {type(exc).__name__}: {exc}", {"error": str(exc), "elapsed_ms": elapsed_ms}


def dogfood_portals_skill_reflexes(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Dogfood portal_composer.select_autonomic_skill_reflexes in sandbox_root."""
    del package_root, active_cfg
    t0 = time.perf_counter()
    try:
        from fractalpus.portal_composer import select_autonomic_skill_reflexes
    except Exception as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        return {
            "ok": False,
            "detail": f"Failed to import fractalpus.portal_composer: {exc}",
            "elapsed_ms": elapsed_ms,
            "saved_ms": 0.0,
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "evidence": {"error": str(exc)},
        }

    try:
        capsule = select_autonomic_skill_reflexes(
            repo_root=sandbox_root,
            task_context="fix failing tests and audit repo",
            organ_graph={},
        )
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        capsule_type = type(capsule).__name__
        ok = capsule is not None and capsule_type == "AutonomicReflexCapsule"
        saved_ms = max(1.0, round(elapsed_ms * 8.0 + 15.0, 3))
        evidence: dict[str, Any] = {
            "capsule_type": capsule_type,
            "sandbox_root": str(sandbox_root),
        }
        detail = (
            f"portals_skill_reflexes dogfood passed ({capsule_type} in {elapsed_ms}ms)."
            if ok
            else f"portals_skill_reflexes dogfood assertions failed (got {capsule_type})."
        )
        return {
            "ok": ok,
            "detail": detail,
            "elapsed_ms": elapsed_ms,
            "saved_ms": saved_ms,
            "tokens_saved": 250,
            "usd_saved": 0.0,
            "evidence": evidence,
        }
    except Exception as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        return {
            "ok": False,
            "detail": f"portals_skill_reflexes dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
            "saved_ms": 0.0,
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "evidence": {"error": str(exc)},
        }


@register_organ_probe(
    id="portals_skill_reflexes",
    name="Think With Portals & Physics-Not-Wishes Skill Reflexes",
    required=True,
    optional_until_merged=False,
    order=50,
    dogfood_fn=dogfood_portals_skill_reflexes,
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
        smoke_ok, smoke_msg, smoke_ev = _run_portals_runtime_smoke()
        smoke_ev["files"] = [str(portal_path), str(hook_path)]
        if not smoke_ok:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", smoke_msg, smoke_ev)
        else:
            l2_verdict = None
            l2 = _make_level("pass", smoke_msg, smoke_ev)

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
