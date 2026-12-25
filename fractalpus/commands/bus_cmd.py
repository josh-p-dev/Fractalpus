"""Cellular CLI command: ``fractalpus bus`` (passthrough to ``org_bus``)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module

_BUS_WATCH_PATH_FLAGS: frozenset[str] = frozenset({
    "--manifest",
    "--registry-json",
    "--shifts-dir",
    "--events-out",
    "--calibration-out",
    "--ops-dir",
    "--state-file",
    "--out",
})


def _normalize_bus_forwarded_args(
    forwarded: list[str],
    *,
    cwd: Path | None = None,
) -> tuple[list[str], Path | None]:
    """Harmonize `fractalpus bus` wrapper flags before forwarding to `org_bus`."""
    end_before_sep = forwarded.index("--") if "--" in forwarded else len(forwarded)
    before_sep = forwarded[:end_before_sep]
    after_sep = forwarded[end_before_sep:]
    subcmd = next((tok for tok in before_sep if not tok.startswith("-")), None)

    if subcmd == "launch-one":
        has_registry_json = any(
            tok == "--registry-json" or tok.startswith("--registry-json=")
            for tok in before_sep
        )
        normalized: list[str] = []
        i = 0
        while i < len(before_sep):
            tok = before_sep[i]
            if tok == "--registry-out":
                if has_registry_json:
                    i += 2 if i + 1 < len(before_sep) else 1
                    continue
                normalized.append("--registry-json")
                i += 1
                continue
            if tok.startswith("--registry-out="):
                if has_registry_json:
                    i += 1
                    continue
                normalized.append("--registry-json=" + tok[len("--registry-out="):])
                i += 1
                continue
            normalized.append(tok)
            i += 1
        return (normalized + after_sep, None)

    if subcmd == "watch":
        has_help = any(tok in ("-h", "--help") for tok in before_sep)
        repo_root: Path | None = None
        stripped: list[str] = []
        i = 0
        while i < len(before_sep):
            tok = before_sep[i]
            if tok == "--repo-root":
                if i + 1 >= len(before_sep) or (has_help and before_sep[i + 1] in ("-h", "--help")):
                    if not has_help:
                        raise ValueError("error: --repo-root requires a directory path")
                    i += 1
                    continue
                raw_val = before_sep[i + 1]
                if not raw_val.strip():
                    if not has_help:
                        raise ValueError("error: --repo-root requires a directory path")
                    i += 2
                    continue
                repo_root = Path(raw_val)
                i += 2
                continue
            if tok.startswith("--repo-root="):
                raw_val = tok[len("--repo-root="):]
                if not raw_val.strip():
                    if not has_help:
                        raise ValueError("error: --repo-root requires a directory path")
                    i += 1
                    continue
                repo_root = Path(raw_val)
                i += 1
                continue
            stripped.append(tok)
            i += 1

        if repo_root is None:
            return (stripped + after_sep, None)

        base_cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        resolved_args: list[str] = []
        j = 0
        while j < len(stripped):
            tok = stripped[j]
            if tok in _BUS_WATCH_PATH_FLAGS and j + 1 < len(stripped):
                resolved_args.append(tok)
                val = stripped[j + 1]
                if val and not Path(val).is_absolute():
                    val = str((base_cwd / val).resolve())
                resolved_args.append(val)
                j += 2
                continue
            flag, eq, val = tok.partition("=")
            if eq and flag in _BUS_WATCH_PATH_FLAGS:
                if val and not Path(val).is_absolute():
                    resolved_args.append(f"{flag}={(base_cwd / val).resolve()}")
                else:
                    resolved_args.append(tok)
                j += 1
                continue
            resolved_args.append(tok)
            j += 1
        return (resolved_args + after_sep, repo_root)

    return (list(forwarded), None)


def _dispatch_bus(forwarded: list[str]) -> int:
    cli = get_cli_module()
    try:
        normalized, repo_root = _normalize_bus_forwarded_args(forwarded, cwd=Path.cwd())
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if repo_root is not None:
        target_dir = repo_root.expanduser().resolve()
        if not target_dir.is_dir():
            print(f"error: --repo-root directory does not exist: {repo_root}", file=sys.stderr)
            return 2
        prev_cwd = Path.cwd()
        os.chdir(target_dir)
        try:
            return cli._dispatch_script_main("org_bus", normalized, prog_label="fractalpus bus", pass_argv=False)
        finally:
            os.chdir(prev_cwd)
    return cli._dispatch_script_main("org_bus", normalized, prog_label="fractalpus bus", pass_argv=False)


def cmd_bus(args: argparse.Namespace) -> int:
    return _dispatch_bus(list(getattr(args, "bus_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_bus = subparsers.add_parser("bus", add_help=False, help="Forward commands verbatim to org_bus.")
    p_bus.add_argument("bus_args", nargs=argparse.REMAINDER)
    p_bus.set_defaults(func=cmd_bus)
    return p_bus


COMMAND_SPEC = CommandSpec(
    name="bus",
    help="Forward commands verbatim to org_bus.",
    register_parser=register_parser,
    handler=cmd_bus,
    passthrough=True,
    dispatch=_dispatch_bus,
    group="org",
)
