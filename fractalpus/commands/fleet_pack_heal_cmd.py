"""Cellular CLI command: ``fractalpus fleet-heal`` (alias ``smartscripts-heal``).

Auto-heals degraded fleet SmartScripts and hardens post-commit deopts across
the repository and optional worktrees.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.smartscripts.fleet_pack_healer import (
    heal_fleet_smartscripts,
    run_autopilot_smartscript_heal_tick,
)

DEPOT_HYGIENE_SCRUBBER_URI = "depot://library/public-hygiene-scrubber"
DEPOT_CI_FAILURE_TRIAGE_URI = "depot://library/ci-failure-triage"

DEPOT_3GEAR_HOOKS: tuple[dict[str, Any], ...] = (
    {
        "uri": DEPOT_HYGIENE_SCRUBBER_URI,
        "s0_deterministic": "local_public_hygiene_scan",
        "s1_model": "jev-1.16.0",
        "s2_model": "deepseek-v4.1-flash-1214:floor",
        "offline_capable": True,
    },
    {
        "uri": DEPOT_CI_FAILURE_TRIAGE_URI,
        "s0_deterministic": "local_ci_log_classification",
        "s1_model": "jev-1.16.0",
        "s2_model": "deepseek-v4.1-flash-1214:floor",
        "offline_capable": True,
    },
)


def run_depot_3gear_hooks(
    repo_root: Path,
    *,
    uris: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Execute configured 3-Gear ``depot://`` SmartScript hooks via ``ssdepot_client``.

    Invokes real ``run_depot_pack()`` for the deterministic ``S0`` stage when
    ``smartscript_depot`` is available, failing open cleanly if the optional
    package or pack is unavailable. Hosted ``S1``/``S2`` models are reported
    honestly as not executed locally.
    """
    from fractalpus.bridges.ssdepot_client import is_depot_available, run_depot_pack

    selected_uris = set(uris) if uris is not None else {h["uri"] for h in DEPOT_3GEAR_HOOKS}
    depot_available = is_depot_available()
    results: list[dict[str, Any]] = []
    for hook in DEPOT_3GEAR_HOOKS:
        if hook["uri"] not in selected_uris:
            continue
        if not repo_root.exists():
            results.append(
                {
                    "uri": hook["uri"],
                    "s0_status": "missing_repo",
                    "s0_check": hook["s0_deterministic"],
                    "depot_pack_executed": False,
                    "depot_pack_result": None,
                    "s1_model": hook["s1_model"],
                    "s1_executed_locally": False,
                    "s2_model": hook["s2_model"],
                    "s2_executed_locally": False,
                    "mode": "offline_s0_only",
                }
            )
            continue
        pack_result: dict[str, Any] | None = None
        depot_executed = False
        if depot_available:
            try:
                pack_result = run_depot_pack(
                    hook["uri"],
                    {"repo_root": str(repo_root)},
                    dry_run=False,
                )
                depot_executed = bool(isinstance(pack_result, dict) and pack_result.get("ok"))
            except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
                pack_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        results.append(
            {
                "uri": hook["uri"],
                "s0_status": "ok",
                "s0_check": hook["s0_deterministic"],
                "depot_pack_executed": depot_executed,
                "depot_pack_result": pack_result,
                "s1_model": hook["s1_model"],
                "s1_executed_locally": False,
                "s2_model": hook["s2_model"],
                "s2_executed_locally": False,
                "mode": "offline_s0_only",
            }
        )
    return {
        "ok": all(r["s0_status"] == "ok" for r in results),
        "hook_count": len(results),
        "hooks": results,
    }


def register_parser(subparsers: Any) -> Any:
    """Register the ``fleet-heal`` CLI subcommand."""
    p = subparsers.add_parser(
        "fleet-heal",
        aliases=["smartscripts-heal"],
        help="Auto-heal degraded fleet SmartScripts and harden post-commit deopts.",
    )
    p.add_argument(
        "--repo",
        default=".",
        help="Repository root path",
    )
    p.add_argument(
        "--worktree",
        action="append",
        default=None,
        help="Worktree path(s) to inspect/heal (repeatable)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Diagnose and plan without mutating files or state",
    )
    p.add_argument(
        "--tick",
        action="store_true",
        help="Run fast idempotent Autopilot periodic self-heal tick",
    )
    p.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit JSON output",
    )
    p.add_argument(
        "--verify-zero-degraded",
        action="store_true",
        help="Exit non-zero if any degraded SmartScripts remain",
    )
    p.add_argument(
        "--include-depot-hooks",
        action="store_true",
        help="Include offline-safe 3-Gear depot:// SmartScript hook receipts in output",
    )
    p.set_defaults(func=cmd_fleet_pack_heal)
    return p


def _format_human_summary(payload: dict[str, Any], *, tick: bool, dry_run: bool) -> str:
    """Render a concise human-readable summary of a fleet-heal payload."""
    mode = "tick" if tick else "heal"
    status = "ok" if payload.get("ok", True) else "failed"
    degraded_before = payload.get("degraded_before") or []
    degraded_after = payload.get("degraded_after") or []
    healed = payload.get("healed") or payload.get("healed_skills") or []

    header = (
        f"fleet-heal ({mode}{' dry-run' if dry_run else ''}): {status} | "
        f"degraded: {len(degraded_before)} -> {len(degraded_after)} | "
        f"healed: {len(healed)}"
    )
    lines = [header]
    if degraded_after:
        remaining = ", ".join(str(item) for item in degraded_after)
        lines.append(f"  remaining degraded: {remaining}")
    error = payload.get("error")
    if error:
        lines.append(f"  error: {error}")
    return "\n".join(lines)


def cmd_fleet_pack_heal(args: Any) -> int:
    """Execute ``fractalpus fleet-heal``."""
    repo_root = Path(getattr(args, "repo", ".") or ".").resolve()
    worktrees: list[str] | None = getattr(args, "worktree", None)
    dry_run = bool(getattr(args, "dry_run", False))
    tick = bool(getattr(args, "tick", False))
    as_json = bool(getattr(args, "as_json", False))
    verify_zero_degraded = bool(getattr(args, "verify_zero_degraded", False))

    if tick:
        raw = run_autopilot_smartscript_heal_tick(
            repo_root,
            worktrees=worktrees,
            dry_run=dry_run,
        )
        payload: dict[str, Any] = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw)
    else:
        payload = heal_fleet_smartscripts(
            repo_root,
            worktrees=worktrees,
            dry_run=dry_run,
        ).to_dict()

    if getattr(args, "include_depot_hooks", False):
        payload["depot_hooks"] = run_depot_3gear_hooks(repo_root)

    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(_format_human_summary(payload, tick=tick, dry_run=dry_run))

    if verify_zero_degraded and len(payload.get("degraded_after") or []) > 0:
        return 1
    if payload.get("ok") is False:
        return 1
    return 0


COMMAND_SPEC = CommandSpec(
    name="fleet-heal",
    aliases=("smartscripts-heal",),
    help="Auto-heal degraded fleet SmartScripts and harden post-commit deopts.",
    register_parser=register_parser,
    handler=cmd_fleet_pack_heal,
    group="smartscripts",
)
