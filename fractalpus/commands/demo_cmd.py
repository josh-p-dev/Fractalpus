"""CLI command cell for ``fractalpus demo`` (sterile top-level imports)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec


def _probe_local_capabilities(repo_root: Any) -> list[dict[str, Any]]:
    """Probe local optional tool availability offline with zero network calls."""
    import importlib.util
    import os
    import shutil
    from pathlib import Path

    root = Path(repo_root).resolve()
    home = Path.home()

    def _gh_auth_offline() -> tuple[bool, str]:
        gh_bin = shutil.which("gh")
        env_token = bool(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
        hosts_candidates = [
            home / ".config" / "gh" / "hosts.yml",
            Path(os.environ.get("APPDATA", "")) / "GitHub CLI" / "hosts.yml"
            if os.environ.get("APPDATA")
            else None,
        ]
        hosts_file = next(
            (p for p in hosts_candidates if p is not None and p.is_file()),
            None,
        )
        authenticated = env_token or (hosts_file is not None)
        if gh_bin and authenticated:
            return True, "authenticated"
        if gh_bin:
            return True, "unauthenticated"
        if authenticated:
            return False, "token_only"
        return False, "missing"

    claude_bin = shutil.which("claude")
    claude_ready = bool(
        claude_bin or os.environ.get("CLAUDE_CODE") or (home / ".claude").is_dir()
    )
    codex_bin = shutil.which("codex")
    codex_ready = bool(
        codex_bin or os.environ.get("CODEX_HOME") or (home / ".codex").is_dir()
    )
    gh_detected, gh_status = _gh_auth_offline()
    blood_bin = shutil.which("blood")
    blood_ready = bool(
        blood_bin or os.environ.get("BLOOD_HOME") or (home / ".blood").is_dir()
    )
    depot_bin = shutil.which("smartscript-depot")
    depot_spec = importlib.util.find_spec("smartscript_depot") is not None
    repo_packs = (root / "smartscripts" / "packs").is_dir()
    depot_ready = bool(
        depot_bin
        or depot_spec
        or repo_packs
        or os.environ.get("SMARTSCRIPT_DEPOT_HOME")
    )

    return [
        {
            "id": "claude",
            "name": "Claude Code",
            "detected": claude_ready,
            "status": "ready" if claude_ready else "missing",
            "offline_check": True,
            "summary": "Optional headless cross-family reviewer and builder CLI.",
        },
        {
            "id": "codex",
            "name": "Codex CLI",
            "detected": codex_ready,
            "status": "ready" if codex_ready else "missing",
            "offline_check": True,
            "summary": "Optional peer-sniper and audit CLI for PR checks.",
        },
        {
            "id": "gh",
            "name": "GitHub CLI (gh)",
            "detected": gh_detected,
            "status": gh_status,
            "offline_check": True,
            "summary": "Optional GitHub Issues, PR, and CI workflow bridge.",
        },
        {
            "id": "blood",
            "name": "Blood Runtime",
            "detected": blood_ready,
            "status": "ready" if blood_ready else "missing",
            "offline_check": True,
            "summary": "Optional deterministic local S0 runtime for zero-token checks.",
        },
        {
            "id": "smartscript-depot",
            "name": "SmartScript Depot",
            "detected": depot_ready,
            "status": "ready" if depot_ready else "missing",
            "offline_check": True,
            "summary": "Reusable local/package SmartScript workflow catalog.",
        },
    ]


def _build_dry_run_preview(
    report: dict[str, Any],
    capability_cards: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a safe, read-only dry-run wave preview requiring zero network calls."""
    repo = report.get("repo", {})
    ready_tools = [card["id"] for card in capability_cards if card.get("detected")]
    runners = list(repo.get("test_runners", []))
    actions = [
        "Inspect repository stack and git topology (read-only)",
        "Detect local optional tools without network calls or API keys",
        "List available local SmartScript packs and offline readiness checks",
    ]
    if runners:
        actions.append(f"Preview local test commands for: {', '.join(runners)}")
    return {
        "mode": "dry-run",
        "read_only": True,
        "offline": True,
        "cost_usd": 0,
        "network_calls": 0,
        "ready_tools": ready_tools,
        "planned_actions": actions,
    }


def _format_offline_extras(
    capability_cards: list[dict[str, Any]],
    dry_run_preview: dict[str, Any],
) -> str:
    lines: list[str] = [
        "",
        "6. Local Capability Cards (offline, $0, zero network calls)",
    ]
    for card in capability_cards:
        lines.append(
            f"   [{card.get('status', 'missing')}] {card.get('name', card.get('id', '?'))}: {card.get('summary', '')}"
        )
    lines.extend(
        [
            "",
            "7. Safe Dry-Run Wave Preview (read-only, $0)",
            f"   Ready local tools: {', '.join(dry_run_preview.get('ready_tools', [])) or 'none detected (offline stdlib mode ready)'}",
        ]
    )
    for action in dry_run_preview.get("planned_actions", []):
        lines.append(f"   - {action}")
    return "\n".join(lines)


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "demo",
        help="Run a 30-second offline $0 readiness tour of your repository",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository directory to inspect (default: current directory)",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List discovered SmartScript packs only.",
    )
    parser.set_defaults(func=cmd_demo)
    return parser


def cmd_demo(args: argparse.Namespace) -> int:
    if getattr(args, "list", False):
        from pathlib import Path

        from fractalpus.demo_tour import _probe_smartscripts

        probe = _probe_smartscripts(Path(getattr(args, "repo_root", ".")).resolve())
        packs = probe.get("packs", [])
        source = probe.get("source", "none")
        if getattr(args, "as_json", False):
            payload = {
                "schema": "fractalpus.demo.packs.v1",
                "source": source,
                "packs_dir": probe.get("packs_dir"),
                "count": len(packs),
                "packs": packs,
            }
            print(json.dumps(payload, indent=2))
        else:
            print(f"SmartScript Packs ({len(packs)} found, source={source}):")
            for pack in packs:
                marker = "* " if pack.get("highlighted") else ""
                print(f"{marker}{pack['id']} ({pack['path']}) - {pack['name']}")
        return 0

    from fractalpus.demo_tour import format_demo_tour, run_demo_tour

    repo_root = getattr(args, "repo_root", ".")
    report = run_demo_tour(repo_root)
    capability_cards = _probe_local_capabilities(repo_root)
    dry_run_preview = _build_dry_run_preview(report, capability_cards)

    report["offline"] = True
    report["cost_usd"] = 0
    report["network_calls"] = 0
    report["capability_cards"] = capability_cards
    report["dry_run_preview"] = dry_run_preview

    if getattr(args, "as_json", False):
        print(json.dumps(report, indent=2))
    else:
        print(format_demo_tour(report))
        print(_format_offline_extras(capability_cards, dry_run_preview))
    return 0


COMMAND_SPEC = CommandSpec(
    name="demo",
    help="Run a 30-second offline $0 readiness tour of your repository",
    register_parser=register_parser,
    handler=cmd_demo,
    group="onboarding",
)
