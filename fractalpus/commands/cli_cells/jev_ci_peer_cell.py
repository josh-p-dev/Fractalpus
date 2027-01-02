"""CLI cell for Jev, CI, scar, route, capsule, specialization, RSI, v3 status/doctor/probes, and peer-review."""

from __future__ import annotations

import argparse
import inspect
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _import_fractalpus_module,
    _load_script_module,
    find_plugin_root,
)

PRIORITY = 100


def _pt_attr(name: str) -> Any:
    from fractalpus.commands.cli_cells import passthrough_cell

    return _cli_attr(name, getattr(passthrough_cell, name))


def cmd_jev_calibrate(args: argparse.Namespace) -> int:
    from fractalpus.jev_adapter import run_cli_jev_calibrate

    payload = run_cli_jev_calibrate(
        repo_root=Path.cwd(),
        receipts_path=getattr(args, "receipts", None),
        alpha=float(getattr(args, "alpha", 0.1)),
    )
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(
            f"jev calibrate ok={payload.get('ok')} "
            f"count={payload.get('count', '?')} "
            f"threshold={payload.get('threshold', '?')}"
        )
    return 0 if payload.get("ok") else 1


def cmd_jev_probe(args: argparse.Namespace) -> int:
    from fractalpus.jev_adapter import run_cli_jev_probe

    payload = run_cli_jev_probe(
        repo_root=Path.cwd(),
        mode=str(getattr(args, "mode", "text") or "text"),
        prompt=getattr(args, "prompt", None),
        image=getattr(args, "image", None),
        model=getattr(args, "model", None),
        receipts_path=getattr(args, "receipts", None),
    )
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(
            f"jev probe ok={payload.get('ok')} "
            f"mode={payload.get('mode', getattr(args, 'mode', 'text'))} "
            f"model={payload.get('model', getattr(args, 'model', ''))}"
        )
    return 0 if payload.get("ok") else 1


def cmd_eval(args: argparse.Namespace) -> int:
    from fractalpus.eval import standalone_ergonomics

    eval_args = list(getattr(args, "eval_args", None) or [])
    if getattr(args, "json", False) and "--json" not in eval_args:
        eval_args.append("--json")
    return int(standalone_ergonomics.main(eval_args))


def cmd_specialization(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "spec_command", "select")
    payload = {
        "ok": False,
        "subcommand": subcmd,
        "error": "fractalpus.specialization was archived in v5.5.0 (archive/frontier-2026-12-28).",
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else payload["error"])
    return 1


def cmd_rsi(args: argparse.Namespace) -> int:
    rsi_mod = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)("rsi.cli")
    return _pt_attr("_invoke_module_main_with_prog")(
        rsi_mod,
        rsi_mod.main,
        list(getattr(args, "rsi_args", []) or []),
        prog_label="fractalpus rsi",
    )


def cmd_v3_status(args: argparse.Namespace) -> int:
    sr_mod = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)("status_reader")
    payload = sr_mod.read_status(Path.cwd())
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        fmt = getattr(sr_mod, "format_v3_status_human", None) or sr_mod.format_dad
        print(fmt(payload))
    return 0


def cmd_v3_doctor(args: argparse.Namespace) -> int:
    from fractalpus.doctor import run_doctor

    payload = run_doctor(Path.cwd(), fix=bool(getattr(args, "fix", False)))
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"doctor ok={payload.get('ok', True)}")
    if isinstance(payload, dict) and "exit_code" in payload:
        return int(payload["exit_code"])
    return 0 if payload.get("ok", True) else 1


def cmd_live_probes(args: argparse.Namespace) -> int:
    from fractalpus.live_probes import run_live_probes

    kwargs: dict[str, Any] = {"include_network": bool(getattr(args, "live_network", False))}
    try:
        params = inspect.signature(run_live_probes).parameters
    except (TypeError, ValueError):
        params = {}
    if "command_name" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        kwargs["command_name"] = "fractalpus live-probes"
    payload = run_live_probes(**kwargs)
    if isinstance(payload, dict):
        payload["command"] = "fractalpus live-probes"
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"live-probes ok={payload.get('ok', True)}")
    return 0 if payload.get("ok", True) else 1


def cmd_jev_receipts(args: argparse.Namespace) -> int:
    return _pt_attr("_dispatch_script_main")(
        "jev_receipts",
        list(getattr(args, "receipts_args", []) or []),
        prog_label="fractalpus jev receipts",
        pass_argv=True,
    )


def cmd_scar_triage(args: argparse.Namespace) -> int:
    return _pt_attr("_dispatch_script_main")(
        "ci_failure_triage",
        list(getattr(args, "scar_args", []) or []),
        prog_label="fractalpus scar triage",
        pass_argv=True,
    )


def cmd_scar_draft_repro(args: argparse.Namespace) -> int:
    return _pt_attr("_dispatch_script_main")(
        "scar_harvester",
        list(getattr(args, "scar_args", []) or []),
        prog_label="fractalpus scar draft-repro",
        pass_argv=True,
    )


