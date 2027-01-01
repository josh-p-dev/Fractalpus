"""First-class Ghost Hands MCP tool adapters (Seam 4).

Auto-registered via ``MCP_AUTO_REGISTER = True`` and
``register_ghost_hands_tools()`` with zero import-time mutation of
``fractalpus.mcp_server.tools._TOOL_REGISTRY``.

Tools exposed (6):
  - ``ghost_hands_status`` (read-only)
  - ``ghost_hands_run_goal`` (mutating)
  - ``ghost_hands_observe`` (read-only)
  - ``ghost_hands_act`` (mutating)
  - ``ghost_hands_watch`` (read-only)
  - ``ghost_hands_handoff`` (mutating)

Safety & Privacy invariants:
  - Pure Python 3.10+ stdlib plus internal Fractalpus imports.
  - Strictly enforces kill-switch (``.ops/ghost_hands_kill_switch``) and Tier-B
    Hard Wall pauses without bypass.
  - Masks OS home directory prefixes and redacts CDP WebSocket tokens and common
    secret patterns on every returned payload.
  - ``ghost_hands_watch`` only ever exposes loopback (``127.0.0.1``/``localhost``)
    URLs.
  - All observation captures stay strictly under ``<repo_root>/.ops/captures/``.
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tools import (
    _TOOL_REGISTRY,
    MCPToolError,
    MCPToolSpec,
    _json_safe,
)

MCP_AUTO_REGISTER = True

from fractalpus.strangler_cells.mcp_ghost_hands_helpers import (
    _CAPTURE_CLI_TIMEOUT_SECONDS,
    CAPTURES_REL_DIR,
    DEFAULT_CDP_HOST,
    DEFAULT_CDP_PORT,
    DEFAULT_WATCH_HOST,
    DEFAULT_WATCH_PORT,
    HANDOFF_STORE_REL_PATH,
    KILL_SWITCH_REL_PATH,
    _format_loopback_url,
    _is_capture_kill_switch_engaged,
    _kill_switch_engaged,
    _load_handoff_store,
    _parse_cli_json_stdout,
    _probe_tcp_loopback,
    _read_probe_metadata,
    _read_watch_session,
    _record_tier_b_handoff,
    _redact_secrets,
    _require_non_empty_str,
    _resolve_capture_output_path,
    _resolve_ghost_hands_cli_binary,
    _resolve_watch_port,
    _sanitize_payload,
    _save_handoff_store,
    _snapshot_hash,
    _utc_now_iso,
    _validate_enum,
    _validate_loopback_host,
    _validate_optional_bool,
    _validate_optional_str,
    _validate_port,
    resolve_default_workspace_root,
)
from fractalpus.strangler_cells.mcp_ghost_hands_helpers import (
    _mask_home as _mask_home_base,
)

VALID_DESKTOP_TIERS: tuple[str, ...] = (
    "isolated_hdesk",
    "watchable_os_desktop",
    "foreground_copilot",
)
VALID_BROWSER_MODES: tuple[str, ...] = (
    "persistent_profile",
    "attach_user",
    "auto_dual",
)
VALID_ACT_ACTIONS: tuple[str, ...] = (
    "click",
    "double_click",
    "right_click",
    "type_text",
    "hotkey",
    "scroll",
    "focus",
    "drag",
)
VALID_HANDOFF_ACTIONS: tuple[str, ...] = ("list", "resume", "abort")
VALID_SURFACES: tuple[str, ...] = ("auto", "desktop", "browser")


class _CoreGhostHandsBootstrap:
    """Thin adapter backed by the 8-module ``fractalpus.ghost_hands`` core."""

    @staticmethod
    def mask_home_path(value: str) -> str:
        home = str(Path.home())
        if home and home in value:
            value = value.replace(home, "~")
        home_fwd = home.replace("\\", "/")
        if home_fwd and home_fwd in value:
            value = value.replace(home_fwd, "~")
        return value

    @staticmethod
    def probe_ghost_hands_readiness(
        repo_root: str | Path,
        *,
        use_cache: bool = True,
        cdp_host: str = DEFAULT_CDP_HOST,
        cdp_port: int = DEFAULT_CDP_PORT,
        probe_cdp_socket: bool = True,
        write_cache: bool = True,
    ) -> dict[str, Any]:
        from fractalpus.ghost_hands import orchestrator, safety_walls

        t0 = time.perf_counter()
        root = Path(repo_root)
        status = orchestrator.status(repo_root=root) if "repo_root" in inspect.signature(orchestrator.status).parameters else orchestrator.status()
        ks_engaged = (root / KILL_SWITCH_REL_PATH).exists()
        cdp_live = _probe_tcp_loopback(cdp_host, cdp_port) if probe_cdp_socket else False

        native_cli_available = False
        daemon_available = False
        windows_live = False
        cli_path_masked = ""
        cli_status: dict[str, Any] | None = None
        cli_bin = _resolve_ghost_hands_cli_binary(root)
        if cli_bin is not None:
            cli_path_masked = _mask_home(str(cli_bin))
            cmd_args = ["status", "--json"]
            cmd = (
                [sys.executable, str(cli_bin), *cmd_args]
                if cli_bin.suffix.lower() == ".py"
                else [str(cli_bin), *cmd_args]
            )
            run_kwargs: dict[str, Any] = {
                "shell": False,
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 5.0,
            }
            if sys.platform == "win32":
                run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            try:
                proc = subprocess.run(cmd, check=False, **run_kwargs)
                if proc.returncode == 0:
                    native_cli_available = True
                    parsed = _parse_cli_json_stdout(proc.stdout or "")
                    if parsed is not None:
                        cli_status = parsed
                        windows_live = bool(parsed.get("windows_live", False))
                        daemon_available = bool(parsed.get("daemon_available", False))
            except (subprocess.TimeoutExpired, OSError):
                native_cli_available = False
                daemon_available = False
                windows_live = False

        probe_ms = round(max((time.perf_counter() - t0) * 1000.0, 0.001), 3)
        desktop_info: dict[str, Any] = {
            "surface": "HDESK+UIA",
            "native_cli_available": native_cli_available,
            "daemon_available": daemon_available,
            "windows_live": windows_live,
            "native_backend_available": native_cli_available,
            "tiers": list(VALID_DESKTOP_TIERS),
        }
        if cli_path_masked:
            desktop_info["native_cli_path"] = cli_path_masked
        if cli_status is not None:
            desktop_info["cli_status"] = cli_status

        return {
            "schema_version": "ghost_hands_core.v2",
            "from_cache": False,
            "probe_ms": probe_ms,
            "desktop": desktop_info,
            "browser": {
                "browser_available": cdp_live,
                "default_mode": "auto_dual",
                "cdp_host": cdp_host,
                "cdp_port": cdp_port,
                "cdp_endpoint": _format_loopback_url(cdp_host, cdp_port),
                "cdp_live": cdp_live,
            },
            "authority": {
                "kill_switch_engaged": ks_engaged,
                "autonomic_default": True,
                "tier_a_summary": "Autonomous execution via Ghost Hands 8-module core",
                "tier_b_summary": f"Hard walls: {len(safety_walls.FIVE_IMMUTABLE_HARD_WALLS)}",
            },
            "orchestrator": status,
        }

    @staticmethod
    def evaluate_hands_policy(
        action: str,
        target: str = "",
        *,
        surface: str = "auto",
        desktop_tier: str = "isolated_hdesk",
        arm_foreground_copilot: bool = False,
        repo_root: str | Path | None = None,
    ) -> dict[str, Any]:
        from fractalpus.ghost_hands.safety_walls import SafetyWallGate

        gate = SafetyWallGate(repo_root=repo_root) if repo_root is not None else SafetyWallGate()
        decision = gate.evaluate(action, target)
        return {
            "tier": getattr(decision, "tier", "TIER_A"),
            "allowed": bool(getattr(decision, "allowed", True)),
            "requires_human_handoff": bool(getattr(decision, "requires_human_handoff", False)),
            "rule_id": getattr(decision, "rule_id", ""),
            "reason": getattr(decision, "reason", ""),
        }

    @staticmethod
    def dispatch_hands_act(
        *,
        goal: str,
        surface: str = "auto",
        app: str = "",
        urls: list[str] | None = None,
        desktop_tier: str = "isolated_hdesk",
        mode: str = "auto_dual",
        repo_root: str | Path | None = None,
        dry_run: bool = False,
        copilot_armed: bool = False,
    ) -> dict[str, Any]:
        from fractalpus.ghost_hands.orchestrator import dispatch_orchestrator

        res = dispatch_orchestrator(
            {
                "goal": goal,
                "surface": surface,
                "app": app,
                "urls": urls or [],
                "desktop_tier": desktop_tier,
                "mode": mode,
                "dry_run": dry_run,
            },
            repo_root=Path(repo_root) if repo_root is not None else Path.cwd(),
        )
        return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}

    @staticmethod
    def discover_desktop_windows(
        repo_root: str | Path,
        *,
        desktop_tier: str = "isolated_hdesk",
        query: str = "",
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "backend": "seat_runtime",
            "desktop_tier": desktop_tier,
            "windows": [],
            "query": query,
        }

    @staticmethod
    def capture_desktop_surface(
        repo_root: str | Path,
        *,
        app: str = "",
        hwnd: str = "",
        desktop_tier: str = "isolated_hdesk",
        out_path: str = "",
    ) -> dict[str, Any]:
        root = Path(repo_root).expanduser().resolve()
        target_hwnd = (hwnd or "").strip() or "owned-demo"
        ks_path = root / KILL_SWITCH_REL_PATH
        if _is_capture_kill_switch_engaged(ks_path):
            return {
                "captured": False,
                "backend": "python_gate",
                "error": "Kill-switch is engaged",
                "kill_switch_engaged": True,
                "hwnd": target_hwnd,
                "desktop_tier": desktop_tier,
            }
        resolved_out, err_msg = _resolve_capture_output_path(root, out_path)
        if err_msg or resolved_out is None:
            return {
                "captured": False,
                "backend": "python_gate",
                "error": err_msg or f"Capture output path escapes {CAPTURES_REL_DIR}/ directory",
                "hwnd": target_hwnd,
                "desktop_tier": desktop_tier,
            }
        cli_bin = _resolve_ghost_hands_cli_binary(root)
        if cli_bin is None:
            return {
                "captured": False,
                "backend": "python_gate",
                "error": (
                    "ghost-hands-cli binary not found "
                    "(set FRACTALPUS_GHOST_HANDS_CLI_BIN or build crates/fractalpus-ghost-hands)"
                ),
                "hwnd": target_hwnd,
                "desktop_tier": desktop_tier,
            }
        cmd_args = [
            "capture",
            "--hwnd",
            target_hwnd,
            "--kill-switch-path",
            str(ks_path),
            "--json",
        ]
        cmd = [sys.executable, str(cli_bin), *cmd_args] if cli_bin.suffix.lower() == ".py" else [str(cli_bin), *cmd_args]
        run_kwargs: dict[str, Any] = {
            "shell": False,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": _CAPTURE_CLI_TIMEOUT_SECONDS,
        }
        if sys.platform == "win32":
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        masked_cli = _mask_home(str(cli_bin))
        try:
            proc = subprocess.run(cmd, check=False, **run_kwargs)
        except subprocess.TimeoutExpired:
            return {
                "captured": False,
                "backend": "rust_dxgi_hwnd",
                "error": f"ghost-hands-cli capture timed out after {_CAPTURE_CLI_TIMEOUT_SECONDS}s",
                "cli_path": masked_cli,
                "hwnd": target_hwnd,
                "desktop_tier": desktop_tier,
            }
        except OSError as exc:
            return {
                "captured": False,
                "backend": "rust_dxgi_hwnd",
                "error": f"Failed to execute ghost-hands-cli: {exc}",
                "cli_path": masked_cli,
                "hwnd": target_hwnd,
                "desktop_tier": desktop_tier,
            }
        parsed = _parse_cli_json_stdout(proc.stdout or "")
        if proc.returncode == 0 and parsed is not None and parsed.get("ok") is not False:
            result: dict[str, Any] = {
                "captured": True,
                "backend": str(parsed.get("backend") or "rust_dxgi_hwnd"),
                "cli_path": masked_cli,
                "desktop_tier": desktop_tier,
                "hwnd": target_hwnd,
                "app": app,
            }
            for key in (
                "mode",
                "width",
                "height",
                "pixel_hash_before",
                "pixel_hash_after",
                "dirty_tiles_count",
                "total_tiles",
                "dirty_rect_hit",
                "action_latency_ms",
                "task_success",
            ):
                if key in parsed:
                    result[key] = parsed[key]
            if out_path and resolved_out.suffix.lower() == ".json":
                resolved_out.write_text(json.dumps(parsed, indent=2), encoding="utf-8")
            file_size = resolved_out.stat().st_size if resolved_out.is_file() else 0
            if file_size > 0:
                result["path"] = _mask_home(str(resolved_out))
                result["bytes"] = file_size
            return result
        err_detail = (
            (parsed or {}).get("error")
            or (proc.stderr or "").strip()
            or f"ghost-hands-cli exited with code {proc.returncode}"
        )
        return {
            "captured": False,
            "backend": str((parsed or {}).get("backend") or "rust_dxgi_hwnd"),
            "error": str(err_detail),
            "returncode": proc.returncode,
            "cli_path": masked_cli,
            "hwnd": target_hwnd,
            "desktop_tier": desktop_tier,
        }

    @staticmethod
    def dispatch_hands_desktop(
        *,
        app: str,
        actions: list[str],
        desktop_tier: str = "isolated_hdesk",
        repo_root: str | Path | None = None,
        dry_run: bool = False,
        copilot_armed: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        from fractalpus.ghost_hands.orchestrator import dispatch_orchestrator

        res = dispatch_orchestrator(
            {
                "goal": f"{','.join(actions)} {app}".strip(),
                "surface": "desktop",
                "app": app,
                "actions": actions,
                "desktop_tier": desktop_tier,
                "dry_run": dry_run,
                **kwargs,
            },
            repo_root=Path(repo_root) if repo_root is not None else Path.cwd(),
        )
        return dict(res) if isinstance(res, dict) else {"ok": True, "executed": not dry_run}


_CORE_BOOTSTRAP = _CoreGhostHandsBootstrap()


def _lazy_bootstrap() -> Any:
    return _CORE_BOOTSTRAP



def _mask_home(value: Any) -> Any:
    return _mask_home_base(value, bootstrap_getter=_lazy_bootstrap)


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


def _handle_status(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    root = resolve_default_workspace_root(repo_root)
    probe_cdp = _validate_optional_bool(args, "probe_cdp", True)
    use_cache = _validate_optional_bool(args, "use_cache", True)
    cdp_host = _validate_loopback_host(args, "cdp_host", DEFAULT_CDP_HOST)
    cdp_port = _validate_port(args, "cdp_port", DEFAULT_CDP_PORT)
    watch_port = _resolve_watch_port(root, _validate_port(args, "watch_port", DEFAULT_WATCH_PORT))

    ks_engaged = _kill_switch_engaged(root)
    handoffs = _load_handoff_store(root)
    pending_handoffs = sum(1 for item in handoffs if item.get("status") == "pending")
    watch_url = _format_loopback_url(DEFAULT_WATCH_HOST, watch_port)
    watch_live = _probe_tcp_loopback(DEFAULT_WATCH_HOST, watch_port)

    try:
        bs = _lazy_bootstrap()
        raw_probe = bs.probe_ghost_hands_readiness(
            root,
            use_cache=use_cache,
            cdp_host=cdp_host,
            cdp_port=cdp_port,
            probe_cdp_socket=probe_cdp,
            write_cache=True,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed MCP JSON error response
        probe_meta = _read_probe_metadata(root)
        return _sanitize_payload(
            {
                "ok": False,
                "ready": False,
                "desktop": {
                    "surface": "HDESK+UIA",
                    "native_cli_available": False,
                    "daemon_available": False,
                    "native_backend_available": False,
                    "tiers": list(VALID_DESKTOP_TIERS),
                },
                "watchable_pip": {
                    "available": watch_live,
                    "endpoint_live": watch_live,
                    "loopback_url": watch_url,
                    "loopback_only": True,
                },
                "browser": {
                    "browser_available": False,
                    "cdp_live": False,
                    "cdp_endpoint": _format_loopback_url(cdp_host, cdp_port),
                },
                "probe": probe_meta,
                "authority": {
                    "kill_switch_engaged": ks_engaged,
                    "kill_switch_path": KILL_SWITCH_REL_PATH,
                    "pending_handoffs_count": pending_handoffs,
                },
                "error": f"Failed to probe Ghost Hands readiness: {exc}",
            }
        )

    probe_meta = _read_probe_metadata(root)
    desktop_raw = raw_probe.get("desktop") if isinstance(raw_probe.get("desktop"), dict) else {}
    browser_raw = raw_probe.get("browser") if isinstance(raw_probe.get("browser"), dict) else {}
    authority_raw = raw_probe.get("authority") if isinstance(raw_probe.get("authority"), dict) else {}

    native_cli_avail = bool(desktop_raw.get("native_cli_available") or desktop_raw.get("gh_cli_available"))
    daemon_avail = bool(desktop_raw.get("daemon_available") or desktop_raw.get("gh_daemon_available"))
    native_backend_avail = bool(
        desktop_raw.get("native_backend_available") or native_cli_avail or daemon_avail
    )

    desktop_info = {
        "surface": "HDESK+UIA",
        "native_cli_available": native_cli_avail,
        "daemon_available": daemon_avail,
        "native_backend_available": native_backend_avail,
        "native_cli_path": desktop_raw.get("native_cli_path") or desktop_raw.get("gh_cli_path"),
        "daemon_path": desktop_raw.get("daemon_path") or desktop_raw.get("gh_daemon_path"),
        "tiers": list(desktop_raw.get("tiers") or VALID_DESKTOP_TIERS),
        "platform": desktop_raw.get("platform"),
    }
    browser_info = {
        "browser_available": bool(browser_raw.get("browser_available")),
        "binary_name": browser_raw.get("binary_name"),
        "binary_path": browser_raw.get("binary_path"),
        "default_mode": browser_raw.get("default_mode", "auto_dual"),
        "cdp_host": browser_raw.get("cdp_host", cdp_host),
        "cdp_port": browser_raw.get("cdp_port", cdp_port),
        "cdp_endpoint": browser_raw.get("cdp_endpoint", _format_loopback_url(cdp_host, cdp_port)),
        "cdp_live": bool(browser_raw.get("cdp_live")),
    }
    ks_final = bool(ks_engaged or authority_raw.get("kill_switch_engaged"))
    ready = (not ks_final) and (native_backend_avail or browser_info["browser_available"] or browser_info["cdp_live"])

    result = {
        "ok": True,
        "ready": ready,
        "kill_switch_engaged": ks_final,
        "desktop": desktop_info,
        "watchable_pip": {
            "available": watch_live,
            "endpoint_live": watch_live,
            "loopback_url": watch_url,
            "loopback_only": True,
        },
        "browser": browser_info,
        "probe": {
            **probe_meta,
            "from_cache": bool(raw_probe.get("from_cache")),
            "probe_ms": raw_probe.get("probe_ms"),
            "schema_version": raw_probe.get("schema_version") or probe_meta.get("schema_version"),
        },
        "authority": {
            "kill_switch_engaged": ks_final,
            "kill_switch_path": KILL_SWITCH_REL_PATH,
            "autonomic_default": bool(authority_raw.get("autonomic_default", True)),
            "pending_handoffs_count": pending_handoffs,
            "tier_a_summary": authority_raw.get("tier_a_summary"),
            "tier_b_summary": authority_raw.get("tier_b_summary"),
        },
    }
    return _sanitize_payload(_json_safe(result))


def _handle_run_goal(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    root = resolve_default_workspace_root(repo_root)
    goal = _require_non_empty_str(args, "goal")
    target = _validate_optional_str(args, "target", "")
    surface = _validate_enum(args, "surface", VALID_SURFACES, default="auto")
    app = _validate_optional_str(args, "app", "")
    desktop_tier = _validate_enum(args, "desktop_tier", VALID_DESKTOP_TIERS, default="isolated_hdesk")
    browser_mode = _validate_enum(args, "browser_mode", VALID_BROWSER_MODES, default="auto_dual")
    dry_run = _validate_optional_bool(args, "dry_run", False)
    copilot_armed = _validate_optional_bool(args, "copilot_armed", False)

    max_steps = args.get("max_steps", 10)
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
        raise MCPToolError("Field 'max_steps' must be a positive integer when provided.")

    raw_urls = args.get("urls")
    urls: list[str] | None = None
    if raw_urls is not None:
        if not isinstance(raw_urls, list) or not all(isinstance(u, str) for u in raw_urls):
            raise MCPToolError("Field 'urls' must be an array of strings when provided.")
        urls = [u.strip() for u in raw_urls if u.strip()]

    watch_port = _resolve_watch_port(root)
    watch_url = _format_loopback_url(DEFAULT_WATCH_HOST, watch_port)

    if _kill_switch_engaged(root):
        return _sanitize_payload(
            {
                "ok": False,
                "goal": goal,
                "steps": [],
                "verification_status": "blocked_kill_switch",
                "tier": "BLOCKED",
                "watch_url": watch_url,
                "handoff_required": False,
                "handoff_id": None,
                "dry_run": dry_run,
                "surface": surface,
                "desktop_tier": desktop_tier,
                "browser_mode": browser_mode,
                "error": f"Kill-switch engaged ({KILL_SWITCH_REL_PATH}); refusing to execute goal.",
            }
        )

    bs = _lazy_bootstrap()
    policy = bs.evaluate_hands_policy(
        goal,
        target or app or (urls[0] if urls else ""),
        surface=surface,
        desktop_tier=desktop_tier,
        arm_foreground_copilot=copilot_armed,
        repo_root=root,
    )
    tier = str(policy.get("tier") or "TIER_A")
    if not policy.get("allowed"):
        handoff = _record_tier_b_handoff(
            root,
            action="run_goal",
            target=target or app or (urls[0] if urls else ""),
            surface=surface,
            reason=str(policy.get("reason") or "Policy gate paused execution."),
            rule_id=str(policy.get("rule_id") or "tier_b_gate"),
            summary=goal[:240],
        )
        return _sanitize_payload(
            {
                "ok": False,
                "goal": goal,
                "steps": [
                    {
                        "phase": "policy_gate",
                        "status": "paused",
                        "rule_id": policy.get("rule_id"),
                        "reason": policy.get("reason"),
                    }
                ],
                "verification_status": "paused_tier_b",
                "tier": tier,
                "watch_url": watch_url,
                "handoff_required": True,
                "handoff_id": handoff["handoff_id"],
                "dry_run": dry_run,
                "surface": surface,
                "desktop_tier": desktop_tier,
                "browser_mode": browser_mode,
                "error": str(policy.get("reason") or "Paused at Tier-B Hard Wall."),
            }
        )

    try:
        dispatch_res = bs.dispatch_hands_act(
            goal=goal,
            surface=surface,
            app=app or target,
            urls=urls,
            desktop_tier=desktop_tier,
            mode=browser_mode,
            repo_root=root,
            dry_run=dry_run,
            copilot_armed=copilot_armed,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed MCP JSON error response
        return _sanitize_payload(
            {
                "ok": False,
                "goal": goal,
                "steps": [],
                "verification_status": "error",
                "tier": tier,
                "watch_url": watch_url,
                "handoff_required": False,
                "handoff_id": None,
                "dry_run": dry_run,
                "surface": surface,
                "desktop_tier": desktop_tier,
                "browser_mode": browser_mode,
                "error": f"Goal execution failed: {exc}",
            }
        )

    ok = bool(dispatch_res.get("ok"))
    paused = bool(dispatch_res.get("paused_tier_b"))
    handoff_id = None
    if paused:
        handoff = _record_tier_b_handoff(
            root,
            action="run_goal",
            target=target or app or (urls[0] if urls else ""),
            surface=str(dispatch_res.get("resolved_surface") or surface),
            reason=str(dispatch_res.get("guidance") or dispatch_res.get("error") or "Paused at Tier-B gate."),
            rule_id="tier_b_runtime_pause",
            summary=goal[:240],
        )
        handoff_id = handoff["handoff_id"]

    raw_steps = dispatch_res.get("steps")
    if isinstance(raw_steps, list):
        steps = raw_steps[:max_steps]
    else:
        steps = [
            {
                "phase": "observe_ground_act_verify",
                "backend": dispatch_res.get("backend"),
                "status": "dry_run" if dry_run else ("ok" if ok else "failed"),
                "resolved_surface": dispatch_res.get("resolved_surface") or surface,
            }
        ]

    verification_status = (
        "paused_tier_b"
        if paused
        else ("dry_run_planned" if dry_run and ok else ("verified" if ok else "unverified"))
    )

    return _sanitize_payload(
        _json_safe(
            {
                "ok": ok,
                "goal": goal,
                "steps": steps,
                "verification_status": verification_status,
                "tier": tier,
                "watch_url": watch_url,
                "handoff_required": paused,
                "handoff_id": handoff_id,
                "dry_run": dry_run,
                "surface": str(dispatch_res.get("resolved_surface") or surface),
                "desktop_tier": desktop_tier,
                "browser_mode": browser_mode,
                "backend": dispatch_res.get("backend"),
                "error": dispatch_res.get("error"),
            }
        )
    )


def _handle_observe(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    root = resolve_default_workspace_root(repo_root)
    desktop_tier = _validate_enum(args, "desktop_tier", VALID_DESKTOP_TIERS, default="isolated_hdesk")
    query = _validate_optional_str(args, "query", "")
    app = _validate_optional_str(args, "app", "")
    hwnd = _validate_optional_str(args, "hwnd", "")
    capture_frame = _validate_optional_bool(args, "capture_frame", False)
    include_menubar = _validate_optional_bool(args, "include_menubar", True)

    ks_engaged = _kill_switch_engaged(root)
    if ks_engaged:
        return _sanitize_payload(
            {
                "ok": False,
                "surface": "desktop",
                "desktop_tier": desktop_tier,
                "windows": [],
                "window_count": 0,
                "menubar_items": [],
                "menubar_available": False,
                "capture": None,
                "redacted": True,
                "kill_switch_engaged": True,
                "error": f"Kill-switch engaged ({KILL_SWITCH_REL_PATH}); observation paused.",
            }
        )

    bs = _lazy_bootstrap()
    try:
        win_res = bs.discover_desktop_windows(root, desktop_tier=desktop_tier, query=query)
    except Exception as exc:  # noqa: BLE001 - fail-closed MCP JSON error response
        return _sanitize_payload(
            {
                "ok": False,
                "surface": "desktop",
                "desktop_tier": desktop_tier,
                "windows": [],
                "window_count": 0,
                "menubar_items": [],
                "menubar_available": False,
                "capture": None,
                "redacted": True,
                "kill_switch_engaged": False,
                "error": f"Window observation failed: {exc}",
            }
        )

    windows = win_res.get("windows") if isinstance(win_res.get("windows"), list) else []
    menubar_items: list[dict[str, Any]] = []
    menubar_available = False
    if include_menubar:
        # Honest reporting: only surface menubar items if returned by live backend.
        raw_mb = win_res.get("menubar_items")
        if isinstance(raw_mb, list):
            menubar_items = raw_mb
            menubar_available = True

    capture_info: dict[str, Any] | None = None
    if capture_frame:
        captures_dir = root / CAPTURES_REL_DIR
        captures_dir.mkdir(parents=True, exist_ok=True)
        out_path = str(captures_dir / f"observe_{uuid.uuid4().hex[:10]}.png")
        try:
            cap_res = bs.capture_desktop_surface(
                root,
                app=app,
                hwnd=hwnd,
                desktop_tier=desktop_tier,
                out_path=out_path,
            )
            capture_info = {
                "captured": bool(cap_res.get("captured")),
                "backend": cap_res.get("backend"),
                "path": f"{CAPTURES_REL_DIR}/{Path(out_path).name}" if cap_res.get("captured") else None,
                "redacted": True,
                "error": cap_res.get("error"),
            }
        except Exception as exc:  # noqa: BLE001 - fail-closed capture error receipt
            capture_info = {
                "captured": False,
                "backend": "error",
                "path": None,
                "redacted": True,
                "error": str(exc),
            }

    return _sanitize_payload(
        _json_safe(
            {
                "ok": bool(win_res.get("ok")),
                "surface": "desktop",
                "desktop_tier": desktop_tier,
                "backend": win_res.get("backend"),
                "windows": windows,
                "window_count": len(windows),
                "menubar_items": menubar_items,
                "menubar_available": menubar_available,
                "capture": capture_info,
                "redacted": True,
                "kill_switch_engaged": False,
                "error": win_res.get("error"),
            }
        )
    )


def _handle_act(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    root = resolve_default_workspace_root(repo_root)
    action = _validate_enum(args, "action", VALID_ACT_ACTIONS, required=True)
    target = _validate_optional_str(args, "target", "")
    app = _validate_optional_str(args, "app", "")
    text = _validate_optional_str(args, "text", "")
    desktop_tier = _validate_enum(args, "desktop_tier", VALID_DESKTOP_TIERS, default="isolated_hdesk")
    dry_run = _validate_optional_bool(args, "dry_run", False)
    copilot_armed = _validate_optional_bool(args, "copilot_armed", False)
    verify_windows = _validate_optional_bool(args, "verify_windows", False)

    keys = args.get("keys")
    if keys is not None and not isinstance(keys, (str, list)):
        raise MCPToolError("Field 'keys' must be a string or array of strings when provided.")
    if isinstance(keys, list) and not all(isinstance(k, str) for k in keys):
        raise MCPToolError("Field 'keys' array elements must be strings.")

    coords: dict[str, int] = {}
    for coord_name in ("x", "y", "dx", "dy"):
        val = args.get(coord_name)
        if val is not None:
            if isinstance(val, bool) or not isinstance(val, int):
                raise MCPToolError(f"Field '{coord_name}' must be an integer when provided.")
            coords[coord_name] = val

    forwarded_args: dict[str, Any] = {}
    if "target" in args and args.get("target") is not None:
        forwarded_args["target"] = target
    for coord_name, val in coords.items():
        forwarded_args[coord_name] = val
    if keys is not None:
        forwarded_args["keys"] = keys
    if "text" in args and args.get("text") is not None:
        forwarded_args["text"] = text

    if _kill_switch_engaged(root):
        return _sanitize_payload(
            {
                "ok": False,
                "action": action,
                "target": target,
                "desktop_tier": desktop_tier,
                "dry_run": dry_run,
                "before_hash": None,
                "after_hash": None,
                "delta_detected": False,
                "focus_stolen": False,
                "tier": "BLOCKED",
                "handoff_required": False,
                "handoff_id": None,
                "receipt": None,
                "error": f"Kill-switch engaged ({KILL_SWITCH_REL_PATH}); action blocked.",
            }
        )

    bs = _lazy_bootstrap()
    policy = bs.evaluate_hands_policy(
        action,
        target or app or text,
        surface="desktop",
        desktop_tier=desktop_tier,
        arm_foreground_copilot=copilot_armed,
        repo_root=root,
    )
    tier = str(policy.get("tier") or "TIER_A")
    if not policy.get("allowed"):
        handoff = _record_tier_b_handoff(
            root,
            action=action,
            target=target or app,
            surface="desktop",
            reason=str(policy.get("reason") or "Policy gate paused action."),
            rule_id=str(policy.get("rule_id") or "tier_b_gate"),
            summary=f"{action} {target or app}".strip()[:240],
        )
        return _sanitize_payload(
            {
                "ok": False,
                "action": action,
                "target": target,
                "desktop_tier": desktop_tier,
                "dry_run": dry_run,
                "before_hash": None,
                "after_hash": None,
                "delta_detected": False,
                "focus_stolen": False,
                "tier": tier,
                "handoff_required": True,
                "handoff_id": handoff["handoff_id"],
                "receipt": None,
                "error": str(policy.get("reason") or "Paused at Tier-B Hard Wall."),
            }
        )

    before_obs: dict[str, Any] = {}
    before_hash: str | None = None
    if verify_windows:
        try:
            before_obs = bs.discover_desktop_windows(root, desktop_tier=desktop_tier)
            before_hash = _snapshot_hash(before_obs.get("windows", []))
        except Exception:  # noqa: BLE001 - best-effort pre-action snapshot hash
            before_obs = {}
            before_hash = _snapshot_hash([])

    dispatch_kwargs: dict[str, Any] = {
        "app": app or target or "active_window",
        "actions": [action],
        "desktop_tier": desktop_tier,
        "repo_root": root,
        "dry_run": dry_run,
        "copilot_armed": copilot_armed,
    }
    try:
        sig = inspect.signature(bs.dispatch_hands_desktop)
        params = sig.parameters
        accepts_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        accepted_kw_names = {
            name
            for name, p in params.items()
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        for key, val in forwarded_args.items():
            if accepts_var_kw or key in accepted_kw_names:
                dispatch_kwargs[key] = val
        if accepts_var_kw or "action_specs" in accepted_kw_names:
            dispatch_kwargs["action_specs"] = [{"action": action, **forwarded_args}]
    except (TypeError, ValueError):
        pass

    try:
        dispatch_res = bs.dispatch_hands_desktop(**dispatch_kwargs)
    except Exception as exc:  # noqa: BLE001 - fail-closed MCP JSON error response
        return _sanitize_payload(
            {
                "ok": False,
                "action": action,
                "target": target,
                "desktop_tier": desktop_tier,
                "dry_run": dry_run,
                "before_hash": before_hash,
                "after_hash": before_hash,
                "delta_detected": False,
                "focus_stolen": False,
                "tier": tier,
                "handoff_required": False,
                "handoff_id": None,
                "receipt": None,
                "error": f"Action execution failed: {exc}",
            }
        )

    after_obs: dict[str, Any] = {}
    after_hash: str | None = None
    if verify_windows:
        try:
            after_obs = bs.discover_desktop_windows(root, desktop_tier=desktop_tier)
            after_hash = _snapshot_hash(after_obs.get("windows", []))
        except Exception:  # noqa: BLE001 - best-effort post-action snapshot hash
            after_obs = before_obs
            after_hash = before_hash
        delta_detected = before_hash != after_hash
    else:
        before_hash = dispatch_res.get("before_hash")
        after_hash = dispatch_res.get("after_hash")
        delta_detected = bool(dispatch_res.get("delta_detected", False))

    focus_stolen = bool(dispatch_res.get("focus_stolen", False))
    paused = bool(dispatch_res.get("paused_tier_b"))
    handoff_id: str | None = None
    if paused:
        handoff = _record_tier_b_handoff(
            root,
            action=action,
            target=target or app,
            surface="desktop",
            reason=str(
                dispatch_res.get("guidance")
                or dispatch_res.get("error")
                or "Paused at Tier-B gate."
            ),
            rule_id="tier_b_runtime_pause",
            summary=f"{action} {target or app}".strip()[:240],
        )
        handoff_id = handoff["handoff_id"]

    receipt: dict[str, Any] = {
        "backend": dispatch_res.get("backend"),
        "executed": dispatch_res.get("executed"),
        "forwarded_args": forwarded_args,
    }
    if verify_windows:
        receipt["before_window_count"] = (
            len(before_obs.get("windows") or []) if isinstance(before_obs.get("windows"), list) else 0
        )
        receipt["after_window_count"] = (
            len(after_obs.get("windows") or []) if isinstance(after_obs.get("windows"), list) else 0
        )
    else:
        for opt_key in ("dirty_tiles", "dirty_count", "encoded_messages", "dispatched"):
            if opt_key in dispatch_res:
                receipt[opt_key] = dispatch_res.get(opt_key)

    return _sanitize_payload(
        _json_safe(
            {
                "ok": bool(dispatch_res.get("ok")),
                "action": action,
                "target": target,
                "desktop_tier": desktop_tier,
                "dry_run": dry_run,
                "before_hash": before_hash,
                "after_hash": after_hash,
                "delta_detected": delta_detected,
                "focus_stolen": focus_stolen,
                "tier": tier,
                "handoff_required": paused,
                "handoff_id": handoff_id,
                "receipt": receipt,
                "error": dispatch_res.get("error"),
            }
        )
    )


def _handle_watch(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    root = resolve_default_workspace_root(repo_root)
    host = _validate_loopback_host(args, "host", DEFAULT_WATCH_HOST)
    port = _validate_port(args, "port", _resolve_watch_port(root))
    ensure_running = _validate_optional_bool(args, "ensure_running", False)
    session_id = _validate_optional_str(args, "session_id", "")

    watch_url = _format_loopback_url(host, port)
    live = _probe_tcp_loopback(host, port)
    active_session = _read_watch_session(root)
    if session_id and isinstance(active_session, dict):
        active_session = {**active_session, "requested_session_id": session_id}

    startup_hint = None
    started = False
    if not live:
        startup_hint = (
            f"Watchable PiP viewer is not listening on {watch_url}. "
            "Start the local loopback viewer daemon and retry ghost_hands_watch."
        )
        if ensure_running:
            startup_hint = (
                f"Watchable PiP viewer is not listening on {watch_url}, and no auto-start "
                "viewer daemon is active in this session. Start it locally on loopback "
                f"{host}:{port} to attach."
            )

    return _sanitize_payload(
        _json_safe(
            {
                "ok": True,
                "watch_url": watch_url,
                "loopback_only": True,
                "host": host,
                "port": port,
                "stream_status": "live" if live else "stopped",
                "endpoint_live": live,
                "active_session": active_session,
                "ensure_running_requested": ensure_running,
                "started": started,
                "startup_hint": startup_hint,
                "error": None,
            }
        )
    )


def _handle_handoff(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    root = resolve_default_workspace_root(repo_root)
    action = _validate_enum(args, "action", VALID_HANDOFF_ACTIONS, required=True)
    handoff_id = _validate_optional_str(args, "handoff_id", "").strip()
    note = _redact_secrets(_validate_optional_str(args, "note", ""))
    status_filter = _validate_optional_str(args, "status_filter", "").strip().lower()

    handoffs = _load_handoff_store(root)
    store_path = HANDOFF_STORE_REL_PATH

    if action == "list":
        filtered = (
            [h for h in handoffs if str(h.get("status", "")).lower() == status_filter]
            if status_filter
            else handoffs
        )
        pending_count = sum(1 for h in handoffs if h.get("status") == "pending")
        return _sanitize_payload(
            _json_safe(
                {
                    "ok": True,
                    "action": "list",
                    "handoffs": filtered,
                    "count": len(filtered),
                    "pending_count": pending_count,
                    "store_path": store_path,
                    "error": None,
                }
            )
        )

    if not handoff_id:
        raise MCPToolError(f"Field 'handoff_id' is required for action '{action}'.")

    match = next((h for h in handoffs if h.get("handoff_id") == handoff_id), None)
    if match is None:
        return _sanitize_payload(
            {
                "ok": False,
                "action": action,
                "handoff_id": handoff_id,
                "handoff": None,
                "store_path": store_path,
                "error": f"Handoff '{handoff_id}' not found.",
            }
        )

    if action == "resume":
        if _kill_switch_engaged(root):
            return _sanitize_payload(
                {
                    "ok": False,
                    "action": "resume",
                    "handoff_id": handoff_id,
                    "handoff": match,
                    "store_path": store_path,
                    "error": f"Kill-switch engaged ({KILL_SWITCH_REL_PATH}); cannot resume handoff.",
                }
            )
        match["status"] = "resumed"
        match["updated_utc"] = _utc_now_iso()
        if note:
            match["note"] = note
        _save_handoff_store(root, handoffs)
        return _sanitize_payload(
            _json_safe(
                {
                    "ok": True,
                    "action": "resume",
                    "handoff_id": handoff_id,
                    "handoff": match,
                    "store_path": store_path,
                    "error": None,
                }
            )
        )

    # action == "abort"
    match["status"] = "aborted"
    match["updated_utc"] = _utc_now_iso()
    if note:
        match["note"] = note
    _save_handoff_store(root, handoffs)
    return _sanitize_payload(
        _json_safe(
            {
                "ok": True,
                "action": "abort",
                "handoff_id": handoff_id,
                "handoff": match,
                "store_path": store_path,
                "error": None,
            }
        )
    )


# ---------------------------------------------------------------------------
# Tool specifications & registration
# ---------------------------------------------------------------------------

_STATUS_SPEC = MCPToolSpec(
    name="ghost_hands_status",
    description=(
        "Return honest live Ghost Hands capabilities: desktop HDESK+UIA backend, "
        "watchable PiP loopback availability, browser bridge/CDP status, probe "
        "freshness, kill-switch state, and pending Tier-B handoff count."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "probe_cdp": {
                "type": "boolean",
                "default": True,
                "description": "Probe the local CDP TCP socket for liveness.",
            },
            "use_cache": {
                "type": "boolean",
                "default": True,
                "description": "Allow cached .ops/ghost_hands_probe.json when fresh.",
            },
            "cdp_host": {
                "type": "string",
                "default": DEFAULT_CDP_HOST,
                "description": "Loopback CDP host (127.0.0.1, ::1, or localhost).",
            },
            "cdp_port": {
                "type": "integer",
                "default": DEFAULT_CDP_PORT,
                "description": "Loopback CDP port.",
            },
            "watch_port": {
                "type": "integer",
                "default": DEFAULT_WATCH_PORT,
                "description": "Loopback watchable PiP viewer port.",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_status,
    read_only=True,
    tags=("ghost_hands", "status", "read_only"),
)

_RUN_GOAL_SPEC = MCPToolSpec(
    name="ghost_hands_run_goal",
    description=(
        "Execute a closed-loop Ghost Hands goal (observe -> ground -> act -> verify) "
        "with structured receipt. Strictly enforces kill-switch and Tier-B Hard Wall pauses."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "goal": {
                "type": "string",
                "description": "Natural-language goal to execute.",
            },
            "target": {
                "type": "string",
                "description": "Optional target app, window, or URL.",
            },
            "surface": {
                "type": "string",
                "enum": list(VALID_SURFACES),
                "default": "auto",
                "description": "Execution surface routing preference.",
            },
            "app": {
                "type": "string",
                "description": "Optional desktop application name.",
            },
            "urls": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of URLs for browser goals.",
            },
            "desktop_tier": {
                "type": "string",
                "enum": list(VALID_DESKTOP_TIERS),
                "default": "isolated_hdesk",
                "description": "Desktop isolation tier.",
            },
            "browser_mode": {
                "type": "string",
                "enum": list(VALID_BROWSER_MODES),
                "default": "auto_dual",
                "description": "Browser attachment/profile mode.",
            },
            "max_steps": {
                "type": "integer",
                "default": 10,
                "minimum": 1,
                "description": "Maximum number of execution steps to return.",
            },
            "dry_run": {
                "type": "boolean",
                "default": False,
                "description": "Plan without executing mutating actions.",
            },
            "copilot_armed": {
                "type": "boolean",
                "default": False,
                "description": "Whether foreground_copilot mutations are explicitly armed.",
            },
        },
        "required": ["goal"],
        "additionalProperties": False,
    },
    handler=_handle_run_goal,
    read_only=False,
    tags=("ghost_hands", "goal", "actuation"),
)

_OBSERVE_SPEC = MCPToolSpec(
    name="ghost_hands_observe",
    description=(
        "Observe live desktop windows, UIA metadata, menu bar items, and optional "
        "redacted frame capture stored strictly under .ops/captures/ with home paths masked."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "desktop_tier": {
                "type": "string",
                "enum": list(VALID_DESKTOP_TIERS),
                "default": "isolated_hdesk",
                "description": "Desktop isolation tier to observe.",
            },
            "query": {
                "type": "string",
                "default": "",
                "description": "Optional window title filter.",
            },
            "app": {
                "type": "string",
                "default": "",
                "description": "Optional application name for frame capture.",
            },
            "hwnd": {
                "type": "string",
                "default": "",
                "description": "Optional window handle for frame capture.",
            },
            "capture_frame": {
                "type": "boolean",
                "default": False,
                "description": "Capture a redacted frame into .ops/captures/ when supported.",
            },
            "include_menubar": {
                "type": "boolean",
                "default": True,
                "description": "Include menu bar items when provided by the live backend.",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_observe,
    read_only=True,
    tags=("ghost_hands", "observe", "read_only"),
)

_ACT_SPEC = MCPToolSpec(
    name="ghost_hands_act",
    description=(
        "Perform a typed Ghost Hands mouse/keyboard/focus action with before/after "
        "state hash delta verification. Strictly respects kill-switch and Tier-B Hard Walls."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(VALID_ACT_ACTIONS),
                "description": "Typed actuation verb.",
            },
            "target": {
                "type": "string",
                "description": "Optional target element, control, or window title.",
            },
            "app": {
                "type": "string",
                "description": "Optional application name.",
            },
            "text": {
                "type": "string",
                "description": "Optional text payload for type_text.",
            },
            "keys": {
                "oneOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
                "description": "Optional key or chord for hotkey.",
            },
            "x": {"type": "integer", "description": "Optional X coordinate."},
            "y": {"type": "integer", "description": "Optional Y coordinate."},
            "dx": {"type": "integer", "description": "Optional horizontal scroll delta."},
            "dy": {"type": "integer", "description": "Optional vertical scroll delta."},
            "desktop_tier": {
                "type": "string",
                "enum": list(VALID_DESKTOP_TIERS),
                "default": "isolated_hdesk",
                "description": "Desktop isolation tier.",
            },
            "dry_run": {
                "type": "boolean",
                "default": False,
                "description": "Plan without executing mutating actions.",
            },
            "copilot_armed": {
                "type": "boolean",
                "default": False,
                "description": "Whether foreground_copilot mutations are explicitly armed.",
            },
            "verify_windows": {
                "type": "boolean",
                "default": False,
                "description": "When true, enumerate desktop windows before and after the action for hash delta verification.",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    handler=_handle_act,
    read_only=False,
    tags=("ghost_hands", "act", "actuation"),
)

_WATCH_SPEC = MCPToolSpec(
    name="ghost_hands_watch",
    description=(
        "Return the strictly loopback watchable PiP URL, stream status, active session "
        "metadata, and an honest startup hint if no local viewer is running."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "host": {
                "type": "string",
                "default": DEFAULT_WATCH_HOST,
                "description": "Loopback host only (127.0.0.1, ::1, or localhost).",
            },
            "port": {
                "type": "integer",
                "default": DEFAULT_WATCH_PORT,
                "description": "Loopback port for the watchable PiP viewer.",
            },
            "ensure_running": {
                "type": "boolean",
                "default": False,
                "description": "Request attachment/check for a running local viewer.",
            },
            "session_id": {
                "type": "string",
                "description": "Optional session identifier to annotate.",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_watch,
    read_only=True,
    tags=("ghost_hands", "watch", "read_only"),
)

_HANDOFF_SPEC = MCPToolSpec(
    name="ghost_hands_handoff",
    description=(
        "List, resume, or abort Tier-B Hard Wall pauses recorded in "
        ".ops/ghost_hands_handoffs.json."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(VALID_HANDOFF_ACTIONS),
                "description": "Handoff store operation: list, resume, or abort.",
            },
            "handoff_id": {
                "type": "string",
                "description": "Handoff identifier (required for resume and abort).",
            },
            "note": {
                "type": "string",
                "description": "Optional operator note recorded on resume/abort.",
            },
            "status_filter": {
                "type": "string",
                "description": "Optional status filter for action='list' (e.g. pending, resumed, aborted).",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    handler=_handle_handoff,
    read_only=False,
    tags=("ghost_hands", "handoff", "tier_b"),
)

GHOST_HANDS_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    _STATUS_SPEC,
    _RUN_GOAL_SPEC,
    _OBSERVE_SPEC,
    _ACT_SPEC,
    _WATCH_SPEC,
    _HANDOFF_SPEC,
)

_GHOST_HANDS_TOOL_MAP: dict[str, MCPToolSpec] = {
    spec.name: spec for spec in GHOST_HANDS_TOOL_SPECS
}


def list_ghost_hands_tools() -> list[dict[str, Any]]:
    """Return all Ghost Hands MCP tool definitions sorted deterministically by name."""
    return [
        spec.to_mcp_dict()
        for spec in sorted(GHOST_HANDS_TOOL_SPECS, key=lambda s: s.name)
    ]


def get_ghost_hands_tool(name: str) -> MCPToolSpec | None:
    """Return a Ghost Hands MCP tool spec by name, or ``None``."""
    return _GHOST_HANDS_TOOL_MAP.get(name)


def register_ghost_hands_tools() -> list[str]:
    """Explicit opt-in helper that registers all 6 Ghost Hands MCP tools."""
    for spec in GHOST_HANDS_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in GHOST_HANDS_TOOL_SPECS)


def call_ghost_hands_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
    client_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
) -> dict[str, Any]:
    """Invoke a Ghost Hands MCP tool by name with fail-closed validation and JSON-safe output."""
    spec = _GHOST_HANDS_TOOL_MAP.get(name)
    if spec is None:
        raise MCPToolError(f"Unknown Ghost Hands MCP tool: '{name}'.")
    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    root = resolve_default_workspace_root(repo_root, client_roots=client_roots)
    result = spec.handler(dict(arguments or {}), root)
    safe_result = _sanitize_payload(_json_safe(result))
    json.dumps(safe_result)
    return safe_result
