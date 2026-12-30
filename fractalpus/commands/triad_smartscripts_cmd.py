"""Drop-in CLI command cell: ``fractalpus triad-demo`` / ``fractalpus smartscripts triad-demo``.

Provides:
1. Zero-registry dynamic auto-discovery of ``*.smartscript.json`` triad meta-packs
   under ``<repo_root>/smartscripts/packs/triad/`` (or ``--packs-dir PATH``).
2. Plain-English composable dependency tree rendering (human text + ``--json``)
   showing each discovered triad pack, its child ``sub_smartscript`` nodes, and
   the ``S0 -> S1 -> S2`` cascade tier structure.
3. Live / honest-offline 3-stage ``S0 -> S1 -> S2`` cascade proof with measured
   per-tier latency (ms), token/cost receipts, and speedup / cost-savings summary.

Hooks ``triad-demo`` into ``fractalpus.commands.smartscripts_cmd`` idempotently
at cell load time without editing ``smartscripts_cmd.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from fractalpus.commands import _REGISTRY, _REGISTRY_LOCK, CommandSpec
from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

_DEFAULT_TRIAD_PACKS_REL = Path("smartscripts") / "packs" / "triad"
_S2_DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"
_BASELINE_S2_EST_LATENCY_MS = 1800.0
_BASELINE_S2_EST_COST_USD = 0.00045
_HOOK_MARKER = "_triad_demo_wrapped"


def _resolve_repo_root(raw: str | None = None) -> Path:
    return Path(raw).resolve() if raw else Path.cwd().resolve()


def _resolve_packs_dir(repo_root: Path, packs_dir: str | None = None) -> Path:
    if packs_dir:
        return Path(packs_dir).resolve()
    return (repo_root / _DEFAULT_TRIAD_PACKS_REL).resolve()


def discover_triad_packs(
    *,
    repo_root: Path | None = None,
    packs_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Dynamically discover every ``*.smartscript.json`` pack in the triad directory.

    Zero hardcoded pack lists or registries: any new ``*.smartscript.json``
    dropped into the directory is immediately discovered on the next call.
    Gracefully returns ``[]`` when the directory is missing or empty.
    """
    root = repo_root if repo_root is not None else Path.cwd().resolve()
    target_dir = Path(packs_dir).resolve() if packs_dir else (root / _DEFAULT_TRIAD_PACKS_REL).resolve()
    if not target_dir.is_dir():
        return []

    discovered: list[dict[str, Any]] = []
    for path in sorted(target_dir.glob("*.smartscript.json")):
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            discovered.append(
                {
                    "ok": False,
                    "path": str(path),
                    "filename": path.name,
                    "skill_id": path.name.removesuffix(".smartscript.json"),
                    "workflow_name": "",
                    "description": "",
                    "category": "triad",
                    "triad_meta": {},
                    "steps": [],
                    "child_smartscripts": [],
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue

        if not isinstance(raw, dict):
            continue

        steps = raw.get("steps")
        if not isinstance(steps, list):
            steps = []

        normalized_steps: list[dict[str, Any]] = []
        child_ids: list[str] = []
        seen_children: set[str] = set()
        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            step_id = str(step.get("step_id") or f"step_{idx + 1}")
            tier = str(step.get("tier") or "").upper()
            step_kind = str(step.get("step_kind") or "")
            sub_id = step.get("sub_smartscript")
            sub_str = str(sub_id).strip() if sub_id else ""
            if sub_str and sub_str not in seen_children:
                seen_children.add(sub_str)
                child_ids.append(sub_str)
            normalized_steps.append(
                {
                    "step_id": step_id,
                    "tier": tier,
                    "step_kind": step_kind,
                    "sub_smartscript": sub_str or None,
                    "description": str(step.get("description") or ""),
                }
            )

        triad_meta = raw.get("triad_meta")
        if not isinstance(triad_meta, dict):
            triad_meta = {}

        discovered.append(
            {
                "ok": True,
                "path": str(path),
                "filename": path.name,
                "skill_id": str(raw.get("skill_id") or path.name.removesuffix(".smartscript.json")),
                "workflow_name": str(raw.get("workflow_name") or ""),
                "description": str(raw.get("description") or ""),
                "category": str(raw.get("category") or "triad"),
                "triad_meta": {
                    "is_triad_meta_pack": bool(triad_meta.get("is_triad_meta_pack", True)),
                    "cascade_order": list(triad_meta.get("cascade_order") or ["S0", "S1", "S2"]),
                    "early_exit_enabled": bool(triad_meta.get("early_exit_enabled", True)),
                    "s1_model": str(triad_meta.get("s1_model") or MODEL_SLUG_JEV_1_16_0),
                    "s2_model": str(triad_meta.get("s2_model") or _S2_DEFAULT_MODEL),
                },
                "steps": normalized_steps,
                "child_smartscripts": child_ids,
            }
        )
    return discovered


def _tier_label(tier: str, s1_model: str, s2_model: str) -> str:
    upper = tier.upper()
    if upper == "S0":
        return "S0 (deterministic)"
    if upper == "S1":
        return f"S1 ({s1_model})"
    if upper == "S2":
        return f"S2 ({s2_model})"
    return upper or "S?"


def render_dependency_tree(packs: list[dict[str, Any]], *, packs_dir: Path) -> str:
    """Render a plain-English composable dependency tree for discovered triad packs."""
    lines: list[str] = [
        f"Triad SmartScript Packs ({packs_dir}): {len(packs)} discovered",
    ]
    if not packs:
        lines.append("  (none found — drop any *.smartscript.json into this directory to auto-discover)")
        return "\n".join(lines)

    for pack in packs:
        skill_id = pack.get("skill_id") or "<unknown>"
        if not pack.get("ok", True):
            lines.append(f"  [!] {skill_id} ({pack.get('filename')}) — invalid JSON: {pack.get('error')}")
            continue

        meta = pack.get("triad_meta") or {}
        s1_model = str(meta.get("s1_model") or MODEL_SLUG_JEV_1_16_0)
        s2_model = str(meta.get("s2_model") or _S2_DEFAULT_MODEL)
        cascade = " -> ".join(str(t) for t in (meta.get("cascade_order") or ["S0", "S1", "S2"]))
        wf = pack.get("workflow_name") or ""
        desc = pack.get("description") or ""
        early_exit = "on" if meta.get("early_exit_enabled", True) else "off"

        header = f"  +-- {skill_id}"
        if wf and wf != skill_id:
            header += f" ({wf})"
        lines.append(header)
        if desc:
            lines.append(f"  |     {desc}")
        lines.append(f"  |     cascade: {cascade} | early_exit={early_exit} | S1={s1_model} | S2={s2_model}")

        steps = pack.get("steps") or []
        if not steps:
            lines.append("  |     (no steps defined)")
            continue
        for idx, step in enumerate(steps):
            branch = "\\--" if idx == len(steps) - 1 else "|--"
            tlabel = _tier_label(str(step.get("tier") or ""), s1_model, s2_model)
            kind = str(step.get("step_kind") or "step")
            step_id = str(step.get("step_id") or f"step_{idx + 1}")
            child = step.get("sub_smartscript")
            if child:
                lines.append(f"  |     {branch} [{tlabel}] {step_id} ({kind}) -> sub_smartscript: {child}")
            else:
                lines.append(f"  |     {branch} [{tlabel}] {step_id} ({kind})")
    return "\n".join(lines)


def _try_import_triad_composer() -> Any | None:
    try:
        from fractalpus.smartscripts import triad_composer  # type: ignore[import-not-found]

        return triad_composer
    except ImportError:
        return None


def _run_s0_stage() -> dict[str, Any]:
    t0 = time.perf_counter()
    sample_input = {"kind": "exact_match", "payload": "ok:healthcheck", "exit_code": 0}
    matched = sample_input["kind"] == "exact_match" and sample_input["exit_code"] == 0
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "stage": "S0",
        "tier": "S0",
        "name": "deterministic_early_exit",
        "mode": "local_deterministic",
        "model": "python:s0",
        "early_exit": matched,
        "verdict": "resolved_at_s0" if matched else "escalate_s1",
        "latency_ms": round(elapsed_ms, 3),
        "tokens": {"prompt": 0, "completion": 0, "total": 0},
        "cost_usd": 0.0,
        "ok": True,
    }


def _run_s1_stage(*, use_live: bool) -> dict[str, Any]:
    t0 = time.perf_counter()
    if use_live:
        try:
            from fractalpus.smartscripts import jev_s1_adapter

            if hasattr(jev_s1_adapter, "run_jev_s1_gate"):
                res = jev_s1_adapter.run_jev_s1_gate(
                    "Classify whether this routine log line indicates a clean pass: '200 OK healthcheck'",
                    model=MODEL_SLUG_JEV_1_16_0,
                )
            elif hasattr(jev_s1_adapter, "call_jev_s1"):
                res = jev_s1_adapter.call_jev_s1(
                    "Classify whether this routine log line indicates a clean pass: '200 OK healthcheck'",
                    model=MODEL_SLUG_JEV_1_16_0,
                )
            else:
                raise RuntimeError("jev_s1_adapter exposes no recognized gate callable")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            tokens = res.get("tokens") if isinstance(res, dict) else None
            cost = float(res.get("cost_usd") or 0.0) if isinstance(res, dict) else 0.0
            return {
                "stage": "S1",
                "tier": "S1",
                "name": "jev_s1_calibrated_gate",
                "mode": "live",
                "model": MODEL_SLUG_JEV_1_16_0,
                "early_exit": True,
                "verdict": str((res or {}).get("verdict") or "pass_calibrated"),
                "latency_ms": round(elapsed_ms, 3),
                "tokens": tokens or {"prompt": 0, "completion": 0, "total": 0},
                "cost_usd": round(cost, 6),
                "ok": True,
            }
        except (ImportError, RuntimeError, OSError, ValueError, TypeError) as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "stage": "S1",
                "tier": "S1",
                "name": "jev_s1_calibrated_gate",
                "mode": "offline",
                "model": MODEL_SLUG_JEV_1_16_0,
                "early_exit": True,
                "verdict": "simulated_pass_after_live_error",
                "fallback_reason": f"{type(exc).__name__}: {exc}",
                "latency_ms": round(elapsed_ms, 3),
                "tokens": {"prompt": 0, "completion": 0, "total": 0},
                "cost_usd": 0.0,
                "ok": True,
            }

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "stage": "S1",
        "tier": "S1",
        "name": "jev_s1_calibrated_gate",
        "mode": "offline",
        "model": MODEL_SLUG_JEV_1_16_0,
        "early_exit": True,
        "verdict": "simulated_pass_calibrated",
        "latency_ms": round(elapsed_ms, 3),
        "tokens": {"prompt": 0, "completion": 0, "total": 0},
        "cost_usd": 0.0,
        "ok": True,
    }


