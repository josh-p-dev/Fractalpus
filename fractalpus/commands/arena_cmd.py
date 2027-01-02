"""Cellular CLI command: ``fractalpus arena`` (cross-family adversarial arena)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.arena.cross_family_challenger import (
    DEFAULT_TIMEOUT_SECONDS,
    run_cross_family_arena,
)
from fractalpus.commands import CommandSpec


def _resolve_target_prompt(args: argparse.Namespace) -> str:
    if getattr(args, "prompt", None):
        return str(args.prompt)
    if getattr(args, "diff", None):
        diff_path = Path(str(args.diff))
        return diff_path.read_text(encoding="utf-8", errors="replace")
    if getattr(args, "file", None):
        file_path = Path(str(args.file))
        return file_path.read_text(encoding="utf-8", errors="replace")
    if getattr(args, "stdin", False):
        return sys.stdin.read()
    return ""


def _parse_providers(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [part.strip() for part in str(raw).split(",") if part.strip()]
    return items or None


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        status = "OK" if payload.get("ok") else "FAIL"
        degraded = " (degraded)" if payload.get("degraded") else ""
        providers = ",".join(payload.get("providers_succeeded") or []) or "none"
        consensus = len(payload.get("consensus_findings") or [])
        mode = payload.get("consensus_mode") or "unknown"
        print(
            f"[arena] {status}{degraded} providers={providers} "
            f"consensus_findings={consensus} mode={mode}"
        )


def cmd_arena(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    compile_scars = bool(getattr(args, "compile_scars", True))
    repo_root = Path(getattr(args, "repo_root", None) or ".")
    providers = _parse_providers(getattr(args, "providers", None))
    timeout_seconds = float(getattr(args, "timeout", DEFAULT_TIMEOUT_SECONDS))
    source_pr = str(getattr(args, "source_pr", None) or "#arena")
    wave_id = str(getattr(args, "wave_id", None) or "")
    offline = bool(getattr(args, "offline", False))

    prompt = _resolve_target_prompt(args)
    result = run_cross_family_arena(
        prompt,
        repo_root=repo_root,
        providers=providers,
        timeout_seconds=timeout_seconds,
        source_pr=source_pr,
        wave_id=wave_id,
        compile_scars=compile_scars,
        dry_run=dry_run,
        offline=offline,
    )
    _emit(result, as_json=as_json)
    return 0 if result.get("ok") else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_arena = subparsers.add_parser(
        "arena",
        help="Run parallel cross-family adversarial challenges (claude + codex).",
    )
    target = p_arena.add_mutually_exclusive_group()
    target.add_argument("--diff", help="Path to a diff file to challenge.")
    target.add_argument("--file", help="Path to a source/text file to challenge.")
    target.add_argument("--prompt", help="Inline adversarial review prompt.")
    target.add_argument(
        "--stdin",
        action="store_true",
        help="Read the challenge prompt from standard input.",
    )
    p_arena.add_argument(
        "--repo-root",
        default=".",
        help="Repository root used as cwd and for .ops/rsi guard persistence.",
    )
    p_arena.add_argument(
        "--providers",
        default="",
        help="Comma-separated challenger providers (default: claude,codex).",
    )
    p_arena.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Per-provider timeout in seconds.",
    )
    p_arena.add_argument(
        "--source-pr",
        default="#arena",
        help="Source PR or identifier recorded on compiled scar guards.",
    )
    p_arena.add_argument(
        "--wave-id",
        default="",
        help="Optional wave identifier recorded on compiled scar guards.",
    )
    p_arena.add_argument(
        "--compile-scars",
        dest="compile_scars",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Compile consensus [P0]/[P1] findings into .ops/rsi/compiled_scar_guards.json.",
    )
    p_arena.add_argument(
        "--offline",
        action="store_true",
        help="Skip optional Jev S1 scoring.",
    )
    p_arena.add_argument(
        "--dry-run",
        action="store_true",
        help="Run arena analysis without persisting compiled scar guards.",
    )
    p_arena.add_argument(
        "--json",
        action="store_true",
        help="Emit deterministic JSON output.",
    )
    p_arena.set_defaults(func=cmd_arena)
    return p_arena


COMMAND_SPEC = CommandSpec(
    name="arena",
    help="Run parallel cross-family adversarial challenges (claude + codex).",
    register_parser=register_parser,
    handler=cmd_arena,
    group="arena",
)
