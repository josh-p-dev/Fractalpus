"""Cellular CLI command: ``fractalpus hands`` (alias: ``fractalpus ghost-hands``).

Extracted verbatim from ``scripts/fractalpus_cli.py`` as part of the v360
cellular CLI architecture (Epic #1997 / #2012). Shared infrastructure helpers
remain accessed through :func:`fractalpus.commands._shared.get_cli_module` so
monkeypatching on ``scripts.fractalpus_cli`` continues to work seamlessly.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from fractalpus.commands import CommandSpec, register_command
from fractalpus.commands._shared import get_cli_module

# ---------------------------------------------------------------------------
# Ghost Hands constants
# ---------------------------------------------------------------------------

_GH_BUILD_HINT = (
    "cargo build --manifest-path crates/fractalpus-ghost-hands/Cargo.toml "
    "--release --features windows_live --bin ghost-hands-cli"
)
_GH_TELEMETRY_COMMANDS = frozenset({"operator", "capture", "probe", "topology"})
_GH_KILL_SWITCH_GATED_COMMANDS = frozenset({"operator", "capture", "probe", "topology"})
_GH_LIVE_COMMANDS = frozenset({"operator", "capture", "probe", "topology"})
_GH_KILL_SWITCH_ENV_VAR = "FRACTALPUS_GHOST_HANDS_KILL_SWITCH"
_GH_KILL_SWITCH_TRUE_VALUES = frozenset({"1", "true", "TRUE"})
_GH_DAEMON_ADDR_ENV_VAR = "FRACTALPUS_GHOST_HANDS_DAEMON_ADDR"


# ---------------------------------------------------------------------------
# Ghost Hands helpers
# ---------------------------------------------------------------------------

def _gh_discover_repo_root(start: Path) -> Path:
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
            except Exception:
                pass
    for anc in (start, *start.parents):
        if (anc / ".ops").is_dir() or (anc / ".git").exists():
            return anc
    return start


def _gh_is_kill_switch_engaged(ks_path: Path) -> bool:
    for env_key in ("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", _GH_KILL_SWITCH_ENV_VAR):
        if os.environ.get(env_key, "") in _GH_KILL_SWITCH_TRUE_VALUES:
            return True
    if ks_path.exists():
        return True
    if ks_path.name == "ghost_hands_kill_switch":
        legacy = ks_path.with_name("ghost_hands_kill_switch")
        if legacy.exists():
            return True
    return False


def _gh_parse_hwnd_int(raw: str) -> int | None:
    s = raw.strip().lower()
    try:
        if s.startswith("0x"):
            return int(s, 16)
        return int(s, 10)
    except ValueError:
        return None


def _gh_hwnd_is_allowlisted(raw_hwnd: str, allowlist: list[str]) -> bool:
    norm = raw_hwnd.strip().lower()
    if not norm:
        return False
    if norm == "owned-demo":
        return True
    norm_int = _gh_parse_hwnd_int(norm)
    for entry in allowlist:
        cand = str(entry).strip().lower()
        if not cand:
            continue
        if cand == norm:
            return True
        if norm_int is not None:
            cand_int = _gh_parse_hwnd_int(cand)
            if cand_int is not None and cand_int == norm_int:
                return True
    return False


def _gh_get_caller_tier() -> str | None:
    for env_key in ("FRACTALPUS_LEVEL", "PCP_LEVEL"):
        val = os.environ.get(env_key, "").strip().upper()
        if val:
            return val
    return None


def _gh_check_authorization(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    command: str,
) -> str | None:
    if command not in _GH_LIVE_COMMANDS:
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
    elif command == "probe":
        if raw_hwnd is not None and not _gh_hwnd_is_allowlisted(str(raw_hwnd), hwnd_allowlist):
            return "target_not_allowlisted"

    return None


def _gh_utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _gh_resolve_path(raw: str, repo_root: Path) -> Path:
    p = Path(raw).expanduser()
    if p.is_absolute():
        return p
    return repo_root / p


def _gh_load_context(args: argparse.Namespace) -> dict[str, Any]:
    cli = get_cli_module()
    raw_repo = getattr(args, "gh_repo_root", None)
    repo_root = (
        Path(raw_repo).expanduser().resolve()
        if raw_repo
        else _gh_discover_repo_root(Path.cwd().resolve())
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
        or fallback_root.get("ghost_hands")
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
        (
            (loaded.get("ghost_hands") if isinstance(loaded.get("ghost_hands"), dict) else None)
            or (loaded.get("ghost_hands") if isinstance(loaded.get("ghost_hands"), dict) else None)
        )
        if isinstance(loaded, dict)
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
    allowed_tiers = [str(x) for x in allowed_tiers_raw] if isinstance(allowed_tiers_raw, list) else list(defaults["allowed_tiers"])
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
        raw_gh_daemon_addr = os.environ.get(_GH_DAEMON_ADDR_ENV_VAR, "").strip() or None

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


def _gh_resolve_binary(repo_root: Path) -> Path | None:
    from fractalpus.ghost_hands.native_probe import resolve_ghost_hands_cli_binary

    return resolve_ghost_hands_cli_binary(repo_root=repo_root)


def _gh_parse_daemon_addr(raw: str) -> tuple[str, int] | None:
    """Parse ``host:port`` (including ``[ipv6]:port``) into ``(host, port)`` or ``None``."""
    text = str(raw or "").strip()
    if not text or ":" not in text:
        return None
    host_raw, port_raw = text.rsplit(":", 1)
    host = host_raw.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if not host or any(ch.isspace() for ch in host):
        return None
    try:
        port = int(port_raw.strip())
    except ValueError:
        return None
    if port < 1 or port > 65535:
        return None
    return (host, port)


def _gh_probe_daemon(host: str, port: int, *, timeout: float = 0.5) -> dict[str, Any]:
    """Probe ``gh_daemon`` via persistent loopback client (``PING`` + ``STATUS``)."""
    cli = get_cli_module()
    try:
        mod = cli._import_fractalpus_module("ghost_hands.gh_daemon_client")
        client_cls = getattr(mod, "DaemonClient")
    except (ImportError, AttributeError):
        from fractalpus.ghost_hands.daemon_client import DaemonClient as client_cls  # type: ignore[no-redef]
    with client_cls(host=host, port=port, timeout=timeout) as client:
        client.ping()
        status = client.status()
    return {
        "connected": True,
        "addr": f"{host}:{port}",
        "status": status,
    }


def _gh_append_outcome(outcomes_path: Path, record: dict[str, Any]) -> None:
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with outcomes_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)


def _gh_build_outcome_record(
    command: str,
    payload: dict[str, Any],
    *,
    exit_code: int | None = None,
) -> dict[str, Any]:
    raw_latency = payload.get("action_latency_ms", 0.0)
    if isinstance(raw_latency, bool) or not isinstance(raw_latency, (int, float)):
        latency = 0.0
    else:
        latency = float(raw_latency)

    record: dict[str, Any] = {
        "timestamp_utc": str(payload.get("timestamp_utc") or _gh_utc_now_iso()),
        "command": str(payload.get("command") or command),
        "backend": str(payload.get("backend") or "unknown"),
        "task_success": bool(payload.get("task_success") is True),
        "action_latency_ms": latency,
        "dirty_rect_hit": bool(payload.get("dirty_rect_hit") is True),
        "preempted": bool(payload.get("preempted") is True),
        "abstained": bool(payload.get("abstained") is True),
    }
    for key in (
        "mode",
        "reason",
        "wndproc_clicks",
        "wndproc_keys",
        "dirty_tiles_count",
        "ok",
        "exit_code",
        "gh_daemon_keepalive",
        "gh_daemon_fallback",
        "gh_daemon_error",
    ):
        if key in payload:
            record[key] = payload[key]
    if exit_code is not None and "exit_code" not in record:
        record["exit_code"] = exit_code
    return record


def _gh_parse_json_stdout(stdout_text: str) -> dict[str, Any] | None:
    stripped = stdout_text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(stripped.splitlines()):
        cand = line.strip()
        if not cand.startswith("{"):
            continue
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _gh_median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def cmd_ghost_hands_kill_switch(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    ctx = _gh_load_context(args)
    ks_path: Path = ctx["kill_switch_path"]
    action = str(args.action)
    if action == "engage":
        ks_path.parent.mkdir(parents=True, exist_ok=True)
        cli._atomic_write_text(ks_path, _gh_utc_now_iso() + "\n")
    elif action == "clear":
        ks_path.unlink(missing_ok=True)
    engaged = _gh_is_kill_switch_engaged(ks_path)
    payload = {
        "command": "kill-switch",
        "action": action,
        "path": str(ks_path),
        "engaged": engaged,
        "ok": True,
    }
    print(json.dumps(payload))
    return 0


def cmd_gh_auth(args: argparse.Namespace) -> int:
    ctx = _gh_load_context(args)
    ks_path: Path = ctx["kill_switch_path"]
    payload = {
        "command": "auth",
        "ok": True,
        "enabled": ctx["enabled"],
        "allowed_tiers": ctx["allowed_tiers"],
        "max_lease_ttl_sec": ctx["max_lease_ttl_sec"],
        "hwnd_allowlist": ctx["hwnd_allowlist"],
        "process_allowlist": ctx["process_allowlist"],
        "kill_switch_path": str(ks_path),
        "kill_switch_engaged": _gh_is_kill_switch_engaged(ks_path),
        "outcomes_log_path": str(ctx["outcomes_log_path"]),
    }
    if ctx["as_json"]:
        print(json.dumps(payload))
    else:
        for k, v in payload.items():
            if k in ("command", "ok"):
                continue
            print(f"{k}: {v}")
    return 0


def cmd_gh_replay(args: argparse.Namespace) -> int:
    ctx = _gh_load_context(args)
    ol_path: Path = ctx["outcomes_log_path"]
    limit = int(getattr(args, "limit", 20))
    records: list[dict[str, Any]] = []
    malformed_lines = 0
    if ol_path.is_file():
        with ol_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    malformed_lines += 1
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
                else:
                    malformed_lines += 1

    count = len(records)
    success_count = sum(1 for r in records if r.get("task_success") is True)
    dirty_hits = sum(1 for r in records if r.get("dirty_rect_hit") is True)
    preemptions = sum(1 for r in records if r.get("preempted") is True)
    abstentions = sum(1 for r in records if r.get("abstained") is True)
    latencies = [
        float(v)
        for r in records
        for v in (r.get("action_latency_ms"),)
        if not isinstance(v, bool) and isinstance(v, (int, float))
    ]
    med_lat = _gh_median(latencies)
    summary = {
        "count": count,
        "success_count": success_count,
        "success_rate": round(success_count / count, 4) if count > 0 else None,
        "p50_latency_ms": round(med_lat, 3) if med_lat is not None else None,
        "dirty_rect_hit_rate": round(dirty_hits / count, 4) if count > 0 else None,
        "preemptions": preemptions,
        "abstentions": abstentions,
        "abstention_rate": round(abstentions / count, 4) if count > 0 else None,
        "malformed_lines": malformed_lines,
    }
    entries = records if limit <= 0 else records[-limit:]
    payload = {
        "command": "replay",
        "ok": True,
        "outcomes_log_path": str(ol_path),
        "summary": summary,
        "entries": entries,
    }
    if ctx["as_json"]:
        print(json.dumps(payload))
    else:
        print(f"outcomes_log_path: {ol_path}")
        print(
            f"count={count} success={success_count} "
            f"success_rate={summary['success_rate']} "
            f"p50_latency_ms={summary['p50_latency_ms']} "
            f"dirty_rect_hit_rate={summary['dirty_rect_hit_rate']} "
            f"preemptions={preemptions} abstentions={abstentions} "
            f"abstention_rate={summary['abstention_rate']} "
            f"malformed_lines={malformed_lines}"
        )
    return 0


def _gh_status_is_unhealthy(parsed: dict[str, Any]) -> bool:
    return (
        parsed.get("ok") is False
        or parsed.get("kill_switch_engaged") is True
        or parsed.get("available") is False
        or parsed.get("ready") is False
        or parsed.get("healthy") is False
        or parsed.get("enabled") is False
    )


def _gh_run_native(args: argparse.Namespace, command: str) -> int:
    cli = get_cli_module()
    _subproc = getattr(cli, "subprocess", subprocess)
    ctx = _gh_load_context(args)
    ks_path: Path = ctx["kill_switch_path"]
    ol_path: Path = ctx["outcomes_log_path"]
    as_json: bool = ctx["as_json"]

    # Kill-switch pre-check BEFORE locating or invoking gh_cli.
    if command in _GH_KILL_SWITCH_GATED_COMMANDS and _gh_is_kill_switch_engaged(ks_path):
        receipt = {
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
        _gh_append_outcome(ol_path, _gh_build_outcome_record(command, receipt, exit_code=2))
        print(json.dumps(receipt))
        return 2

    # Authorization policy pre-check BEFORE locating or invoking gh_cli.
    auth_reason = _gh_check_authorization(args, ctx, command)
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
        if command in _GH_TELEMETRY_COMMANDS:
            _gh_append_outcome(ol_path, _gh_build_outcome_record(command, receipt, exit_code=2))
        print(json.dumps(receipt))
        return 2

    # Opt-in gh_daemon daemon keep-alive probe (runs ONLY after kill-switch + authorization pass).
    gh_daemon_addr_raw: str | None = ctx.get("gh_daemon_addr_raw")
    gh_daemon_meta: dict[str, Any] = {}
    if gh_daemon_addr_raw:
        parsed_addr = _gh_parse_daemon_addr(gh_daemon_addr_raw)
        if parsed_addr is None:
            gh_daemon_meta = {"gh_daemon_fallback": True, "gh_daemon_error": f"invalid_gh_daemon_addr:{gh_daemon_addr_raw}"}
        else:
            try:
                probe = _gh_probe_daemon(parsed_addr[0], parsed_addr[1])
                if command == "status":
                    gh_daemon_meta = {"gh_daemon": probe}
                elif command in _GH_LIVE_COMMANDS:
                    gh_daemon_meta = {"gh_daemon_keepalive": True, "gh_daemon_status": probe["status"]}
            except Exception as exc:
                gh_daemon_meta = {"gh_daemon_fallback": True, "gh_daemon_error": str(exc)}

    gh_bin = _gh_resolve_binary(ctx["repo_root"])
    if gh_bin is None:
        if command == "status" and gh_daemon_meta.get("gh_daemon", {}).get("connected") is True:
            receipt: dict[str, Any] = {
                "command": command,
                "ok": True,
                "backend": "gh_daemon",
                "task_success": True,
                "action_latency_ms": 0.0,
                "dirty_rect_hit": False,
                "preempted": False,
                "abstained": False,
                "reason": "gh_cli_not_found",
                "build_hint": _GH_BUILD_HINT,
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
            "build_hint": _GH_BUILD_HINT,
        }
        if gh_daemon_meta:
            receipt.update(gh_daemon_meta)
        if command in _GH_TELEMETRY_COMMANDS:
            _gh_append_outcome(ol_path, _gh_build_outcome_record(command, receipt, exit_code=2))
        if as_json:
            print(json.dumps(receipt))
        else:
            print(f"error: ghost-hands-cli binary not found. Build with: {_GH_BUILD_HINT}", file=sys.stderr)
        return 2

    cmd_args: list[str]
    if command == "status":
        cmd_args = ["status", "--kill-switch-path", str(ks_path), "--json"]
    elif command == "topology":
        cmd_args = ["topology", "--json"]
    elif command == "capture":
        hwnd = str(getattr(args, "hwnd", None) or "owned-demo")
        cmd_args = ["capture", "--hwnd", hwnd, "--kill-switch-path", str(ks_path), "--json"]
    elif command == "probe":
        cmd_args = ["probe", "--text", str(args.text)]
        hwnd = getattr(args, "hwnd", None)
        if hwnd:
            cmd_args.extend(["--hwnd", str(hwnd)])
        cmd_args.append("--json")
    elif command == "operator":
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
    else:
        raise ValueError(f"Unsupported Ghost Hands command: {command}")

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
        if command in _GH_TELEMETRY_COMMANDS:
            _gh_append_outcome(ol_path, _gh_build_outcome_record(command, receipt, exit_code=2))
        print(json.dumps(receipt))
        return 2

    stdout_text = proc.stdout or ""
    if command == "status":
        parsed = _gh_parse_json_stdout(stdout_text)
        unhealthy = parsed is not None and _gh_status_is_unhealthy(parsed)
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
    if command in _GH_TELEMETRY_COMMANDS:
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
            _gh_append_outcome(ol_path, _gh_build_outcome_record(command, receipt, exit_code=2))
            if proc.stderr:
                sys.stderr.write(proc.stderr)
            print(json.dumps(receipt))
            return 2
        if gh_daemon_meta:
            parsed.update(gh_daemon_meta)
        _gh_append_outcome(ol_path, _gh_build_outcome_record(command, parsed, exit_code=proc.returncode))
        if gh_daemon_meta:
            print(json.dumps(parsed))
        elif stdout_text:
            sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
        return int(proc.returncode)

    if stdout_text:
        sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
    elif proc.stderr:
        sys.stderr.write(proc.stderr)
    return int(proc.returncode)


def _ghost_hands_organ_catalog() -> list[dict[str, Any]]:
    """Return availability catalog for extended Ghost Hands organ modules."""
    from fractalpus.ghost_hands.crucible_leaderboard import LeaderboardEntry
    from fractalpus.ghost_hands.crucibles.creative_canvas_mission import (
        ParallelChromeCDPMissionReceipt,
    )
    from fractalpus.ghost_hands.crucibles.productivity_mission import (
        ProductivityMissionConfig,
    )
    from fractalpus.ghost_hands.crucibles.superlinear_100x_crucible import (
        SuperlinearCrucibleConfig,
    )
    from fractalpus.ghost_hands.crucibles.visual_drift_recovery import (
        VisualDriftCrucibleReceipt,
    )
    from fractalpus.ghost_hands.hardware_seat_broker import SeatPlane
    from fractalpus.ghost_hands.optical_sieve import ContactSheetBuilder
    from fractalpus.ghost_hands.parallel_asset_browser import AssetRequest
    from fractalpus.ghost_hands.selector_migrator import SelectorDriftFinding
    from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric
    from fractalpus.ghost_hands.smartscript_compiler import (
        GhostHandsSmartScriptCompiler,
    )
    from fractalpus.ghost_hands.speculative_executor import ConflictDecision
    from fractalpus.ghost_hands.studio_pipeline import PipelineCycleError
    from fractalpus.ghost_hands.tier_b_ux import TierBApprovalPrompt
    from fractalpus.ghost_hands.universal_apps import UniversalAppRegistry
    from fractalpus.ghost_hands.window_isolation_guard import WindowIsolationError

    symbols: tuple[tuple[str, Any], ...] = (
        ("crucible_leaderboard", LeaderboardEntry),
        ("crucibles.creative_canvas_mission", ParallelChromeCDPMissionReceipt),
        ("crucibles.productivity_mission", ProductivityMissionConfig),
        ("crucibles.superlinear_100x_crucible", SuperlinearCrucibleConfig),
        ("crucibles.visual_drift_recovery", VisualDriftCrucibleReceipt),
        ("hardware_seat_broker", SeatPlane),
        ("optical_sieve", ContactSheetBuilder),
        ("parallel_asset_browser", AssetRequest),
        ("selector_migrator", SelectorDriftFinding),
        ("shared_world_state", SharedWorldStateFabric),
        ("smartscript_compiler", GhostHandsSmartScriptCompiler),
        ("speculative_executor", ConflictDecision),
        ("studio_pipeline", PipelineCycleError),
        ("tier_b_ux", TierBApprovalPrompt),
        ("universal_apps", UniversalAppRegistry),
        ("window_isolation_guard", WindowIsolationError),
    )
    return [
        {
            "module": f"fractalpus.ghost_hands.{mod_name}",
            "symbol": getattr(sym, "__name__", str(sym)),
            "available": True,
        }
        for mod_name, sym in symbols
    ]


def cmd_gh_status(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "status")


def cmd_gh_topology(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "topology")


def cmd_gh_capture(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "capture")


def cmd_gh_probe(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "probe")


def cmd_gh_operator(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "operator")


def _gh_emit_error(command: str, exc: Exception, as_json: bool) -> int:
    if as_json:
        payload: dict[str, Any] = {
            "ok": False,
            "command": command,
            "error_type": exc.__class__.__name__,
            "error": str(exc),
        }
        code = getattr(exc, "code", None)
        if code is not None:
            payload["code"] = code
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        sys.stderr.write(f"error ({command}): {exc.__class__.__name__}: {exc}\n")
    return 1


def _assert_kill_switch_clear(kill_switch_path: str | Path | None = None) -> None:
    """Fail-closed Ghost Hands kill-switch check (env var + sentinel file)."""
    from fractalpus.ghost_hands.errors import KillSwitchError

    for env_key in ("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", "FRACTALPUS_GHOST_HANDS_KILL_SWITCH"):
        env_val = os.environ.get(env_key, "").strip().lower()
        if env_val in {"1", "true", "yes", "on", "engaged"}:
            raise KillSwitchError(f"{env_key} is engaged")
    candidates: list[Path] = []
    if kill_switch_path is not None:
        candidates.append(Path(kill_switch_path))
    candidates.append(Path(".ops/ghost_hands_kill_switch"))
    candidates.append(Path(".ops/ghost_hands_kill_switch"))
    for path in candidates:
        if path.exists():
            raise KillSwitchError(f"Kill-switch sentinel file present: {path}")


def cmd_gh_visual_qa(args: argparse.Namespace) -> int:
    ctx = _gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    trace_path = getattr(args, "trace_out", None) or ctx["outcomes_log_path"]
    vision_mode = getattr(args, "vision_mode", "jev-pyramid") or "jev-pyramid"
    try:
        _assert_kill_switch_clear(ctx["kill_switch_path"])
        from fractalpus.ghost_hands.visual_pr_gate import run_cli_visual_qa

        result = run_cli_visual_qa(
            target=args.target,
            out_path=getattr(args, "out", None),
            db_path=getattr(args, "db", None),
            trace_path=trace_path,
            gh_bin=getattr(args, "gh_bin", None),
            vision_mode=vision_mode,
            kill_switch_path=ctx["kill_switch_path"],
            repo_root=ctx.get("repo_root"),
        )
    except Exception as exc:
        return _gh_emit_error("visual-qa", exc, as_json)

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"visual-qa target={result.get('target', args.target)} "
            f"ok={bool(result.get('ok'))} "
            f"vision_mode={result.get('vision_mode', vision_mode)} "
            f"defects_count={result.get('defects_count', '?')} "
            f"screenshot_path={result.get('screenshot_path', '?')} "
            f"out_path={result.get('out_path', getattr(args, 'out', None))}"
        )
    return 0 if bool(result.get("ok")) else 1


def cmd_gh_find(args: argparse.Namespace) -> int:
    ctx = _gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        from fractalpus.ghost_hands.jev_vision_pyramid import JevVisualPyramid
    except Exception as exc:
        return _gh_emit_error("find", exc, as_json)

    try:
        pyramid = JevVisualPyramid()
        result = pyramid.find_target(args.image, args.query)
        payload = result.to_dict() if hasattr(result, "to_dict") else vars(result)
    except Exception as exc:
        return _gh_emit_error("find", exc, as_json)

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(
            f"find image={args.image} query={args.query!r} "
            f"found={payload.get('found', payload.get('ok', '?'))} "
            f"bbox={payload.get('bbox', '?')} "
            f"confidence={payload.get('confidence', '?')}"
        )
    return 0 if payload.get("found", payload.get("ok", True)) else 1


def cmd_gh_index(args: argparse.Namespace) -> int:
    ctx = _gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        raise RuntimeError("Legacy element index engine was removed in v3; use `fractalpus.ghost_hands.element_store`.")
    except Exception as exc:
        return _gh_emit_error("index", exc, as_json)


def cmd_gh_pool(args: argparse.Namespace) -> int:
    ctx = _gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        raw_tasks = str(args.tasks)
        tasks_path = Path(raw_tasks)
        tasks_text = tasks_path.read_text(encoding="utf-8") if tasks_path.is_file() else raw_tasks
        tasks = json.loads(tasks_text)
        if not isinstance(tasks, list) or not all(isinstance(item, dict) for item in tasks):
            raise ValueError("--tasks must be a JSON array of objects (or path to a JSON file containing one).")
    except Exception as exc:
        return _gh_emit_error("pool", exc, as_json)

    try:
        raise RuntimeError("Legacy pool batch runner was removed in v3; use `fractalpus.ghost_hands_pool`.")
    except Exception as exc:
        return _gh_emit_error("pool", exc, as_json)


def cmd_gh_dispatch(args: argparse.Namespace) -> int:
    ctx = _gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        from fractalpus.ghost_hands.element_store import ElementStore
        from fractalpus.ghost_hands.hybrid_dispatch import (
            DEFAULT_CDP_URL,
            HybridDispatcher,
            build_live_cdp_backend,
            load_fixture_dispatcher,
        )
    except Exception as exc:
        return _gh_emit_error("dispatch", exc, as_json)

    store = None
    try:
        if args.fixture:
            dispatcher, _fixture = load_fixture_dispatcher(Path(str(args.fixture)))
        else:
            store = ElementStore(args.db) if args.db else None
            cdp_url = str(
                getattr(args, "cdp_url", None)
                or os.environ.get("FRACTALPUS_CDP_URL")
                or DEFAULT_CDP_URL
            ).strip()
            cdp_manager, cdp_invoker = build_live_cdp_backend(cdp_url, origin=str(args.origin))
            dispatcher = HybridDispatcher(
                element_store=store,
                cdp_manager=cdp_manager,
                cdp_invoker=cdp_invoker,
                native_bridge=None,
            )

        receipt = dispatcher.dispatch(
            tab=str(args.tab),
            target=str(args.target),
            origin=str(args.origin),
            force_vision=bool(args.force_vision),
            occluded=bool(args.occluded),
            canvas=bool(args.canvas),
            unlabelled=bool(args.unlabelled),
        )
    except Exception as exc:
        return _gh_emit_error("dispatch", exc, as_json)
    finally:
        if store is not None:
            store.close()

    payload = receipt.to_dict()
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"dispatch tab={receipt.tab} target={receipt.target} "
            f"route={receipt.route_taken} ok={receipt.ok} "
            f"focus_theft={receipt.focus_theft_events} "
            f"vlm_reduction_pct={receipt.vlm_token_reduction_pct}"
        )
    return 0 if receipt.ok else 1


def cmd_gh_hunt(args: argparse.Namespace) -> int:
    ctx = _gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        raise RuntimeError("Legacy visual hunt engine was removed in v3; use `fractalpus hands validate-trace`.")
    except Exception as exc:
        return _gh_emit_error("hunt", exc, as_json)


def cmd_gh_counterfactual(args: argparse.Namespace) -> int:
    try:
        from fractalpus.ghost_hands.counterfactual_harness import main as counterfactual_main
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    argv: list[str] = ["--mode", str(args.mode)]
    if args.rubric_path:
        argv.extend(["--rubric-path", str(args.rubric_path)])
    if args.output:
        argv.extend(["--output", str(args.output)])
    if not bool(args.headless):
        argv.append("--no-headless")
    return int(counterfactual_main(argv))


def cmd_gh_ab_diff(args: argparse.Namespace) -> int:
    try:
        from fractalpus.ghost_hands.ab_diff_runner import main as ab_diff_main
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    argv: list[str] = [
        "--baseline-url",
        str(args.baseline_url),
        "--candidate-url",
        str(args.candidate_url),
    ]
    if args.assertions_path:
        argv.extend(["--assertions-path", str(args.assertions_path)])
    if args.journey_path:
        argv.extend(["--journey-path", str(args.journey_path)])
    if args.output:
        argv.extend(["--output", str(args.output)])
    if not bool(args.headless):
        argv.append("--no-headless")
    if bool(getattr(args, "json", False)):
        argv.append("--json")
    return int(ab_diff_main(argv))


def cmd_gh_validate_trace(args: argparse.Namespace) -> int:
    from fractalpus.ghost_hands.trace_validator import serialize_trace_v1, validate_trace_v1

    path = Path(args.trace_path)
    if not path.is_file():
        print(json.dumps({"ok": False, "error": f"trace file not found: {path}"}))
        return 1
    results = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        ok, err = validate_trace_v1(obj)
        results.append({"ok": ok, "error": err, "serialized_len": len(serialize_trace_v1(obj)) if ok else 0})
    all_ok = all(r["ok"] for r in results)
    if getattr(args, "json", False):
        print(json.dumps({"ok": all_ok, "count": len(results), "results": results}, indent=2))
    else:
        print(f"validate-trace ok={all_ok} count={len(results)}")
    return 0 if all_ok else 1


def cmd_gh_scout(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    return cli._dispatch_script_main(
        "ghost_hands_research_scout",
        list(getattr(args, "gh_extra_args", []) or []),
        prog_label="fractalpus hands scout",
        pass_argv=True,
    )


def cmd_gh_defect(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    dt_mod = cli._import_fractalpus_module("ghost_hands.defect_ticket")
    payload = {
        "ok": True,
        "ticket": dt_mod.DefectTicket.__name__,
        "build_fn": dt_mod.build_defect_ticket.__name__,
        "validate_fn": dt_mod.validate_defect_ticket.__name__,
        "detect_fn": dt_mod.detect_all_defect_classes.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"ghost-hands defect ready ticket={payload['ticket']}")
    return 0


def cmd_gh_visual_gate(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    vg_mod = cli._import_fractalpus_module("ghost_hands.visual_pr_gate")
    payload = {
        "ok": True,
        "gate": vg_mod.VisualPrGate.__name__,
        "image_diff_fn": vg_mod.compute_image_diff_metrics.__name__,
        "html_diff_fn": vg_mod.diff_html_snapshots.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"ghost-hands visual-gate ready gate={payload['gate']}")
    return 0


def cmd_gh_cdp(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    cdp_mod = cli._import_fractalpus_module("ghost_hands.cdp_channel")
    payload = {
        "ok": True,
        "manager": cdp_mod.CDPChannelManager.__name__,
        "session": cdp_mod.CDPTabSession.__name__,
        "probe_fn": cdp_mod.probe_rendered_browser.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"ghost-hands cdp ready manager={payload['manager']}")
    return 0


def cmd_gh_modality(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    mr_mod = cli._import_fractalpus_module("modality_router")
    payload = {
        "ok": True,
        "router": mr_mod.ModalityRouter.__name__,
        "request": mr_mod.ModalityRouteRequest.__name__,
        "budget": mr_mod.ModalityBudget.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"ghost-hands modality ready router={payload['router']}")
    return 0


def cmd_gh_review_ux(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    vg_mod = cli._import_fractalpus_module("ghost_hands.visual_pr_gate")
    dt_mod = cli._import_fractalpus_module("ghost_hands.defect_ticket")
    before = getattr(args, "before", None)
    after = getattr(args, "after", None)
    if before and after:
        metrics = vg_mod.compute_image_diff_metrics(Path(before), Path(after))
        payload: dict[str, Any] = {
            "ok": True,
            "before": str(before),
            "after": str(after),
            "metrics": metrics,
        }
    else:
        payload = {
            "ok": True,
            "gate": vg_mod.VisualPrGate.__name__,
            "image_diff_fn": vg_mod.compute_image_diff_metrics.__name__,
            "html_diff_fn": vg_mod.diff_html_snapshots.__name__,
            "detect_fn": dt_mod.detect_all_defect_classes.__name__,
        }
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"ghost-hands review-ux ok={payload['ok']}")
    return 0


def _emit_gh_frame_io_error(
    args: argparse.Namespace,
    cmd_name: str,
    path: str | Path,
    exc: OSError,
) -> int:
    err_path = str(getattr(exc, "filename", None) or path)
    payload: dict[str, Any] = {
        "ok": False,
        "error": str(exc),
        "path": err_path,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"ghost-hands {cmd_name} error: {payload['error']} ({err_path})", file=sys.stderr)
    return 1


def cmd_gh_check_frames(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    jvp_mod = cli._import_fractalpus_module("ghost_hands.jev_vision_pyramid")
    prev_path = getattr(args, "prev", None)
    curr_path = getattr(args, "curr", None)
    threshold = int(getattr(args, "threshold", 4))
    if prev_path and curr_path:
        for candidate in (prev_path, curr_path):
            if not Path(candidate).is_file():
                return _emit_gh_frame_io_error(
                    args,
                    "check-frames",
                    candidate,
                    FileNotFoundError(2, "No such file or directory", str(candidate)),
                )
        try:
            short_circuit, reason, meta = jvp_mod.should_short_circuit_frames(
                Path(prev_path),
                Path(curr_path),
                dhash_max_hamming=threshold,
            )
        except OSError as exc:
            return _emit_gh_frame_io_error(args, "check-frames", prev_path, exc)
        payload: dict[str, Any] = {
            "ok": True,
            "short_circuit": short_circuit,
            "reason": reason,
            "threshold": threshold,
            "metadata": meta,
        }
    else:
        payload = {
            "ok": True,
            "short_circuit_fn": jvp_mod.should_short_circuit_frames.__name__,
            "pyramid": jvp_mod.JevVisualPyramid.__name__,
            "dhash_fn": jvp_mod.compute_dhash_64.__name__,
            "threshold": threshold,
        }
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"ghost-hands check-frames ok={payload['ok']}")
    return 0


def cmd_gh_compare(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    jvp_mod = cli._import_fractalpus_module("ghost_hands.jev_vision_pyramid")
    frame_a = getattr(args, "frame_a", None)
    frame_b = getattr(args, "frame_b", None)
    threshold = int(getattr(args, "threshold", 4))
    if frame_a and frame_b:
        for candidate in (frame_a, frame_b):
            if not Path(candidate).is_file():
                return _emit_gh_frame_io_error(
                    args,
                    "compare",
                    candidate,
                    FileNotFoundError(2, "No such file or directory", str(candidate)),
                )
        try:
            dhash_a = jvp_mod.compute_dhash_64(Path(frame_a))
            dhash_b = jvp_mod.compute_dhash_64(Path(frame_b))
            hamming = jvp_mod.dhash_hamming_distance(dhash_a, dhash_b)
            short_circuit, reason, _meta = jvp_mod.should_short_circuit_frames(
                Path(frame_a),
                Path(frame_b),
                dhash_max_hamming=threshold,
            )
        except OSError as exc:
            return _emit_gh_frame_io_error(args, "compare", frame_a, exc)
        payload: dict[str, Any] = {
            "ok": True,
            "frame_a": str(frame_a),
            "frame_b": str(frame_b),
            "dhash_a": dhash_a,
            "dhash_b": dhash_b,
            "hamming_distance": hamming,
            "short_circuit": short_circuit,
            "reason": reason,
        }
    else:
        payload = {
            "ok": True,
            "dhash_fn": jvp_mod.compute_dhash_64.__name__,
            "hamming_fn": jvp_mod.dhash_hamming_distance.__name__,
            "short_circuit_fn": jvp_mod.should_short_circuit_frames.__name__,
            "threshold": threshold,
        }
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"ghost-hands compare ok={payload['ok']}")
    return 0


def cmd_gh_digest(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    tv_mod = cli._import_fractalpus_module("ghost_hands.trace_validator")
    dt_mod = cli._import_fractalpus_module("ghost_hands.defect_ticket")
    trace_path = getattr(args, "trace", None)
    if trace_path:
        path = Path(trace_path)
        if not path.is_file():
            payload: dict[str, Any] = {"ok": False, "error": f"trace file not found: {path}"}
            print(json.dumps(payload, indent=2) if getattr(args, "json", False) else payload["error"])
            return 1
        validation = tv_mod.validate_trace_v1(path.read_text(encoding="utf-8"))
        payload = {
            "ok": bool(validation.get("ok", False)),
            "trace": str(path),
            "validation": validation,
        }
    else:
        payload = {
            "ok": True,
            "validator_fn": tv_mod.validate_trace_v1.__name__,
            "serializer_fn": tv_mod.serialize_trace_v1.__name__,
            "ticket_validator_fn": dt_mod.validate_defect_ticket.__name__,
            "detect_fn": dt_mod.detect_all_defect_classes.__name__,
        }
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"ghost-hands digest ok={payload['ok']}")
    return 0 if payload.get("ok", False) else 1


# ---------------------------------------------------------------------------
# Ghost Hands passthrough & parser registration
# ---------------------------------------------------------------------------

_GH_PASSTHROUGH_DISPATCH = {
    "scout": cmd_gh_scout,
}


def dispatch_gh_passthrough(argv: list[str]) -> int | None:
    """Dispatch Ghost Hands passthrough subcommands (``scout``).

    Accepts either ``["hands", "<subcmd>", ...]`` or ``["ghost-hands", "<subcmd>", ...]`` or ``["<subcmd>", ...]`` and
    returns the integer exit code when handled, or ``None`` otherwise.
    """
    if len(argv) >= 2 and argv[0] in ("hands", "ghost-hands") and argv[1] in _GH_PASSTHROUGH_DISPATCH:
        return int(_GH_PASSTHROUGH_DISPATCH[argv[1]](argparse.Namespace(gh_extra_args=list(argv[2:]))))
    if len(argv) >= 1 and argv[0] in _GH_PASSTHROUGH_DISPATCH:
        return int(_GH_PASSTHROUGH_DISPATCH[argv[0]](argparse.Namespace(gh_extra_args=list(argv[1:]))))
    return None


def register_extended_hands_parser(
    sub: argparse._SubParsersAction[Any],
    *,
    command_name: str = "hands",
) -> argparse.ArgumentParser:
    def _add_gh_common_args(
        target: argparse.ArgumentParser,
        *,
        suppress_defaults: bool,
        include_path_alias: bool = False,
    ) -> None:
        dflt = argparse.SUPPRESS if suppress_defaults else None
        target.add_argument("--repo-root", dest="gh_repo_root", default=dflt, help="Repository root for resolving config and relative paths.")
        target.add_argument("--config", dest="gh_config", default=dflt, help="Explicit config JSON path.")
        target.add_argument("--json", dest="gh_json", action="store_true", default=dflt, help="Output JSON.")
        if include_path_alias:
            target.add_argument("--kill-switch-path", "--path", dest="ghost_hands_kill_switch_path", default=dflt, help="Override kill-switch sentinel path.")
        else:
            target.add_argument("--kill-switch-path", dest="ghost_hands_kill_switch_path", default=dflt, help="Override kill-switch sentinel path.")
        target.add_argument("--outcomes-log", dest="gh_outcomes_log", default=dflt, help="Override Ghost Hands outcomes JSONL log path.")
        target.add_argument("--gh_daemon-addr", dest="gh_gh_daemon_addr", default=dflt, help="Optional ghost-handsd daemon loopback address (host:port) for keep-alive probing (env: FRACTALPUS_GHOST_HANDS_DAEMON_ADDR).")

    p_gh = sub.add_parser(command_name, help="Desktop/window Ghost Hands operator, capture, probe, topology, replay, auth, and kill-switch.")
    _add_gh_common_args(p_gh, suppress_defaults=False)
    gh_sub = p_gh.add_subparsers(dest="gh_command", required=True)

    p_gh_status = gh_sub.add_parser(
        "status",
        help="Query ghost-hands-cli backend and kill-switch status.",
        description="Query ghost-hands-cli backend and kill-switch status (read-only inspection).",
        epilog=(
            "Exit codes:\n"
            "  0  Healthy / ready (read-only inspection).\n"
            "  1  Backend reported unhealthy state (ok: false, kill_switch_engaged: true,\n"
            "     available: false, ready: false, healthy: false, enabled: false, or non-zero native exit).\n"
            "  2  ghost-hands-cli binary not found, exec error/timeout, or policy gate abstention."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_gh_common_args(p_gh_status, suppress_defaults=True)
    p_gh_status.set_defaults(func=cmd_gh_status)

    p_gh_topology = gh_sub.add_parser("topology", help="Inspect Ghost Hands window/display topology.")
    _add_gh_common_args(p_gh_topology, suppress_defaults=True)
    p_gh_topology.set_defaults(func=cmd_gh_topology)

    p_gh_capture = gh_sub.add_parser("capture", help="Capture a target window via ghost-hands-cli (gated by kill-switch).")
    _add_gh_common_args(p_gh_capture, suppress_defaults=True)
    p_gh_capture.add_argument("--hwnd", default="owned-demo", help="Target window handle or alias (default: owned-demo).")
    p_gh_capture.set_defaults(func=cmd_gh_capture)

    p_gh_probe = gh_sub.add_parser("probe", help="Probe text/UI state via ghost-hands-cli.")
    _add_gh_common_args(p_gh_probe, suppress_defaults=True)
    p_gh_probe.add_argument("--text", required=True, help="Probe text query.")
    p_gh_probe.add_argument("--hwnd", default=None, help="Optional target window handle or alias.")
    p_gh_probe.set_defaults(func=cmd_gh_probe)

    p_gh_operator = gh_sub.add_parser("operator", help="Run Ghost Hands operator action via ghost-hands-cli (gated by kill-switch).")
    _add_gh_common_args(p_gh_operator, suppress_defaults=True)
    p_gh_operator.add_argument("--owned-window-demo", dest="owned_window_demo", action="store_true", help="Run the owned-window demo mode.")
    p_gh_operator.add_argument("--hwnd", default=None, help="Optional target window handle or alias.")
    p_gh_operator.add_argument("extra_args", nargs=argparse.REMAINDER, help="Additional arguments forwarded to ghost-hands-cli operator.")
    p_gh_operator.set_defaults(func=cmd_gh_operator)

    p_gh_replay = gh_sub.add_parser("replay", help="Replay and summarize Ghost Hands outcomes JSONL telemetry.")
    _add_gh_common_args(p_gh_replay, suppress_defaults=True)
    p_gh_replay.add_argument("--limit", type=int, default=20, help="Number of trailing entries to return (<=0 for all; default: 20).")
    p_gh_replay.set_defaults(func=cmd_gh_replay)

    p_gh_auth = gh_sub.add_parser("auth", help="Report effective Ghost Hands authorization policy.")
    _add_gh_common_args(p_gh_auth, suppress_defaults=True)
    p_gh_auth.set_defaults(func=cmd_gh_auth)

    p_gh_ks = gh_sub.add_parser("kill-switch", help="Inspect, engage, or clear the Ghost Hands kill-switch sentinel.")
    _add_gh_common_args(p_gh_ks, suppress_defaults=True, include_path_alias=True)
    p_gh_ks.add_argument("action", choices=("status", "engage", "clear"), help="Kill-switch action.")
    p_gh_ks.set_defaults(func=cmd_ghost_hands_kill_switch)

    p_gh_visual_qa = gh_sub.add_parser("visual-qa", help="Run Ghost Hands visual QA against an HTML file or localhost URL.")
    _add_gh_common_args(p_gh_visual_qa, suppress_defaults=True)
    p_gh_visual_qa.add_argument("--target", required=True, help="HTML file path or localhost URL.")
    p_gh_visual_qa.add_argument("--out", default=None, help="Optional receipt JSON output path.")
    p_gh_visual_qa.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_gh_visual_qa.add_argument("--trace-out", dest="trace_out", default=None, help="Optional trace output path.")
    p_gh_visual_qa.add_argument("--gh-bin", dest="gh_bin", default=None, help="Optional ghost-hands-cli binary override.")
    p_gh_visual_qa.add_argument(
        "--vision-mode",
        dest="vision_mode",
        default="jev-pyramid",
        choices=["jev-pyramid", "dom-only"],
        help="Vision pipeline mode (default: jev-pyramid).",
    )
    p_gh_visual_qa.set_defaults(func=cmd_gh_visual_qa)

    p_gh_find = gh_sub.add_parser("find", help="Locate a UI target inside an image using JevVisualPyramid.")
    _add_gh_common_args(p_gh_find, suppress_defaults=True)
    p_gh_find.add_argument("--image", required=True, help="Path to screenshot or UI image.")
    p_gh_find.add_argument("--query", required=True, help="Target UI element description or query.")
    p_gh_find.set_defaults(func=cmd_gh_find)

    p_gh_index = gh_sub.add_parser("index", help="Index and BM25-query UI elements via the Ghost Hands element store.")
    _add_gh_common_args(p_gh_index, suppress_defaults=True)
    p_gh_index.add_argument("--source", required=True, help="Source HTML path or localhost URL.")
    p_gh_index.add_argument("--query", required=True, help="BM25 query string.")
    p_gh_index.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_gh_index.add_argument("--limit", type=int, default=10, help="Maximum number of results (default: 10).")
    p_gh_index.set_defaults(func=cmd_gh_index)

    p_gh_pool = gh_sub.add_parser("pool", help="Run a batch of Ghost Hands tasks across a worker pool.")
    _add_gh_common_args(p_gh_pool, suppress_defaults=True)
    p_gh_pool.add_argument("--workers", type=int, required=True, help="Number of pool workers.")
    p_gh_pool.add_argument("--tasks", required=True, help="JSON array string or path to a JSON file of task objects.")
    p_gh_pool.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_gh_pool.set_defaults(func=cmd_gh_pool)

    p_gh_dispatch = gh_sub.add_parser(
        "dispatch",
        help="Dispatch a UI action via hybrid A11y -> CDP -> UIA -> Jev dirty-tile fallback.",
    )
    _add_gh_common_args(p_gh_dispatch, suppress_defaults=True)
    p_gh_dispatch.add_argument("--tab", required=True, help="Target tab identifier.")
    p_gh_dispatch.add_argument("--target", required=True, help="Target selector (e.g. role:name).")
    p_gh_dispatch.add_argument("--origin", default="http://127.0.0.1", help="Allowed origin URL.")
    p_gh_dispatch.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_gh_dispatch.add_argument("--fixture", default=None, help="Optional offline JSON fixture path.")
    p_gh_dispatch.add_argument(
        "--cdp-url",
        default=None,
        help="Live Chrome/CDP debugging HTTP endpoint URL (env: FRACTALPUS_CDP_URL, default: http://127.0.0.1:9222).",
    )
    p_gh_dispatch.add_argument("--force-vision", action="store_true", help="Force Jev dirty-tile vision fallback.")
    p_gh_dispatch.add_argument("--occluded", action="store_true", help="Signal that the target is occluded.")
    p_gh_dispatch.add_argument("--canvas", action="store_true", help="Signal that the target is inside a canvas.")
    p_gh_dispatch.add_argument("--unlabelled", action="store_true", help="Signal that the target is unlabelled.")
    p_gh_dispatch.set_defaults(func=cmd_gh_dispatch)

    p_gh_hunt = gh_sub.add_parser(
        "hunt",
        help="Closed-loop visual bug-hunt with anti-cheat golden-baseline firewall (S5).",
    )
    _add_gh_common_args(p_gh_hunt, suppress_defaults=True)
    p_gh_hunt.add_argument("--url", default="", help="Loopback target URL (e.g. http://127.0.0.1:8080).")
    p_gh_hunt.add_argument("--out", required=True, help="Output directory for defects JSON, PNGs, and receipts.")
    p_gh_hunt.add_argument(
        "--verify-locked",
        dest="verify_locked",
        action="store_true",
        help="Lock golden baselines/tests via eval_firewall SHA-256 manifest.",
    )
    p_gh_hunt.add_argument(
        "--golden",
        action="append",
        default=[],
        help="Path (file or directory) to pin and lock as golden baseline/test.",
    )
    p_gh_hunt.add_argument("--fixture", default=None, help="Optional offline HTML fixture path.")
    p_gh_hunt.add_argument(
        "--test-mutation",
        dest="test_mutation",
        action="append",
        default=[],
        help="Optional candidate mutation path to verify firewall blocking.",
    )
    p_gh_hunt.set_defaults(func=cmd_gh_hunt)

    p_gh_counterfactual = gh_sub.add_parser(
        "counterfactual",
        help="Run the 10-variant CDP counterfactual UI verification harness.",
    )
    p_gh_counterfactual.add_argument(
        "--rubric-path",
        dest="rubric_path",
        default=None,
        help="Optional external JSON rubric path for blind scoring.",
    )
    p_gh_counterfactual.add_argument(
        "--output",
        dest="output",
        default=None,
        help="Optional path to write the JSON receipt.",
    )
    p_gh_counterfactual.add_argument(
        "--mode",
        choices=("sequential", "parallel", "both"),
        default="both",
        help="Execution mode (default: both).",
    )
    p_gh_counterfactual.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        default=True,
        help="Run Chromium headless (default: True).",
    )
    p_gh_counterfactual.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Run Chromium off-screen instead of headless.",
    )
    p_gh_counterfactual.set_defaults(func=cmd_gh_counterfactual)

    p_gh_ab_diff = gh_sub.add_parser(
        "ab-diff",
        help="Run a parallel 2-tab CDP A/B visual and behavioral diff.",
    )
    p_gh_ab_diff.add_argument(
        "--baseline-url",
        dest="baseline_url",
        required=True,
        help="Baseline URL for tab A.",
    )
    p_gh_ab_diff.add_argument(
        "--candidate-url",
        dest="candidate_url",
        required=True,
        help="Candidate URL for tab B.",
    )
    p_gh_ab_diff.add_argument(
        "--assertions-path",
        "--rubric-path",
        dest="assertions_path",
        default=None,
        help="Optional blind CoS assertions JSON path (alias: --rubric-path).",
    )
    p_gh_ab_diff.add_argument(
        "--journey-path",
        dest="journey_path",
        default=None,
        help="Optional semantic journey JSON path.",
    )
    p_gh_ab_diff.add_argument(
        "--output",
        dest="output",
        default=None,
        help="Optional path to write the JSON receipt.",
    )
    p_gh_ab_diff.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        default=True,
        help="Run Chromium headless (default: True).",
    )
    p_gh_ab_diff.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Run Chromium off-screen instead of headless.",
    )
    p_gh_ab_diff.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit receipt JSON to stdout.",
    )
    p_gh_ab_diff.set_defaults(func=cmd_gh_ab_diff)

    p_gh_vtrace = gh_sub.add_parser("validate-trace", help="Validate a Ghost Hands v1 trace JSONL file.")
    p_gh_vtrace.add_argument("trace_path", help="Path to trace JSONL file.")
    p_gh_vtrace.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_vtrace.set_defaults(func=cmd_gh_validate_trace)

    p_gh_scout = gh_sub.add_parser("scout", add_help=False, help="Forward commands to scripts/ghost_hands_research_scout.py.")
    p_gh_scout.add_argument("gh_extra_args", nargs=argparse.REMAINDER)
    p_gh_scout.set_defaults(func=cmd_gh_scout)

    p_gh_defect = gh_sub.add_parser("defect", help="Inspect Ghost Hands defect ticket schema via fractalpus.ghost_hands.defect_ticket.")
    p_gh_defect.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_defect.set_defaults(func=cmd_gh_defect)

    p_gh_vgate = gh_sub.add_parser("visual-gate", help="Inspect Ghost Hands visual PR gate via fractalpus.ghost_hands.visual_pr_gate.")
    p_gh_vgate.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_vgate.set_defaults(func=cmd_gh_visual_gate)

    p_gh_cdp = gh_sub.add_parser("cdp", help="Inspect Ghost Hands CDP channel via fractalpus.ghost_hands.cdp_channel.")
    p_gh_cdp.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_cdp.set_defaults(func=cmd_gh_cdp)

    p_gh_modality = gh_sub.add_parser("modality", help="Inspect modality router via fractalpus.modality_router.")
    p_gh_modality.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_modality.set_defaults(func=cmd_gh_modality)

    p_gh_review_ux = gh_sub.add_parser("review-ux", help="Run UX/visual PR diff review via fractalpus.ghost_hands.visual_pr_gate and defect_ticket.")
    p_gh_review_ux.add_argument("--before", default=None, help="Optional baseline image path.")
    p_gh_review_ux.add_argument("--after", default=None, help="Optional candidate image path.")
    p_gh_review_ux.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_review_ux.set_defaults(func=cmd_gh_review_ux)

    p_gh_check_frames = gh_sub.add_parser("check-frames", help="Check whether two PNG frames can short-circuit via dHash.")
    p_gh_check_frames.add_argument("--prev", default=None, help="Optional previous PNG frame path.")
    p_gh_check_frames.add_argument("--curr", default=None, help="Optional current PNG frame path.")
    p_gh_check_frames.add_argument("--threshold", type=int, default=4, help="Maximum dHash Hamming distance for short-circuit (default: 4).")
    p_gh_check_frames.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_check_frames.set_defaults(func=cmd_gh_check_frames)

    p_gh_compare = gh_sub.add_parser("compare", help="Compare two PNG frames with 64-bit dHash and Hamming distance.")
    p_gh_compare.add_argument("--frame-a", dest="frame_a", default=None, help="Optional first PNG frame path.")
    p_gh_compare.add_argument("--frame-b", dest="frame_b", default=None, help="Optional second PNG frame path.")
    p_gh_compare.add_argument("--threshold", type=int, default=4, help="Maximum dHash Hamming distance for near-match (default: 4).")
    p_gh_compare.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_compare.set_defaults(func=cmd_gh_compare)

    p_gh_digest = gh_sub.add_parser("digest", help="Digest and validate Ghost Hands v1 trace NDJSON or defect ticket schema.")
    p_gh_digest.add_argument("--trace", default=None, help="Optional path to a Ghost Hands v1 trace NDJSON file.")
    p_gh_digest.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_digest.set_defaults(func=cmd_gh_digest)

    return p_gh


# ---------------------------------------------------------------------------
# Ghost Hands (``fractalpus hands``) helpers, handler, and subparser
# ---------------------------------------------------------------------------

def _load_autonomic_bootstrap() -> Any:
    cli = get_cli_module()
    existing_pkg = sys.modules.get("fractalpus.ghost_hands.autonomic_bootstrap")
    if existing_pkg is not None:
        return existing_pkg
    existing = sys.modules.get("_gh4_autonomic_bootstrap")
    if existing is not None:
        return existing
    for root_cand in (cli.find_plugin_root(), Path(__file__).resolve().parents[2]):
        mod_path = root_cand / "fractalpus" / "ghost_hands" / "autonomic_bootstrap.py"
        if mod_path.is_file():
            spec = importlib.util.spec_from_file_location("_gh4_autonomic_bootstrap", mod_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(spec.name, None)
                    continue
                return mod
    try:
        from fractalpus.ghost_hands import autonomic_bootstrap
        return autonomic_bootstrap
    except Exception:
        return None


def _hands_is_policy_paused_or_blocked(payload: dict[str, Any]) -> bool:
    if (
        bool(payload.get("kill_switch_engaged"))
        or bool(payload.get("paused_tier_b"))
        or bool(payload.get("requires_human_handoff"))
        or bool(payload.get("handoffs"))
    ):
        return True
    try:
        if int(payload.get("paused_tier_b_count") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    policy = payload.get("policy")
    if isinstance(policy, dict):
        if (
            bool(policy.get("kill_switch_engaged"))
            or bool(policy.get("requires_human_handoff"))
            or str(policy.get("tier") or "").upper() in ("BLOCKED", "TIER_B")
            or policy.get("allowed") is False
        ):
            return True
    return False


_HANDS_PATH_FIELDS = (
    "persistent_profile_dir",
    "attach_launch_hint",
    "launch_shortcut",
    "ghost_hands_cli_path",
    "ghost_handsd_path",
    "gh_cli_path",
    "gh_daemon_path",
    "binary_path",
    "kill_switch_path",
)

_LEGACY_HANDS_KEY_RENAMES = (
    ("gh_cli_path", "ghost_hands_cli_path"),
    ("gh_daemon_path", "ghost_handsd_path"),
    ("gh_cli_available", "ghost_hands_cli_available"),
    ("gh_daemon_available", "ghost_handsd_available"),
)


def _normalize_hands_status_keys(mapping: dict[str, Any]) -> dict[str, Any]:
    out = dict(mapping)
    for old_key, new_key in _LEGACY_HANDS_KEY_RENAMES:
        if old_key in out:
            val = out.pop(old_key)
            if new_key not in out:
                out[new_key] = val
    return out


def _sanitize_hands_mapping(mapping: dict[str, Any], mask_fn: Any, redact_ws_fn: Any) -> dict[str, Any]:
    out = _normalize_hands_status_keys(mapping)
    for key in _HANDS_PATH_FIELDS:
        if key in out and isinstance(out[key], str) and out[key]:
            out[key] = mask_fn(out[key])
    if "ws_debugger_url" in out and isinstance(out["ws_debugger_url"], str) and out["ws_debugger_url"]:
        out["ws_debugger_url"] = redact_ws_fn(out["ws_debugger_url"])
    return out


def _sanitize_hands_payload(payload: dict[str, Any], ab: Any) -> dict[str, Any]:
    mask_fn = getattr(ab, "mask_home_path", None)
    redact_ws_fn = getattr(ab, "redact_ws_debugger_url", None)
    if not callable(mask_fn) or not callable(redact_ws_fn):
        out = _normalize_hands_status_keys(payload)
        for nested_key in ("desktop", "browser", "authority"):
            nested = out.get(nested_key)
            if isinstance(nested, dict):
                out[nested_key] = _normalize_hands_status_keys(nested)
        return out
    out = _sanitize_hands_mapping(payload, mask_fn, redact_ws_fn)
    for nested_key in ("desktop", "browser", "authority"):
        nested = out.get(nested_key)
        if isinstance(nested, dict):
            out[nested_key] = _sanitize_hands_mapping(nested, mask_fn, redact_ws_fn)
    return out


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer (>= 1), got {value}")
    return value


def _hands_exit_code(subcmd: str, payload: dict[str, Any]) -> int:
    if subcmd in ("status", "policy", "attach"):
        return 0
    if payload.get("ok"):
        return 0
    if _hands_is_policy_paused_or_blocked(payload):
        return 2
    return 1


def _format_hands_human(subcmd: str, payload: dict[str, Any]) -> str:
    lines: list[str] = []

    if subcmd == "status":
        hint = payload.get("readiness_hint") or payload.get("hint") or payload.get("summary")
        is_ready = payload.get("ready")
        if is_ready is None:
            is_ready = payload.get("ok")
        lines.append(f"Ghost Hands Status: {hint if hint is not None else ('ready' if is_ready else 'check readiness')}")

        desktop = payload.get("desktop")
        if not isinstance(desktop, dict):
            desktop = payload.get("universal_desktop")
        if not isinstance(desktop, dict):
            desktop = {}
        raw_tiers = desktop.get("tiers") if desktop.get("tiers") is not None else payload.get("tiers")

        gh_cli_avail = desktop.get("ghost_hands_cli_available", desktop.get("gh_cli_available"))
        gh_cli_path = desktop.get("ghost_hands_cli_path", desktop.get("gh_cli_path"))
        if gh_cli_avail is not None:
            gh_cli_str = f"{bool(gh_cli_avail)} ({gh_cli_path})" if gh_cli_path else str(bool(gh_cli_avail))
        else:
            gh_cli_str = str(
                desktop.get(
                    "ghost_hands_cli",
                    desktop.get("gh_cli", payload.get("ghost_hands_cli", payload.get("gh_cli", "unknown"))),
                )
            )

        ghd_avail = desktop.get("ghost_handsd_available", desktop.get("gh_daemon_available"))
        ghd_path = desktop.get("ghost_handsd_path", desktop.get("gh_daemon_path"))
        if ghd_avail is not None:
            ghd_str = f"{bool(ghd_avail)} ({ghd_path})" if ghd_path else str(bool(ghd_avail))
        else:
            ghd_str = str(
                desktop.get(
                    "ghost_handsd",
                    desktop.get("gh_daemon", payload.get("ghost_handsd", payload.get("gh_daemon", "unknown"))),
                )
            )

        native_backend = desktop.get("native_backend_available")
        if native_backend is None:
            native_backend = desktop.get("native_backend")
        if native_backend is None:
            native_backend = desktop.get("backend_available", payload.get("native_backend", "unknown"))

        lines.append("Universal Desktop Matrix:")
        lines.append(f"  platform           : {desktop.get('platform') or payload.get('platform') or 'unknown'}")
        lines.append(f"  ghost-hands-cli    : {gh_cli_str}")
        lines.append(f"  ghost-handsd       : {ghd_str}")
        lines.append(f"  native_backend     : {native_backend}")
        for tier_name, tier_label in (
            ("isolated_hdesk", "Isolated HDESK"),
            ("watchable_os_desktop", "Watchable Virtual Desktops 2..N"),
            ("foreground_copilot", "Foreground Co-Pilot"),
        ):
            lookup_names = (tier_name, "watchable_vd") if tier_name == "watchable_os_desktop" else (tier_name,)
            if isinstance(raw_tiers, dict):
                tier_val = next((raw_tiers[n] for n in lookup_names if n in raw_tiers), desktop.get(tier_name, "unknown"))
            elif isinstance(raw_tiers, (list, tuple, set)):
                tier_val = "available" if any(n in raw_tiers for n in lookup_names) else "unavailable"
            else:
                tier_val = next((desktop[n] for n in lookup_names if n in desktop), "unknown")
            lines.append(f"  tier {tier_label:31s}: {tier_val}")

        browser = payload.get("browser") if isinstance(payload.get("browser"), dict) else {}
        binary = browser.get("binary_path") or browser.get("binary_name") or "none"
        cdp_live = bool(browser.get("cdp_live", payload.get("cdp_live", False)))
        cdp_endpoint = (
            browser.get("cdp_endpoint")
            or browser.get("endpoint")
            or (
                f"{browser.get('cdp_host') or browser.get('host')}:{browser.get('cdp_port') or browser.get('port')}"
                if (browser.get("cdp_host") or browser.get('host')) and (browser.get("cdp_port") or browser.get('port'))
                else "none"
            )
        )
        lines.append("Dual-Mode Real Browser:")
        lines.append(f"  binary             : {binary}")
        lines.append(f"  cdp_endpoint       : {cdp_endpoint} (live={cdp_live})")
        if browser.get("persistent_profile_dir"):
            lines.append(f"  profile_dir        : {browser['persistent_profile_dir']}")
        if browser.get("attach_launch_hint"):
            lines.append(f"  attach_launch_hint : {browser['attach_launch_hint']}")

        modules = payload.get("modules") if isinstance(payload.get("modules"), dict) else {}
        lines.append("Ghost Hands Modules:")
        if modules:
            for mod_name, mod_state in modules.items():
                lines.append(f"  {mod_name:20s}: {mod_state}")
        else:
            lines.append("  (none reported)")

        authority = payload.get("authority") if isinstance(payload.get("authority"), dict) else {}
        lines.append("Kill-Switch & Tier A/B Policy:")
        if authority:
            for k, v in authority.items():
                val_str = str(v).replace("ghost_hands_kill_switch", "ghost_hands_kill_switch").replace("gh_outcomes", "ghost_hands_outcomes")
                lines.append(f"  {k:20s}: {val_str}")
        else:
            lines.append(f"  kill_switch_engaged : {bool(payload.get('kill_switch_engaged', False))}")

        probe_ms = payload.get("probe_ms")
        from_cache = payload.get("from_cache")
        timing_parts: list[str] = []
        if probe_ms is not None:
            timing_parts.append(f"probe_ms={probe_ms}")
        if from_cache is not None:
            timing_parts.append(f"from_cache={bool(from_cache)}")
        if timing_parts:
            lines.append("Timing: " + " ".join(timing_parts))
        return "\n".join(lines)

    if subcmd == "attach":
        cdp_live = bool(payload.get("cdp_live"))
        if cdp_live:
            endpoint = (
                payload.get("cdp_endpoint")
                or payload.get("endpoint")
                or (
                    f"{payload.get('host')}:{payload.get('port')}"
                    if payload.get("host") and payload.get("port")
                    else "unknown"
                )
            )
            lines.append(f"Live CDP endpoint discovered: {endpoint}")
            if payload.get("browser_version"):
                lines.append(f"  browser_version : {payload['browser_version']}")
            if payload.get("ws_debugger_url"):
                lines.append(f"  ws_debugger_url : {payload['ws_debugger_url']}")
        else:
            shortcut = payload.get("launch_shortcut") or payload.get("attach_launch_hint") or ""
            lines.append("No live Chrome/Edge CDP endpoint detected.")
            if shortcut:
                lines.append(f"Launch: {shortcut}")
            endpoint = payload.get("cdp_endpoint") or payload.get("endpoint")
            if endpoint:
                lines.append(f"  cdp_endpoint : {endpoint}")
            host = payload.get("host")
            port = payload.get("port")
            if host or port:
                lines.append(f"  target   : {host or '127.0.0.1'}:{port or 9222}")
            if payload.get("guidance"):
                lines.append(f"  guidance : {payload['guidance']}")
        return "\n".join(lines)

    if subcmd == "gauntlet":
        lines.append(
            f"gauntlet: ok={bool(payload.get('ok'))} "
            f"output_dir={payload.get('output_dir', '')}"
        )
        return "\n".join(lines)

    if subcmd == "chaos-probes":
        probes = payload.get("probes") if isinstance(payload.get("probes"), dict) else {}
        lines.append(f"chaos-probes: ok={bool(payload.get('ok'))} count={len(probes)}")
        for name, result in probes.items():
            p_ok = result.get("ok") if isinstance(result, dict) else bool(result)
            lines.append(f"  {name}: ok={p_ok}")
        return "\n".join(lines)

    if subcmd == "facade":
        lines.append(
            f"facade: ok={bool(payload.get('ok'))} "
            f"cli={payload.get('ghost_hands_cli_path', '')} "
            f"cdp_live={payload.get('cdp_live', 'unknown')}"
        )
        return "\n".join(lines)

    if subcmd == "policy":
        lines.append(f"Policy tier={payload.get('tier', 'unknown')} allowed={payload.get('allowed', 'unknown')}")
        lines.append(f"  requires_human_handoff : {bool(payload.get('requires_human_handoff', False))}")
        lines.append(f"  rule_id                : {payload.get('rule_id', '')}")
        lines.append(f"  reason                 : {payload.get('reason', '')}")
        if payload.get("handoff_hint"):
            lines.append(f"  handoff_hint           : {payload['handoff_hint']}")
        return "\n".join(lines)

    header_parts = [f"hands {subcmd}: ok={bool(payload.get('ok'))}"]
    for key in ("surface", "tier", "desktop_tier", "app", "goal", "mode", "backend"):
        val = (payload.get("resolved_surface") or payload.get("surface")) if key == "surface" else payload.get(key)
        if val not in (None, ""):
            header_parts.append(f"{key}={val}")
    lines.append(" ".join(header_parts))

    policy = payload.get("policy") if isinstance(payload.get("policy"), dict) else None
    if policy is not None:
        p_tier = policy.get("tier", "unknown")
        p_allowed = policy.get("allowed", "unknown")
        p_handoff = bool(policy.get("requires_human_handoff", False))
        lines.append(f"  policy  : tier={p_tier} allowed={p_allowed} requires_human_handoff={p_handoff}")
    if payload.get("kill_switch_engaged"):
        lines.append("  kill_switch_engaged: True")
    paused_count = payload.get("paused_tier_b_count")
    if paused_count:
        lines.append(f"  paused_tier_b_count: {paused_count}")
    elif payload.get("paused_tier_b"):
        lines.append(f"  paused_tier_b      : {payload['paused_tier_b']}")
    handoffs = payload.get("handoffs")
    if isinstance(handoffs, list) and handoffs:
        lines.append(f"  handoffs ({len(handoffs)}):")
        for item in handoffs:
            lines.append(f"    - {item}")
    elif handoffs:
        lines.append(f"  handoffs: {handoffs}")

    if subcmd == "windows":
        windows = payload.get("windows")
        if isinstance(windows, list):
            lines.append(f"  windows ({len(windows)}):")
            for win in windows:
                if isinstance(win, dict):
                    hwnd = win.get("hwnd", "")
                    title = win.get("title") or win.get("name") or ""
                    proc = win.get("app") or win.get("process") or win.get("class_name") or ""
                    parts = [p for p in (str(hwnd) if hwnd != "" else "", str(proc), str(title)) if p]
                    lines.append("    - " + " | ".join(parts))
                else:
                    lines.append(f"    - {win}")

    if subcmd == "capture":
        if payload.get("captured") is not None:
            lines.append(f"  captured : {payload['captured']}")
        if payload.get("out_path"):
            lines.append(f"  out_path : {payload['out_path']}")

    if payload.get("guidance"):
        lines.append(f"  guidance : {payload['guidance']}")
    if payload.get("error"):
        lines.append(f"  error    : {payload['error']}")
    return "\n".join(lines)


def cmd_hands(args: argparse.Namespace) -> int:
    subcmd = str(getattr(args, "hands_command", "") or "")
    from fractalpus.commands.hands_watch_cmd import (
        WATCH_SUBCOMMANDS,
        dispatch_hands_watch,
    )

    if subcmd in WATCH_SUBCOMMANDS:
        return dispatch_hands_watch(args)
    if subcmd in ("gauntlet", "chaos-probes", "facade"):
        if subcmd == "gauntlet":
            from fractalpus.ghost_hands.axis_b_gauntlet import run_axis_b_gauntlet

            payload = run_axis_b_gauntlet(
                args.output_dir,
                repo_root=args.repo,
                chrome_tabs=args.chrome_tabs,
                gh_daemon_bin=args.daemon_bin,
                run_live_chrome=not args.no_live_chrome,
                live_jev=bool(args.live_jev),
            )
            if not isinstance(payload, dict):
                payload = {"ok": bool(payload), "result": payload}
            payload = _normalize_hands_status_keys(payload)
            exit_code = 0 if payload.get("ok") else 1
        elif subcmd == "chaos-probes":
            from fractalpus.ghost_hands.dogfood_chaos_probes import (
                probe_copilot_preemption,
                probe_gh_daemon_crash_recovery,
                probe_uia_timeout_and_fallback,
                run_opaque_black_synthetic_probe,
            )

            probes: dict[str, Any] = {
                "copilot_preemption": probe_copilot_preemption(),
                "uia_timeout_and_fallback": probe_uia_timeout_and_fallback(
                    hwnd=args.hwnd,
                    timeout_ms=args.timeout_ms,
                    simulate_timeout=bool(args.simulate_timeout),
                ),
                "opaque_black_synthetic": run_opaque_black_synthetic_probe(),
            }
            if args.daemon_exe:
                ks_path = args.kill_switch_path or str(
                    Path(args.repo).resolve() / ".ops" / "ghost_hands_kill_switch"
                )
                probes["daemon_crash_recovery"] = probe_gh_daemon_crash_recovery(
                    args.daemon_exe,
                    ks_path,
                )
            all_ok = all(
                bool(res.get("ok", res.get("passed", False))) if isinstance(res, dict) else bool(res)
                for res in probes.values()
            )
            payload = {"ok": all_ok, "probes": probes}
            exit_code = 0 if all_ok else 1
        else:
            from fractalpus.ghost_hands.ghost_hands import GhostHands, GhostHandsConfig

            gh = GhostHands(GhostHandsConfig(repo_root=Path(args.repo).resolve()))
            raw_status = gh.status(probe_cdp=not args.no_cdp_probe)
            payload = raw_status if isinstance(raw_status, dict) else {"ok": True, "result": raw_status}
            payload = _normalize_hands_status_keys(payload)
            exit_code = 0 if payload.get("ok", True) else 1

        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(_format_hands_human(subcmd, payload))
        return exit_code
    ab = _load_autonomic_bootstrap()
    if ab is None:
        err = {
            "ok": False,
            "error": "autonomic_bootstrap_unavailable",
            "message": "fractalpus.ghost_hands.autonomic_bootstrap is unavailable",
        }
        if getattr(args, "json", False):
            print(json.dumps(err, indent=2))
        else:
            print(err["message"], file=sys.stderr)
        return 1

    if subcmd == "status":
        payload = ab.probe_ghost_hands_readiness(
            repo_root=args.repo,
            use_cache=not args.no_cache,
            cdp_host=args.host,
            cdp_port=args.port,
            probe_cdp_socket=not args.no_cdp_probe,
        )
    elif subcmd == "desktop":
        payload = ab.dispatch_hands_desktop(
            app=args.app,
            actions=args.action or None,
            desktop_tier=args.tier,
            repo_root=args.repo,
            dry_run=args.dry_run,
            copilot_armed=args.copilot_armed,
        )
    elif subcmd == "act":
        payload = ab.dispatch_hands_act(
            goal=args.goal,
            surface=args.surface,
            app=args.app,
            urls=args.urls,
            desktop_tier=args.tier,
            mode=args.mode,
            max_tabs=args.max_tabs,
            repo_root=args.repo,
            dry_run=args.dry_run,
            copilot_armed=args.copilot_armed,
        )
    elif subcmd == "windows":
        payload = ab.discover_desktop_windows(
            repo_root=args.repo,
            desktop_tier=args.tier,
            query=args.query,
        )
    elif subcmd == "capture":
        payload = ab.capture_desktop_surface(
            repo_root=args.repo,
            app=args.app,
            hwnd=args.hwnd,
            desktop_tier=args.tier,
            out_path=args.out,
        )
    elif subcmd == "browse":
        payload = ab.dispatch_hands_browse(
            urls=args.urls,
            query=args.query,
            max_tabs=args.max_tabs,
            mode=args.mode,
            repo_root=args.repo,
            dry_run=args.dry_run,
        )
    elif subcmd == "attach":
        payload = ab.dispatch_hands_attach(
            port=args.port,
            host=args.host,
            repo_root=args.repo,
        )
    elif subcmd == "policy":
        payload = ab.evaluate_hands_policy(
            action=args.action,
            target=args.target,
            surface=args.surface,
            desktop_tier=args.tier,
            repo_root=args.repo,
            context={"copilot_armed": bool(args.copilot_armed)},
        )
    else:
        payload = {"ok": False, "error": f"unknown_hands_command: {subcmd}"}

    if not isinstance(payload, dict):
        payload = {"ok": False, "result": payload}
    else:
        payload = _sanitize_hands_payload(payload, ab)

    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(_format_hands_human(subcmd, payload))
    return _hands_exit_code(subcmd, payload)


_HANDS_TIER_CHOICES = [
    "isolated_hdesk",
    "watchable_os_desktop",
    "watchable_vd",
    "foreground_copilot",
]
_HANDS_MODE_CHOICES = [
    "persistent_profile",
    "attach_user",
    "auto_dual",
    "persistent",
    "persistent_swarm",
    "swarm",
    "attach",
    "auto",
]


def _register_hands_subparser(
    subparsers: argparse._SubParsersAction[Any],
    *,
    command_name: str = "hands",
) -> None:
    p_hands = subparsers.add_parser(
        command_name,
        help=(
            "Universal Ghost Hands actuation: ANY native OS desktop app/GUI "
            "(mouse+keyboard across Isolated HDESKs, Virtual Desktops 2..N, Co-Pilot) "
            "+ parallel real browsers."
        ),
    )
    hands_sub = p_hands.add_subparsers(dest="hands_command", required=True)

    p_hands_status = hands_sub.add_parser("status", help="Probe universal desktop and browser Ghost Hands readiness.")
    p_hands_status.add_argument("--repo", default=".")
    p_hands_status.add_argument("--port", type=int, default=9222)
    p_hands_status.add_argument("--host", default="127.0.0.1")
    p_hands_status.add_argument("--no-cache", action="store_true")
    p_hands_status.add_argument("--no-cdp-probe", action="store_true")
    p_hands_status.add_argument("--json", action="store_true")
    p_hands_status.set_defaults(func=cmd_hands)

    p_hands_desktop = hands_sub.add_parser("desktop", help="Actuate any native OS desktop application.")
    p_hands_desktop.add_argument("--app", required=True)
    p_hands_desktop.add_argument("--action", action="append", default=[])
    p_hands_desktop.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_desktop.add_argument("--copilot-armed", action="store_true")
    p_hands_desktop.add_argument("--dry-run", action="store_true")
    p_hands_desktop.add_argument("--repo", default=".")
    p_hands_desktop.add_argument("--json", action="store_true")
    p_hands_desktop.set_defaults(func=cmd_hands)

    p_hands_act = hands_sub.add_parser("act", help="Dispatch a universal Ghost Hands goal across desktop or browser.")
    p_hands_act.add_argument("--goal", required=True)
    p_hands_act.add_argument("--surface", choices=["auto", "desktop", "browser"], default="auto")
    p_hands_act.add_argument("--app", default="")
    p_hands_act.add_argument("--urls", nargs="+", default=None)
    p_hands_act.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_act.add_argument("--mode", choices=_HANDS_MODE_CHOICES, default="persistent_profile")
    p_hands_act.add_argument("--max-tabs", type=_positive_int, default=None)
    p_hands_act.add_argument("--copilot-armed", action="store_true")
    p_hands_act.add_argument("--dry-run", action="store_true")
    p_hands_act.add_argument("--repo", default=".")
    p_hands_act.add_argument("--json", action="store_true")
    p_hands_act.set_defaults(func=cmd_hands)

    p_hands_windows = hands_sub.add_parser("windows", help="Discover native desktop windows.")
    p_hands_windows.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_windows.add_argument("--query", default="")
    p_hands_windows.add_argument("--repo", default=".")
    p_hands_windows.add_argument("--json", action="store_true")
    p_hands_windows.set_defaults(func=cmd_hands)

    p_hands_capture = hands_sub.add_parser("capture", help="Capture a native desktop surface.")
    p_hands_capture.add_argument("--app", default="")
    p_hands_capture.add_argument("--hwnd", default="")
    p_hands_capture.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_capture.add_argument("--out", default="")
    p_hands_capture.add_argument("--repo", default=".")
    p_hands_capture.add_argument("--json", action="store_true")
    p_hands_capture.set_defaults(func=cmd_hands)

    p_hands_browse = hands_sub.add_parser("browse", help="Dispatch parallel real browser navigation.")
    p_hands_browse.add_argument("--urls", nargs="+", default=None)
    p_hands_browse.add_argument("--query", default="")
    p_hands_browse.add_argument("--max-tabs", type=_positive_int, default=None)
    p_hands_browse.add_argument("--mode", choices=_HANDS_MODE_CHOICES, default="persistent_profile")
    p_hands_browse.add_argument("--dry-run", action="store_true")
    p_hands_browse.add_argument("--repo", default=".")
    p_hands_browse.add_argument("--json", action="store_true")
    p_hands_browse.set_defaults(func=cmd_hands)

    p_hands_attach = hands_sub.add_parser("attach", help="Discover or show launch shortcut for live CDP browser attach.")
    p_hands_attach.add_argument("--port", type=int, default=9222)
    p_hands_attach.add_argument("--host", default="127.0.0.1")
    p_hands_attach.add_argument("--repo", default=".")
    p_hands_attach.add_argument("--json", action="store_true")
    p_hands_attach.set_defaults(func=cmd_hands)

    p_hands_policy = hands_sub.add_parser("policy", help="Evaluate Ghost Hands Tier A/B and kill-switch policy.")
    p_hands_policy.add_argument("--action", required=True)
    p_hands_policy.add_argument("--target", default="")
    p_hands_policy.add_argument("--surface", choices=["universal", "desktop", "browser"], default="universal")
    p_hands_policy.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_policy.add_argument("--copilot-armed", action="store_true")
    p_hands_policy.add_argument("--repo", default=".")
    p_hands_policy.add_argument("--json", action="store_true")
    p_hands_policy.set_defaults(func=cmd_hands)

    p_hands_gauntlet = hands_sub.add_parser(
        "gauntlet",
        help="Run the Ghost Hands Axis-B gauntlet verification harness.",
    )
    p_hands_gauntlet.add_argument("--output-dir", required=True)
    p_hands_gauntlet.add_argument("--chrome-tabs", type=int, default=6)
    p_hands_gauntlet.add_argument("--no-live-chrome", action="store_true")
    p_hands_gauntlet.add_argument("--daemon-bin", default=None)
    p_hands_gauntlet.add_argument("--live-jev", action="store_true")
    p_hands_gauntlet.add_argument("--repo", default=".")
    p_hands_gauntlet.add_argument("--json", action="store_true")
    p_hands_gauntlet.set_defaults(func=cmd_hands)

    p_hands_chaos = hands_sub.add_parser(
        "chaos-probes",
        help="Run Ghost Hands dogfood chaos probes (preemption, UIA timeout, opaque black, optional daemon crash recovery).",
    )
    p_hands_chaos.add_argument("--hwnd", type=int, default=None)
    p_hands_chaos.add_argument("--timeout-ms", type=int, default=1500)
    p_hands_chaos.add_argument("--simulate-timeout", action="store_true")
    p_hands_chaos.add_argument("--daemon-exe", default=None)
    p_hands_chaos.add_argument("--kill-switch-path", default=None)
    p_hands_chaos.add_argument("--repo", default=".")
    p_hands_chaos.add_argument("--json", action="store_true")
    p_hands_chaos.set_defaults(func=cmd_hands)

    p_hands_facade = hands_sub.add_parser(
        "facade",
        help="Query the high-level GhostHands facade status.",
    )
    p_hands_facade.add_argument("--repo", default=".")
    p_hands_facade.add_argument("--no-cdp-probe", action="store_true")
    p_hands_facade.add_argument("--json", action="store_true")
    p_hands_facade.set_defaults(func=cmd_hands)

    from fractalpus.commands.hands_watch_cmd import register_hands_watch_subcommands

    register_hands_watch_subcommands(hands_sub, cmd_handler=cmd_hands)

    p_hands_backends = hands_sub.add_parser(
        "backends",
        help="Probe and self-test cross-platform Ghost Hands native backends (Windows/Linux/macOS).",
    )
    p_hands_backends.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON output.")
    p_hands_backends.set_defaults(func=cmd_hands_backends, backends_subcommand="probe", platform="auto")
    b_nested = p_hands_backends.add_subparsers(dest="backends_subcommand", required=False)
    b_probe = b_nested.add_parser("probe", help="Probe native Ghost Hands backend capabilities for a platform.")
    _backends_add_common_args(b_probe, _SINGLE_PLATFORMS, "Target platform to probe (default: auto).")
    b_probe.set_defaults(func=cmd_hands_backends, backends_subcommand="probe")
    b_cap = b_nested.add_parser("capabilities", help="Show capability report(s) for one or all platforms.")
    _backends_add_common_args(b_cap, _MULTI_PLATFORMS, "Target platform or 'all' (default: auto).")
    b_cap.set_defaults(func=cmd_hands_backends, backends_subcommand="capabilities")
    b_test = b_nested.add_parser("self-test", help="Run non-destructive self-test checks for one or all platforms.")
    _backends_add_common_args(b_test, _MULTI_PLATFORMS, "Target platform or 'all' (default: auto).")
    b_test.set_defaults(func=cmd_hands_backends, backends_subcommand="self-test")

    from fractalpus.commands.hands_prove_cmd import register_prove_live_subparser

    register_prove_live_subparser(hands_sub)

    from fractalpus.commands.hands_studio_cmd import register_studio_subparser

    register_studio_subparser(hands_sub)

    # Mount extended Ghost Hands subcommands (visual-gate, review-ux, topology,
    # operator, probe, replay, auth, kill-switch, etc.) from register_extended_hands_parser
    # without colliding with core subcommands already registered above.
    _tmp_root = argparse.ArgumentParser(add_help=False)
    _tmp_sub = _tmp_root.add_subparsers(dest="_tmp_cmd")
    _tmp_gh = register_extended_hands_parser(_tmp_sub, command_name=command_name)
    _ext_action = next(
        (act for act in _tmp_gh._actions if isinstance(act, argparse._SubParsersAction)),
        None,
    )
    if _ext_action is not None:
        _help_by_name = {
            ca.dest: ca for ca in _ext_action._choices_actions
        }
        for _ext_name, _ext_parser in _ext_action.choices.items():
            if _ext_name in hands_sub.choices:
                continue
            hands_sub.choices[_ext_name] = _ext_parser
            hands_sub._name_parser_map[_ext_name] = _ext_parser
            _ca = _help_by_name.get(_ext_name)
            if _ca is not None:
                hands_sub._choices_actions.append(_ca)



# ---------------------------------------------------------------------------
# Cellular registration & backward-compatibility exports
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Cross-platform Ghost Hands Backends (formerly gh_backends_cmd.py)
# ---------------------------------------------------------------------------

_BACKENDS_ORGAN_ID = "fractalpus.commands.hands_cmd"
_SINGLE_PLATFORMS: tuple[str, ...] = ("auto", "windows", "linux", "macos")
_MULTI_PLATFORMS: tuple[str, ...] = ("auto", "windows", "linux", "macos", "all")


def _backends_resolve_platform(raw_platform: str | None) -> str:
    from fractalpus.ghost_hands.backends import detect_platform

    value = (raw_platform or "auto").strip().lower()
    if value == "auto":
        return detect_platform()
    return value


def _backends_format_report_line(platform: str, report: dict[str, Any]) -> str:
    return (
        f"[{platform}] backend={report.get('backend_name')} "
        f"session={report.get('session_type')} display={report.get('display_server')} "
        f"available={report.get('available')} ax={report.get('accessibility_available')} "
        f"capture={report.get('capture_available')} actuate={report.get('actuation_available')} "
        f"isolated={report.get('isolated_session_available')}"
    )


def _backends_add_common_args(parser: argparse.ArgumentParser, choices: tuple[str, ...], help_text: str) -> None:
    parser.add_argument("--platform", choices=choices, default="auto", help=help_text)
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output.",
    )


def cmd_hands_backends(args: argparse.Namespace) -> int:
    import uuid
    from fractalpus.ghost_hands.backends import (
        emit_backend_decision_event,
        get_platform_backend,
        probe_all_backends,
        self_test_all_backends,
    )

    as_json = bool(getattr(args, "json", False))
    subcommand = getattr(args, "backends_subcommand", None) or getattr(args, "subcommand", None) or "probe"
    raw_platform = str(getattr(args, "platform", "auto") or "auto").strip().lower()

    def _emit(payload: dict[str, Any], lines: list[str]) -> None:
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            for line in lines:
                print(line)

    try:
        if subcommand == "probe":
            resolved = _backends_resolve_platform(raw_platform)
            backend = get_platform_backend(platform_override=resolved)
            report = backend.probe_capabilities()
            report_dict = report.to_dict()
            contract, effect = emit_backend_decision_event(
                action="cli_probe",
                consumer_id=_BACKENDS_ORGAN_ID,
                activation_mechanism="cli:hands:backends:probe",
                before=f"requested={raw_platform}",
                after=f"platform={resolved},available={report.available}",
                receipt_id=f"hands-backends-probe-{uuid.uuid4().hex[:12]}",
                organ_id=_BACKENDS_ORGAN_ID,
                effective=bool(report.available),
                provenance="live_execution" if report.available else "dry_run",
                detail={"command": "probe", "platform": resolved, "backend_name": report.backend_name, "available": report.available},
            )
            payload: dict[str, Any] = {
                "ok": True,
                "command": "probe",
                "platform": resolved,
                "report": report_dict,
                "decision_contract": contract,
                "decision_effect": effect,
            }
            _emit(payload, [_backends_format_report_line(resolved, report_dict)])
            return 0
        if subcommand == "capabilities":
            if raw_platform == "all":
                all_reports = probe_all_backends()
                capabilities = {key: val.to_dict() for key, val in all_reports.items()}
                selected = "all"
            else:
                resolved = _backends_resolve_platform(raw_platform)
                backend = get_platform_backend(platform_override=resolved)
                capabilities = {resolved: backend.probe_capabilities().to_dict()}
                selected = resolved
            any_avail = any(bool(item.get("available")) for item in capabilities.values())
            contract, effect = emit_backend_decision_event(
                action="cli_capabilities",
                consumer_id=_BACKENDS_ORGAN_ID,
                activation_mechanism="cli:hands:backends:capabilities",
                before=f"requested={raw_platform}",
                after=f"platforms={','.join(sorted(capabilities))},any_available={any_avail}",
                receipt_id=f"hands-backends-capabilities-{uuid.uuid4().hex[:12]}",
                organ_id=_BACKENDS_ORGAN_ID,
                effective=any_avail,
                provenance="live_execution" if any_avail else "dry_run",
                detail={"command": "capabilities", "platform": selected, "platforms_probed": sorted(capabilities), "any_available": any_avail},
            )
            payload = {
                "ok": True,
                "command": "capabilities",
                "platform": selected,
                "capabilities": capabilities,
                "decision_contract": contract,
                "decision_effect": effect,
            }
            _emit(payload, [_backends_format_report_line(k, v) for k, v in capabilities.items()])
            return 0
        if subcommand == "self-test":
            if raw_platform == "all":
                raw_results = self_test_all_backends()
                results = {key: val.to_dict() for key, val in raw_results.items()}
                selected = "all"
            else:
                resolved = _backends_resolve_platform(raw_platform)
                backend = get_platform_backend(platform_override=resolved)
                results = {resolved: backend.self_test().to_dict()}
                selected = resolved
            all_ok = bool(results) and all(bool(item.get("ok")) for item in results.values())
            all_avail = bool(results) and all(bool((item.get("capability_report") or {}).get("available")) for item in results.values())
            contract, effect = emit_backend_decision_event(
                action="cli_self_test",
                consumer_id=_BACKENDS_ORGAN_ID,
                activation_mechanism="cli:hands:backends:self-test",
                before=f"requested={raw_platform}",
                after=f"platform={selected},ok={all_ok},all_available={all_avail}",
                receipt_id=f"hands-backends-self-test-{uuid.uuid4().hex[:12]}",
                organ_id=_BACKENDS_ORGAN_ID,
                effective=(all_ok and all_avail),
                provenance="live_execution" if (all_ok and all_avail) else "dry_run",
                detail={"command": "self-test", "platform": selected, "ok": all_ok, "all_available": all_avail, "platforms_tested": sorted(results)},
            )
            payload = {
                "ok": all_ok,
                "command": "self-test",
                "platform": selected,
                "results": results,
                "decision_contract": contract,
                "decision_effect": effect,
            }
            _emit(payload, [f"[{k}] ok={v.get('ok')} backend={v.get('backend_name')} errors={list(v.get('errors') or ())}" for k, v in results.items()])
            return 0 if all_ok else 1
        raise ValueError(f"Unknown hands backends subcommand: {subcommand}")
    except Exception as exc:
        err = {"ok": False, "command": subcommand, "error": str(exc)}
        if as_json:
            print(json.dumps(err, indent=2))
        else:
            print(f"error: {err['error']}", file=sys.stderr)
        return 1


def _register_ghost_hands_alias_subparser(subparsers: argparse._SubParsersAction[Any]) -> None:
    _register_hands_subparser(subparsers, command_name="ghost-hands")


COMMAND_SPEC = CommandSpec(
    name="hands",
    help=(
        "Universal Ghost Hands actuation: ANY native OS desktop app/GUI "
        "(mouse+keyboard across Isolated HDESKs, Virtual Desktops 2..N, Co-Pilot) "
        "+ parallel real browsers."
    ),
    register_parser=_register_hands_subparser,
    handler=cmd_hands,
    group="ghost-hands",
)

register_command(
    CommandSpec(
        name="ghost-hands",
        help=(
            "Alias for 'hands' — universal Ghost Hands actuation across native OS "
            "desktop apps/GUIs and parallel real browsers."
        ),
        register_parser=_register_ghost_hands_alias_subparser,
        handler=cmd_hands,
        group="ghost-hands",
    )
)

BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    # Ghost Hands constants
    "_GH_BUILD_HINT",
    "_GH_TELEMETRY_COMMANDS",
    "_GH_KILL_SWITCH_GATED_COMMANDS",
    "_GH_LIVE_COMMANDS",
    "_GH_KILL_SWITCH_ENV_VAR",
    "_GH_KILL_SWITCH_TRUE_VALUES",
    "_GH_DAEMON_ADDR_ENV_VAR",
    # Ghost Hands helpers & handlers
    "_gh_discover_repo_root",
    "_gh_is_kill_switch_engaged",
    "_gh_parse_hwnd_int",
    "_gh_hwnd_is_allowlisted",
    "_gh_get_caller_tier",
    "_gh_check_authorization",
    "_gh_utc_now_iso",
    "_gh_resolve_path",
    "_gh_load_context",
    "_gh_resolve_binary",
    "_gh_parse_daemon_addr",
    "_gh_probe_daemon",
    "_gh_append_outcome",
    "_gh_build_outcome_record",
    "_gh_parse_json_stdout",
    "_gh_median",
    "cmd_ghost_hands_kill_switch",
    "cmd_gh_auth",
    "cmd_gh_replay",
    "_gh_status_is_unhealthy",
    "_gh_run_native",
    "cmd_gh_status",
    "cmd_gh_topology",
    "cmd_gh_capture",
    "cmd_gh_probe",
    "cmd_gh_operator",
    "_gh_emit_error",
    "_assert_kill_switch_clear",
    "cmd_gh_visual_qa",
    "cmd_gh_find",
    "cmd_gh_index",
    "cmd_gh_pool",
    "cmd_gh_dispatch",
    "cmd_gh_hunt",
    "cmd_gh_counterfactual",
    "cmd_gh_ab_diff",
    "cmd_gh_validate_trace",
    "cmd_gh_scout",
    "cmd_gh_defect",
    "cmd_gh_visual_gate",
    "cmd_gh_cdp",
    "cmd_gh_modality",
    "cmd_gh_review_ux",
    "_emit_gh_frame_io_error",
    "cmd_gh_check_frames",
    "cmd_gh_compare",
    "cmd_gh_digest",
    # Ghost Hands constants, helpers, handler & subparser
    "_load_autonomic_bootstrap",
    "_hands_is_policy_paused_or_blocked",
    "_HANDS_PATH_FIELDS",
    "_sanitize_hands_mapping",
    "_sanitize_hands_payload",
    "_positive_int",
    "_hands_exit_code",
    "_format_hands_human",
    "cmd_hands",
    "_HANDS_TIER_CHOICES",
    "_HANDS_MODE_CHOICES",
    "_register_hands_subparser",
)