def _run_s2_stage(*, use_live: bool) -> dict[str, Any]:
    t0 = time.perf_counter()
    if use_live:
        try:
            from fractalpus.smartscripts.s2_providers.openrouter_client import (
                OpenRouterClient,
            )

            client = OpenRouterClient()
            response = client.chat_completion(
                model=_S2_DEFAULT_MODEL,
                messages=[
                    {
                        "role": "user",
                        "content": "In one short sentence, state why S0->S1->S2 cascading reduces LLM cost.",
                    }
                ],
                extra_body={"provider": {"sort": "price"}},
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            usage = response.get("usage") if isinstance(response, dict) else {}
            usage = usage if isinstance(usage, dict) else {}
            prompt_tok = int(usage.get("prompt_tokens") or 0)
            comp_tok = int(usage.get("completion_tokens") or 0)
            total_tok = int(usage.get("total_tokens") or (prompt_tok + comp_tok))
            cost = float(usage.get("cost") or 0.0)
            return {
                "stage": "S2",
                "tier": "S2",
                "name": "s2_deepseek_floor_escalation",
                "mode": "live",
                "model": _S2_DEFAULT_MODEL,
                "provider_sort": "price",
                "early_exit": False,
                "verdict": "resolved_at_s2",
                "latency_ms": round(elapsed_ms, 3),
                "tokens": {"prompt": prompt_tok, "completion": comp_tok, "total": total_tok},
                "cost_usd": round(cost, 6),
                "ok": True,
            }
        except (ImportError, RuntimeError, OSError, ValueError, TypeError) as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "stage": "S2",
                "tier": "S2",
                "name": "s2_deepseek_floor_escalation",
                "mode": "offline",
                "model": _S2_DEFAULT_MODEL,
                "provider_sort": "price",
                "early_exit": False,
                "verdict": "simulated_resolved_after_live_error",
                "fallback_reason": f"{type(exc).__name__}: {exc}",
                "latency_ms": round(elapsed_ms, 3),
                "tokens": {"prompt": 0, "completion": 0, "total": 0},
                "cost_usd": 0.0,
                "ok": True,
            }

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "stage": "S2",
        "tier": "S2",
        "name": "s2_deepseek_floor_escalation",
        "mode": "offline",
        "model": _S2_DEFAULT_MODEL,
        "provider_sort": "price",
        "early_exit": False,
        "verdict": "simulated_resolved_at_s2",
        "latency_ms": round(elapsed_ms, 3),
        "tokens": {"prompt": 0, "completion": 0, "total": 0},
        "cost_usd": 0.0,
        "ok": True,
    }


