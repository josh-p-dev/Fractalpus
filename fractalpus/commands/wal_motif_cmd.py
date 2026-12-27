"""Cellular CLI command: ``fractalpus wal-motif`` (native WAL motif miner & pack parity)."""

from __future__ import annotations

import argparse
from dataclasses import asdict, is_dataclass
from enum import Enum
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

__all__ = ["COMMAND_SPEC", "cmd_wal_motif", "register_parser"]

_UNIFIED_HELP = """\
usage: fractalpus wal-motif <subcommand> [options]

Native WAL motif miner, Bucket-A effect filter, pack parity checker, and ROI reporter.

subcommands:
  mine          Mine recurring session-scoped tool motifs from a JSONL WAL file.
  verify-packs  Verify typed Bucket-A parity across core stack and fleet packs.
  roi-report    Combine WAL projected savings with realized capability ledger ROI.

Run `fractalpus wal-motif <subcommand> --help` for subcommand options.
"""

_DEFAULT_WAL_REL = Path(".ops") / "wal" / "post_tool_use.jsonl"


def _repo_root() -> Path:
    cwd = Path.cwd().resolve()
    return next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)


def _safe_path(raw: str) -> Path:
    """Validate and resolve a user-supplied filesystem path.

    Rejects empty/whitespace strings and NUL bytes while intentionally allowing
    absolute paths outside the repository root (for example temporary test paths).
    """
    if not raw or not raw.strip():
        raise argparse.ArgumentTypeError("expected a non-empty path")
    if "\x00" in raw:
        raise argparse.ArgumentTypeError(f"path contains NUL byte: {raw!r}")
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"cannot resolve path {raw!r}: {exc}") from exc


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer >= 1, got {value}")
    return value


def _flatten_name_list(raw_groups: list[list[str]] | None, *, flag: str) -> list[str] | None:
    if not raw_groups:
        return None
    items: list[str] = []
    for group in raw_groups:
        for entry in group:
            for part in entry.split(","):
                name = part.strip()
                if name:
                    items.append(name)
    if not items:
        raise argparse.ArgumentTypeError(f"{flag} must include at least one non-empty name")
    return items


