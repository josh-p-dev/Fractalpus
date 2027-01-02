"""CLI command cell for ``fractalpus start`` (sterile top-level imports)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec


def _build_start_dry_run_preview(receipt: dict[str, Any]) -> dict[str, Any]:
    """Build a safe, plain-English dry-run wave preview from a start receipt."""
    cards = receipt.get("capability_cards", [])
    ready_tools = [
        str(card.get("id"))
        for card in cards
        if isinstance(card, dict) and card.get("detected") and card.get("id")
    ]
    env = receipt.get("environment", {})
    runners = list(env.get("test_runners", [])) if isinstance(env, dict) else []
    actions = [
        "Verify local config and hook isolation (offline, $0)",
        "Inspect detected tools without sending network requests",
        "Keep API keys optional until you choose to enable cloud features",
    ]
    if runners:
        actions.append(f"Preview local test runners ready to use: {', '.join(runners)}")
    return {
        "mode": "dry-run",
        "read_only": True,
        "offline": True,
        "cost_usd": 0,
        "network_calls": 0,
        "ready_tools": ready_tools,
        "planned_actions": actions,
    }


def _build_start_next_steps(receipt: dict[str, Any]) -> list[dict[str, str]]:
    """Return plain-English actionable next steps for Day-0 onboarding."""
    return [
        {
            "command": "fractalpus demo",
            "why": "Re-run the read-only offline $0 tour anytime without making changes.",
        },
        {
            "command": "fractalpus status",
            "why": "Check workspace health and active readiness at a glance.",
        },
        {
            "command": "fractalpus doctor",
            "why": "Verify local CLI tools, hooks, and repository hygiene.",
        },
        {
            "command": str(receipt.get("next_command", "/fractalpus <your goal>")),
            "why": "Start your first guided mission when you are ready.",
        },
    ]


def _format_start_extras(
    dry_run_preview: dict[str, Any],
    next_steps: list[dict[str, str]],
) -> str:
    lines: list[str] = [
        "",
        "Safe Dry-Run Wave Preview (read-only, $0, zero network calls):",
        f"  Ready local tools: {', '.join(dry_run_preview.get('ready_tools', [])) or 'none detected (offline stdlib mode ready)'}",
    ]
    for action in dry_run_preview.get("planned_actions", []):
        lines.append(f"  - {action}")
    lines.extend(["", "Plain-English Next Steps:"])
    for step in next_steps:
        lines.append(f"  - {step['command']}: {step['why']}")
    return "\n".join(lines)


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "start",
        help="Run the 30-second offline $0 Day-0 onboarding wizard",
    )
    parser.add_argument(
        "--repo-root",
        "--repo",
        dest="repo_root",
        default=".",
        help="Repository directory to onboard (default: current directory)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview onboarding receipt read-only without writing .ops/fractalpus.json",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Skip interactive prompts and apply safe defaults",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit clean machine-readable JSON receipt on stdout",
    )
    parser.add_argument(
        "--skip-demo",
        action="store_true",
        help="Skip the offline demo tour preview",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing .ops/fractalpus.json with starter defaults",
    )
    parser.set_defaults(func=cmd_start)
    return parser


def _run_start_dry_run_receipt(
    repo_root: str,
    *,
    non_interactive: bool,
    skip_demo: bool,
    as_json: bool,
) -> dict[str, Any]:
    """Build a read-only ``start`` receipt without creating or modifying files."""
    import time
    from pathlib import Path

    from fractalpus.onboarding import wizard as _wiz

    start_time = time.monotonic()
    resolved_root = Path(repo_root).resolve()
    plugin_root = _wiz._plugin_root()
    warnings: list[str] = []

    mode = "non_interactive" if (non_interactive or as_json) else "dry_run"
    environment = _wiz.detect_environment(resolved_root)
    capability_cards = _wiz.build_capability_cards(environment.get("tools", {}))
    config_path = resolved_root / ".ops" / "fractalpus.json"
    config_receipt: dict[str, Any] = {
        "status": "dry_run",
        "path": str(config_path),
        "created": False,
        "skipped": True,
        "keys": [],
    }
    hooks_dir = plugin_root / "hooks"
    hooks_receipt: dict[str, Any] = {
        "ok": hooks_dir.is_dir(),
        "plugin_root": str(plugin_root),
        "passed": 0,
        "total": 0,
        "status": "dry_run" if hooks_dir.is_dir() else "missing_hooks_dir",
        "skipped": True,
    }
    health_receipt = _wiz._lightweight_health_check(resolved_root, plugin_root)
    if skip_demo:
        demo_receipt: dict[str, Any] = {"skipped": True, "ok": True, "summary": None}
    else:
        try:
            from fractalpus.demo_tour import format_demo_tour, run_demo_tour

            report = run_demo_tour(resolved_root)
            demo_receipt = {
                "skipped": False,
                "ok": True,
                "schema": report.get("schema"),
                "languages": report.get("stack_profile", {}).get("languages", []),
                "test_runners": report.get("stack_profile", {}).get("test_runners", []),
                "summary": format_demo_tour(report),
            }
        except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
            warnings.append(f"demo tour failed open: {type(exc).__name__}: {exc}")
            demo_receipt = {
                "skipped": False,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "summary": None,
            }

    elapsed_ms = int((time.monotonic() - start_time) * 1000)
    return {
        "schema_version": _wiz.SCHEMA_VERSION,
        "ok": True,
        "dry_run": True,
        "offline": True,
        "cost_usd": 0,
        "mode": mode,
        "repo_root": str(resolved_root),
        "environment": environment,
        "capability_cards": capability_cards,
        "config": config_receipt,
        "hooks": hooks_receipt,
        "health": health_receipt,
        "demo": demo_receipt,
        "next_command": _wiz.DEFAULT_NEXT_COMMAND,
        "cli_pointers": ["fractalpus status", "fractalpus doctor"],
        "elapsed_ms": elapsed_ms,
        "warnings": warnings,
    }


def cmd_start(args: argparse.Namespace) -> int:
    from fractalpus.onboarding.wizard import format_wizard_receipt, run_start_wizard

    repo_root = str(getattr(args, "repo_root", "."))
    non_interactive = bool(getattr(args, "non_interactive", False))
    skip_demo = bool(getattr(args, "skip_demo", False))
    force = bool(getattr(args, "force", False))
    as_json = bool(getattr(args, "as_json", False))
    dry_run = bool(getattr(args, "dry_run", False))

    if dry_run:
        receipt = _run_start_dry_run_receipt(
            repo_root,
            non_interactive=non_interactive,
            skip_demo=skip_demo,
            as_json=as_json,
        )
    else:
        receipt = run_start_wizard(
            repo_root=repo_root,
            non_interactive=non_interactive,
            skip_demo=skip_demo,
            force=force,
            as_json=as_json,
        )
    dry_run_preview = _build_start_dry_run_preview(receipt)
    next_steps = _build_start_next_steps(receipt)

    receipt["offline"] = True
    receipt["cost_usd"] = 0
    receipt["network_calls"] = 0
    receipt["dry_run_preview"] = dry_run_preview
    receipt["next_steps"] = next_steps

    if getattr(args, "as_json", False):
        print(json.dumps(receipt, indent=2))
    else:
        print(format_wizard_receipt(receipt))
        print(_format_start_extras(dry_run_preview, next_steps))
    return 0 if receipt.get("ok", False) else 1


COMMAND_SPEC = CommandSpec(
    name="start",
    help="Run the 30-second offline $0 Day-0 onboarding wizard",
    register_parser=register_parser,
    handler=cmd_start,
    group="onboarding",
)
