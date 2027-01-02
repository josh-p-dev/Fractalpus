"""60-second offline Day-0 onboarding wizard for ``fractalpus start``.

Pure Python 3.10+ stdlib. Performs real, read-only local environment detection,
non-destructively creates a schema-valid 5-key starter ``.ops/fractalpus.json``
if absent, verifies hook isolation honestly, optionally runs the 10-second
offline demo tour, and returns a machine-readable JSON receipt.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_CONFIG_SCHEMA_URL = (
    "https://github.com/josh-p-dev/Fractalpus/fractalpus.config.schema.json"
)
DEFAULT_NEXT_COMMAND = "/fractalpus <your goal>"


def _load_default_starter_models(plugin_root: Path) -> dict[str, str]:
    """Derive starter tier model slugs from ``fractalpus.config.json`` when present."""
    cfg_path = plugin_root / "fractalpus.config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            models = raw.get("models") if isinstance(raw, dict) else None
            if isinstance(models, dict):
                derived = {
                    tier: str(models[tier]).strip()
                    for tier in ("l0", "l1", "l2", "worker")
                    if isinstance(models.get(tier), str) and str(models[tier]).strip()
                }
                if derived:
                    return derived
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            pass
    return {}


def _plugin_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _run_git(repo_root: Path, args: list[str]) -> str | None:
    if shutil.which("git") is None:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _detect_git_status(repo_root: Path) -> dict[str, Any]:
    inside = _run_git(repo_root, ["rev-parse", "--is-inside-work-tree"])
    is_git_repo = inside == "true"
    if not is_git_repo:
        return {
            "is_git_repo": False,
            "branch": None,
            "clean": None,
            "origin_url": None,
        }

    branch = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    status_out = _run_git(repo_root, ["status", "--porcelain"])
    clean = (status_out == "") if status_out is not None else None
    origin_url = _run_git(repo_root, ["remote", "get-url", "origin"])
    return {
        "is_git_repo": True,
        "branch": branch or None,
        "clean": clean,
        "origin_url": origin_url or None,
    }


def _detect_harnesses() -> dict[str, bool]:
    return {
        "antigravity": bool(
            os.environ.get("ANTIGRAVITY_PROJECT_ID")
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or (Path.home() / ".gemini" / "antigravity").is_dir()
        ),
        "codex": bool(
            shutil.which("codex")
            or os.environ.get("CODEX_HOME")
            or (Path.home() / ".codex").is_dir()
        ),
        "claude": bool(
            shutil.which("claude")
            or os.environ.get("CLAUDE_CODE")
            or (Path.home() / ".claude").is_dir()
        ),
    }


def _detect_stack(repo_root: Path) -> tuple[list[str], list[str]]:
    try:
        from fractalpus.demo_tour import _detect_languages_and_runners

        langs, runners = _detect_languages_and_runners(repo_root)
        return list(langs), list(runners)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
        logging.getLogger(__name__).debug(
            "demo_tour stack detection unavailable, using stdlib fallback: %s", exc
        )

    langs_fallback: list[str] = []
    if (repo_root / "pyproject.toml").is_file() or any(repo_root.glob("*.py")):
        langs_fallback.append("Python")
    if (repo_root / "package.json").is_file():
        langs_fallback.append("JavaScript")
    if (repo_root / "Cargo.toml").is_file():
        langs_fallback.append("Rust")
    if (repo_root / "go.mod").is_file():
        langs_fallback.append("Go")

    runners_fallback: list[str] = []
    if (
        ((repo_root / "pytest.ini").is_file() or (repo_root / "tests").is_dir())
        and "Python" in langs_fallback
    ):
        runners_fallback.append("pytest")
    return langs_fallback, runners_fallback


def _detect_gh_auth() -> dict[str, Any]:
    """Check ``gh`` CLI availability and offline auth state with zero network calls."""
    gh_bin = shutil.which("gh")
    env_token = bool(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
    home = Path.home()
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
        status = "authenticated"
    elif gh_bin:
        status = "unauthenticated"
    elif authenticated:
        status = "token_only"
    else:
        status = "missing"
    return {
        "detected": bool(gh_bin),
        "authenticated": authenticated,
        "status": status,
        "path": gh_bin,
        "offline_check": True,
    }


def _detect_tools() -> dict[str, dict[str, Any]]:
    """Offline auto-detection of the 5 optional Day-0 tools (zero network calls)."""
    home = Path.home()
    claude_bin = shutil.which("claude")
    claude_present = bool(
        claude_bin or os.environ.get("CLAUDE_CODE") or (home / ".claude").is_dir()
    )
    codex_bin = shutil.which("codex")
    codex_present = bool(
        codex_bin or os.environ.get("CODEX_HOME") or (home / ".codex").is_dir()
    )
    blood_bin = shutil.which("blood")
    blood_present = bool(
        blood_bin or os.environ.get("BLOOD_HOME") or (home / ".blood").is_dir()
    )
    depot_bin = shutil.which("smartscript-depot")
    depot_spec = importlib.util.find_spec("smartscript_depot") is not None
    depot_present = bool(
        depot_bin or depot_spec or os.environ.get("SMARTSCRIPT_DEPOT_HOME")
    )
    return {
        "claude": {
            "detected": claude_present,
            "status": "ready" if claude_present else "missing",
            "path": claude_bin,
            "offline_check": True,
        },
        "codex": {
            "detected": codex_present,
            "status": "ready" if codex_present else "missing",
            "path": codex_bin,
            "offline_check": True,
        },
        "gh": _detect_gh_auth(),
        "blood": {
            "detected": blood_present,
            "status": "ready" if blood_present else "missing",
            "path": blood_bin,
            "offline_check": True,
        },
        "smartscript-depot": {
            "detected": depot_present,
            "status": "ready" if depot_present else "missing",
            "path": depot_bin,
            "module_available": depot_spec,
            "offline_check": True,
        },
    }


def build_capability_cards(tools: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Build crisp What / How / Why opt-in cards for the 5 auto-detected tools."""
    specs = [
        (
            "claude",
            "Claude Code",
            "Headless cross-family reviewer and parallel builder CLI.",
            "Install `claude` CLI and opt in with `fractalpus peer-review --engine claude`.",
            "Independent second-family review catches blind spots before merge.",
        ),
        (
            "codex",
            "Codex CLI",
            "Scoped peer-sniper and audit CLI for PR red-teaming and forensics.",
            "Install `codex` CLI and configure `.codex/hooks.json` via `fractalpus init`.",
            "Adds fast cross-harness verification without changing your primary editor.",
        ),
        (
            "gh",
            "GitHub CLI (gh)",
            "Connects Epics, Sub-Issues, PRs, and CI status to your swarm.",
            "Run `gh auth login` (or set `GH_TOKEN`) when you are ready to go online.",
            "Turns GitHub Issues into living project memory and enables stream-merging.",
        ),
        (
            "blood",
            "Blood Runtime",
            "Deterministic local S0 compiler/runtime for fast zero-token scripts.",
            "Install `blood` and add it to PATH; run via `fractalpus smartscript run`.",
            "Cuts token spend and latency on repeatable checks and scrubbers.",
        ),
        (
            "smartscript-depot",
            "SmartScript Depot",
            "Reusable catalog of composable S0+S1+S2 workflow SmartScripts.",
            "Install `smartscript-depot` (`pip install smartscript-depot`) to mount `depot://`.",
            "Reuses proven automation recipes across repos instead of reinventing them.",
        ),
    ]
    cards: list[dict[str, Any]] = []
    for tool_id, name, what, how, why in specs:
        info = tools.get(tool_id, {})
        cards.append(
            {
                "id": tool_id,
                "name": name,
                "detected": bool(info.get("detected", False)),
                "status": str(info.get("status", "missing")),
                "opt_in": True,
                "what": what,
                "how": how,
                "why": why,
            }
        )
    return cards


