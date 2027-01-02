"""Cellular dispatch handlers and lazy backend loaders for Fractalpus MCP server.

Extracts cohesive tool-handler dispatch cells from ``octopus_unified_tools.py``
and JSON-RPC method dispatch cells from ``server.py`` so importing or listing
MCP tool schemas never eagerly imports heavy backend providers.

Pure Python 3.10+ stdlib only at import time.
"""

from __future__ import annotations

import importlib
import inspect
import json
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tools import (
    MCPToolError,
    _json_safe,
    validate_safe_repo_path,
)

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

BRAIN_ACTIONS: dict[str, str] = {
    "profile": "octopus_brain_profile",
    "cycle": "octopus_brain_cycle",
    "rollback": "octopus_brain_rollback",
    "autophagy": "octopus_autophagy_report",
    "approve_tier_b": "octopus_approve_tier_b",
}

QUALITY_ACTIONS: dict[str, str] = {
    "reflex": "octopus_quality_reflex",
    "verify_capsule": "octopus_verify_proof_capsule",
    "causal_replay": "octopus_causal_replay",
}

MESH_ACTIONS: dict[str, str] = {
    "route_task": "octopus_route_task",
    "wire_dispatch": "octopus_wire_dispatch",
    "quorum_decide": "octopus_quorum_decide",
    "arena_eval": "octopus_arena_eval",
    "polyglot_onboard": "octopus_polyglot_onboard",
    "live_probes": "octopus_live_probes",
}