def cmd_route(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "route_command", "recommend")
    imp = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)
    if subcmd == "recommend":
        from fractalpus.routing.canonical_router import (
            CanonicalRouteRequest,
            build_default_router,
        )
        from fractalpus.routing.subscription_arbitrage import ArbitrageTaskSignal

        jf_mod = imp("jev_features")
        re_mod = imp("routing_economy")
        router = build_default_router()
        req = CanonicalRouteRequest(
            task=ArbitrageTaskSignal(
                task_id="cli_route_recommend",
                semantic_class="general_engineering",
            )
        )
        result = router.route(req)
        canonical_route = {
            "selected_substrate": result.decision.selected_substrate,
            "fallback_chain": list(result.decision.fallback_chain),
            "pricing_tier": result.decision.pricing_tier,
            "intelligence_source": result.decision.intelligence_source,
            "s0_capacity_count": result.s0_capacity_count,
            "s1_advisor_used": result.s1_advisor_used,
            "s2_gear": result.s2_gear,
            "layers_engaged": list(result.layers_engaged),
            "estimated_marginal_usd": result.decision.estimated_marginal_usd,
            "daily_budget_usd": result.decision.daily_budget_usd,
        }
        payload = {
            "ok": True,
            "subcommand": "recommend",
            "economy": re_mod.RoutingEconomy.__name__,
            "filter_fn": re_mod.filter_allowed_arms.__name__,
            "feature_fn": getattr(jf_mod, "extract_routing_feature_vector", jf_mod.extract_topology_features).__name__,
            "topology_fn": jf_mod.extract_topology_features.__name__,
            "canonical_route": canonical_route,
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
        else:
            print(
                f"route recommend ok={payload['ok']} "
                f"selected={canonical_route['selected_substrate']} "
                f"s0_capacities={canonical_route['s0_capacity_count']} "
                f"gear={canonical_route['s2_gear']}"
            )
    elif subcmd == "risk":
        from fractalpus.routing.thompson_bandit import score_diff_risk

        files = list(getattr(args, "files", None) or ())
        diff_text = getattr(args, "diff_text", None)
        risk = score_diff_risk(files, diff_text=diff_text)
        payload = {"ok": True, "subcommand": "risk", **risk}
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
        else:
            print(
                f"route risk ok={payload['ok']} "
                f"score={risk['risk_score']} "
                f"escalate={risk['escalate']} "
                f"target={risk['escalation_target']}"
            )
    else:
        bl_mod = imp("budget.ledger")
        payload = {
            "ok": True,
            "subcommand": subcmd,
            "ledger": bl_mod.BudgetLedger.__name__,
            "snapshot": bl_mod.BudgetSnapshot.__name__,
            "receipt": bl_mod.CommitReceipt.__name__,
            "reservation": bl_mod.ReservationHandle.__name__,
        }
        print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"route {subcmd} ok={payload['ok']}")
    return 0


def cmd_capsule(args: argparse.Namespace) -> int:
    sc_mod = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)("shift_capsule")
    payload = {
        "ok": True,
        "schema": sc_mod.ShiftCapsuleV1.__name__,
        "build_fn": sc_mod.build_shift_capsule.__name__,
        "verify_fn": sc_mod.verify_shift_capsule.__name__,
        "load_fn": sc_mod.load_shift_capsule.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"capsule ready schema={payload['schema']}")
    return 0


def cmd_ci_affected(args: argparse.Namespace) -> int:
    ic_mod = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)("incremental_ci")
    payload = {
        "ok": True,
        "discover_fn": ic_mod.discover_changed_files.__name__,
        "graph_fn": ic_mod.build_import_graph.__name__,
        "select_fn": ic_mod.select_affected_tests.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"ci affected ready select_fn={payload['select_fn']}")
    return 0


def cmd_ci_local_sub(args: argparse.Namespace) -> int:
    return _pt_attr("_dispatch_ci_local")(list(getattr(args, "ci_args", []) or []))


def cmd_ci_graph(args: argparse.Namespace) -> int:
    return _pt_attr("_dispatch_script_main")(
        "repo_graph",
        list(getattr(args, "ci_args", []) or []),
        prog_label="fractalpus ci graph",
        pass_argv=True,
    )


def cmd_specialization_propose(args: argparse.Namespace) -> int:
    mod = _cli_attr("_load_script_module", _load_script_module)("role_overlay")
    if mod is None:
        print(json.dumps({"ok": False, "error": "scripts/role_overlay.py is unavailable"}), file=sys.stderr)
        return 1
    payload = {
        "ok": True,
        "overlay": getattr(mod, "RoleOverlay", type(None)).__name__,
        "firewall": getattr(mod, "RoleBoundaryFirewall", type(None)).__name__,
        "validate_fn": "validate_overlay" if callable(getattr(mod, "validate_overlay", None)) else "",
        "compose_fn": "compose_overlay" if callable(getattr(mod, "compose_overlay", None)) else "",
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"specialization propose ready overlay={payload['overlay']}")
    return 0


def cmd_specialization_eval(args: argparse.Namespace) -> int:
    return _pt_attr("_dispatch_script_main")(
        "specialization_eval_arena",
        list(getattr(args, "spec_args", []) or []),
        prog_label="fractalpus specialization eval",
        pass_argv=True,
    )


def _load_peer_reviewer_module() -> Any | None:
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    return _cli_attr("_load_script_module", _load_script_module)("peer_reviewer", plugin_root=plugin_root)


def _peer_reviewer_unavailable(args: argparse.Namespace) -> int:
    payload = {"ok": False, "error": "peer_reviewer module is not available"}
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    else:
        print(payload["error"], file=sys.stderr)
    return 1


