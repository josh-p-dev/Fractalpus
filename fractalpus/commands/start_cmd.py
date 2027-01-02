"""CLI command cell for ``fractalpus start`` (sterile top-level imports)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.onboarding.quickstart_v2 import detect_active_harness


def _build_start_dry_run_preview(receipt: dict[str, Any]) -> dict[str, Any]:
    """Build a safe, plain-English preview of what this check inspected."""
    cards = receipt.get("capability_cards", [])
    ready_tools = [
        str(card.get("id"))
        for card in cards
        if isinstance(card, dict) and card.get("detected") and card.get("id")
    ]
    env = receipt.get("environment", {})
    runners = list(env.get("test_runners", [])) if isinstance(env, dict) else []
    actions = [
        "Verify local setup and safety checks (offline, $0, no network calls)",
        "Detect installed tools without changing any of your source files",
        "Keep API keys optional until you choose to turn on cloud features",
    ]
    if runners:
        actions.append(f"Found local test runners ready to use: {', '.join(runners)}")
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
    """Return warm, plain-English next steps for beginners and power users."""
    return [
        {
            "command": "fractalpus demo",
            "why": "Take the read-only offline $0 tour anytime without changing files.",
        },
        {
            "command": "fractalpus status",
            "why": "See your project's health and active work at a glance.",
        },
        {
            "command": "fractalpus doctor",
            "why": "Run a quick check on local tools, hooks, and repo hygiene.",
        },
        {
            "command": str(receipt.get("next_command", "fractalpus quickstart")),
            "why": "Start your first guided mission whenever you are ready.",
        },
    ]


def _format_start_extras(
    dry_run_preview: dict[str, Any],
    next_steps: list[dict[str, str]],
) -> str:
    lines: list[str] = [
        "",
        "What This Check Did (read-only preview, $0, zero network calls):",
        f"  Ready local tools: {', '.join(dry_run_preview.get('ready_tools', [])) or 'none yet (local offline mode is ready)'}",
    ]
    for action in dry_run_preview.get("planned_actions", []):
        lines.append(f"  - {action}")
    lines.extend(["", "Suggested Next Steps:"])
    for step in next_steps:
        lines.append(f"  - {step['command']}: {step['why']}")
    return "\n".join(lines)


def _format_warm_start_output(
    receipt: dict[str, Any],
    dry_run_preview: dict[str, Any],
    next_steps: list[dict[str, str]],
    harness: dict[str, str] | None = None,
) -> str:
    """Format a warm, jargon-free, harness-aware post-install quickstart summary."""
    active_harness = harness if harness is not None else detect_active_harness()
    env = receipt.get("environment", {}) if isinstance(receipt.get("environment"), dict) else {}
    git_info = env.get("git", {}) if isinstance(env.get("git"), dict) else {}
    cfg = receipt.get("config", {}) if isinstance(receipt.get("config"), dict) else {}
    health = receipt.get("health", {}) if isinstance(receipt.get("health"), dict) else {}
    demo = receipt.get("demo", {}) if isinstance(receipt.get("demo"), dict) else {}
    is_dry_run = bool(receipt.get("dry_run", False))

    cfg_status = str(cfg.get("status", "ready"))
    cfg_label_map = {
        "created": "Created starter config",
        "preserved": "Kept your existing config",
        "overwritten": "Updated starter config",
        "dry_run": "Preview only (no config written)",
    }
    cfg_label = cfg_label_map.get(cfg_status, cfg_status)

    langs = ", ".join(str(x) for x in env.get("languages", [])) or "auto-detect on first task"
    runners = ", ".join(str(x) for x in env.get("test_runners", [])) or "none detected yet"
    git_summary = (
        f"Git repo on branch '{git_info.get('branch') or 'HEAD'}'"
        if git_info.get("is_git_repo")
        else "Not a Git repo yet (you can still explore safely)"
    )
    health_ok = health.get("status") == "ok"
    health_label = "Ready to go" if health_ok else "Needs a quick look (run `fractalpus doctor`)"

    title = (
        "Fractalpus Post-Install Quickstart Preview (offline, $0, no files changed)"
        if is_dry_run
        else "Welcome to Fractalpus — Post-Install Quickstart & Readiness Tour"
    )
    lines = [
        title,
        "=" * len(title),
        "",
        "You already have Fractalpus installed. Here is a quick, offline $0 check",
        "of your workspace — no API keys required.",
        "",
        f"  Environment: {active_harness['label']}",
        f"  Tip:         {active_harness['tip']}",
        f"  Project:     {receipt.get('repo_root', '.')}",
        f"  System:      {env.get('os', 'unknown')} / Python {env.get('python_version', 'unknown')}",
        f"  Git:         {git_summary}",
        f"  Stack:       {langs} (tests: {runners})",
        f"  Config:      {cfg_label} -> {cfg.get('path', '.ops/fractalpus.json')}",
        f"  Status:      {health_label}",
        "",
        "Why people use Fractalpus:",
        "  - It builds itself continuously with real tests and safety checks,",
        "    and can build any project you point it at.",
        "  - Beginners: start with plain-English requests — everything runs locally at $0.",
        "  - Power users: scale up to parallel workstreams, optional cloud keys, and reusable workflows.",
    ]

    if not demo.get("skipped") and demo.get("summary"):
        lines.extend(["", "Quick Repo Tour:", str(demo["summary"])])

    cards = receipt.get("capability_cards", [])
    if isinstance(cards, list) and cards:
        ready = [str(c.get("name", c.get("id", ""))) for c in cards if isinstance(c, dict) and c.get("detected")]
        optional = [str(c.get("name", c.get("id", ""))) for c in cards if isinstance(c, dict) and not c.get("detected")]
        lines.append("")
        lines.append("Optional Helper Tools (all opt-in):")
        if ready:
            lines.append(f"  Ready now: {', '.join(ready)}")
        if optional:
            lines.append(f"  Not installed (optional): {', '.join(optional)}")

    lines.append(_format_start_extras(dry_run_preview, next_steps))

    warnings = receipt.get("warnings", [])
    if isinstance(warnings, list) and warnings:
        lines.append("")
        lines.append("Notes:")
        for warning in warnings:
            lines.append(f"  - {warning}")

    return "\n".join(lines)


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "start",
        help="Run the warm, offline $0 post-install quickstart and readiness tour",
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


def _resolve_plugin_root() -> Any:
    """Resolve plugin root via canonical ``fractalpus._paths.get_plugin_root()``.

    Handles bundled wheel payload (``fractalpus/_plugin_root``), env overrides
    (``FRACTALPUS_ROOT``/``PLUGIN_ROOT``), and editable/repo checkouts cleanly.
    """
    from fractalpus._paths import get_plugin_root

    return get_plugin_root()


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
    plugin_root = _resolve_plugin_root()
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
    from fractalpus.onboarding.wizard import run_start_wizard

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
        from fractalpus.onboarding import wizard as _wiz

        orig_plugin_root = _wiz._plugin_root
        _wiz._plugin_root = _resolve_plugin_root
        try:
            receipt = run_start_wizard(
                repo_root=repo_root,
                non_interactive=non_interactive,
                skip_demo=skip_demo,
                force=force,
                as_json=as_json,
            )
        finally:
            _wiz._plugin_root = orig_plugin_root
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
        print(_format_warm_start_output(receipt, dry_run_preview, next_steps))
    return 0 if receipt.get("ok", False) else 1


COMMAND_SPEC = CommandSpec(
    name="start",
    help="Run the warm, offline $0 post-install quickstart and readiness tour",
    register_parser=register_parser,
    handler=cmd_start,
    group="onboarding",
)