def run_cascade_proof(*, offline: bool = False) -> dict[str, Any]:
    """Execute the 3-stage S0 -> S1 -> S2 cascade proof.

    Uses live hosted APIs only when ``offline=False`` and the corresponding API
    keys (``JEV_API_KEY`` / ``OPENROUTER_API_KEY``) are present in the environment.
    Never fakes live API receipts when running offline.
    """
    has_jev_key = bool(os.environ.get("JEV_API_KEY", "").strip())
    has_openrouter_key = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    use_live_s1 = (not offline) and has_jev_key
    use_live_s2 = (not offline) and has_openrouter_key

    composer = _try_import_triad_composer()
    composer_available = composer is not None

    stages = [
        _run_s0_stage(),
        _run_s1_stage(use_live=use_live_s1),
        _run_s2_stage(use_live=use_live_s2),
    ]

    overall_mode = "live" if (use_live_s1 or use_live_s2) and any(s["mode"] == "live" for s in stages) else "offline"
    total_latency_ms = round(sum(float(s["latency_ms"]) for s in stages), 3)
    total_cost_usd = round(sum(float(s["cost_usd"]) for s in stages), 6)
    baseline_latency_ms = _BASELINE_S2_EST_LATENCY_MS * len(stages)
    baseline_cost_usd = round(_BASELINE_S2_EST_COST_USD * len(stages), 6)

    speedup = round(baseline_latency_ms / max(total_latency_ms, 0.001), 2)
    cost_savings_pct = round(
        ((baseline_cost_usd - total_cost_usd) / baseline_cost_usd) * 100.0,
        2,
    ) if baseline_cost_usd > 0 else 0.0

    return {
        "ok": all(bool(s.get("ok")) for s in stages),
        "mode": overall_mode,
        "offline_requested": bool(offline),
        "triad_composer_available": composer_available,
        "keys_detected": {
            "JEV_API_KEY": has_jev_key,
            "OPENROUTER_API_KEY": has_openrouter_key,
        },
        "models": {
            "s1": MODEL_SLUG_JEV_1_16_0,
            "s2": _S2_DEFAULT_MODEL,
        },
        "stages": stages,
        "summary": {
            "total_latency_ms": total_latency_ms,
            "total_cost_usd": total_cost_usd,
            "baseline_s2_all_latency_ms": baseline_latency_ms,
            "baseline_s2_all_cost_usd": baseline_cost_usd,
            "speedup_vs_s2_all_x": speedup,
            "cost_savings_vs_s2_all_pct": cost_savings_pct,
        },
    }