def cmd_peer_review_enable(args: argparse.Namespace) -> int:
    provider = getattr(args, "provider", None) or getattr(args, "harness", None)
    if not provider:
        err = "Specify a provider (e.g. 'fractalpus peer-review enable codex' or '--harness codex')."
        print(json.dumps({"ok": False, "error": err}, indent=2) if getattr(args, "json", False) else err, file=sys.stderr)
        return 2
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    mod = _cli_attr("_load_peer_reviewer_module", _load_peer_reviewer_module)()
    if mod is not None and callable(getattr(mod, "set_peer_reviewer_enabled", None)):
        result = mod.set_peer_reviewer_enabled(repo_dir, provider, True, model=args.model, effort=args.effort)
    elif provider == "claude-code":
        cfg_path = repo_dir / ".ops" / "fractalpus.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_data: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg_data = loaded
            except (OSError, ValueError):
                cfg_data = {}
        pr_sec = cfg_data.setdefault("peer_reviewers", {})
        if not isinstance(pr_sec, dict):
            pr_sec = {}
            cfg_data["peer_reviewers"] = pr_sec
        cc_sec = pr_sec.setdefault("claude_code", {})
        if not isinstance(cc_sec, dict):
            cc_sec = {}
            pr_sec["claude_code"] = cc_sec
        cc_sec["enabled"] = True
        cc_sec["cli"] = "claude"
        cc_sec["consent_granted"] = True
        if getattr(args, "model", None):
            cc_sec["default_model"] = args.model
        if getattr(args, "effort", None):
            cc_sec["effort"] = args.effort
        cfg_path.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
        result = {"ok": True, "provider": provider, "enabled": True, "config_path": str(cfg_path)}
    else:
        return _peer_reviewer_unavailable(args)
    print(json.dumps(result, indent=2) if getattr(args, "json", False) else f"Enabled peer reviewer '{provider}' in {repo_dir}")
    return 0 if result.get("ok", True) else 1


def cmd_peer_review_disable(args: argparse.Namespace) -> int:
    provider = getattr(args, "provider", None) or getattr(args, "harness", None)
    if not provider:
        err = "Specify a provider (e.g. 'fractalpus peer-review disable codex' or '--harness codex')."
        print(json.dumps({"ok": False, "error": err}, indent=2) if getattr(args, "json", False) else err, file=sys.stderr)
        return 2
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    mod = _cli_attr("_load_peer_reviewer_module", _load_peer_reviewer_module)()
    if mod is None or not callable(getattr(mod, "set_peer_reviewer_enabled", None)):
        return _peer_reviewer_unavailable(args)
    result = mod.set_peer_reviewer_enabled(repo_dir, provider, False)
    print(json.dumps(result, indent=2) if getattr(args, "json", False) else f"Disabled peer reviewer '{provider}' in {repo_dir}")
    return 0 if result.get("ok", True) else 1