def detect_environment(repo_root: Path) -> dict[str, Any]:
    languages, test_runners = _detect_stack(repo_root)
    return {
        "os": platform.system(),
        "platform": sys.platform,
        "python_executable": sys.executable,
        "python_version": platform.python_version(),
        "repo_root": str(repo_root),
        "git": _detect_git_status(repo_root),
        "languages": languages,
        "test_runners": test_runners,
        "harnesses": _detect_harnesses(),
        "tools": _detect_tools(),
    }


def build_starter_config(repo_root: Path, org_name: str | None = None) -> dict[str, Any]:
    """Return a clean 5-key starter config valid against ``fractalpus.config.schema.json``."""
    resolved_org = (org_name or repo_root.name or "Fractalpus").strip() or "Fractalpus"
    return {
        "$schema": DEFAULT_CONFIG_SCHEMA_URL,
        "schema_version": SCHEMA_VERSION,
        "org_name": resolved_org,
        "paths": {
            "current_state_path": ".ops/CURRENT.md",
        },
        "models": _load_default_starter_models(_plugin_root()),
    }


def ensure_starter_config(
    repo_root: Path,
    *,
    force: bool = False,
    org_name: str | None = None,
) -> dict[str, Any]:
    config_path = repo_root / ".ops" / "fractalpus.json"
    if config_path.is_file() and not force:
        try:
            existing = json.loads(config_path.read_text(encoding="utf-8"))
            keys = sorted(existing.keys()) if isinstance(existing, dict) else []
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            keys = []
        return {
            "path": str(config_path),
            "status": "preserved",
            "keys": keys,
        }

    existed_before = config_path.is_file()
    starter = build_starter_config(repo_root, org_name=org_name)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(starter, indent=2) + "\n", encoding="utf-8")
    return {
        "path": str(config_path),
        "status": "overwritten" if (force and existed_before) else "created",
        "keys": sorted(starter.keys()),
    }