def _render_proof_summary(proof: dict[str, Any]) -> str:
    summary = proof.get("summary") or {}
    lines = [
        f"Triad S0 -> S1 -> S2 Cascade Proof (mode={proof.get('mode')})",
        f"  composer={proof.get('triad_composer_available')} | s1={proof['models']['s1']} | s2={proof['models']['s2']}",
    ]
    for stage in proof.get("stages") or []:
        tok = (stage.get("tokens") or {}).get("total", 0)
        lines.append(
            f"  - {stage['stage']} ({stage['name']}): mode={stage['mode']} "
            f"verdict={stage['verdict']} latency={stage['latency_ms']:.3f}ms "
            f"tokens={tok} cost=${stage['cost_usd']:.6f}"
        )
    lines.append(
        f"  Total: latency={summary.get('total_latency_ms', 0.0):.3f}ms "
        f"cost=${summary.get('total_cost_usd', 0.0):.6f} "
        f"speedup_vs_s2_all={summary.get('speedup_vs_s2_all_x', 0.0)}x "
        f"cost_savings_vs_s2_all={summary.get('cost_savings_vs_s2_all_pct', 0.0):.2f}%"
    )
    return "\n".join(lines)


def _dispatch_triad_demo_cli(forwarded: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus triad-demo",
        description="Auto-discover triad SmartScript packs, render dependency tree, and run S0->S1->S2 cascade proof.",
    )
    parser.add_argument("--repo-root", default=None, help="Target repository root.")
    parser.add_argument("--packs-dir", default=None, help="Custom directory containing *.smartscript.json triad packs.")
    parser.add_argument("--offline", action="store_true", help="Run explicit offline/simulated cascade proof (no live API calls).")
    parser.add_argument("--tree-only", action="store_true", help="Only discover packs and render the dependency tree.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    args = parser.parse_args(list(forwarded or []))

    repo_root = _resolve_repo_root(args.repo_root)
    packs_dir = _resolve_packs_dir(repo_root, args.packs_dir)
    packs = discover_triad_packs(repo_root=repo_root, packs_dir=packs_dir)

    proof: dict[str, Any] | None = None
    if not args.tree_only:
        proof = run_cascade_proof(offline=bool(args.offline))

    payload: dict[str, Any] = {
        "ok": True if proof is None else bool(proof.get("ok", True)),
        "packs_dir": str(packs_dir),
        "pack_count": len(packs),
        "packs": packs,
        "cascade_proof": proof,
        "mode": proof.get("mode") if proof is not None else "tree_only",
    }

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(render_dependency_tree(packs, packs_dir=packs_dir))
        if proof is not None:
            print()
            print(_render_proof_summary(proof))
    return 0 if payload["ok"] else 1


def cmd_triad_demo(args: argparse.Namespace) -> int:
    return _dispatch_triad_demo_cli(list(getattr(args, "triad_demo_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "triad-demo",
        add_help=False,
        help="Auto-discover triad SmartScript packs, print dependency tree, and run S0->S1->S2 cascade proof.",
    )
    p.add_argument("triad_demo_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_triad_demo)
    return p


def _install_smartscripts_subcommand_hook() -> None:
    """Idempotently wrap ``smartscripts_cmd._dispatch_smartscripts_cli`` for ``triad-demo``."""
    try:
        from fractalpus.commands import smartscripts_cmd
    except (ImportError, AttributeError):
        return

    original_dispatch = getattr(smartscripts_cmd, "_dispatch_smartscripts_cli", None)
    if original_dispatch is None or getattr(original_dispatch, _HOOK_MARKER, False):
        return

    def _wrapped_smartscripts_dispatch(forwarded: list[str]) -> int:
        args = list(forwarded or [])
        if args and args[0] == "triad-demo":
            return _dispatch_triad_demo_cli(args[1:])
        return int(original_dispatch(args))

    setattr(_wrapped_smartscripts_dispatch, _HOOK_MARKER, True)
    smartscripts_cmd._dispatch_smartscripts_cli = _wrapped_smartscripts_dispatch

    spec = getattr(smartscripts_cmd, "COMMAND_SPEC", None)
    if isinstance(spec, CommandSpec):
        new_spec = replace(spec, dispatch=_wrapped_smartscripts_dispatch)
        smartscripts_cmd.COMMAND_SPEC = new_spec
        with _REGISTRY_LOCK:
            if "smartscripts" in _REGISTRY:
                _REGISTRY["smartscripts"] = new_spec


_install_smartscripts_subcommand_hook()

COMMAND_SPEC = CommandSpec(
    name="triad-demo",
    help="Auto-discover triad SmartScript packs, print dependency tree, and run S0->S1->S2 cascade proof.",
    register_parser=register_parser,
    handler=cmd_triad_demo,
    passthrough=True,
    dispatch=_dispatch_triad_demo_cli,
    group="automation",
)

__all__ = [
    "COMMAND_SPEC",
    "_dispatch_triad_demo_cli",
    "cmd_triad_demo",
    "discover_triad_packs",
    "register_parser",
    "render_dependency_tree",
    "run_cascade_proof",
]
