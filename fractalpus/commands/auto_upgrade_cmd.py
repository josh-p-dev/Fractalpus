"""Self-registering CLI command: ``fractalpus auto-upgrade``."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs
from fractalpus.upgrade_cells.consumer_live_convergence_gate import (
    DEFAULT_CRITICAL_THRESHOLD,
    DEFAULT_WARN_THRESHOLD,
    run_consumer_live_convergence_gate,
)
from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    format_status_line,
    read_state,
    resolve_auto_upgrade_config,
    resolve_state_path,
    run_downstream_auto_upgrade,
    save_auto_upgrade_config,
)

_AUTOPILOT_SUBSYSTEM_NAME = "downstream_auto_upgrade"


def _resolve_repo(repo_arg: str | None) -> Path:
    return Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()


def _spawn_detached_self(args: argparse.Namespace) -> dict[str, object]:
    cmd = [sys.executable, "-m", "fractalpus", "auto-upgrade", "run", "--quiet"]
    if args.repo:
        cmd.extend(["--repo", str(_resolve_repo(args.repo))])
    if args.force:
        cmd.append("--force")
    if args.dry_run:
        cmd.append("--dry-run")
    env = dict(os.environ)
    env["FRACTALPUS_AUTO_UPGRADE_WORKER"] = "1"
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        shell=False,
        close_fds=True,
        **headless_subprocess_kwargs(daemon=True),
    )
    return {"ok": True, "status": "spawned_background", "pid": proc.pid}


def cmd_auto_upgrade_enable(args: argparse.Namespace) -> int:
    repo_root = None if args.global_scope else _resolve_repo(args.repo)
    res = save_auto_upgrade_config(
        enabled=True,
        repo_root=repo_root,
        is_global=bool(args.global_scope),
        interval_minutes=args.interval_minutes,
        allow_major=True if args.allow_major else None,
        channel=args.channel,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"[auto-upgrade] enabled in {res['path']} ({res['auto_upgrade']})")
    return 0


def cmd_auto_upgrade_disable(args: argparse.Namespace) -> int:
    repo_root = None if args.global_scope else _resolve_repo(args.repo)
    res = save_auto_upgrade_config(
        enabled=False,
        repo_root=repo_root,
        is_global=bool(args.global_scope),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"[auto-upgrade] disabled in {res['path']}")
    return 0


def cmd_auto_upgrade_status(args: argparse.Namespace) -> int:
    repo_root = _resolve_repo(args.repo)
    cfg = resolve_auto_upgrade_config(repo_root)
    state_path = resolve_state_path(repo_root)
    state = read_state(state_path)
    payload = {
        "ok": True,
        "config": cfg,
        "state_path": str(state_path),
        "state": state,
        "autopilot_subsystem": _AUTOPILOT_SUBSYSTEM_NAME,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(format_status_line(state, cfg))
    return 0


def cmd_auto_upgrade_run(args: argparse.Namespace) -> int:
    if args.background and os.environ.get("FRACTALPUS_AUTO_UPGRADE_WORKER") != "1":
        res = _spawn_detached_self(args)
        if not args.quiet:
            print(json.dumps(res, indent=2) if args.json else f"[auto-upgrade] spawned pid={res['pid']}")
        return 0

    repo_root = _resolve_repo(args.repo)
    res = run_downstream_auto_upgrade(
        repo_root=repo_root,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
        quiet=bool(args.quiet),
    )
    target_version = str(res.get("latest_version") or res.get("installed_version") or "").strip()
    raw_conv_repos = list(getattr(args, "convergence_repo", None) or [])
    if target_version and (args.dry_run or raw_conv_repos or res.get("status") not in ("skipped", "error", "failed")):
        conv_repos = [Path(r).expanduser().resolve() for r in raw_conv_repos] if raw_conv_repos else [repo_root]
        gate_res = run_consumer_live_convergence_gate(
            target_version,
            conv_repos,
            dry_run=bool(args.dry_run),
            expected_lockfile_sha256=getattr(args, "expected_lockfile_sha256", None),
            warn_threshold=float(getattr(args, "warn_threshold", DEFAULT_WARN_THRESHOLD)),
            critical_threshold=float(getattr(args, "critical_threshold", DEFAULT_CRITICAL_THRESHOLD)),
        )
        res["convergence_gate"] = gate_res
        if not gate_res.get("ok", False):
            res["status"] = "failed"
            res["error"] = f"convergence_gate:{gate_res.get('status')}"
    if not args.quiet:
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"[auto-upgrade] status={res.get('status')} "
                f"installed={res.get('installed_version')} "
                f"latest={res.get('latest_version')} "
                f"reason={res.get('skipped_reason') or res.get('error') or 'ok'}"
            )
    return 0 if res.get("status") not in ("error", "failed") else 1


def cmd_auto_upgrade(args: argparse.Namespace) -> int:
    fn = getattr(args, "auto_upgrade_func", None)
    if callable(fn):
        return int(fn(args))
    return cmd_auto_upgrade_status(args)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "auto-upgrade",
        help="Opt-in downstream automatic Fractalpus release upgrades.",
    )
    sub = p.add_subparsers(dest="auto_upgrade_action")

    p_en = sub.add_parser("enable", help="Enable opt-in downstream auto-upgrade.")
    p_en.add_argument("--repo", default=None, help="Target repository directory.")
    p_en.add_argument("--global", dest="global_scope", action="store_true", help="Write to ~/.fractalpus/config.json.")
    p_en.add_argument("--interval-minutes", type=int, default=None, help="Check interval in minutes (default: 15).")
    p_en.add_argument("--allow-major", action="store_true", default=False, help="Allow major semver upgrades (e.g. v5 -> v6).")
    p_en.add_argument("--channel", choices=("latest", "main"), default=None, help="Release channel (default: latest).")
    p_en.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_en.set_defaults(auto_upgrade_func=cmd_auto_upgrade_enable)

    p_dis = sub.add_parser("disable", help="Disable opt-in downstream auto-upgrade.")
    p_dis.add_argument("--repo", default=None, help="Target repository directory.")
    p_dis.add_argument("--global", dest="global_scope", action="store_true", help="Write to ~/.fractalpus/config.json.")
    p_dis.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_dis.set_defaults(auto_upgrade_func=cmd_auto_upgrade_disable)

    p_st = sub.add_parser("status", help="Show auto-upgrade config and cached receipt.")
    p_st.add_argument("--repo", default=None, help="Target repository directory.")
    p_st.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_st.set_defaults(auto_upgrade_func=cmd_auto_upgrade_status)

    p_run = sub.add_parser("run", help="Check and apply eligible downstream auto-upgrade.")
    p_run.add_argument("--repo", default=None, help="Target repository directory.")
    p_run.add_argument("--force", action="store_true", default=False, help="Ignore disabled/interval cache guards.")
    p_run.add_argument("--dry-run", action="store_true", default=False, help="Check without applying upgrade or writing state.")
    p_run.add_argument("--convergence-repo", action="append", default=None, help="Consumer repository path for convergence gate (repeatable).")
    p_run.add_argument("--expected-lockfile-sha256", default=None, help="Expected lockfile SHA-256 digest for parity gate.")
    p_run.add_argument("--warn-threshold", type=float, default=DEFAULT_WARN_THRESHOLD, help="Context utilization warning threshold (default: 0.75).")
    p_run.add_argument("--critical-threshold", type=float, default=DEFAULT_CRITICAL_THRESHOLD, help="Context utilization critical threshold (default: 0.85).")
    p_run.add_argument("--background", action="store_true", default=False, help="Run detached in background.")
    p_run.add_argument("--quiet", action="store_true", default=False, help="Suppress stdout.")
    p_run.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_run.set_defaults(auto_upgrade_func=cmd_auto_upgrade_run)

    p.set_defaults(func=cmd_auto_upgrade)
    return p


COMMAND_SPEC = CommandSpec(
    name="auto-upgrade",
    help="Opt-in downstream automatic Fractalpus release upgrades.",
    register_parser=register_parser,
    handler=cmd_auto_upgrade,
    group="upgrade",
)