def _verify_hooks(plugin_root: Path, warnings: list[str]) -> dict[str, Any]:
    hooks_dir = plugin_root / "hooks"
    if not hooks_dir.is_dir():
        warnings.append(f"hooks directory not found under plugin root: {plugin_root}")
        return {
            "ok": False,
            "plugin_root": str(plugin_root),
            "passed": 0,
            "total": 0,
            "status": "missing_hooks_dir",
        }
    try:
        from fractalpus.hook_isolation_canary import run_hook_isolation_canary

        canary = run_hook_isolation_canary(plugin_root, verify_native="auto")
        probes = canary.get("probes", [])
        total = len(probes) if isinstance(probes, list) else 0
        passed = (
            sum(1 for p in probes if isinstance(p, dict) and p.get("ok"))
            if isinstance(probes, list)
            else 0
        )
        ok = bool(canary.get("ok", False))
        return {
            "ok": ok,
            "plugin_root": str(plugin_root),
            "passed": passed,
            "total": total,
            "status": "ok" if ok else "failed",
        }
    except (
        ImportError,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        warnings.append(f"hook isolation canary failed open: {type(exc).__name__}: {exc}")
        return {
            "ok": False,
            "plugin_root": str(plugin_root),
            "passed": 0,
            "total": 0,
            "status": f"error:{type(exc).__name__}",
        }


def _lightweight_health_check(repo_root: Path, plugin_root: Path) -> dict[str, Any]:
    ops_config = repo_root / ".ops" / "fractalpus.json"
    schema_file = plugin_root / "fractalpus.config.schema.json"
    hooks_json = plugin_root / "hooks.json"
    agents_md = repo_root / "AGENTS.md"
    checks = {
        "ops_config_present": ops_config.is_file(),
        "schema_present": schema_file.is_file(),
        "hooks_json_present": hooks_json.is_file(),
        "agents_md_present": agents_md.is_file(),
    }
    ok = checks["ops_config_present"] and checks["hooks_json_present"]
    return {
        "ok": ok,
        "offline": True,
        "status": "ok" if ok else "degraded",
        "checks": checks,
    }


def _prompt_with_default(prompt: str, default: str) -> str:
    try:
        raw = input(f"{prompt} [{default}]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return default
    return raw or default


def run_start_wizard(
    repo_root: str | Path = ".",
    *,
    non_interactive: bool = False,
    skip_demo: bool = False,
    force: bool = False,
    as_json: bool = False,
) -> dict[str, Any]:
    """Run the 60-second offline Day-0 onboarding wizard and return a receipt."""
    start_time = time.monotonic()
    resolved_root = Path(repo_root).resolve()
    plugin_root = _plugin_root()
    warnings: list[str] = []

    is_tty = bool(sys.stdin.isatty() and sys.stdout.isatty())
    interactive = is_tty and not non_interactive and not as_json
    mode = "interactive" if interactive else "non_interactive"

    org_name: str | None = None
    if interactive:
        default_org = resolved_root.name or "Fractalpus"
        org_name = _prompt_with_default("Organization / repo name", default_org)

    environment = detect_environment(resolved_root)
    capability_cards = build_capability_cards(environment.get("tools", {}))
    config_receipt = ensure_starter_config(
        resolved_root,
        force=force,
        org_name=org_name,
    )
    hooks_receipt = _verify_hooks(plugin_root, warnings)
    health_receipt = _lightweight_health_check(resolved_root, plugin_root)

    if skip_demo:
        demo_receipt: dict[str, Any] = {
            "skipped": True,
            "ok": True,
            "summary": None,
        }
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
        except (
            ImportError,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            subprocess.SubprocessError,
        ) as exc:
            warnings.append(f"demo tour failed open: {type(exc).__name__}: {exc}")
            demo_receipt = {
                "skipped": False,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "summary": None,
            }

    elapsed_ms = int((time.monotonic() - start_time) * 1000)
    ok = bool(health_receipt.get("ok", False)) and bool(
        config_receipt.get("status") in {"created", "preserved", "overwritten"}
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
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
        "next_command": DEFAULT_NEXT_COMMAND,
        "cli_pointers": ["fractalpus status", "fractalpus doctor"],
        "elapsed_ms": elapsed_ms,
        "warnings": warnings,
    }


def format_wizard_receipt(receipt: dict[str, Any]) -> str:
    """Format a ``run_start_wizard`` receipt for human-readable terminal output."""
    env = receipt.get("environment", {})
    git_info = env.get("git", {})
    cfg = receipt.get("config", {})
    hooks = receipt.get("hooks", {})
    health = receipt.get("health", {})
    demo = receipt.get("demo", {})

    lines = [
        "Fractalpus Day-0 Onboarding Wizard (offline, $0)",
        "=" * 50,
        f"Mode:        {receipt.get('mode', '?')}",
        f"Repo:        {receipt.get('repo_root', '?')}",
        f"OS / Python: {env.get('os', '?')} ({env.get('platform', '?')}) / Python {env.get('python_version', '?')}",
        f"Git:         repo={git_info.get('is_git_repo')} branch={git_info.get('branch') or 'n/a'} clean={git_info.get('clean')}",
        f"Stack:       languages={', '.join(env.get('languages', [])) or 'none'} runners={', '.join(env.get('test_runners', [])) or 'none'}",
        f"Config:      {cfg.get('status', '?')} -> {cfg.get('path', '?')} ({len(cfg.get('keys', []))} keys)",
        f"Hooks:       {hooks.get('status', '?')} ({hooks.get('passed', 0)}/{hooks.get('total', 0)} probes passed)",
        f"Health:      {health.get('status', '?')}",
    ]
    if not demo.get("skipped") and demo.get("summary"):
        lines.extend(["", str(demo["summary"])])
    cards = receipt.get("capability_cards", [])
    if cards:
        lines.extend(["", "Capability Cards (opt-in, offline $0):"])
        for card in cards:
            status = card.get("status", "missing")
            name = card.get("name", card.get("id", "?"))
            lines.append(f"  [{status}] {name}")
            lines.append(f"    What: {card.get('what', '')}")
            lines.append(f"    How:  {card.get('how', '')}")
            lines.append(f"    Why:  {card.get('why', '')}")
    lines.extend(
        [
            "",
            "Next step:",
            f"  {receipt.get('next_command', DEFAULT_NEXT_COMMAND)}",
            "Quick CLI checks:",
            "  fractalpus status",
            "  fractalpus doctor",
        ]
    )
    warnings = receipt.get("warnings", [])
    if warnings:
        lines.append("")
        lines.append("Warnings:")
        for w in warnings:
            lines.append(f"  - {w}")
    return "\n".join(lines)
