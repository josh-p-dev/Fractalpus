"""Guided zero-config interactive setup and ``fractalpus quickstart`` 2.0 core."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

OPS_CONFIG_REL = ".ops/fractalpus.json"
OPS_PCP_REL = ".ops/pcp/project.md"

_STACK_MARKERS: tuple[tuple[str, str, str], ...] = (
    ("pyproject.toml", "python", "pytest"),
    ("requirements.txt", "python", "pytest"),
    ("package.json", "node", "npm test"),
    ("Cargo.toml", "rust", "cargo test"),
    ("go.mod", "go", "go test ./..."),
)


def _try_optional_stack_autodetect(repo_root: Path) -> dict[str, Any] | None:
    """Optionally use ``stack_autodetect_cell`` if available; fail open."""
    try:
        from fractalpus.onboarding import stack_autodetect_cell  # type: ignore[attr-defined]
    except ImportError:
        return None
    for attr in ("detect_stack", "autodetect_stack", "detect_repo_stack"):
        fn = getattr(stack_autodetect_cell, attr, None)
        if callable(fn):
            try:
                res = fn(repo_root)
            except (OSError, ValueError, TypeError, RuntimeError):
                return None
            if isinstance(res, dict):
                return res
    return None


def detect_repo_profile(repo_root: Path) -> dict[str, Any]:
    """Inspect ``repo_root`` and return a normalized stack/profile dict."""
    optional = _try_optional_stack_autodetect(repo_root)
    stacks: list[str] = []
    suggested_checks: list[str] = []

    if optional is not None:
        raw_stacks = optional.get("stacks") or optional.get("languages") or []
        if isinstance(raw_stacks, (list, tuple)):
            for item in raw_stacks:
                if isinstance(item, str) and item and item not in stacks:
                    stacks.append(item)
        raw_checks = optional.get("checks") or optional.get("test_commands") or []
        if isinstance(raw_checks, (list, tuple)):
            for item in raw_checks:
                if isinstance(item, str) and item and item not in suggested_checks:
                    suggested_checks.append(item)

    if not stacks:
        for marker, stack_name, check_cmd in _STACK_MARKERS:
            if (repo_root / marker).exists():
                if stack_name not in stacks:
                    stacks.append(stack_name)
                if check_cmd not in suggested_checks:
                    suggested_checks.append(check_cmd)

    has_github_workflows = (repo_root / ".github" / "workflows").is_dir()
    has_git = (repo_root / ".git").exists()

    return {
        "repo_name": repo_root.name or "project",
        "stacks": stacks or ["generic"],
        "suggested_checks": suggested_checks,
        "has_github_workflows": has_github_workflows,
        "has_git": has_git,
    }


def build_default_config(profile: dict[str, Any], repo_name: str) -> dict[str, Any]:
    """Build a minimal, valid, secret-free ``.ops/fractalpus.json`` payload."""
    return {
        "schema_version": 1,
        "project": {
            "name": repo_name,
            "stacks": list(profile.get("stacks") or ["generic"]),
        },
        "onboarding": {
            "managed_by": "fractalpus-quickstart-v2",
            "mode": "zero-config",
        },
        "checks": {
            "suggested": list(profile.get("suggested_checks") or []),
        },
    }


def build_project_pcp(profile: dict[str, Any], repo_name: str) -> str:
    """Build a minimal, secret-free ``.ops/pcp/project.md`` document."""
    stacks = ", ".join(str(s) for s in (profile.get("stacks") or ["generic"]))
    checks = profile.get("suggested_checks") or []
    check_lines = "\n".join(f"- `{c}`" for c in checks) if checks else "- Add project verification commands here."
    return (
        f"# {repo_name} — Project PCP\n\n"
        f"- **Detected stacks:** {stacks}\n"
        f"- **Managed by:** `fractalpus quickstart`\n\n"
        f"## Verification\n"
        f"{check_lines}\n"
    )


def _default_next_steps(dry_run: bool) -> list[str]:
    if dry_run:
        return [
            "Re-run without --dry-run to write the planned .ops/ files.",
            "Run `fractalpus smoke-check` after initialization.",
        ]
    return [
        "Review `.ops/fractalpus.json` and `.ops/pcp/project.md`.",
        "Run `fractalpus smoke-check` to verify your local setup.",
    ]


def run_quickstart(
    repo: str | Path = ".",
    *,
    non_interactive: bool = False,
    dry_run: bool = False,
    force: bool = False,
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Execute zero-config quickstart setup on ``repo``."""
    repo_root = Path(repo).resolve()
    if not repo_root.exists() or not repo_root.is_dir():
        return {
            "ok": False,
            "error": "target repo directory does not exist",
            "dry_run": dry_run,
            "force": force,
            "non_interactive": non_interactive,
            "created": [],
            "preserved": [],
            "overwritten": [],
            "planned": [],
            "next_steps": [],
        }

    profile = detect_repo_profile(repo_root)
    repo_name = str(profile["repo_name"])

    interactive = not non_interactive and (
        input_fn is not None or sys.stdin.isatty()
    )
    if interactive:
        reader = input_fn or input
        writer = output_fn or print
        entered = reader(f"Project name [{repo_name}]: ").strip()
        if entered:
            repo_name = entered
        if not dry_run:
            confirm = reader("Proceed with writing .ops/ files? [Y/n]: ").strip().lower()
            if confirm in {"n", "no"}:
                writer("Quickstart cancelled.")
                return {
                    "ok": True,
                    "cancelled": True,
                    "repo_name": repo_name,
                    "stacks": list(profile["stacks"]),
                    "dry_run": dry_run,
                    "force": force,
                    "non_interactive": non_interactive,
                    "created": [],
                    "preserved": [],
                    "overwritten": [],
                    "planned": [],
                    "next_steps": ["Re-run `fractalpus quickstart` when ready."],
                }

    config_payload = build_default_config(profile, repo_name)
    config_text = json.dumps(config_payload, indent=2, sort_keys=True) + "\n"
    pcp_text = build_project_pcp(profile, repo_name)

    targets: tuple[tuple[str, str], ...] = (
        (OPS_CONFIG_REL, config_text),
        (OPS_PCP_REL, pcp_text),
    )

    created: list[str] = []
    preserved: list[str] = []
    overwritten: list[str] = []
    planned: list[str] = []

    for rel_path, content in targets:
        abs_path = repo_root / rel_path
        exists = abs_path.exists()
        if dry_run:
            if exists and not force:
                preserved.append(rel_path)
            else:
                planned.append(rel_path)
            continue

        if exists and not force:
            preserved.append(rel_path)
            continue

        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(content, encoding="utf-8")
        if exists:
            overwritten.append(rel_path)
        else:
            created.append(rel_path)

    return {
        "ok": True,
        "repo_name": repo_name,
        "stacks": list(profile["stacks"]),
        "dry_run": dry_run,
        "force": force,
        "non_interactive": non_interactive,
        "created": created,
        "preserved": preserved,
        "overwritten": overwritten,
        "planned": planned,
        "next_steps": _default_next_steps(dry_run),
    }


def format_quickstart_summary(result: dict[str, Any]) -> str:
    """Format a quickstart receipt as plain-English text."""
    if not result.get("ok"):
        return f"quickstart failed: {result.get('error', 'unknown error')}"
    if result.get("cancelled"):
        return "quickstart cancelled."

    lines = [
        f"quickstart ok: project={result.get('repo_name')} stacks={','.join(result.get('stacks', []))}"
    ]
    for label in ("planned", "created", "overwritten", "preserved"):
        items = result.get(label) or []
        if items:
            lines.append(f"  {label}: {', '.join(items)}")
    steps = result.get("next_steps") or []
    if steps:
        lines.append("Next steps:")
        for step in steps:
            lines.append(f"  - {step}")
    return "\n".join(lines)
