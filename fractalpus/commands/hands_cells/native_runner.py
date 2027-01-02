"""Native ``ghost-hands-cli`` runner, authorization, kill-switch, and telemetry helpers."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.commands._shared import get_cli_module
from fractalpus.commands.hands_cells.preflight_errors import (
    enrich_receipt_with_remediation,
    format_preflight_error_human,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_build_outcome_record as _gh_build_outcome_record,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_get_caller_tier as _gh_get_caller_tier,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_hwnd_is_allowlisted as _gh_hwnd_is_allowlisted,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_parse_daemon_addr as _gh_parse_daemon_addr,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_parse_json_stdout as _gh_parse_json_stdout,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_resolve_path as _gh_resolve_path,
)

GH_BUILD_HINT = (
    "cargo build --manifest-path crates/fractalpus-ghost-hands/Cargo.toml "
    "--release --features windows_live --bin ghost-hands-cli"
)
GH_TELEMETRY_COMMANDS = frozenset({"operator", "capture", "probe", "topology"})
GH_KILL_SWITCH_GATED_COMMANDS = frozenset({"operator", "capture", "probe", "topology"})
GH_LIVE_COMMANDS = frozenset({"operator", "capture", "probe", "topology"})
GH_KILL_SWITCH_ENV_VAR = "FRACTALPUS_GHOST_HANDS_KILL_SWITCH"
GH_KILL_SWITCH_TRUE_VALUES = frozenset({"1", "true", "TRUE"})
GH_DAEMON_ADDR_ENV_VAR = "FRACTALPUS_GHOST_HANDS_DAEMON_ADDR"


def gh_discover_repo_root(start: Path) -> Path:
    cli = get_cli_module()
    plugin_root = cli.find_plugin_root()
    config_loader = cli._load_script_module("config_loader", plugin_root=plugin_root)
    if config_loader is not None:
        fn = getattr(config_loader, "find_repo_root", None)
        if callable(fn):
            try:
                found = fn(start)
                if found is not None:
                    return Path(found).resolve()
            except Exception:  # noqa: BLE001, S110
                pass
    for anc in (start, *start.parents):
        if (anc / ".ops").is_dir() or (anc / ".git").exists():
            return anc
    return start


def gh_is_kill_switch_engaged(ks_path: Path) -> bool:
    if os.environ.get(GH_KILL_SWITCH_ENV_VAR, "") in GH_KILL_SWITCH_TRUE_VALUES:
        return True
    return ks_path.exists()


def gh_check_authorization(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    command: str,
) -> str | None:
    if command not in GH_LIVE_COMMANDS:
        return None
    if not ctx.get("enabled", False):
        return "ghost_hands_disabled"

    allowed_tiers = [str(t).strip().upper() for t in ctx.get("allowed_tiers", []) if str(t).strip()]
    if not allowed_tiers:
        return "tier_not_allowed"
    caller_tier = _gh_get_caller_tier()
    if caller_tier is not None and caller_tier not in allowed_tiers:
        return "tier_not_allowed"

    hwnd_allowlist: list[str] = list(ctx.get("hwnd_allowlist") or [])
    raw_hwnd = getattr(args, "hwnd", None)

    if command == "capture":
        target = str(raw_hwnd if raw_hwnd is not None else "owned-demo")
        if not _gh_hwnd_is_allowlisted(target, hwnd_allowlist):
            return "target_not_allowlisted"
    elif command == "operator":
        owned_demo = bool(getattr(args, "owned_window_demo", False))
        if raw_hwnd is not None:
            if not _gh_hwnd_is_allowlisted(str(raw_hwnd), hwnd_allowlist):
                return "target_not_allowlisted"
        elif not owned_demo:
            return "target_not_allowlisted"
    elif command == "probe" and raw_hwnd is not None and not _gh_hwnd_is_allowlisted(str(raw_hwnd), hwnd_allowlist):
        return "target_not_allowlisted"

    return None


def gh_load_context(args: argparse.Namespace) -> dict[str, Any]:
    cli = get_cli_module()
    raw_repo = getattr(args, "gh_repo_root", None)
    repo_root = (
        Path(raw_repo).expanduser().resolve()
        if raw_repo
        else gh_discover_repo_root(Path.cwd().resolve())
    )
    raw_cfg = getattr(args, "gh_config", None)
    cfg_path = Path(raw_cfg).expanduser().resolve() if raw_cfg else None

    loaded = cli._try_load_config_module(repo_dir=repo_root, config_path=cfg_path)
    if not isinstance(loaded, dict):
        loaded = cli._load_base_config(cli.find_plugin_root())
        if cfg_path is not None and cfg_path.is_file():
            loaded = cli._deep_merge(loaded, cli._read_json(cfg_path))
    fallback_root = cli._FALLBACK_DEFAULT_CONFIG
    defaults = dict(
        fallback_root.get("ghost_hands")
        or {
            "enabled": True,
            "kill_switch_path": ".ops/ghost_hands_kill_switch",
            "max_lease_ttl_sec": 3600,
            "allowed_tiers": ["L0", "L1", "L2", "L3"],
            "hwnd_allowlist": [],
            "process_allowlist": [],
            "outcomes_log_path": ".ops/ghost_hands_outcomes.jsonl",
        }
    )
    raw_gh = (
        loaded.get("ghost_hands")
        if isinstance(loaded, dict) and isinstance(loaded.get("ghost_hands"), dict)
        else None
    )
    gh_cfg = cli._deep_merge(defaults, raw_gh) if isinstance(raw_gh, dict) else defaults

    ks_override = getattr(args, "ghost_hands_kill_switch_path", None)
    ks_raw = str(ks_override) if ks_override else str(gh_cfg.get("kill_switch_path") or defaults["kill_switch_path"])
    ks_path = _gh_resolve_path(ks_raw, repo_root)

    ol_override = getattr(args, "gh_outcomes_log", None)
    ol_raw = str(ol_override) if ol_override else str(gh_cfg.get("outcomes_log_path") or defaults["outcomes_log_path"])
    ol_path = _gh_resolve_path(ol_raw, repo_root)

    allowed_tiers_raw = gh_cfg.get("allowed_tiers")
    allowed_tiers = (
        [str(x) for x in allowed_tiers_raw]
        if isinstance(allowed_tiers_raw, list)
        else list(defaults["allowed_tiers"])
    )
    hwnd_raw = gh_cfg.get("hwnd_allowlist")
    hwnd_allowlist = [str(x) for x in hwnd_raw] if isinstance(hwnd_raw, list) else []
    proc_raw = gh_cfg.get("process_allowlist")
    process_allowlist = [str(x) for x in proc_raw] if isinstance(proc_raw, list) else []
    try:
        max_lease_ttl_sec = int(gh_cfg.get("max_lease_ttl_sec", defaults["max_lease_ttl_sec"]))
    except (TypeError, ValueError):
        max_lease_ttl_sec = int(defaults["max_lease_ttl_sec"])

    raw_gh_daemon_addr = getattr(args, "gh_gh_daemon_addr", None)
    if not raw_gh_daemon_addr:
        raw_gh_daemon_addr = os.environ.get(GH_DAEMON_ADDR_ENV_VAR, "").strip() or None

    return {
        "repo_root": repo_root,
        "enabled": bool(gh_cfg.get("enabled", False)),
        "allowed_tiers": allowed_tiers,
        "max_lease_ttl_sec": max_lease_ttl_sec,
        "hwnd_allowlist": hwnd_allowlist,
        "process_allowlist": process_allowlist,
        "kill_switch_path": ks_path,
        "outcomes_log_path": ol_path,
        "as_json": bool(getattr(args, "gh_json", False)),
        "gh_daemon_addr_raw": str(raw_gh_daemon_addr).strip() if raw_gh_daemon_addr else None,
    }


def gh_probe_daemon(host: str, port: int, *, timeout: float = 0.5) -> dict[str, Any]:
    """Probe ``gh_daemon`` via persistent loopback client (retired in 8-module core reset)."""
    raise RuntimeError("legacy daemon_client retired in ghost_hands 8-module core reset")


def gh_append_outcome(outcomes_path: Path, record: dict[str, Any]) -> None:
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with outcomes_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)


def gh_status_is_unhealthy(parsed: dict[str, Any]) -> bool:
    return (
        parsed.get("ok") is False
        or parsed.get("kill_switch_engaged") is True
        or parsed.get("available") is False
        or parsed.get("ready") is False
        or parsed.get("healthy") is False
        or parsed.get("enabled") is False
    )


def assert_kill_switch_clear(kill_switch_path: str | Path | None = None) -> None:
    """Fail-closed Ghost Hands kill-switch check (env var + sentinel file)."""
    from fractalpus.ghost_hands.safety_walls import KillSwitchError

    env_val = os.environ.get(GH_KILL_SWITCH_ENV_VAR, "").strip().lower()
    if env_val in {"1", "true", "yes", "on", "engaged"}:
        raise KillSwitchError(f"{GH_KILL_SWITCH_ENV_VAR} is engaged")
    candidates: list[Path] = []
    if kill_switch_path is not None:
        candidates.append(Path(kill_switch_path))
    candidates.append(Path(".ops/ghost_hands_kill_switch"))
    for path in candidates:
        if path.exists():
            raise KillSwitchError(f"Kill-switch sentinel file present: {path}")


def ghost_hands_organ_catalog() -> list[dict[str, Any]]:
    """Return availability catalog for the 8-module Ghost Hands core."""
    core_modules = (
        "seat_runtime",
        "perception",
        "world_state",
        "closed_loop_agent",
        "browser_farm",
        "mosaic_recorder",
        "safety_walls",
        "orchestrator",
    )
    return [
        {
            "module": f"fractalpus.ghost_hands.{mod_name}",
            "symbol": mod_name,
            "available": True,
        }
        for mod_name in core_modules
    ]


def _emit_gate_receipt(
    command: str,
    receipt: dict[str, Any],
    *,
    as_json: bool,
    ol_path: Path,
    exit_code: int = 2,
    record_telemetry: bool = True,
) -> int:
    enriched = enrich_receipt_with_remediation(receipt, command=command)
    if record_telemetry:
        gh_append_outcome(ol_path, _gh_build_outcome_record(command, enriched, exit_code=exit_code))
    if as_json:
        print(json.dumps(enriched))
    else:
        reason = str(enriched.get("reason") or enriched.get("error") or "preflight_failed")
        sys.stderr.write(format_preflight_error_human(command, reason) + "\n")
    return exit_code


def _build_native_cmd_args(command: str, args: argparse.Namespace, ks_path: Path) -> list[str]:
    if command == "status":
        return ["status", "--kill-switch-path", str(ks_path), "--json"]
    if command == "topology":
        return ["topology", "--json"]
    if command == "capture":
        hwnd = str(getattr(args, "hwnd", None) or "owned-demo")
        return ["capture", "--hwnd", hwnd, "--kill-switch-path", str(ks_path), "--json"]
    if command == "probe":
        cmd_args = ["probe", "--text", str(args.text)]
        hwnd = getattr(args, "hwnd", None)
        if hwnd:
            cmd_args.extend(["--hwnd", str(hwnd)])
        cmd_args.append("--json")
        return cmd_args
    if command == "operator":
        cmd_args = ["operator"]
        if getattr(args, "owned_window_demo", False):
            cmd_args.append("--owned-window-demo")
        hwnd = getattr(args, "hwnd", None)
        if hwnd:
            cmd_args.extend(["--hwnd", str(hwnd)])
        cmd_args.extend(["--kill-switch-path", str(ks_path), "--json"])
        extra = list(getattr(args, "extra_args", None) or [])
        if extra and extra[0] == "--":
            extra = extra[1:]
        cmd_args.extend(extra)
        return cmd_args
    raise ValueError(f"Unsupported Ghost Hands command: {command}")


def gh_run_native(
    args: argparse.Namespace,
    command: str,
    *,
    load_context_fn: Callable[[argparse.Namespace], dict[str, Any]] = gh_load_context,
    resolve_binary_fn: Callable[[Path], Path | None],
    is_kill_switch_engaged_fn: Callable[[Path], bool] = gh_is_kill_switch_engaged,
    check_authorization_fn: Callable[[argparse.Namespace, dict[str, Any], str], str | None] = gh_check_authorization,
    probe_daemon_fn: Callable[[str, int], dict[str, Any]] = gh_probe_daemon,
) -> int:
    cli = get_cli_module()
    _subproc = getattr(cli, "subprocess", subprocess)
    ctx = load_context_fn(args)
    ks_path: Path = ctx["kill_switch_path"]
    ol_path: Path = ctx["outcomes_log_path"]
    as_json: bool = ctx["as_json"]

    if command in GH_KILL_SWITCH_GATED_COMMANDS and is_kill_switch_engaged_fn(ks_path):
        receipt: dict[str, Any] = {
            "command": command,
            "ok": False,
            "backend": "python_gate",
            "task_success": False,
            "action_latency_ms": 0.0,
            "dirty_rect_hit": False,
            "preempted": False,
            "abstained": True,
            "reason": "kill_switch_engaged",
        }
        return _emit_gate_receipt(command, receipt, as_json=as_json, ol_path=ol_path)

    auth_reason = check_authorization_fn(args, ctx, command)
    if auth_reason is not None:
        receipt = {
            "command": command,
            "ok": False,
            "backend": "python_gate",
            "task_success": False,
            "action_latency_ms": 0.0,
            "dirty_rect_hit": False,
            "preempted": False,
            "abstained": True,
            "reason": auth_reason,
        }
        return _emit_gate_receipt(
            command,
            receipt,
            as_json=as_json,
            ol_path=ol_path,
            record_telemetry=command in GH_TELEMETRY_COMMANDS,
        )

    gh_daemon_addr_raw: str | None = ctx.get("gh_daemon_addr_raw")
    gh_daemon_meta: dict[str, Any] = {}
    if gh_daemon_addr_raw:
        parsed_addr = _gh_parse_daemon_addr(gh_daemon_addr_raw)
        if parsed_addr is None:
            gh_daemon_meta = {
                "gh_daemon_fallback": True,
                "gh_daemon_error": f"invalid_gh_daemon_addr:{gh_daemon_addr_raw}",
            }
        else:
            try:
                probe = probe_daemon_fn(parsed_addr[0], parsed_addr[1])
                if command == "status":
                    gh_daemon_meta = {"gh_daemon": probe}
                elif command in GH_LIVE_COMMANDS:
                    gh_daemon_meta = {"gh_daemon_keepalive": True, "gh_daemon_status": probe["status"]}
            except Exception as exc:  # noqa: BLE001
                gh_daemon_meta = {"gh_daemon_fallback": True, "gh_daemon_error": str(exc)}

    gh_bin = resolve_binary_fn(ctx["repo_root"])
    if gh_bin is None:
        if command == "status" and gh_daemon_meta.get("gh_daemon", {}).get("connected") is True:
            receipt = {
                "command": command,
                "ok": True,
                "backend": "gh_daemon",
                "task_success": True,
                "action_latency_ms": 0.0,
                "dirty_rect_hit": False,
                "preempted": False,
                "abstained": False,
                "reason": "gh_cli_not_found",
                "build_hint": GH_BUILD_HINT,
            }
            receipt.update(gh_daemon_meta)
            if as_json:
                print(json.dumps(receipt))
            else:
                gh_daemon_info = gh_daemon_meta["gh_daemon"]
                print(f"status: healthy (ghost-handsd connected at {gh_daemon_info['addr']}; ghost-hands-cli not found)")
            return 0
        receipt = {
            "command": command,
            "ok": False,
            "backend": "python_gate",
            "task_success": False,
            "action_latency_ms": 0.0,
            "dirty_rect_hit": False,
            "preempted": False,
            "abstained": True,
            "reason": "gh_cli_not_found",
            "build_hint": GH_BUILD_HINT,
        }
        if gh_daemon_meta:
            receipt.update(gh_daemon_meta)
        return _emit_gate_receipt(
            command,
            receipt,
            as_json=as_json,
            ol_path=ol_path,
            record_telemetry=command in GH_TELEMETRY_COMMANDS,
        )

    cmd_args = _build_native_cmd_args(command, args, ks_path)
    argv = [sys.executable, str(gh_bin), *cmd_args] if gh_bin.suffix.lower() == ".py" else [str(gh_bin), *cmd_args]
    run_kwargs: dict[str, Any] = {
        "shell": False,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 60,
    }
    if sys.platform == "win32":
        run_kwargs["creationflags"] = getattr(_subproc, "CREATE_NO_WINDOW", 0x08000000)

    try:
        proc = _subproc.run(argv, **run_kwargs)
    except (OSError, _subproc.TimeoutExpired) as exc:
        reason = "gh_cli_timeout" if isinstance(exc, _subproc.TimeoutExpired) else "gh_cli_exec_error"
        receipt = {
            "command": command,
            "ok": False,
            "backend": "python_gate",
            "task_success": False,
            "action_latency_ms": 0.0,
            "dirty_rect_hit": False,
            "preempted": False,
            "abstained": True,
            "reason": reason,
            "error": str(exc),
        }
        return _emit_gate_receipt(
            command,
            receipt,
            as_json=as_json,
            ol_path=ol_path,
            record_telemetry=command in GH_TELEMETRY_COMMANDS,
        )

    stdout_text = proc.stdout or ""
    if command == "status":
        parsed = _gh_parse_json_stdout(stdout_text)
        unhealthy = parsed is not None and gh_status_is_unhealthy(parsed)
        if gh_daemon_meta and parsed is not None:
            parsed.update(gh_daemon_meta)
        if as_json:
            if gh_daemon_meta and parsed is not None:
                print(json.dumps(parsed))
            elif stdout_text:
                sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
            elif proc.stderr:
                sys.stderr.write(proc.stderr)
        elif parsed is not None:
            print(f"status: {'unhealthy' if unhealthy or proc.returncode != 0 else 'healthy'}")
            for key in ("available", "kill_switch_engaged", "enabled", "ready", "reason"):
                if key in parsed and parsed[key] is not None and not isinstance(parsed[key], (dict, list)):
                    print(f"  {key}: {parsed[key]}")
            if gh_daemon_meta.get("gh_daemon", {}).get("connected") is True:
                print(f"  ghost_handsd: connected ({gh_daemon_meta['gh_daemon']['addr']})")
            elif gh_daemon_meta.get("gh_daemon_fallback"):
                print(f"  ghost_handsd: fallback ({gh_daemon_meta.get('gh_daemon_error', '')})")
        else:
            if stdout_text:
                sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
            elif proc.stderr:
                sys.stderr.write(proc.stderr)
        if proc.returncode != 0:
            return int(proc.returncode)
        if unhealthy:
            return 1
        return 0

    if command in GH_TELEMETRY_COMMANDS:
        parsed = _gh_parse_json_stdout(stdout_text)
        if parsed is None:
            receipt = {
                "command": command,
                "ok": False,
                "backend": "python_gate",
                "task_success": False,
                "action_latency_ms": 0.0,
                "dirty_rect_hit": False,
                "preempted": False,
                "abstained": True,
                "reason": "gh_cli_invalid_json",
                "exit_code": proc.returncode,
            }
            if gh_daemon_meta:
                receipt.update(gh_daemon_meta)
            if proc.stderr:
                sys.stderr.write(proc.stderr)
            return _emit_gate_receipt(command, receipt, as_json=as_json, ol_path=ol_path)
        if gh_daemon_meta:
            parsed.update(gh_daemon_meta)
        effective_exit_code = int(proc.returncode)
        injected_ok = False
        if command == "capture":
            capture_ok = (
                parsed.get("captured") is True
                and parsed.get("task_success") is True
                and not parsed.get("error")
                and parsed.get("ok") is not False
            )
            if capture_ok:
                if "ok" not in parsed:
                    parsed["ok"] = True
                    injected_ok = True
                effective_exit_code = 0
            else:
                effective_exit_code = 1
        parsed = enrich_receipt_with_remediation(parsed, command=command)
        gh_append_outcome(
            ol_path,
            _gh_build_outcome_record(command, parsed, exit_code=effective_exit_code),
        )
        if gh_daemon_meta or injected_ok:
            print(json.dumps(parsed))
        elif stdout_text:
            sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
        return effective_exit_code

    if stdout_text:
        sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
    elif proc.stderr:
        sys.stderr.write(proc.stderr)
    return int(proc.returncode)
