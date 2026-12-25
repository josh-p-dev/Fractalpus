"""Organ probe: Pre-PR / Immune Guards & Living Docs Parity."""

from __future__ import annotations

import importlib.util
import time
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
)


def _run_immune_guard_runtime_smoke(guard_path: Path) -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag evaluate_command smoke check on guard_universal_safety."""
    t0 = time.perf_counter()
    eval_fn = None
    try:
        from hooks.guard_universal_safety import evaluate_command as _eval_cmd  # type: ignore[import-not-found]

        eval_fn = _eval_cmd
    except Exception:
        try:
            spec = importlib.util.spec_from_file_location("_fp_probe_guard_universal_safety", str(guard_path))
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                eval_fn = getattr(mod, "evaluate_command", None)
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return False, f"Failed to load guard_universal_safety: {exc}", {"error": str(exc), "elapsed_ms": elapsed_ms}

    if not callable(eval_fn):
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, "guard_universal_safety.evaluate_command not found or not callable.", {"elapsed_ms": elapsed_ms}

    try:
        deny_res = eval_fn("git push --force origin main")
        allow_res = eval_fn("git status")
        deny_action = deny_res.get("decision") if isinstance(deny_res, dict) else getattr(deny_res, "decision", str(deny_res))
        allow_action = allow_res.get("decision") if isinstance(allow_res, dict) else getattr(allow_res, "decision", str(allow_res))
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        ok = str(deny_action).lower() == "deny" and str(allow_action).lower() == "allow"
        evidence: dict[str, Any] = {
            "runtime_smoke": "guard_universal_safety.evaluate_command",
            "force_push_verdict": deny_action,
            "git_status_verdict": allow_action,
            "elapsed_ms": elapsed_ms,
        }
        if not ok:
            return False, "guard_universal_safety runtime smoke assertions failed.", evidence
        return (
            True,
            f"guard_universal_safety.evaluate_command zero-flag runtime smoke passed (force-push={deny_action}, status={allow_action} in {elapsed_ms}ms).",
            evidence,
        )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, f"guard_universal_safety runtime smoke raised {type(exc).__name__}: {exc}", {"error": str(exc), "elapsed_ms": elapsed_ms}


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
        smoke_ok, smoke_msg, smoke_ev = _run_immune_guard_runtime_smoke(resolved["hooks/guard_universal_safety.py"])
        smoke_ev["checked"] = len(resolved)
        if not smoke_ok:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", smoke_msg, smoke_ev)
        else:
            l2_v = None
            l2 = _make_level("pass", smoke_msg, smoke_ev)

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