def _to_jsonable(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _to_jsonable(value.to_dict())
    if is_dataclass(value) and not isinstance(value, type):
        return {k: _to_jsonable(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_to_jsonable(v) for v in value]
    return str(value)


def _emit(payload: Any, *, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(_to_jsonable(payload), indent=2, sort_keys=True))
    else:
        print(summary)


def _emit_error(message: str, *, as_json: bool, extra: dict[str, Any] | None = None) -> None:
    if as_json:
        body: dict[str, Any] = {"ok": False, "error": message}
        if extra:
            body.update(extra)
        print(json.dumps(_to_jsonable(body), indent=2, sort_keys=True))
    else:
        print(f"error: {message}", file=sys.stderr)


def _cmd_mine(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus wal-motif mine",
        description="Mine recurring session-scoped tool motifs from a JSONL WAL file.",
    )
    parser.add_argument(
        "--wal",
        type=_safe_path,
        default=None,
        help="Path to JSONL WAL file (default: .ops/wal/post_tool_use.jsonl).",
    )
    parser.add_argument(
        "--min-occurrences",
        type=_positive_int,
        default=2,
        help="Minimum occurrences required to emit a motif (default: 2).",
    )
    parser.add_argument(
        "--min-len",
        type=_positive_int,
        default=2,
        help="Minimum contiguous motif length (default: 2).",
    )
    parser.add_argument(
        "--max-len",
        type=_positive_int,
        default=5,
        help="Maximum contiguous motif length (default: 5).",
    )
    parser.add_argument(
        "--ops-dir",
        type=_safe_path,
        default=None,
        help="Optional .ops directory for emitting decision receipts.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    args = parser.parse_args(argv)

    if args.min_len > args.max_len:
        _emit_error(
            f"--min-len ({args.min_len}) must be <= --max-len ({args.max_len})",
            as_json=args.json,
        )
        return 2

    wal_path: Path = args.wal if args.wal is not None else (_repo_root() / _DEFAULT_WAL_REL).resolve()
    if not wal_path.is_file():
        _emit_error(
            f"WAL file not found: {wal_path}. Pass --wal <path> to specify a JSONL WAL file.",
            as_json=args.json,
            extra={"wal_path": str(wal_path)},
        )
        return 2

    from fractalpus.smartscripts.native_wal_motif_miner import mine_wal_motifs

    result = mine_wal_motifs(
        wal_path,
        min_occurrences=args.min_occurrences,
        min_len=args.min_len,
        max_len=args.max_len,
        ops_dir=args.ops_dir,
    )
    ok = bool(result.get("ok"))
    summary = (
        f"[wal-motif mine] ok={ok} events={result.get('events_loaded', 0)} "
        f"sessions={result.get('sessions_count', 0)} "
        f"motifs={result.get('motifs_total', 0)} "
        f"admitted={result.get('admitted_count', 0)} "
        f"rejected={result.get('rejected_count', 0)} "
        f"tokens_saved={result.get('total_tokens_saved', 0)}"
    )
    _emit(result, as_json=args.json, summary=summary)
    return 0 if ok else 1


def _cmd_verify_packs(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus wal-motif verify-packs",
        description="Verify typed Bucket-A parity across core stack and fleet packs.",
    )
    parser.add_argument(
        "--repo-root",
        type=_safe_path,
        default=None,
        help="Repository root directory (default: detected .git root or cwd).",
    )
    parser.add_argument(
        "--stacks",
        action="append",
        nargs="+",
        default=None,
        metavar="STACK",
        help="Core stack names to verify (space-separated, comma-separated, or repeated).",
    )
    parser.add_argument(
        "--fleet-packs",
        action="append",
        nargs="+",
        default=None,
        metavar="PACK",
        help="Fleet pack names to verify (space-separated, comma-separated, or repeated).",
    )
    parser.add_argument(
        "--ops-dir",
        type=_safe_path,
        default=None,
        help="Optional .ops directory for emitting decision receipts.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    args = parser.parse_args(argv)

    repo_root: Path = args.repo_root if args.repo_root is not None else _repo_root()
    if not repo_root.is_dir():
        _emit_error(
            f"--repo-root is not an existing directory: {repo_root}",
            as_json=args.json,
            extra={"repo_root": str(repo_root)},
        )
        return 2

    try:
        stacks = _flatten_name_list(args.stacks, flag="--stacks")
        fleet_packs = _flatten_name_list(args.fleet_packs, flag="--fleet-packs")
    except argparse.ArgumentTypeError as exc:
        _emit_error(str(exc), as_json=args.json)
        return 2

    from fractalpus.smartscripts.native_wal_motif_miner import verify_pack_parity

    result = verify_pack_parity(
        repo_root=repo_root,
        stacks=stacks,
        fleet_packs=fleet_packs,
        ops_dir=args.ops_dir,
    )
    ok = bool(result.get("ok"))
    parity_verified = bool(result.get("parity_verified"))
    packs = result.get("packs") or []
    failed = result.get("failed_packs") or []
    summary = (
        f"[wal-motif verify-packs] ok={ok} parity_verified={parity_verified} "
        f"backend={result.get('execution_backend', 'unknown')} "
        f"packs={len(packs)} failed={len(failed)}"
    )
    _emit(result, as_json=args.json, summary=summary)
    return 0 if (ok and parity_verified) else 1


def _cmd_roi_report(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus wal-motif roi-report",
        description="Combine WAL projected savings with realized capability ledger ROI.",
    )
    parser.add_argument(
        "--wal",
        type=_safe_path,
        default=None,
        help="Optional path to JSONL WAL file for projected motif savings.",
    )
    parser.add_argument(
        "--ledger",
        type=_safe_path,
        default=None,
        help="Optional path to capability ledger JSONL file for realized savings.",
    )
    parser.add_argument(
        "--ops-dir",
        type=_safe_path,
        default=None,
        help="Optional .ops directory (used for default ledger lookup and receipt emission).",
    )
    parser.add_argument(
        "--min-occurrences",
        type=_positive_int,
        default=2,
        help="Minimum occurrences required to emit a motif (default: 2).",
    )
    parser.add_argument(
        "--min-len",
        type=_positive_int,
        default=2,
        help="Minimum contiguous motif length (default: 2).",
    )
    parser.add_argument(
        "--max-len",
        type=_positive_int,
        default=5,
        help="Maximum contiguous motif length (default: 5).",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    args = parser.parse_args(argv)

    if args.min_len > args.max_len:
        _emit_error(
            f"--min-len ({args.min_len}) must be <= --max-len ({args.max_len})",
            as_json=args.json,
        )
        return 2

    from fractalpus.smartscripts.native_wal_motif_miner import build_roi_report

    result = build_roi_report(
        wal_path=args.wal,
        ledger_path=args.ledger,
        ops_dir=args.ops_dir,
        min_occurrences=args.min_occurrences,
        min_len=args.min_len,
        max_len=args.max_len,
    )
    ok = bool(result.get("ok"))
    summary = (
        f"[wal-motif roi-report] ok={ok} "
        f"projected_usd={result.get('projected_usd_saved', 0)} "
        f"realized_usd={result.get('realized_usd_saved', 0)}"
    )
    _emit(result, as_json=args.json, summary=summary)
    return 0 if ok else 1


_SUBCOMMAND_HANDLERS = {
    "mine": _cmd_mine,
    "verify-packs": _cmd_verify_packs,
    "roi-report": _cmd_roi_report,
}


def _dispatch_wal_motif(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown wal-motif subcommand: {subcmd!r}\n{_UNIFIED_HELP}", file=sys.stderr, end="")
        return 2
    try:
        return int(handler(forwarded[1:]))
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(str(exc.code), file=sys.stderr)
        return 2
    except (argparse.ArgumentTypeError, OverflowError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError) as exc:
        _emit_error(str(exc), as_json=("--json" in forwarded[1:]))
        return 1


def cmd_wal_motif(args: argparse.Namespace) -> int:
    """Entry point for ``fractalpus wal-motif``."""
    return _dispatch_wal_motif(list(getattr(args, "wal_motif_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``wal-motif`` cellular CLI subparser."""
    p_wal_motif = subparsers.add_parser(
        "wal-motif",
        add_help=False,
        help="Native WAL motif miner, Bucket-A pack parity checker, and ROI reporter.",
    )
    p_wal_motif.add_argument("wal_motif_args", nargs=argparse.REMAINDER)
    p_wal_motif.set_defaults(func=cmd_wal_motif)
    return p_wal_motif


COMMAND_SPEC = CommandSpec(
    name="wal-motif",
    help="Native WAL motif miner, Bucket-A pack parity checker, and ROI reporter.",
    register_parser=register_parser,
    handler=cmd_wal_motif,
    passthrough=True,
    dispatch=_dispatch_wal_motif,
    group="smartscripts",
)
