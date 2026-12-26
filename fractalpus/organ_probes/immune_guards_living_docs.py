"""Organ probe: Pre-PR / Immune Guards & Living Docs Parity."""

from __future__ import annotations

import importlib.util
import re
import time
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _code_root,
    _find_repo_file,
    _is_nonempty_file,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)

_LIVING_DOCS_SCRIPT_RE = re.compile(r"(?:hygiene|borax|parity|living_docs)")
_IMMUNE_RECEIPT_RE = re.compile(r"(?:audit|witness|outcome)")


def _discover_immune_and_docs_files(
    repo_root: Path, package_root: Path
) -> tuple[dict[str, Path], list[str]]:
    """Dynamically discover guard_* hooks and hygiene/borax/parity/living_docs scripts."""
    roots: list[Path] = []
    for candidate in (repo_root, package_root, _code_root()):
        if candidate not in roots and candidate.is_dir():
            roots.append(candidate)

    guard_files: dict[str, Path] = {}
    docs_scripts: dict[str, Path] = {}
    for root in roots:
        hooks_dir = root / "hooks"
        if hooks_dir.is_dir():
            for path in sorted(hooks_dir.glob("guard_*.py")):
                rel = f"hooks/{path.name}"
                guard_files.setdefault(rel, path)
        scripts_dir = root / "scripts"
        if scripts_dir.is_dir():
            for path in sorted(scripts_dir.glob("*.py")):
                if _LIVING_DOCS_SCRIPT_RE.search(path.stem):
                    rel = f"scripts/{path.name}"
                    docs_scripts.setdefault(rel, path)

    resolved: dict[str, Path] = {**guard_files, **docs_scripts}
    missing: list[str] = []
    if "hooks/guard_universal_safety.py" not in resolved:
        missing.append("hooks/guard_universal_safety.py")
    if not docs_scripts:
        missing.append("scripts/*(hygiene|borax|parity|living_docs)*.py")
    return resolved, missing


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


def dogfood_immune_guards_living_docs(
    sandbox_root: Path, package_root: Path, active_cfg: dict[str, Any]
) -> dict[str, Any]:
    """Zero-mock dogfood: run real guard_universal_safety.evaluate_command smoke."""
    t0 = time.perf_counter()
    guard_path = _find_repo_file(sandbox_root, package_root, "hooks/guard_universal_safety.py")
    if guard_path is None:
        candidate = _code_root() / "hooks" / "guard_universal_safety.py"
        if candidate.is_file():
            guard_path = candidate

    if guard_path is None:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        return {
            "ok": False,
            "detail": "guard_universal_safety.py not found in sandbox/package/code root.",
            "elapsed_ms": elapsed_ms,
            "saved_ms": 0.01,
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "evidence": {"missing": "hooks/guard_universal_safety.py"},
        }

    smoke_ok, smoke_msg, smoke_ev = _run_immune_guard_runtime_smoke(guard_path)
    elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
    smoke_ev["guard_path"] = str(guard_path)
    return {
        "ok": bool(smoke_ok),
        "detail": smoke_msg,
        "elapsed_ms": elapsed_ms,
        "saved_ms": 1200.0 if smoke_ok else 0.01,
        "tokens_saved": 350 if smoke_ok else 0,
        "usd_saved": 0.002 if smoke_ok else 0.0,
        "evidence": smoke_ev,
    }


@register_organ_probe(
    id="immune_guards_living_docs",
    name="Pre-PR / Immune Guards & Living Docs Parity",
    required=True,
    optional_until_merged=False,
    order=80,
    dogfood_fn=dogfood_immune_guards_living_docs,
)
def audit_immune_guards_living_docs(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    resolved, missing = _discover_immune_and_docs_files(repo_root, package_root)

    if missing:
        l1 = _make_level("fail", f"Missing immune guard / living docs file(s): {', '.join(missing)}.", {"missing": missing})
        l2 = _make_level("fail", f"Cannot verify guards; missing: {', '.join(missing)}.", {"missing": missing})
        l1_v: str | None = "HALF_WIRED"
        l2_v: str | None = "HALF_WIRED"
    else:
        discovered_files = sorted(resolved.keys())
        l1 = _make_level(
            "pass",
            f"Discovered {len(discovered_files)} immune guard and living-docs script(s).",
            {"files": discovered_files},
        )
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
    found_r = (
        sorted(
            p.name
            for p in ops.glob("*.jsonl")
            if _IMMUNE_RECEIPT_RE.search(p.name) and _is_nonempty_file(p)
        )
        if ops.is_dir()
        else []
    )
    if found_r:
        l4 = _make_level("pass", f"Found immune/observer receipt(s): {', '.join(found_r)}.", {"files": found_r})
    else:
        l4 = _make_level("missing", "No non-empty immune/observer *.jsonl receipts matching audit/witness/outcome.", {"files": []})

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
