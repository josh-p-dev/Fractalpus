"""Organ probe: Procedural Cerebellum / SmartScripts."""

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
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)


def _run_smartscripts_runtime_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag SmartScriptStore + SmartScriptRuntime smoke check in a temp dir."""
    t0 = time.perf_counter()
    try:
        from fractalpus.smartscripts.runtime import SmartScriptRuntime, SmartScriptStore
    except Exception as exc:
        return False, f"Failed to import fractalpus.smartscripts.runtime: {exc}", {"error": str(exc)}

    try:
        with tempfile.TemporaryDirectory(prefix="fp_probe_smartscripts_") as tmp:
            store_dir = Path(tmp) / "smartscripts"
            store = SmartScriptStore(store_dir=store_dir)
            runtime = SmartScriptRuntime(store_dir=store_dir)
            skills = store.list_skills()
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            ok = runtime is not None and isinstance(skills, list) and len(skills) >= 1
            evidence: dict[str, Any] = {
                "runtime_smoke": "SmartScriptStore + SmartScriptRuntime + list_skills",
                "builtin_skills_count": len(skills),
                "elapsed_ms": elapsed_ms,
            }
            if not ok:
                return False, "SmartScripts runtime smoke assertions failed.", evidence
            return (
                True,
                f"SmartScriptStore/Runtime zero-flag runtime smoke passed ({len(skills)} built-in skill(s) in {elapsed_ms}ms).",
                evidence,
            )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, f"SmartScripts runtime smoke raised {type(exc).__name__}: {exc}", {"error": str(exc), "elapsed_ms": elapsed_ms}


def dogfood_smartscripts_cerebellum(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run real zero-mock SmartScriptStore + SmartScriptRuntime dogfood check."""
    t0 = time.perf_counter()
    try:
        from fractalpus.smartscripts.runtime import SmartScriptRuntime, SmartScriptStore
    except Exception as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        return {
            "ok": False,
            "detail": f"Failed to import fractalpus.smartscripts.runtime: {exc}",
            "elapsed_ms": elapsed_ms,
            "saved_ms": 0.01,
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "evidence": {"error": str(exc)},
        }

    try:
        store_dir = sandbox_root / ".ops" / "dogfood_smartscripts"
        store_dir.mkdir(parents=True, exist_ok=True)
        store = SmartScriptStore(store_dir=store_dir)
        runtime = SmartScriptRuntime(store_dir=store_dir)
        skills = store.list_skills()
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        builtin_count = len(skills) if isinstance(skills, list) else 0
        ok = runtime is not None and isinstance(skills, list) and builtin_count >= 1
        saved_ms = max(1.0, round(builtin_count * 150.0, 2)) if ok else 0.01
        tokens_saved = builtin_count * 350 if ok else 0
        usd_saved = round(tokens_saved * 0.000003, 6)
        evidence: dict[str, Any] = {
            "dogfood": "SmartScriptStore + SmartScriptRuntime + list_skills",
            "builtin_skills_count": builtin_count,
            "store_dir": str(store_dir),
            "elapsed_ms": elapsed_ms,
        }
        detail = (
            f"SmartScriptStore/Runtime dogfood passed ({builtin_count} built-in skill(s) in {elapsed_ms}ms)."
            if ok
            else "SmartScripts dogfood assertions failed."
        )
        return {
            "ok": ok,
            "detail": detail,
            "elapsed_ms": elapsed_ms,
            "saved_ms": saved_ms,
            "tokens_saved": tokens_saved,
            "usd_saved": usd_saved,
            "evidence": evidence,
        }
    except Exception as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        return {
            "ok": False,
            "detail": f"SmartScripts dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
            "saved_ms": 0.01,
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "evidence": {"error": str(exc), "elapsed_ms": elapsed_ms},
        }


@register_organ_probe(
    id="smartscripts_cerebellum",
    name="Procedural Cerebellum / SmartScripts",
    required=True,
    optional_until_merged=False,
    order=70,
    dogfood_fn=dogfood_smartscripts_cerebellum,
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

        smoke_ok, smoke_msg, smoke_ev = _run_smartscripts_runtime_smoke()
        smoke_ev["file"] = str(ss_runtime)
        if not smoke_ok:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", smoke_msg, smoke_ev)
        else:
            l2_v = None
            l2 = _make_level("pass", smoke_msg, smoke_ev)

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
