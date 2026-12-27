"""Cellular CLI command: ``fractalpus handoff-compress``."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.consolidation.lossless_handoff_compressor import (
    DEFAULT_BUDGET_MS,
    DEFAULT_MAX_BYTES,
    BudgetOverflowError,
    LosslessAnchorDroppedError,
    compress_handoff,
    run_compression_benchmark,
    verify_claim_preservation,
)

_UNIFIED_HELP = """\
usage: fractalpus handoff-compress <subcommand> [options]

Lossless handoff compressor and claim-preservation verifier (WN4-05).

subcommands:
  compress         Compress a shift transcript or SHIFT_HANDOFF.json (exit 0 pass, 1 overflow/dropped, 2 error).
  verify-lossless  Verify 100% anchor retention between source and capsule (exit 0 pass, 1 dropped, 2 error).
  benchmark        Benchmark 256KB+ compression SLA (<500ms, <=4096 bytes) (exit 0 pass, 1 SLA breach, 2 error).

Run `fractalpus handoff-compress <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = (
    "Compress shift handoffs into <=4KB capsules with 100% irreducible anchor retention."
)


class _HandoffCompressArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass whose ``.error()`` exits cleanly with code 2."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _read_input_source(input_arg: str) -> str | Path:
    if input_arg == "-":
        return sys.stdin.read()
    path = Path(input_arg)
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {input_arg}")
    return path


def _atomic_write_utf8(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _cmd_compress(argv: list[str]) -> int:
    parser = _HandoffCompressArgumentParser(
        prog="fractalpus handoff-compress compress",
        description="Compress a shift transcript or SHIFT_HANDOFF.json into a lossless capsule.",
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to input file, or '-' for stdin.",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help=f"Maximum compact UTF-8 capsule size in bytes (default: {DEFAULT_MAX_BYTES}).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output path for atomic UTF-8 capsule write.",
    )
    parser.add_argument(
        "--allow-overflow",
        action="store_true",
        help="Keep all anchors intact even if they exceed --max-bytes (within_budget=false).",
    )
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger event.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit capsule JSON to stdout.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    if args.max_bytes <= 0:
        raise ValueError(f"--max-bytes must be a positive integer, got {args.max_bytes!r}")

    source = _read_input_source(args.input)
    strict = not bool(args.allow_overflow)

    try:
        capsule = compress_handoff(
            source,
            max_bytes=args.max_bytes,
            strict=strict,
            ops_dir=args.ops_dir,
            explicit_ops_dir=args.ops_dir is not None,
        )
    except (BudgetOverflowError, LosslessAnchorDroppedError) as exc:
        print(f"handoff-compress compress failed: {exc}", file=sys.stderr)
        return 1

    capsule_json = capsule.to_json()
    if args.output:
        _atomic_write_utf8(Path(args.output), capsule_json)

    verif_passed = bool(capsule.verification.get("passed", False))
    if args.as_json or not args.output:
        print(capsule_json)
    else:
        print(
            f"handoff-compress compress: bytes={capsule.compressed_bytes}/{capsule.budget_bytes} "
            f"source_bytes={capsule.source_bytes} ratio={capsule.compression_ratio:.4f} "
            f"within_budget={capsule.within_budget} lossless={verif_passed} "
            f"elapsed_ms={capsule.elapsed_ms:.3f} output={args.output}"
        )

    return 0 if (capsule.within_budget and verif_passed) else 1


def _cmd_verify_lossless(argv: list[str]) -> int:
    parser = _HandoffCompressArgumentParser(
        prog="fractalpus handoff-compress verify-lossless",
        description="Verify 100% irreducible anchor retention between source and capsule.",
    )
    parser.add_argument("--source", required=True, help="Path to source file, or '-' for stdin.")
    parser.add_argument("--capsule", required=True, help="Path to capsule JSON or text file.")
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger event.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    source = _read_input_source(args.source)
    capsule_path = Path(args.capsule)
    if not capsule_path.is_file():
        raise FileNotFoundError(f"Capsule file not found: {args.capsule}")
    raw_capsule = capsule_path.read_text(encoding="utf-8")
    capsule_obj: Any = raw_capsule
    if raw_capsule.lstrip().startswith("{"):
        capsule_obj = json.loads(raw_capsule)

    result = verify_claim_preservation(source, capsule_obj, strict=False)
    if args.as_json:
        print(result.to_json(indent=2))
    else:
        missing_total = sum(len(v) for v in result.missing_anchors.values())
        print(
            f"handoff-compress verify-lossless: passed={result.passed} "
            f"retained={result.retained_anchor_count}/{result.source_anchor_count} "
            f"missing={missing_total} digest_match={result.digest_match}"
        )
    return 0 if result.passed else 1


def _cmd_benchmark(argv: list[str]) -> int:
    parser = _HandoffCompressArgumentParser(
        prog="fractalpus handoff-compress benchmark",
        description="Run synthetic compression benchmark and SLA gate.",
    )
    parser.add_argument("--size-kb", type=int, default=256, help="Synthetic payload size in KB (default: 256).")
    parser.add_argument("--iterations", type=int, default=5, help="Iterations per payload kind (default: 5).")
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help=f"Maximum capsule size in bytes (default: {DEFAULT_MAX_BYTES}).",
    )
    parser.add_argument(
        "--budget-ms",
        type=float,
        default=DEFAULT_BUDGET_MS,
        help=f"Maximum allowed latency in ms (default: {DEFAULT_BUDGET_MS}).",
    )
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger event.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    if args.size_kb <= 0:
        raise ValueError(f"--size-kb must be positive, got {args.size_kb!r}")
    if args.iterations <= 0:
        raise ValueError(f"--iterations must be positive, got {args.iterations!r}")
    if args.max_bytes <= 0:
        raise ValueError(f"--max-bytes must be positive, got {args.max_bytes!r}")
    if args.budget_ms <= 0:
        raise ValueError(f"--budget-ms must be positive, got {args.budget_ms!r}")

    report = run_compression_benchmark(
        size_kb=args.size_kb,
        iterations=args.iterations,
        max_bytes=args.max_bytes,
        budget_ms=args.budget_ms,
        ops_dir=args.ops_dir,
        explicit_ops_dir=args.ops_dir is not None,
    )
    if args.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        t = report["transcript"]
        h = report["shift_handoff_json"]
        print(
            f"handoff-compress benchmark: passed={report['passed']} size_kb={report['size_kb']} "
            f"iterations={report['iterations']} "
            f"transcript(avg={t['avg_ms']}ms,max={t['max_ms']}ms,max_bytes={t['max_bytes']}) "
            f"handoff(avg={h['avg_ms']}ms,max={h['max_ms']}ms,max_bytes={h['max_bytes']})"
        )
    return 0 if report["passed"] else 1


_SUBCOMMAND_HANDLERS = {
    "compress": _cmd_compress,
    "verify-lossless": _cmd_verify_lossless,
    "benchmark": _cmd_benchmark,
}


def _dispatch_handoff_compress(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown handoff-compress subcommand: {subcmd!r}", file=sys.stderr)
        print(_UNIFIED_HELP, end="")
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
    except (ValueError, OSError, json.JSONDecodeError, TypeError, AttributeError) as exc:
        print(f"handoff-compress {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_handoff_compress(args: argparse.Namespace) -> int:
    return _dispatch_handoff_compress(list(getattr(args, "handoff_compress_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "handoff-compress",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("handoff_compress_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_handoff_compress)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="handoff-compress",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_handoff_compress,
    passthrough=True,
    dispatch=_dispatch_handoff_compress,
    group="consolidation",
)
