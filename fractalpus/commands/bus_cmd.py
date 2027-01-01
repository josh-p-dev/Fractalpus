"""Cellular CLI command: ``fractalpus bus`` (passthrough to ``org_bus``)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module

_ADD_PARSER_RE = re.compile(
    r"""\.add_parser\(\s*["']([a-zA-Z0-9][a-zA-Z0-9_\-]*)["'](?:[^)]*?\bhelp\s*=\s*["']([^"']*)["'])?""",
    re.DOTALL,
)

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


def _extract_engine_flag(before_sep: list[str]) -> tuple[str | None, list[str]]:
    """Extract and strip ``--engine`` / ``--engine=<val>`` from tokens before ``--``."""
    engine: str | None = None
    stripped: list[str] = []
    i = 0
    while i < len(before_sep):
        tok = before_sep[i]
        if tok == "--engine":
            if i + 1 >= len(before_sep):
                raise ValueError("error: --engine requires a value (gemini, default, or astra)")
            val = before_sep[i + 1]
            if not val.strip() or val.startswith("-"):
                raise ValueError("error: --engine requires a value (gemini, default, or astra)")
            engine = val
            i += 2
            continue
        if tok.startswith("--engine="):
            val = tok[len("--engine="):]
            if not val.strip():
                raise ValueError("error: --engine requires a value (gemini, default, or astra)")
            engine = val
            i += 1
            continue
        stripped.append(tok)
        i += 1
    return engine, stripped


def _dispatch_launch_astra(astra_args: list[str]) -> int:
    """Dispatch ``fractalpus bus launch --engine astra`` to ``fractalpus.astra_pool.cli``."""
    parser = argparse.ArgumentParser(
        prog="fractalpus bus launch --engine astra",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--manifest",
        "--registry-json",
        dest="manifest",
        default=None,
        help="Path to the bus launch manifest JSON.",
    )
    parser.add_argument("--repo-root", dest="repo_root", default=None)
    parser.add_argument("--slot", dest="slot", default="")
    parser.add_argument("--effort", dest="effort", default="high")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true")
    parser.add_argument("--wave-id", dest="wave_id", default="")
    parser.add_argument("--max-concurrency", dest="max_concurrency", type=int, default=None)
    parser.add_argument("--json", dest="json_output", action="store_true")

    try:
        args = parser.parse_args(astra_args)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 0 if not exc.code else 2

    if not args.manifest or not str(args.manifest).strip():
        print("error: --engine astra requires --manifest (or --registry-json)", file=sys.stderr)
        return 2

    manifest_path = Path(args.manifest).resolve()
    if not manifest_path.is_file():
        print(f"error: manifest file does not exist: {args.manifest}", file=sys.stderr)
        return 2

    from fractalpus.astra_pool.cli import dispatch_bus_manifest_to_astra

    try:
        report = dispatch_bus_manifest_to_astra(
            manifest_path,
            repo_root=args.repo_root if args.repo_root else None,
            dry_run=bool(args.dry_run),
            effort=args.effort,
            slot=args.slot,
            wave_id=args.wave_id,
            max_concurrency=args.max_concurrency,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(report, indent=2, default=str))
    return 0 if isinstance(report, dict) and report.get("ok") else 1


_BUS_SUBCOMMAND_HELP_FALLBACKS: dict[str, str] = {
    "audit-worktrees": "Audit linked git worktrees for staleness, drift, and orphan branches.",
    "board-clear": "Clear messages from the shared bus coordination board.",
    "board-post": "Post a structured status message to the shared bus coordination board.",
    "board-read": "Read messages from the shared bus coordination board.",
    "cleanup": "Clean up completed bus state, temporary manifests, and stale locks.",
    "close-wave": "Close out a completed bus wave and record final receipts.",
    "plan": "Plan and validate a multi-level bus wave manifest before launch.",
    "status": "Show live status of active bus conversations, shifts, and leases.",
    "validate": "Validate bus manifests, shift cards, or DONE.json receipt schemas.",
    "watch": "Monitor active bus conversations and event streams until completion.",
}


def _discover_bus_subcommands_fast() -> list[tuple[str, str]]:
    """Discover ``bus`` subcommands via zero-import regex scan of ``bus`` & ``bus_cells``."""
    pkg_dir = Path(__file__).resolve().parents[1]
    seen: dict[str, str] = {}
    for subdir in ("bus", "bus_cells"):
        target_dir = pkg_dir / subdir
        if not target_dir.is_dir():
            continue
        for py_file in sorted(target_dir.glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            try:
                text = py_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "add_parser(" not in text:
                continue
            for match in _ADD_PARSER_RE.finditer(text):
                name = match.group(1).strip()
                help_txt = " ".join((match.group(2) or "").split())
                if not name or name.startswith("_"):
                    continue
                if name not in seen or (help_txt and not seen[name]):
                    seen[name] = help_txt
    if not seen:
        return []
    seen.setdefault("shatter", "AST-disjoint wave shattering over fractalpus.bus.shatter.")
    for name, existing in list(seen.items()):
        if not existing and name in _BUS_SUBCOMMAND_HELP_FALLBACKS:
            seen[name] = _BUS_SUBCOMMAND_HELP_FALLBACKS[name]
    return sorted(seen.items(), key=lambda kv: kv[0])


def _format_bus_root_help() -> str | None:
    """Render concise ``fractalpus bus --help`` output without importing ``org_bus``."""
    subcmds = _discover_bus_subcommands_fast()
    if not subcmds:
        return None
    lines = [
        "usage: fractalpus bus [-h] [--self-test] <command> ...",
        "",
        "Portable Fractalpus Multi-Level Full-Conversation Bus.",
        "",
        "commands:",
    ]
    for name, help_txt in subcmds:
        if help_txt:
            lines.append(f"  {name:24s}{help_txt}")
        else:
            lines.append(f"  {name}")
    lines.extend(
        [
            "",
            "options:",
            "  -h, --help              show this help message and exit",
            "  --self-test             run org_bus self-test",
            "",
            "Run 'fractalpus bus <command> --help' for command-specific options.",
        ]
    )
    return "\n".join(lines) + "\n"


def _dispatch_bus(forwarded: list[str]) -> int:
    if len(forwarded) == 1 and forwarded[0] in ("-h", "--help"):
        fast_help = _format_bus_root_help()
        if fast_help is not None:
            try:
                sys.stdout.write(fast_help)
                sys.stdout.flush()
            except BrokenPipeError:
                return 0
            return 0

    end_before_sep = forwarded.index("--") if "--" in forwarded else len(forwarded)
    before_sep = forwarded[:end_before_sep]
    after_sep = forwarded[end_before_sep:]
    subcmd_pair = next(
        ((idx, tok) for idx, tok in enumerate(before_sep) if not tok.startswith("-")),
        None,
    )

    if subcmd_pair is not None:
        subcmd_idx, subcmd = subcmd_pair
        if subcmd == "shatter":
            from fractalpus.bus.shatter import run_shatter_cli

            rest_args = before_sep[:subcmd_idx] + before_sep[subcmd_idx + 1:] + after_sep
            return run_shatter_cli(rest_args)

        if subcmd == "launch":
            try:
                engine_val, stripped_before = _extract_engine_flag(before_sep)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            if engine_val is not None:
                engine_norm = engine_val.strip().lower()
                if engine_norm in ("gemini", "default"):
                    forwarded = stripped_before + after_sep
                elif engine_norm == "astra":
                    stripped_subcmd_idx = next(
                        (idx for idx, tok in enumerate(stripped_before) if not tok.startswith("-")),
                        None,
                    )
                    if stripped_subcmd_idx is not None:
                        astra_args = (
                            stripped_before[:stripped_subcmd_idx]
                            + stripped_before[stripped_subcmd_idx + 1:]
                            + after_sep
                        )
                    else:
                        astra_args = stripped_before + after_sep
                    return _dispatch_launch_astra(astra_args)
                else:
                    print(
                        f"error: unknown --engine value {engine_val!r}; "
                        "expected one of: gemini, default, astra",
                        file=sys.stderr,
                    )
                    return 2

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


def _bus_transport_status() -> dict[str, object]:
    from fractalpus.bus.native_dispatch import resolve_native_bus_binary
    from fractalpus.bus.s0_ipc_client import S0IpcClient

    binary = resolve_native_bus_binary()
    return {
        "native_bus_binary": str(binary) if binary is not None else None,
        "s0_ipc_client": S0IpcClient.__name__,
    }


def cmd_bus(args: argparse.Namespace) -> int:
    bus_args = list(getattr(args, "bus_args", []) or [])
    if bus_args and bus_args[0] == "transport-status":
        rest = bus_args[1:]
        if any(tok in ("-h", "--help") for tok in rest):
            print("usage: fractalpus bus transport-status [--json]")
            return 0
        unknown = [tok for tok in rest if tok != "--json"]
        if unknown:
            print(f"error: unrecognized arguments: {' '.join(unknown)}", file=sys.stderr)
            return 2
        print(json.dumps(_bus_transport_status(), indent=2))
        return 0
    return _dispatch_bus(bus_args)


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
