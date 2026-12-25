"""CLI entry point for ``python -m scripts.graveyard_graph``.

Extracted from ``scripts/graveyard_graph.py`` (pure-stdlib Python 3.10+).
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .blackboard_compat import cmd_board_read
from .file_lock import (
    DEFAULT_GH_LIMIT,
    DEFAULT_MAX_ACTIVE_SCARS,
    DEFAULT_MAX_INJECTED_SCARS,
    DEFAULT_MAX_MATCHES,
    VALID_GRAVEYARD_SOURCES,
    VALID_GRAVEYARD_TRUST_TIERS,
    _TOKEN_SPLIT_RE,
)
from .github_search import consult_prior_art
from .index_compiler import (
    compile_graveyard_index,
    format_scars_for_launch,
    query_active_scars,
)
from .promotion import (
    compact_graveyard,
    harden_scar,
    migrate_graveyard,
    promote_candidates,
    quarantine_graveyard_scar,
    supersede_graveyard_scar,
)
from .scar_store import (
    _materialize_graveyard_scars,
    record_graveyard_scar,
    resolve_graveyard_path,
)


def _emit_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True), flush=True)


def _cmd_record(args: argparse.Namespace) -> int:
    tm = {
        "tools": list(args.tool or []),
        "command_regex": str(args.cmd_regex or ""),
        "file_globs": list(args.glob or []),
        "symbols": list(args.symbol or []),
    }
    rec = record_graveyard_scar(
        args.repo_root,
        source=args.source,
        fingerprint=args.fingerprint or "",
        symptom_pattern=args.symptom,
        antibody_advice=args.advice,
        trigger_matcher=tm,
        owned_globs=args.glob or None,
        tags=args.symbol or None,
        severity=args.severity,
        trust_tier=args.trust_tier,
        falsifying_receipt=args.receipt or "",
        falsifying_receipt_sha256=args.falsifying_receipt_sha256 or "",
        ttl_days=args.ttl_days,
        mast_code=args.mast_code or "",
        graveyard_path=args.graveyard_path,
    )
    _emit_json(rec)
    return 0


def _cmd_promote(args: argparse.Namespace) -> int:
    res = promote_candidates(
        args.repo_root,
        min_recurrence=args.min_recurrence,
        use_jev=bool(args.use_jev),
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    tags = list(args.tags or [])
    if args.role:
        tags.append(args.role)
    if args.title:
        tags.extend(t for t in _TOKEN_SPLIT_RE.split(args.title.lower()) if len(t) >= 3)
    if args.include_expired:
        gy_path = resolve_graveyard_path(args.repo_root, graveyard_path=args.graveyard_path)
        scars = _materialize_graveyard_scars(gy_path)
        if args.limit > 0:
            scars = scars[: args.limit]
    else:
        scars = query_active_scars(
            args.repo_root,
            owned_globs=args.glob or None,
            tags=tags or None,
            limit=args.limit,
            graveyard_path=args.graveyard_path,
        )
    if args.json:
        _emit_json(scars)
    else:
        print(
            format_scars_for_launch(
                args.repo_root,
                owned_globs=args.glob or None,
                tags=tags or None,
                graveyard_path=args.graveyard_path,
            )
        )
    return 0


def _cmd_consult(args: argparse.Namespace) -> int:
    report = consult_prior_art(
        args.keywords,
        repo_root=args.repo_root,
        graveyard_path=args.graveyard_path,
        include_gh=bool(args.include_gh),
        limit=args.limit,
        max_matches=args.max_matches,
    )
    _emit_json(report)
    return 0


def _cmd_compile_index(args: argparse.Namespace) -> int:
    res = compile_graveyard_index(
        args.repo_root,
        max_active=args.max_active,
        assert_under_ms=args.assert_under_ms,
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    if res.get("invalid_receipt_ids"):
        return 2
    return 0


def _cmd_harden(args: argparse.Namespace) -> int:
    res = harden_scar(
        args.repo_root,
        args.scar_id,
        args.repro_test,
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    return 0


def _cmd_supersede(args: argparse.Namespace) -> int:
    res = supersede_graveyard_scar(
        args.repo_root,
        old_id=args.old_id,
        superseded_by=args.superseded_by,
        reason=args.reason or "",
        graveyard_path=args.graveyard_path,
    )
    _emit_json(res)
    return 0


def _cmd_quarantine(args: argparse.Namespace) -> int:
    res = quarantine_graveyard_scar(
        args.repo_root,
        args.scar_id,
        reason=args.reason,
        graveyard_path=args.graveyard_path,
    )
    _emit_json(res)
    return 0


def _cmd_compact(args: argparse.Namespace) -> int:
    res = compact_graveyard(
        args.repo_root,
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    return 0


def _cmd_migrate(args: argparse.Namespace) -> int:
    res = migrate_graveyard(
        args.repo_root,
        to_version=args.to_version,
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    return 0


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo-root", default=".", help="Repository root directory (default: .)")
    p.add_argument("--json", action="store_true", help="Emit JSON output.")


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Blackboard and bi-temporal graveyard graph v2.0 utilities.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_read = subparsers.add_parser("read", help="Read blackboard entries.")
    _add_common_flags(p_read)
    p_read.add_argument("--scope", default="")
    p_read.add_argument("--kind", default="")
    p_read.add_argument("--type", dest="entry_type", default="")
    p_read.add_argument("--status", default="")
    p_read.add_argument("--key", default="")
    p_read.add_argument("--since-utc", default="")
    p_read.add_argument("--limit", type=int, default=0)
    p_read.add_argument("--for-injection", action="store_true")
    p_read.add_argument("--include-superseded", action="store_true")
    p_read.add_argument("--ops-dir", default=None)
    p_read.add_argument("--blackboard-dir", default=None)
    p_read.add_argument("--summary", action="store_true")
    p_read.set_defaults(func=cmd_board_read)

    p_rec = subparsers.add_parser("record", help="Record a v2.0 graveyard scar.")
    _add_common_flags(p_rec)
    p_rec.add_argument(
        "--source",
        default="manual",
        choices=sorted(VALID_GRAVEYARD_SOURCES),
        help="Origin of the graveyard scar (default: manual).",
    )
    p_rec.add_argument(
        "--fingerprint",
        default="",
        help="Optional deterministic sha256 fingerprint override for deduplication.",
    )
    p_rec.add_argument(
        "--symptom",
        required=True,
        help="Required failure symptom pattern or short summary describing what broke.",
    )
    p_rec.add_argument(
        "--advice",
        default="",
        help="Concise antibody advice (what to do instead; truncated to 200 chars).",
    )
    p_rec.add_argument(
        "--glob",
        action="append",
        default=[],
        help="Relative file glob pattern this scar applies to (may be repeated).",
    )
    p_rec.add_argument(
        "--tool",
        action="append",
        default=[],
        help="Tool name for trigger matching (may be repeated).",
    )
    p_rec.add_argument(
        "--cmd-regex",
        default="",
        help="Optional regex matched against commands for trigger matching.",
    )
    p_rec.add_argument(
        "--symbol",
        action="append",
        default=[],
        help="Symbol or tag associated with this scar (may be repeated).",
    )
    p_rec.add_argument(
        "--severity",
        default="P1",
        choices=("P0", "P1", "P2"),
        help="Scar severity level (default: P1).",
    )
    p_rec.add_argument(
        "--trust-tier",
        default="receipt_verified",
        choices=sorted(VALID_GRAVEYARD_TRUST_TIERS),
        help="Provenance trust tier (default: receipt_verified).",
    )
    p_rec.add_argument(
        "--receipt",
        default="",
        help="Falsifying receipt / command evidence recorded as falsifying_receipt.",
    )
    p_rec.add_argument(
        "--falsifying-receipt-sha256",
        default="",
        help="64-hex SHA-256 digest of the falsifying receipt (optional 'sha256:' prefix).",
    )
    p_rec.add_argument(
        "--ttl-days",
        type=float,
        default=None,
        help="Optional time-to-live in days before the scar expires.",
    )
    p_rec.add_argument(
        "--mast-code",
        default="",
        help="Optional MAST taxonomy code linked to this failure.",
    )
    p_rec.add_argument(
        "--graveyard-path",
        default=None,
        help="Override path to the graveyard JSONL file.",
    )
    p_rec.set_defaults(func=_cmd_record)

    p_prom = subparsers.add_parser("promote", help="Promote friction candidates and deopt bailouts.")
    _add_common_flags(p_prom)
    p_prom.add_argument("--min-recurrence", type=int, default=2)
    p_prom.add_argument("--use-jev", action="store_true")
    p_prom.add_argument("--graveyard-path", default=None)
    p_prom.add_argument("--index-path", default=None)
    p_prom.set_defaults(func=_cmd_promote)

    p_qry = subparsers.add_parser("query", help="Query active graveyard scars.")
    _add_common_flags(p_qry)
    p_qry.add_argument("--glob", action="append", default=[])
    p_qry.add_argument("--tags", action="append", default=[])
    p_qry.add_argument("--role", default="")
    p_qry.add_argument("--title", default="")
    p_qry.add_argument("--limit", type=int, default=DEFAULT_MAX_INJECTED_SCARS)
    p_qry.add_argument("--include-expired", action="store_true")
    p_qry.add_argument("--graveyard-path", default=None)
    p_qry.set_defaults(func=_cmd_query)

    p_con = subparsers.add_parser("consult", help="Consult prior art in graveyard and optional GitHub.")
    _add_common_flags(p_con)
    p_con.add_argument(
        "--keywords",
        action="append",
        default=[],
        help="Search keywords (comma-separated and/or whitespace-separated; may be repeated).",
    )
    p_con.add_argument("--include-gh", action="store_true")
    p_con.add_argument("--limit", type=int, default=DEFAULT_GH_LIMIT)
    p_con.add_argument("--max-matches", type=int, default=DEFAULT_MAX_MATCHES)
    p_con.add_argument("--graveyard-path", default=None)
    p_con.set_defaults(func=_cmd_consult)

    p_idx = subparsers.add_parser("compile-index", help="Compile atomic .ops/graveyard_scars_index.json.")
    _add_common_flags(p_idx)
    p_idx.add_argument("--assert-under-ms", type=float, default=None)
    p_idx.add_argument("--max-active", type=int, default=DEFAULT_MAX_ACTIVE_SCARS)
    p_idx.add_argument("--graveyard-path", default=None)
    p_idx.add_argument("--index-path", default=None)
    p_idx.set_defaults(func=_cmd_compile_index)

    p_hard = subparsers.add_parser("harden", help="Harden a scar with a repro test and remove from index.")
    _add_common_flags(p_hard)
    p_hard.add_argument("--scar-id", required=True)
    p_hard.add_argument("--repro-test", required=True)
    p_hard.add_argument("--graveyard-path", default=None)
    p_hard.add_argument("--index-path", default=None)
    p_hard.set_defaults(func=_cmd_harden)

    p_sup = subparsers.add_parser("supersede", help="Supersede an existing graveyard scar.")
    _add_common_flags(p_sup)
    p_sup.add_argument("--old-id", required=True)
    p_sup.add_argument("--superseded-by", required=True)
    p_sup.add_argument("--reason", default="")
    p_sup.add_argument("--graveyard-path", default=None)
    p_sup.set_defaults(func=_cmd_supersede)

    p_quar = subparsers.add_parser("quarantine", help="Quarantine an existing graveyard scar.")
    _add_common_flags(p_quar)
    p_quar.add_argument("--scar-id", required=True)
    p_quar.add_argument("--reason", required=True)
    p_quar.add_argument("--graveyard-path", default=None)
    p_quar.set_defaults(func=_cmd_quarantine)

    p_cmp = subparsers.add_parser("compact", help="Compact graveyard JSONL and archive history.")
    _add_common_flags(p_cmp)
    p_cmp.add_argument("--graveyard-path", default=None)
    p_cmp.add_argument("--index-path", default=None)
    p_cmp.set_defaults(func=_cmd_compact)

    p_mig = subparsers.add_parser("migrate", help="Migrate graveyard JSONL schema version.")
    _add_common_flags(p_mig)
    p_mig.add_argument("--to-version", default="2.0")
    p_mig.add_argument("--graveyard-path", default=None)
    p_mig.add_argument("--index-path", default=None)
    p_mig.set_defaults(func=_cmd_migrate)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    except TimeoutError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 1