def cmd_peer_review_explain(args: argparse.Namespace) -> int:
    from fractalpus.onboarding.consent_discovery import (
        CLAUDE_SNIPER_HOW,
        CLAUDE_SNIPER_WHAT,
        CLAUDE_SNIPER_WHY,
        discover_local_claude_cli,
        format_claude_sniper_what_how_why,
    )

    claude_path = discover_local_claude_cli()
    payload = {
        "ok": True,
        "provider": "claude-code",
        "what": CLAUDE_SNIPER_WHAT,
        "how": CLAUDE_SNIPER_HOW,
        "why": CLAUDE_SNIPER_WHY,
        "claude_cli_detected": bool(claude_path),
        "claude_cli_path": claude_path,
        "enable_command": "fractalpus peer-review enable claude-code",
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    else:
        print(format_claude_sniper_what_how_why())
        if claude_path:
            print(f"\nDetected local claude CLI: {claude_path}")
        print(f"Enable: {payload['enable_command']}")
    return 0


def cmd_peer_review_status(args: argparse.Namespace) -> int:
    from fractalpus.onboarding.consent_discovery import (
        _is_claude_sniper_enabled,
        discover_local_claude_cli,
    )

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    claude_path = discover_local_claude_cli()
    repo_cfg: dict[str, Any] = {}
    cfg_path = repo_dir / ".ops" / "fractalpus.json"
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                repo_cfg = loaded
        except (OSError, ValueError):
            repo_cfg = {}

    cc_enabled = _is_claude_sniper_enabled(repo_cfg)
    mod = _cli_attr("_load_peer_reviewer_module", _load_peer_reviewer_module)()
    if mod is not None and callable(getattr(mod, "detect_peer_reviewers", None)):
        result = mod.detect_peer_reviewers(cwd=repo_dir)
        if not isinstance(result, dict):
            result = {"ok": True, "providers": {}}
    else:
        result = {"ok": True, "providers": {}}

    providers = result.setdefault("providers", {})
    if not isinstance(providers, dict):
        providers = {}
        result["providers"] = providers
    cc_legacy = providers.pop("claude-code", None)
    cc_existing = providers.get("claude_code")
    cc_info: dict[str, Any] = {}
    if isinstance(cc_legacy, dict):
        cc_info.update(cc_legacy)
    if isinstance(cc_existing, dict):
        cc_info.update(cc_existing)
    cc_info.setdefault("enabled", cc_enabled)
    cc_info.setdefault("available", bool(claude_path))
    cc_info.setdefault("cli_available", bool(claude_path))
    cc_info.setdefault("effort", None)
    cc_info.setdefault("default_model", None)
    cc_info["binary_path"] = claude_path
    cc_info["consent_status"] = "granted" if cc_enabled else "unasked"
    cc_info["next_step"] = (
        "already enabled"
        if cc_enabled
        else "fractalpus peer-review enable claude-code"
    )
    providers["claude_code"] = cc_info

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        for name, info in providers.items():
            if isinstance(info, dict):
                extra = ""
                if name == "claude_code":
                    extra = (
                        f" binary={info.get('binary_path') or 'not-found'}"
                        f" consent={info.get('consent_status')}"
                        f" next='{info.get('next_step')}'"
                    )
                print(
                    f"{name:12s} enabled={bool(info.get('enabled'))} "
                    f"available={bool(info.get('available'))}{extra}"
                )
    return 0


def _read_json_dict_bom_safe(path: Path) -> dict[str, Any]:
    """Read a JSON object with UTF-8 BOM tolerance; return empty dict on failure."""
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _extract_banned_model_rules(configs: list[dict[str, Any]]) -> tuple[list[str], set[str]]:
    """Collect active banned model substrings and exact allow overrides."""
    banned: list[str] = []
    unbanned: set[str] = set()
    allow_overrides: set[str] = set()
    for cfg in configs:
        bm = cfg.get("banned_models")
        if isinstance(bm, list):
            for item in bm:
                if isinstance(item, str) and item.strip():
                    low = item.strip().lower()
                    if low not in banned:
                        banned.append(low)
        elif isinstance(bm, dict):
            for item in bm.get("universal_substrings") or []:
                if isinstance(item, str) and item.strip():
                    low = item.strip().lower()
                    if low not in banned:
                        banned.append(low)
            for item in bm.get("unban_substrings") or []:
                if isinstance(item, str) and item.strip():
                    unbanned.add(item.strip().lower())
            for item in bm.get("allow_overrides") or []:
                if isinstance(item, str) and item.strip():
                    allow_overrides.add(item.strip().lower())
    active = [item for item in banned if item not in unbanned]
    return active, allow_overrides


def _check_compiled_scar_guards(repo_dir: Path) -> dict[str, Any]:
    """Validate .ops/rsi/compiled_scar_guards.json health (missing | valid | corrupt)."""
    try:
        from fractalpus.memory_cells.cone_and_tablet_helpers import (
            DEFAULT_COMPILED_SCAR_GUARDS_RELPATH,
        )

        relpath = DEFAULT_COMPILED_SCAR_GUARDS_RELPATH
    except Exception:  # noqa: BLE001
        relpath = ".ops/rsi/compiled_scar_guards.json"

    target = repo_dir / relpath
    if not target.is_file():
        return {
            "name": "compiled_scar_guards",
            "status": "fail",
            "ok": False,
            "summary": f"missing ({relpath})",
            "details": {"path": relpath, "state": "missing", "count": 0, "active_count": 0},
            "remediation": f"Run 'fractalpus arena --compile-scars' to create {relpath}.",
        }

    try:
        parsed = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return {
            "name": "compiled_scar_guards",
            "status": "fail",
            "ok": False,
            "summary": f"corrupt JSON ({relpath})",
            "details": {
                "path": relpath,
                "state": "corrupt",
                "count": 0,
                "active_count": 0,
                "error": str(exc),
            },
            "remediation": (
                f"Delete or repair corrupt {relpath}, then run 'fractalpus arena --compile-scars'."
            ),
        }

    if isinstance(parsed, dict):
        raw_guards = parsed.get("guards")
        if not isinstance(raw_guards, list):
            return {
                "name": "compiled_scar_guards",
                "status": "fail",
                "ok": False,
                "summary": f"corrupt schema ({relpath}: expected 'guards' list)",
                "details": {"path": relpath, "state": "corrupt", "count": 0, "active_count": 0},
                "remediation": (
                    f"Delete or repair corrupt {relpath}, then run 'fractalpus arena --compile-scars'."
                ),
            }
    elif isinstance(parsed, list):
        raw_guards = parsed
    else:
        return {
            "name": "compiled_scar_guards",
            "status": "fail",
            "ok": False,
            "summary": f"corrupt schema ({relpath}: expected JSON object or array)",
            "details": {"path": relpath, "state": "corrupt", "count": 0, "active_count": 0},
            "remediation": (
                f"Delete or repair corrupt {relpath}, then run 'fractalpus arena --compile-scars'."
            ),
        }

    invalid_entries = sum(1 for entry in raw_guards if not isinstance(entry, dict))
    if invalid_entries > 0:
        return {
            "name": "compiled_scar_guards",
            "status": "fail",
            "ok": False,
            "summary": f"corrupt entries ({invalid_entries} non-object item(s) in {relpath})",
            "details": {
                "path": relpath,
                "state": "corrupt",
                "count": len(raw_guards),
                "invalid_entries": invalid_entries,
            },
            "remediation": (
                f"Delete or repair corrupt {relpath}, then run 'fractalpus arena --compile-scars'."
            ),
        }

    active_count = sum(1 for entry in raw_guards if entry.get("active") is not False)
    return {
        "name": "compiled_scar_guards",
        "status": "ok",
        "ok": True,
        "summary": f"valid ({len(raw_guards)} guard(s), {active_count} active)",
        "details": {
            "path": relpath,
            "state": "valid",
            "count": len(raw_guards),
            "active_count": active_count,
        },
        "remediation": "",
    }


def _build_peer_review_doctor_payload(repo_dir: Path) -> dict[str, Any]:
    """Run strictly offline, zero-network peer-review & arena readiness checks."""
    from fractalpus.onboarding.consent_discovery import discover_local_claude_cli

    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    plugin_cfg = _read_json_dict_bom_safe(plugin_root / "fractalpus.config.json")
    repo_root_cfg = _read_json_dict_bom_safe(repo_dir / "fractalpus.config.json")
    repo_ops_cfg = _read_json_dict_bom_safe(repo_dir / ".ops" / "fractalpus.json")

    checks: list[dict[str, Any]] = []

    # 1. Local CLI discovery (claude -p and codex)
    claude_path = discover_local_claude_cli() or shutil.which("claude")
    checks.append(
        {
            "name": "claude_cli",
            "status": "ok" if claude_path else "fail",
            "ok": bool(claude_path),
            "summary": f"found ({claude_path})" if claude_path else "missing ('claude' not found)",
            "details": {"cli": "claude", "binary_path": claude_path},
            "remediation": (
                ""
                if claude_path
                else "Install Claude Code CLI and add 'claude' to PATH (or set CLAUDE_CLI_PATH)."
            ),
        }
    )

    codex_path = shutil.which("codex")
    checks.append(
        {
            "name": "codex_cli",
            "status": "ok" if codex_path else "fail",
            "ok": bool(codex_path),
            "summary": f"found ({codex_path})" if codex_path else "missing ('codex' not found)",
            "details": {"cli": "codex", "binary_path": codex_path},
            "remediation": (
                ""
                if codex_path
                else "Install Codex CLI and ensure 'codex' is available on PATH."
            ),
        }
    )

    # 2. Read-only plan-mode safety defaults
    safety_issues: list[str] = []
    for label, cfg in (("fractalpus.config.json", repo_root_cfg), (".ops/fractalpus.json", repo_ops_cfg)):
        pr_sec = cfg.get("peer_reviewers")
        if not isinstance(pr_sec, dict):
            continue
        if pr_sec.get("read_only") is False:
            safety_issues.append(f"{label}: peer_reviewers.read_only is false")
        cc_sec = pr_sec.get("claude_code")
        if isinstance(cc_sec, dict):
            if cc_sec.get("read_only") is False:
                safety_issues.append(f"{label}: peer_reviewers.claude_code.read_only is false")
            if cc_sec.get("dangerously_skip_permissions") is True:
                safety_issues.append(
                    f"{label}: peer_reviewers.claude_code.dangerously_skip_permissions is true"
                )
            perm_mode = cc_sec.get("permission_mode", cc_sec.get("permission-mode"))
            if isinstance(perm_mode, str) and perm_mode.strip() and perm_mode.strip().lower() != "plan":
                safety_issues.append(
                    f"{label}: peer_reviewers.claude_code.permission_mode={perm_mode!r} (expected 'plan')"
                )
        cx_sec = pr_sec.get("codex")
        if isinstance(cx_sec, dict):
            if cx_sec.get("read_only") is False:
                safety_issues.append(f"{label}: peer_reviewers.codex.read_only is false")
            if cx_sec.get("dangerously_bypass_approvals_and_sandbox") is True:
                safety_issues.append(
                    f"{label}: peer_reviewers.codex.dangerously_bypass_approvals_and_sandbox is true"
                )
            sandbox_mode = cx_sec.get("sandbox")
            if (
                isinstance(sandbox_mode, str)
                and sandbox_mode.strip()
                and sandbox_mode.strip().lower() != "read-only"
            ):
                safety_issues.append(
                    f"{label}: peer_reviewers.codex.sandbox={sandbox_mode!r} (expected 'read-only')"
                )

    safety_ok = len(safety_issues) == 0
    checks.append(
        {
            "name": "read_only_plan_mode_safety",
            "status": "ok" if safety_ok else "fail",
            "ok": safety_ok,
            "summary": (
                "enforced (read-only plan-mode defaults active)"
                if safety_ok
                else f"unsafe override(s): {'; '.join(safety_issues)}"
            ),
            "details": {
                "claude_default_mode": "plan",
                "codex_default_sandbox": "read-only",
                "issues": safety_issues,
            },
            "remediation": (
                ""
                if safety_ok
                else (
                    "Set peer_reviewers safety defaults back to read-only plan mode "
                    "('permission_mode': 'plan', 'sandbox': 'read-only') in .ops/fractalpus.json."
                )
            ),
        }
    )

    # 3. banned_models isolation
    banned_substrings, allow_overrides = _extract_banned_model_rules(
        [plugin_cfg, repo_root_cfg, repo_ops_cfg]
    )
    banned_violations: list[dict[str, str]] = []
    for label, cfg in (("fractalpus.config.json", repo_root_cfg), (".ops/fractalpus.json", repo_ops_cfg)):
        pr_sec = cfg.get("peer_reviewers")
        if not isinstance(pr_sec, dict):
            continue
        for provider_key in ("claude_code", "codex"):
            prov_sec = pr_sec.get(provider_key)
            if not isinstance(prov_sec, dict):
                continue
            model_val = prov_sec.get("default_model")
            if not isinstance(model_val, str) or not model_val.strip():
                continue
            model_low = model_val.strip().lower()
            if model_low in allow_overrides:
                continue
            matched = next((sub for sub in banned_substrings if sub in model_low), None)
            if matched:
                banned_violations.append(
                    {
                        "source": label,
                        "provider": provider_key,
                        "model": model_val.strip(),
                        "matched_substring": matched,
                    }
                )

    bm_ok = len(banned_violations) == 0
    if bm_ok:
        bm_summary = f"isolated ({len(banned_substrings)} rule(s), 0 violation(s))"
        bm_remediation = ""
    else:
        first = banned_violations[0]
        bm_summary = (
            f"violation: {first['provider']}.default_model={first['model']!r} "
            f"matches banned '{first['matched_substring']}'"
        )
        bm_remediation = (
            "Remove the banned default_model from peer_reviewers in .ops/fractalpus.json "
            "or leave it unset."
        )
    checks.append(
        {
            "name": "banned_models_isolation",
            "status": "ok" if bm_ok else "fail",
            "ok": bm_ok,
            "summary": bm_summary,
            "details": {
                "banned_rules_count": len(banned_substrings),
                "violations": banned_violations,
            },
            "remediation": bm_remediation,
        }
    )

    # 4. compiled_scar_guards.json arena health
    checks.append(_check_compiled_scar_guards(repo_dir))

    passed = sum(1 for c in checks if c["ok"])
    total = len(checks)
    overall_ok = passed == total
    remediations = [c["remediation"] for c in checks if c.get("remediation")]
    verdict = "READY" if overall_ok else "NEEDS ATTENTION"
    summary = f"Peer-review readiness: {verdict} ({passed}/{total} checks passed)"
    return {
        "ok": overall_ok,
        "command": "fractalpus peer-review doctor",
        "repo_root": str(repo_dir),
        "offline": True,
        "checks": checks,
        "remediation": remediations,
        "summary": summary,
    }


def cmd_peer_review_doctor(args: argparse.Namespace) -> int:
    """Run offline, zero-network diagnostics for cross-family peer review & arena readiness."""
    repo_dir = Path(args.repo).expanduser().resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    payload = _build_peer_review_doctor_payload(repo_dir)
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    else:
        print(payload["summary"])
        for check in payload["checks"]:
            badge = "[OK]" if check["ok"] else "[FAIL]"
            print(f"{badge:6s} {check['name']}: {check['summary']}")
            if check.get("remediation"):
                print(f"       Fix: {check['remediation']}")
    return 0 if payload["ok"] else 1


def cmd_peer_review_run(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    mod = _cli_attr("_load_peer_reviewer_module", _load_peer_reviewer_module)()
    if mod is None or not callable(getattr(mod, "run_peer_review", None)):
        return _peer_reviewer_unavailable(args)
    result = mod.run_peer_review(
        cwd=repo_dir, provider=args.provider, model=args.model, effort=args.effort,
        scope=args.scope, prompt=args.prompt, pr=args.pr, base=args.base,
        force=bool(args.force), dry_run=bool(args.dry_run),
    )
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        summary = result.get("summary") or result.get("output") or result.get("error") or ""
        if summary:
            print(summary)
    return 0 if result.get("ok", True) else 1


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    if len(raw_argv) >= 2 and raw_argv[0] == "eval" and raw_argv[1] in {"init", "run", "harvest", "--help", "-h"}:
        return int(cmd_eval(argparse.Namespace(eval_args=raw_argv[1:])))
    if len(raw_argv) >= 2 and raw_argv[0] == "jev" and raw_argv[1] == "receipts":
        return int(cmd_jev_receipts(argparse.Namespace(receipts_args=raw_argv[2:])))
    if len(raw_argv) >= 2 and raw_argv[0] == "scar" and raw_argv[1] == "triage":
        return int(cmd_scar_triage(argparse.Namespace(scar_args=raw_argv[2:])))
    if len(raw_argv) >= 2 and raw_argv[0] == "scar" and raw_argv[1] == "draft-repro":
        return int(cmd_scar_draft_repro(argparse.Namespace(scar_args=raw_argv[2:])))
    if len(raw_argv) >= 2 and raw_argv[0] == "ci" and raw_argv[1] == "local":
        return int(cmd_ci_local_sub(argparse.Namespace(ci_args=raw_argv[2:])))
    if len(raw_argv) >= 2 and raw_argv[0] == "ci" and raw_argv[1] == "graph":
        return int(cmd_ci_graph(argparse.Namespace(ci_args=raw_argv[2:])))
    if len(raw_argv) >= 2 and raw_argv[0] == "specialization" and raw_argv[1] == "eval":
        return int(cmd_specialization_eval(argparse.Namespace(spec_args=raw_argv[2:])))
    if raw_argv and raw_argv[0] == "rsi":
        return int(cmd_rsi(argparse.Namespace(rsi_args=raw_argv[1:])))
    return None


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    skip = set(skip_cmds or ())
    if "peer-review" not in skip:
        p_pr = subparsers.add_parser("peer-review", help="Configure and run external cross-family peer reviewers.")
        pr_sub = p_pr.add_subparsers(dest="peer_review_command", required=True)
        p_pr_en = pr_sub.add_parser("enable", help="Enable a peer reviewer provider in .ops/fractalpus.json.")
        p_pr_en.add_argument("provider", nargs="?", default=None, choices=["claude-code", "codex"], help="Peer reviewer provider.")
        p_pr_en.add_argument("--harness", dest="harness", default=None, choices=["claude-code", "codex"], help="Alias for provider.")
        p_pr_en.add_argument("--model", default=None, help="Optional default model override.")
        p_pr_en.add_argument("--effort", default=None, help="Optional default effort override.")
        p_pr_en.add_argument("--repo", default=None, help="Target repository directory (default: cwd).")
        p_pr_en.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_pr_en.set_defaults(func=cmd_peer_review_enable)
        p_pr_dis = pr_sub.add_parser("disable", help="Disable a peer reviewer provider in .ops/fractalpus.json.")
        p_pr_dis.add_argument("provider", nargs="?", default=None, choices=["claude-code", "codex"], help="Peer reviewer provider.")
        p_pr_dis.add_argument("--harness", dest="harness", default=None, choices=["claude-code", "codex"], help="Alias for provider.")
        p_pr_dis.add_argument("--repo", default=None, help="Target repository directory (default: cwd).")
        p_pr_dis.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_pr_dis.set_defaults(func=cmd_peer_review_disable)
        p_pr_st = pr_sub.add_parser("status", help="Show peer reviewer configuration and CLI availability.")
        p_pr_st.add_argument("--repo", default=None, help="Target repository directory (default: cwd).")
        p_pr_st.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_pr_st.set_defaults(func=cmd_peer_review_status)
        p_pr_ex = pr_sub.add_parser("explain", help="Explain WHAT, HOW, and WHY for claude -p cross-family peer review.")
        p_pr_ex.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_pr_ex.set_defaults(func=cmd_peer_review_explain)
        p_pr_doc = pr_sub.add_parser(
            "doctor",
            help="Run offline read-only readiness checks for cross-family peer review and arena.",
        )
        p_pr_doc.add_argument("--repo", default=None, help="Target repository directory (default: cwd).")
        p_pr_doc.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_pr_doc.set_defaults(func=cmd_peer_review_doctor)
        p_pr_run = pr_sub.add_parser("run", help="Run an external cross-family peer review.")
        p_pr_run.add_argument("--provider", choices=["auto", "claude-code", "codex"], default="auto", help="Provider.")
        p_pr_run.add_argument("--model", default=None, help="Model override.")
        p_pr_run.add_argument("--effort", choices=["auto", "low", "medium", "high", "xhigh"], default="auto", help="Reasoning effort.")
        p_pr_run.add_argument("--scope", choices=["pr", "plan", "forensics", "diff"], default="pr", help="Review scope.")
        p_pr_run.add_argument("--prompt", default=None, help="Custom review prompt.")
        p_pr_run.add_argument("--pr", default=None, help="PR number or URL.")
        p_pr_run.add_argument("--base", default=None, help="Base branch/ref for diff.")
        p_pr_run.add_argument("--force", action="store_true", help="Run even if disabled in config.")
        p_pr_run.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview command without running.")
        p_pr_run.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_pr_run.add_argument("--repo", default=None, help="Target repository directory (default: cwd).")
        p_pr_run.set_defaults(func=cmd_peer_review_run)

    if "jev" not in skip:
        p_jev = subparsers.add_parser("jev", help="Jev calibration and conformal gate commands.")
        jev_sub = p_jev.add_subparsers(dest="jev_command", required=True)
        p_jev_cal = jev_sub.add_parser("calibrate", help="Run conformal gate calibration check.")
        p_jev_cal.add_argument("--receipts", default=None, help="Optional receipts JSONL path.")
        p_jev_cal.add_argument("--alpha", type=float, default=0.1, help="Miscoverage rate alpha (default: 0.1).")
        p_jev_cal.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_jev_cal.set_defaults(func=cmd_jev_calibrate)
        p_jev_probe = jev_sub.add_parser("probe", help="Run a live Jev text or vision probe with receipt logging.")
        p_jev_probe.add_argument("--mode", choices=("text", "vision"), default="text", help="Probe mode (text or vision).")
        p_jev_probe.add_argument("--prompt", default=None, help="Optional prompt text.")
        p_jev_probe.add_argument("--image", default=None, help="Optional image path for vision probe.")
        p_jev_probe.add_argument("--model", default=None, help="Optional model identifier.")
        p_jev_probe.add_argument("--receipts", default=None, help="Optional receipts JSONL path.")
        p_jev_probe.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_jev_probe.set_defaults(func=cmd_jev_probe)
        p_jev_rec = jev_sub.add_parser("receipts", add_help=False, help="Forward commands to scripts/jev_receipts.py.")
        p_jev_rec.add_argument("receipts_args", nargs=argparse.REMAINDER)
        p_jev_rec.set_defaults(func=cmd_jev_receipts)

    if "eval" not in skip:
        p_eval = subparsers.add_parser(
            "eval",
            add_help=False,
            help="Standalone eval ergonomics harness (init | run | harvest).",
        )
        p_eval.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_eval.add_argument("eval_args", nargs=argparse.REMAINDER)
        p_eval.set_defaults(func=cmd_eval)

    if "specialization" not in skip:
        p_spec = subparsers.add_parser("specialization", help="Specialization selector and topology ledger.")
        spec_sub = p_spec.add_subparsers(dest="spec_command", required=True)
        p_spec_sel = spec_sub.add_parser("select", help="Select specialist overlay.")
        p_spec_sel.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_spec_sel.set_defaults(func=cmd_specialization)
        p_spec_sc = spec_sub.add_parser("scorecard", help="Read topology ledger scorecard.")
        p_spec_sc.add_argument("--ledger", default=None, help="Optional topology ledger JSONL path.")
        p_spec_sc.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_spec_sc.set_defaults(func=cmd_specialization)
        p_spec_prop = spec_sub.add_parser("propose", help="Inspect role overlay proposal API via scripts/role_overlay.py.")
        p_spec_prop.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_spec_prop.set_defaults(func=cmd_specialization_propose)
        p_spec_eval = spec_sub.add_parser("eval", add_help=False, help="Forward commands to scripts/specialization_eval_arena.py.")
        p_spec_eval.add_argument("spec_args", nargs=argparse.REMAINDER)
        p_spec_eval.set_defaults(func=cmd_specialization_eval)

    if "scar" not in skip:
        p_scar = subparsers.add_parser("scar", help="CI failure triage and scar harvester commands.")
        scar_sub = p_scar.add_subparsers(dest="scar_command", required=True)
        p_scar_tr = scar_sub.add_parser("triage", add_help=False, help="Forward commands to scripts/ci_failure_triage.py.")
        p_scar_tr.add_argument("scar_args", nargs=argparse.REMAINDER)
        p_scar_tr.set_defaults(func=cmd_scar_triage)
        p_scar_dr = scar_sub.add_parser("draft-repro", add_help=False, help="Forward commands to scripts/scar_harvester.py.")
        p_scar_dr.add_argument("scar_args", nargs=argparse.REMAINDER)
        p_scar_dr.set_defaults(func=cmd_scar_draft_repro)

    if "route" not in skip:
        p_route = subparsers.add_parser("route", help="Adaptive routing economy, budget ledger, and feature extraction.")
        route_sub = p_route.add_subparsers(dest="route_command", required=True)
        for name, help_text in (
            ("recommend", "Inspect routing economy and feature extraction APIs."),
            ("risk", "Score diff risk for routing escalation."),
            ("ledger", "Inspect budget ledger APIs."),
            ("budget", "Inspect budget reservation and commit APIs."),
        ):
            p_sub = route_sub.add_parser(name, help=help_text)
            if name == "risk":
                p_sub.add_argument(
                    "--files",
                    nargs="*",
                    default=[],
                    help="Changed file paths to score for routing risk.",
                )
                p_sub.add_argument(
                    "--diff-text",
                    default=None,
                    help="Optional unified diff text for risk pattern scanning.",
                )
            p_sub.add_argument("--json", action="store_true", help="Emit JSON output.")
            p_sub.set_defaults(func=cmd_route)

    if "capsule" not in skip:
        p_cap = subparsers.add_parser("capsule", help="Shift capsule build/verify APIs via fractalpus.shift_capsule.")
        p_cap.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_cap.set_defaults(func=cmd_capsule)

    if "ci" not in skip:
        p_ci = subparsers.add_parser("ci", help="Incremental CI, local CI runner, and repo dependency graph.")
        ci_sub = p_ci.add_subparsers(dest="ci_command", required=True)
        p_ci_aff = ci_sub.add_parser("affected", help="Inspect incremental CI affected test selection APIs.")
        p_ci_aff.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_ci_aff.set_defaults(func=cmd_ci_affected)
        p_ci_loc = ci_sub.add_parser("local", add_help=False, help="Forward commands to fractalpus.ci_local.")
        p_ci_loc.add_argument("ci_args", nargs=argparse.REMAINDER)
        p_ci_loc.set_defaults(func=cmd_ci_local_sub)
        p_ci_gr = ci_sub.add_parser("graph", add_help=False, help="Forward commands to scripts/repo_graph.py.")
        p_ci_gr.add_argument("ci_args", nargs=argparse.REMAINDER)
        p_ci_gr.set_defaults(func=cmd_ci_graph)

    if "rsi" not in skip:
        p_rsi = subparsers.add_parser("rsi", add_help=False, help="Forward commands to fractalpus.rsi.cli.")
        p_rsi.add_argument("rsi_args", nargs=argparse.REMAINDER)
        p_rsi.set_defaults(func=cmd_rsi)

    if "v3-status" not in skip:
        p_v3s = subparsers.add_parser("v3-status", help="Fast v3 status via fractalpus.status_reader.")
        p_v3s.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_v3s.set_defaults(func=cmd_v3_status)

    if "v3-doctor" not in skip:
        p_v3d = subparsers.add_parser("v3-doctor", help="v3 diagnostics via fractalpus.doctor.")
        p_v3d.add_argument("--fix", action="store_true", help="Apply safe auto-fixes.")
        p_v3d.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_v3d.set_defaults(func=cmd_v3_doctor)

    if "live-probes" not in skip:
        p_v3p = subparsers.add_parser("live-probes", help="Run live capability probes via fractalpus.live_probes.")
        p_v3p.add_argument("--live-network", "--include-network", dest="live_network", action="store_true", help="Include live network capability probes.")
        p_v3p.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_v3p.set_defaults(func=cmd_live_probes)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_jev_calibrate", "cmd_jev_probe", "cmd_eval", "cmd_specialization",
    "cmd_rsi", "cmd_v3_status", "cmd_v3_doctor", "cmd_live_probes",
    "cmd_jev_receipts", "cmd_scar_triage", "cmd_scar_draft_repro", "cmd_route",
    "cmd_capsule", "cmd_ci_affected", "cmd_ci_local_sub", "cmd_ci_graph",
    "cmd_specialization_propose", "cmd_specialization_eval",
    "_load_peer_reviewer_module", "cmd_peer_review_enable",
    "cmd_peer_review_disable", "cmd_peer_review_explain",
    "cmd_peer_review_status", "cmd_peer_review_doctor", "cmd_peer_review_run",
)