def error_response(
    req_id: Any, code: int, message: str, data: Any = None
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def result_response(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def safe_dict(payload: Any) -> dict[str, Any]:
    safe = _json_safe(payload)
    if not isinstance(safe, dict):
        safe = {"result": safe}
    json.dumps(safe)
    return safe


def read_repo_json(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_claude_s2_provider_id() -> str:
    """Lazily load ``ClaudeCodeProvider.provider_id`` only when invoked."""
    from fractalpus.smartscripts.s2_providers.claude_code import ClaudeCodeProvider

    return ClaudeCodeProvider.provider_id


def load_peer_sniper_flags(repo_root: Path) -> dict[str, bool]:
    """Read live ``peer_sniper_enabled`` and ``peer_reviewers.codex.enabled`` flags."""
    peer_sniper_enabled = False
    codex_enabled = False
    try:
        from fractalpus._paths import load_plugin_script

        cfg_loader = load_plugin_script("config_loader")
        if cfg_loader is not None:
            cfg = cfg_loader.load_config(repo_root)
            models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
            peer_sniper_enabled = bool(models.get("peer_sniper_enabled", False))
            pr = cfg_loader.resolve_peer_reviewers_config(cwd=repo_root, cfg=cfg)
            codex_cfg = pr.get("codex") if isinstance(pr.get("codex"), dict) else {}
            codex_enabled = bool(codex_cfg.get("enabled", False))
            return {
                "peer_sniper_enabled": peer_sniper_enabled,
                "codex_enabled": codex_enabled,
            }
    except Exception:  # noqa: BLE001, S110
        pass

    for cfg_path in (
        repo_root / "fractalpus.config.json",
        repo_root / ".ops" / "fractalpus.json",
    ):
        raw = read_repo_json(cfg_path)
        models = raw.get("models")
        if isinstance(models, dict) and "peer_sniper_enabled" in models:
            peer_sniper_enabled = bool(models.get("peer_sniper_enabled"))
        pr = raw.get("peer_reviewers")
        if isinstance(pr, dict):
            codex_cfg = pr.get("codex")
            if isinstance(codex_cfg, dict) and "enabled" in codex_cfg:
                codex_enabled = bool(codex_cfg.get("enabled"))
    return {
        "peer_sniper_enabled": peer_sniper_enabled,
        "codex_enabled": codex_enabled,
    }


def handle_octopus_census(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    raw_ops = args.get("ops_dir", ".ops")
    ops_path = validate_safe_repo_path(raw_ops, repo_root, allow_none=False)
    top_n = args.get("top_n", 10)
    if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1:
        raise MCPToolError("Field 'top_n' must be a positive integer.")
    compact = bool(args.get("compact", True))
    status_filter = args.get("status_filter")

    try:
        from fractalpus.octopus_ledger.census import (
            format_census_digest,
            run_organ_census,
        )
        from fractalpus.octopus_ledger.emitter import LEDGER_FILENAME
    except ImportError as exc:
        return {
            "ok": False,
            "available": False,
            "effective": 0,
            "error": f"octopus_ledger unavailable: {exc}",
        }

    ledger_path = validate_safe_repo_path(
        ops_path / LEDGER_FILENAME, repo_root, allow_none=False
    )
    report = run_organ_census(
        repo_root=repo_root,
        ledger_path=ledger_path,
        top_n=top_n,
        status_filter=str(status_filter) if status_filter else None,
    )
    if compact:
        banner = report.get("digest_banner") or format_census_digest(report)
        return safe_dict(
            {
                "ok": True,
                "repo_root": str(repo_root),
                "counts": report.get("counts"),
                "digest_banner": banner,
                "top_roi_organs": report.get("top_roi_organs", []),
                "autophagy_candidates": report.get("autophagy_candidates", []),
                "ledger_summary": report.get("ledger_summary"),
            }
        )
    return safe_dict(report)


def handle_wave_compile(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    mode = (
        str(args.get("mode", "plan" if "tasks" in args else "guards")).strip().lower()
    )
    if mode not in {"guards", "plan"}:
        raise MCPToolError("Field 'mode' must be 'guards' or 'plan'.")
    dry_run = bool(args.get("dry_run", False))
    ttl_days = args.get("ttl_days", 30)
    if isinstance(ttl_days, bool) or not isinstance(ttl_days, int) or ttl_days < 1:
        raise MCPToolError("Field 'ttl_days' must be a positive integer.")

    def invalid_plan(reason: str) -> dict[str, Any]:
        return {
            "ok": False,
            "mode": mode,
            "dry_run": dry_run,
            "effective": 0,
            "disjoint": False,
            "repo_root": str(repo_root),
            "tasks": [],
            "overlaps": [],
            "reason": reason,
        }

    if mode == "guards":
        if "tasks" in args:
            return invalid_plan("tasks require plan mode")
        try:
            from fractalpus.rsi_propose_cells.guard_compiler import compile_wave_guards
        except ImportError as exc:
            return {
                "ok": False,
                "available": False,
                "effective": 0,
                "error": f"guard_compiler unavailable: {exc}",
            }
        guards = compile_wave_guards(repo_root=repo_root, ttl_days=ttl_days)
        return safe_dict(
            {
                "ok": True,
                "mode": "guards",
                "dry_run": dry_run,
                "effective": 0 if dry_run else (1 if guards else 0),
                "repo_root": str(repo_root),
                "guards": guards,
                "count": len(guards),
            }
        )

    tasks = args.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return invalid_plan("no_tasks_supplied")
    try:
        from fractalpus.board_cells.glob_overlap import (
            globs_may_overlap as globs_intersect,
        )
        from fractalpus.board_cells.glob_overlap import (
            normalize_owned_glob as normalize_repo_glob,
        )
    except ImportError as exc:
        return {
            "ok": False,
            "available": False,
            "effective": 0,
            "error": f"wave_planner unavailable: {exc}",
        }

    normalized_tasks: list[dict[str, Any]] = []
    for idx, item in enumerate(tasks):
        if not isinstance(item, dict):
            return invalid_plan(f"tasks[{idx}] must be an object.")
        files = item.get("files")
        if not isinstance(files, list) or not files:
            return invalid_plan(f"tasks[{idx}].files must own at least one glob.")
        try:
            safe_files = [normalize_repo_glob(f) for f in files]
        except ValueError as exc:
            return invalid_plan(f"tasks[{idx}].files: {exc}")
        for f in files:
            validate_safe_repo_path(f, repo_root, allow_none=False)
        normalized_tasks.append(
            {
                "task_id": str(item.get("task_id") or f"task_{idx}"),
                "files": safe_files,
            }
        )

    overlaps: list[dict[str, Any]] = []
    for i in range(len(normalized_tasks)):
        for j in range(i + 1, len(normalized_tasks)):
            a, b = normalized_tasks[i], normalized_tasks[j]
            for fa in a["files"]:
                for fb in b["files"]:
                    if globs_intersect(fa, fb):
                        overlaps.append(
                            {
                                "task_a": a["task_id"],
                                "task_b": b["task_id"],
                                "file_a": fa,
                                "file_b": fb,
                            }
                        )
    return safe_dict(
        {
            "ok": len(overlaps) == 0,
            "mode": "plan",
            "dry_run": dry_run,
            "effective": 0 if dry_run or overlaps else 1,
            "repo_root": str(repo_root),
            "tasks": normalized_tasks,
            "overlaps": overlaps,
            "disjoint": len(overlaps) == 0,
        }
    )


def handle_blood_bench(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    compile_flag = bool(args.get("compile", False))
    verify_flag = bool(args.get("verify", False))
    record_ledger = bool(args.get("record_ledger", False))
    prune_cache = bool(args.get("prune_cache", False))
    dry_run = bool(args.get("dry_run", False))

    try:
        from fractalpus.native_blood_runner import discover_crates, run_blood_bench
    except ImportError as exc:
        return {
            "ok": False,
            "available": False,
            "effective": 0,
            "error": f"native_blood_runner unavailable: {exc}",
        }

    crates = discover_crates(repo_root)
    if dry_run:
        return safe_dict(
            {
                "ok": True,
                "dry_run": True,
                "effective": 0,
                "repo_root": str(repo_root),
                "crate_count": len(crates),
                "crates": [c.name for c in crates],
            }
        )
    if not crates:
        return safe_dict(
            {
                "ok": True,
                "status": "no_crates",
                "effective": 0,
                "repo_root": str(repo_root),
                "crate_count": 0,
                "crates": [],
            }
        )

    report = run_blood_bench(
        repo_root,
        compile=compile_flag,
        verify=verify_flag,
        record_ledger=record_ledger,
        prune_cache=prune_cache,
    )
    out = safe_dict(report)
    out["repo_root"] = str(repo_root)
    if int(out.get("crate_count", 0) or 0) == 0:
        out["effective"] = 0
    return out


def handle_octopus_brain(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    action = str(args.get("action", "profile")).strip().lower()
    target_tool = BRAIN_ACTIONS.get(action)
    if not target_tool:
        raise MCPToolError(
            f"Invalid octopus_brain action: {action!r}. Must be one of: {', '.join(sorted(BRAIN_ACTIONS))}."
        )
    params = args.get("params") or {}
    if not isinstance(params, dict):
        raise MCPToolError("Field 'params' must be a JSON object.")
    from fractalpus.mcp_server.octopus_brain_tools import call_octopus_brain_tool

    return call_octopus_brain_tool(target_tool, params, repo_root=repo_root)


def handle_octopus_quality(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    action = str(args.get("action", "reflex")).strip().lower()
    target_tool = QUALITY_ACTIONS.get(action)
    if not target_tool:
        raise MCPToolError(
            f"Invalid octopus_quality action: {action!r}. Must be one of: {', '.join(sorted(QUALITY_ACTIONS))}."
        )
    params = args.get("params") or {}
    if not isinstance(params, dict):
        raise MCPToolError("Field 'params' must be a JSON object.")
    from fractalpus.mcp_server.octopus_quality_tools import call_octopus_quality_tool

    return call_octopus_quality_tool(target_tool, params, repo_root=repo_root)


def handle_octopus_mesh(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    action = str(args.get("action", "live_probes")).strip().lower()
    target_tool = MESH_ACTIONS.get(action)
    if not target_tool:
        raise MCPToolError(
            f"Invalid octopus_mesh action: {action!r}. Must be one of: {', '.join(sorted(MESH_ACTIONS))}."
        )
    params = args.get("params") or {}
    if not isinstance(params, dict):
        raise MCPToolError("Field 'params' must be a JSON object.")
    from fractalpus.mcp_server.octopus_mesh_tools import call_octopus_mesh_tool

    return call_octopus_mesh_tool(target_tool, params, repo_root=repo_root)


def handle_astra_sniper(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    action = str(args.get("action", "status")).strip().lower()
    if action not in {"status", "dry_run", "audit"}:
        raise MCPToolError("Field 'action' must be one of: status, dry_run, audit.")

    provider = str(args.get("provider", "auto") or "auto").strip().lower()
    if provider not in {"auto", "claude-code", "codex"}:
        raise MCPToolError("Field 'provider' must be one of: auto, claude-code, codex.")

    flags = load_peer_sniper_flags(repo_root)
    enabled = bool(flags["peer_sniper_enabled"] or flags["codex_enabled"])

    portable = None
    codex_exe: str | None = None
    claude_portable = None
    claude_exe: str | None = None
    try:
        from fractalpus._paths import load_plugin_script

        portable = load_plugin_script("invoke_astra_portable")
        if portable is not None:
            try:
                codex_exe = str(portable.discover_codex_exe())
            except FileNotFoundError:
                codex_exe = None
        try:
            claude_portable = load_plugin_script("invoke_claude_portable")
            if claude_portable is not None:
                discover_claude = getattr(claude_portable, "discover_claude_exe", None)
                if callable(discover_claude):
                    try:
                        claude_exe = str(discover_claude())
                    except FileNotFoundError:
                        claude_exe = None
        except (ImportError, OSError, AttributeError, RuntimeError):
            claude_portable = None
    except Exception:  # noqa: BLE001
        portable = None

    if claude_exe is None:
        claude_exe = shutil.which("claude")

    selected_provider = provider
    if selected_provider == "auto":
        selected_provider = "codex" if (codex_exe or not claude_exe) else "claude-code"

    if action == "status":
        s2_provider_id = load_claude_s2_provider_id()
        if selected_provider == "claude-code":
            return safe_dict(
                {
                    "ok": True,
                    "action": "status",
                    "provider": "claude-code",
                    "available": bool(claude_portable is not None or claude_exe),
                    "codex_available": bool(codex_exe),
                    "codex_exe": codex_exe,
                    "claude_available": bool(claude_exe),
                    "claude_exe": claude_exe,
                    "claude_s2_provider": s2_provider_id,
                    "peer_sniper_enabled": flags["peer_sniper_enabled"],
                    "codex_enabled": flags["codex_enabled"],
                    "effective": 0 if not (enabled and claude_exe) else 1,
                    "repo_root": str(repo_root),
                }
            )
        return safe_dict(
            {
                "ok": True,
                "action": "status",
                "available": portable is not None,
                "codex_available": bool(codex_exe),
                "codex_exe": codex_exe,
                "claude_s2_provider": s2_provider_id,
                "peer_sniper_enabled": flags["peer_sniper_enabled"],
                "codex_enabled": flags["codex_enabled"],
                "effective": 0 if not (enabled and codex_exe) else 1,
                "repo_root": str(repo_root),
            }
        )

    prompt = str(args.get("prompt") or "").strip()
    if action == "dry_run":
        if selected_provider == "codex" and portable is not None and prompt:
            try:
                portable.validate_forbidden(
                    prompt,
                    [repo_root],
                    portable.load_forbidden_patterns(repo_root, policy_root=repo_root),
                )
            except ValueError as exc:
                raise MCPToolError(str(exc)) from exc
        if selected_provider == "claude-code":
            return safe_dict(
                {
                    "ok": True,
                    "action": "dry_run",
                    "provider": "claude-code",
                    "dry_run": True,
                    "skipped": True,
                    "effective": 0,
                    "codex_available": bool(codex_exe),
                    "claude_available": bool(claude_exe),
                    "peer_sniper_enabled": flags["peer_sniper_enabled"],
                    "codex_enabled": flags["codex_enabled"],
                    "prompt_len": len(prompt),
                    "repo_root": str(repo_root),
                }
            )
        return safe_dict(
            {
                "ok": True,
                "action": "dry_run",
                "dry_run": True,
                "skipped": True,
                "effective": 0,
                "codex_available": bool(codex_exe),
                "peer_sniper_enabled": flags["peer_sniper_enabled"],
                "codex_enabled": flags["codex_enabled"],
                "prompt_len": len(prompt),
                "repo_root": str(repo_root),
            }
        )

    # action == "audit": strictly fail-closed opt-in (zero unapproved spend).
    if not enabled:
        return safe_dict(
            {
                "ok": False,
                "action": "audit",
                "available": False,
                "skipped": True,
                "effective": 0,
                "reason": "peer_sniper_disabled_in_config",
                "peer_sniper_enabled": flags["peer_sniper_enabled"],
                "codex_enabled": flags["codex_enabled"],
                "repo_root": str(repo_root),
            }
        )
    if selected_provider == "claude-code":
        if not claude_exe and claude_portable is None:
            return safe_dict(
                {
                    "ok": False,
                    "action": "audit",
                    "provider": "claude-code",
                    "available": False,
                    "skipped": True,
                    "effective": 0,
                    "reason": "claude_cli_unavailable",
                    "repo_root": str(repo_root),
                }
            )
        if not prompt:
            raise MCPToolError(
                "Field 'prompt' is required for astra_sniper action='audit'."
            )
        from fractalpus.claude_pool import ClaudeMissionSpec, run_claude_pool

        effort = str(args.get("effort") or "medium").strip().lower()
        spec = ClaudeMissionSpec(
            slot=str(args.get("slot") or "mcp-audit"),
            mode="audit",
            cwd=".",
            prompt=prompt,
            effort=effort,
        )
        report = run_claude_pool([spec], repo_root=repo_root, dry_run=False)
        out = safe_dict(report)
        out.setdefault("provider", "claude-code")
        if not out.get("ok"):
            out["effective"] = 0
        return out

    if not codex_exe or portable is None:
        return safe_dict(
            {
                "ok": False,
                "action": "audit",
                "available": False,
                "skipped": True,
                "effective": 0,
                "reason": "codex_cli_unavailable",
                "repo_root": str(repo_root),
            }
        )
    if not prompt:
        raise MCPToolError("Field 'prompt' is required for astra_sniper action='audit'.")

    from fractalpus.astra_pool import AstraMissionSpec, run_astra_pool

    effort = str(args.get("effort") or "medium").strip().lower()
    spec = AstraMissionSpec(
        slot=str(args.get("slot") or "mcp-audit"),
        mode="audit",
        cwd=".",
        prompt=prompt,
        effort=effort,
    )
    report = run_astra_pool([spec], repo_root=repo_root, dry_run=False)
    out = safe_dict(report)
    if not out.get("ok"):
        out["effective"] = 0
    return out


def try_optional_organ(
    module_candidates: tuple[str, ...],
    organ_name: str,
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    """Lazily invoke an optional R51 organ, reporting ``available: false, effective: 0`` when absent."""
    mod = None
    for mod_name in module_candidates:
        try:
            mod = importlib.import_module(mod_name)
            break
        except ImportError:
            continue
    if mod is None:
        return {
            "ok": False,
            "available": False,
            "skipped": True,
            "effective": 0,
            "status": "INTEGRATION_GAP",
            "organ": organ_name,
            "reason": f"{organ_name}_module_unavailable",
            "repo_root": str(repo_root),
        }
    for fn_name in ("run_mcp_action", "run_report", "analyze", "status"):
        fn = getattr(mod, fn_name, None)
        if callable(fn):
            try:
                params = args.get("params", {})
                if not isinstance(params, dict) or "repo_root" in params:
                    raise ValueError(
                        "params must be an object without a repo_root override"
                    )
                signature = inspect.signature(fn)
                try:
                    bound = signature.bind(repo_root=repo_root, **params)
                except TypeError:
                    bound = signature.bind(repo_root, **params)
                res = fn(*bound.args, **bound.kwargs)
                out = safe_dict(res)
                out.setdefault("available", True)
                out.setdefault("organ", organ_name)
                return out
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "available": True,
                    "effective": 0,
                    "organ": organ_name,
                    "error": f"{type(exc).__name__}: {exc}",
                }
    return {
        "ok": False,
        "available": False,
        "skipped": True,
        "effective": 0,
        "organ": organ_name,
        "reason": f"{organ_name}_entrypoint_unavailable",
        "repo_root": str(repo_root),
    }


def has_explicit_override_module(
    candidates: tuple[str, ...],
    *,
    ignore_real_packages: tuple[str, ...] = (),
) -> bool:
    ignored = frozenset(ignore_real_packages)
    for name in candidates:
        if name not in sys.modules:
            continue
        mod = sys.modules[name]
        if name in ignored and mod is not None and getattr(mod, "__file__", None):
            continue
        return True
    return False


def handle_epistemic_tablets(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    overrides = ("fractalpus.epistemic_tablets", "fractalpus.epistemic.tablets")
    if has_explicit_override_module(overrides, ignore_real_packages=overrides):
        return try_optional_organ(overrides, "epistemic_tablets", args, repo_root)
    try:
        from fractalpus.epistemic.arrival_tablets import (
            default_arrival_tablets,
            run_arrival_tablets,
        )
    except ImportError:
        return {
            "ok": False,
            "available": False,
            "skipped": True,
            "effective": 0,
            "status": "INTEGRATION_GAP",
            "organ": "epistemic_tablets",
            "reason": "epistemic_tablets_module_unavailable",
            "repo_root": str(repo_root),
        }

    action = str(args.get("action") or "status").strip().lower()
    params = args.get("params") or {}
    if not isinstance(params, dict):
        raise MCPToolError("Field 'params' must be a JSON object.")

    if action in {"status", "list"}:
        tablets = default_arrival_tablets()
        return safe_dict(
            {
                "ok": True,
                "available": True,
                "organ": "epistemic_tablets",
                "module": "fractalpus.epistemic.arrival_tablets",
                "action": action,
                "effective": 0,
                "tablet_count": len(tablets),
                "tablets": [
                    {
                        "tablet_id": t.tablet_id,
                        "title": t.title,
                        "severity": t.severity,
                        "expiry_utc": t.expiry_utc,
                    }
                    for t in tablets
                ],
                "repo_root": str(repo_root),
            }
        )

    if action in {"run", "check", "verify"}:
        raw_files = params.get("files")
        target_paths: list[str] | None = None
        if raw_files is not None:
            if not isinstance(raw_files, list):
                raise MCPToolError(
                    "Field 'params.files' must be a list of repo-relative paths."
                )
            target_paths = [
                str(
                    validate_safe_repo_path(
                        f, repo_root, allow_none=False
                    ).relative_to(repo_root.resolve())
                )
                for f in raw_files
            ]
        raw_ids = params.get("tablet_ids")
        if raw_ids is not None and not isinstance(raw_ids, list):
            raise MCPToolError("Field 'params.tablet_ids' must be a list of tablet IDs.")
        if params.get("stats_path") is not None:
            raise MCPToolError(
                "Argument 'params.stats_path' is rejected on read-only epistemic_tablets."
            )
        report = run_arrival_tablets(
            repo_root,
            target_paths=target_paths,
            tablet_ids=raw_ids,
            stats_path=None,
        )
        out = safe_dict(report.to_dict())
        out.update(
            {
                "ok": report.verdict in ("CONFIRMED", "NO_TABLETS_YET"),
                "available": True,
                "organ": "epistemic_tablets",
                "module": "fractalpus.epistemic.arrival_tablets",
                "action": action,
                "repo_root": str(repo_root),
            }
        )
        if report.verdict == "NO_TABLETS_YET":
            out["status"] = "no_tablets_yet"
            out["effective"] = 0
        return out

    raise MCPToolError(
        f"Invalid epistemic_tablets action: {action!r}. Use status, list, run, check, or verify."
    )


def handle_reopen_radar(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    overrides = ("fractalpus.reopen_radar", "fractalpus.vitals.reopen_radar")
    if has_explicit_override_module(
        overrides, ignore_real_packages=("fractalpus.reopen_radar",)
    ):
        return try_optional_organ(overrides, "reopen_radar", args, repo_root)

    action = str(args.get("action") or "status").strip().lower()
    params = args.get("params") or {}
    if not isinstance(params, dict):
        raise MCPToolError("Field 'params' must be a JSON object.")

    effective_action = str(params.get("action") or action).strip().lower()
    raw_store_arg = params.get("store_path")
    has_explicit_radar_store = (
        isinstance(raw_store_arg, str)
        and Path(raw_store_arg).name == "reopen_radar.jsonl"
    )
    wants_radar_engine = (
        effective_action in {"evaluate", "register", "reopen"}
        or any(k in params for k in ("hypothesis_id", "metrics", "conditions"))
        or has_explicit_radar_store
        or (
            raw_store_arg is None
            and (repo_root / ".ops" / "reopen_radar.jsonl").is_file()
            and not (repo_root / ".ops" / "reopen_triggers.jsonl").is_file()
        )
    )
    if wants_radar_engine:
        return try_optional_organ(
            ("fractalpus.reopen_radar",), "reopen_radar", args, repo_root
        )

    try:
        from fractalpus.epistemic.reopen_triggers import ReopenTriggerRegistry
    except ImportError:
        return {
            "ok": False,
            "available": False,
            "skipped": True,
            "effective": 0,
            "status": "INTEGRATION_GAP",
            "organ": "reopen_radar",
            "reason": "reopen_radar_module_unavailable",
            "repo_root": str(repo_root),
        }

    raw_store = params.get("store_path", ".ops/reopen_triggers.jsonl")
    store_path = validate_safe_repo_path(raw_store, repo_root, allow_none=False)
    registry = ReopenTriggerRegistry(store_path)
    all_triggers = registry.list_all()
    open_triggers = registry.list_open()
    challenges = registry.list_challenges()
    evaluations = registry.list_evaluations()

    if action == "status":
        return safe_dict(
            {
                "ok": True,
                "available": True,
                "organ": "reopen_radar",
                "action": "status",
                "status": "ok" if store_path.is_file() else "empty_store",
                "effective": 0,
                "store_path": str(store_path),
                "total_count": len(all_triggers),
                "open_count": len(open_triggers),
                "challenge_count": len(challenges),
                "evaluation_count": len(evaluations),
                "open_decision_ids": [t.decision_id for t in open_triggers[:20]],
                "repo_root": str(repo_root),
            }
        )
    if action == "list":
        return safe_dict(
            {
                "ok": True,
                "available": True,
                "organ": "reopen_radar",
                "action": "list",
                "effective": 0,
                "triggers": [t.to_dict() for t in all_triggers],
                "open_count": len(open_triggers),
                "repo_root": str(repo_root),
            }
        )
    if action == "challenges":
        return safe_dict(
            {
                "ok": True,
                "available": True,
                "organ": "reopen_radar",
                "action": "challenges",
                "effective": 0,
                "challenges": [c.to_dict() for c in challenges],
                "challenge_count": len(challenges),
                "repo_root": str(repo_root),
            }
        )

    raise MCPToolError(
        f"Invalid reopen_radar action: {action!r}. Use status, list, or challenges."
    )


UNIFIED_DISPATCH_CELLS: dict[
    str, Callable[[dict[str, Any], Path], dict[str, Any]]
] = {
    "octopus_census": handle_octopus_census,
    "wave_compile": handle_wave_compile,
    "blood_bench": handle_blood_bench,
    "octopus_brain": handle_octopus_brain,
    "octopus_quality": handle_octopus_quality,
    "octopus_mesh": handle_octopus_mesh,
    "astra_sniper": handle_astra_sniper,
    "epistemic_tablets": handle_epistemic_tablets,
    "reopen_radar": handle_reopen_radar,
}


def dispatch_unified_tool(
    tool_name: str, args: dict[str, Any], repo_root: Path
) -> dict[str, Any]:
    """Dispatch a unified Octopus MCP tool call through its registered cell."""
    handler = UNIFIED_DISPATCH_CELLS.get(tool_name)
    if handler is None:
        raise MCPToolError(f"Unknown unified MCP tool: {tool_name!r}.")
    return handler(args, repo_root)


def dispatch_server_method(
    server: Any,
    req_id: Any,
    method: str,
    params: Any,
    *,
    negotiate_version_fn: Callable[[str | None], str],
    get_package_version_fn: Callable[[], str],
    filter_tools_fn: Callable[[list[dict[str, Any]], str], list[dict[str, Any]]],
    list_tools_fn: Callable[..., list[dict[str, Any]]],
    call_tool_fn: Callable[..., Any],
    list_resources_fn: Callable[..., list[dict[str, Any]]],
    read_resource_fn: Callable[..., Any],
    get_prompt_fn: Callable[..., Any],
    resource_error_cls: type[Exception],
    prompt_error_cls: type[Exception],
) -> dict[str, Any]:
    """Dispatch a JSON-RPC 2.0 request method for ``MCPServer``."""
    if method == "initialize":
        init_roots = server._extract_initialize_roots(params)
        if init_roots:
            server._update_client_roots(init_roots)
        requested_version = (
            params.get("protocolVersion") if isinstance(params, dict) else None
        )
        negotiated_version = negotiate_version_fn(requested_version)
        server.protocol_version = negotiated_version
        return result_response(
            req_id,
            {
                "protocolVersion": negotiated_version,
                "capabilities": {
                    "tools": {"listChanged": True},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {
                    "name": server.server_name,
                    "version": get_package_version_fn(),
                },
            },
        )

    if method == "roots/list":
        if isinstance(params, dict) and isinstance(params.get("roots"), list):
            server._update_client_roots(params["roots"])
        roots_out = server._client_roots or (
            [server.repo_root] if server.repo_root else []
        )
        return result_response(
            req_id,
            {"roots": [{"uri": p.as_uri(), "name": p.name} for p in roots_out]},
        )

    if method == "ping":
        return result_response(req_id, {})

    if method == "tools/list":
        tools_out = filter_tools_fn(
            list_tools_fn(repo_root=server.repo_root),
            server.profile,
        )
        server.write_live_manifest(force=False)
        return result_response(req_id, {"tools": tools_out})

    if method == "resources/list":
        server.repo_root = server._current_workspace()
        return result_response(
            req_id, {"resources": list_resources_fn(repo_root=server.repo_root)}
        )

    if method == "resources/read":
        if not isinstance(params, dict):
            return error_response(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "resources/read requires object params.",
            )
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            return error_response(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "resources/read requires string 'uri'.",
            )
        try:
            server.repo_root = server._current_workspace()
            return result_response(
                req_id, read_resource_fn(uri, repo_root=server.repo_root)
            )
        except resource_error_cls as exc:
            return error_response(req_id, JSONRPC_INVALID_PARAMS, str(exc))

    if method == "prompts/list":
        return result_response(req_id, {"prompts": []})

    if method == "prompts/get":
        if not isinstance(params, dict):
            return error_response(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "prompts/get requires object params.",
            )
        prompt_name = params.get("name")
        if not isinstance(prompt_name, str) or not prompt_name.strip():
            return error_response(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "prompts/get requires string 'name'.",
            )
        prompt_args = params.get("arguments")
        if prompt_args is not None and not isinstance(prompt_args, dict):
            return error_response(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "prompts/get 'arguments' must be an object.",
            )
        try:
            server.repo_root = server._current_workspace()
            return result_response(
                req_id,
                get_prompt_fn(
                    prompt_name, arguments=prompt_args, repo_root=server.repo_root
                ),
            )
        except prompt_error_cls as exc:
            return error_response(req_id, JSONRPC_INVALID_PARAMS, str(exc))

    if method == "tools/call":
        if not isinstance(params, dict):
            return error_response(
                req_id, JSONRPC_INVALID_PARAMS, "tools/call requires object params."
            )
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return error_response(
                req_id, JSONRPC_INVALID_PARAMS, "tools/call requires string 'name'."
            )
        tool_args = params.get("arguments")
        if tool_args is not None and not isinstance(tool_args, dict):
            return error_response(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "tools/call 'arguments' must be an object.",
            )
        try:
            if server._roots_failed:
                raise MCPToolError(
                    "Workspace roots unavailable. Refresh client roots before retrying."
                )
            if server._client_supports_roots and (
                not server.initialized
                or server._roots_dirty
                or server._pending_roots_req_id is not None
            ):
                raise MCPToolError(
                    "Workspace roots pending. Retry after roots/list completes."
                )
            server.repo_root = server._current_workspace()
            output = call_tool_fn(
                tool_name,
                tool_args or {},
                repo_root=server._explicit_repo_root,
                client_roots=server._client_roots,
            )
            server.write_live_manifest(force=False)
            return result_response(
                req_id,
                {
                    "content": [
                        {"type": "text", "text": json.dumps(output, sort_keys=True)}
                    ],
                    "isError": isinstance(output, dict)
                    and output.get("ok") is False,
                },
            )
        except MCPToolError as exc:
            return result_response(
                req_id,
                {
                    "content": [
                        {"type": "text", "text": json.dumps({"error": str(exc)})}
                    ],
                    "isError": True,
                },
            )
        except Exception as exc:  # noqa: BLE001
            return result_response(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": f"{type(exc).__name__}: {exc}"}
                            ),
                        }
                    ],
                    "isError": True,
                },
            )

    return error_response(
        req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: '{method}'."
    )
