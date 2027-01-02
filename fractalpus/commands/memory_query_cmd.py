"""Cellular CLI command: ``fractalpus memory query`` (bi-temporal PPR recall).

Drop-in CLI cell registered via :class:`fractalpus.commands.CommandSpec` with
zero edits to ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    DEFAULT_COMPILED_SCAR_GUARDS_RELPATH,
    compute_sha384_hex,
    load_compiled_scar_guards,
)
from fractalpus.research.bitemporal_pyramid import (
    DEFAULT_INJECTION_BUDGET_CHARS,
    DEFAULT_PYRAMID_PATH,
    BiTemporalHypergraph,
    render_budgeted_injection,
)

DEFAULT_GRAVEYARD_JSONL_PATH = ".ops/graveyard.jsonl"
DEFAULT_CAUSAL_GRAVEYARD_JSON_PATH = ".ops/causal_graveyard.json"


def _resolve_repo_path(repo_dir: Path, raw: str | None, default_rel: str) -> Path:
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_absolute() else (repo_dir / p)
    return repo_dir / default_rel


def _match_terms(query_text: str, haystack: str) -> bool:
    terms = [t for t in query_text.lower().split() if t]
    if not terms:
        return True
    low = haystack.lower()
    return any(term in low for term in terms)


def _append_budgeted_lines(base: str, extra_lines: list[str], budget_chars: int) -> str:
    out = base
    for line in extra_lines:
        clean = " ".join(line.split())
        if not clean:
            continue
        candidate = f"{out}\n{clean}" if out else clean
        if len(candidate) <= budget_chars:
            out = candidate
        else:
            break
    return out[:budget_chars]


def cmd_memory_query(args: argparse.Namespace) -> int:
    """Execute bi-temporal HippoRAG-2 PPR recall with strict <=799-char budget."""
    budget_chars = int(args.budget_chars)
    if budget_chars <= 0 or budget_chars > DEFAULT_INJECTION_BUDGET_CHARS:
        print(
            f"error: --budget-chars must satisfy 1 <= budget <= {DEFAULT_INJECTION_BUDGET_CHARS}, "
            f"got {budget_chars}",
            file=sys.stderr,
        )
        return 2

    hops = int(args.hops)
    if hops < 1:
        print(f"error: --hops must be >= 1, got {hops}", file=sys.stderr)
        return 2

    top_k = int(args.top_k)
    if top_k <= 0:
        print(f"error: --top-k must be > 0, got {top_k}", file=sys.stderr)
        return 2

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    pyramid_path = _resolve_repo_path(repo_dir, args.pyramid, DEFAULT_PYRAMID_PATH)
    graveyard_path = _resolve_repo_path(repo_dir, args.graveyard, DEFAULT_GRAVEYARD_JSONL_PATH)
    causal_path = _resolve_repo_path(
        repo_dir, args.causal_graveyard, DEFAULT_CAUSAL_GRAVEYARD_JSON_PATH
    )

    graph = BiTemporalHypergraph()
    loaded_pyramid = graph.load_jsonl(pyramid_path)
    loaded_graveyard = graph.load_jsonl(graveyard_path)
    loaded_causal = graph.load_causal_graveyard_json(causal_path)

    query_text = " ".join(args.query).strip() if isinstance(args.query, list) else str(args.query).strip()
    if not query_text:
        print("error: query text must be non-empty", file=sys.stderr)
        return 2

    try:
        results = graph.ppr_recall(
            query_text,
            as_of=args.as_of,
            hops=hops,
            top_k=top_k,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    compiled_guards_arg = getattr(args, "compiled_guards", None)
    want_guards = compiled_guards_arg is not None
    want_scars = bool(getattr(args, "scars", False))

    matched_guards: list[dict[str, Any]] = []
    if want_guards:
        guards_target = _resolve_repo_path(
            repo_dir,
            str(compiled_guards_arg),
            DEFAULT_COMPILED_SCAR_GUARDS_RELPATH,
        )
        for guard in load_compiled_scar_guards(guards_target):
            summary = str(
                guard.get("summary")
                or guard.get("message")
                or guard.get("rule")
                or guard.get("antibody_advice")
                or guard.get("do_instead")
                or ""
            ).strip()
            title = str(guard.get("title") or guard.get("name") or guard.get("guard_id") or "").strip()
            globs = guard.get("globs") or guard.get("owned_globs") or []
            if isinstance(globs, str):
                globs = [globs]
            haystack = " ".join([title, summary, str(guard.get("pattern") or ""), " ".join(str(g) for g in globs)])
            if _match_terms(query_text, haystack):
                matched_guards.append({
                    "guard_id": str(guard.get("guard_id") or guard.get("id") or ""),
                    "title": title,
                    "summary": summary,
                    "sha384": str(guard.get("sha384") or ""),
                    "provenance": dict(guard.get("provenance") or {}),
                    "active": bool(guard.get("active", True)),
                    "globs": [str(g) for g in globs],
                })

    matched_scars: list[dict[str, Any]] = []
    if want_scars:
        for hit in results:
            hit_dict = hit.to_dict()
            source_kind = str(hit_dict.get("source", "") or hit_dict.get("kind", "")).lower()
            if "scar" in source_kind or "graveyard" in source_kind:
                hit_dict["sha384"] = compute_sha384_hex(hit_dict)
                matched_scars.append(hit_dict)
        if not matched_scars:
            for rec in graph.records:
                rec_kind = str(getattr(rec, "source", "") or getattr(rec, "kind", "")).lower()
                if "scar" in rec_kind or "graveyard" in rec_kind:
                    rec_dict = rec.to_dict() if hasattr(rec, "to_dict") else {"id": str(rec)}
                    haystack = json.dumps(rec_dict, ensure_ascii=False, default=str)
                    if _match_terms(query_text, haystack):
                        rec_dict["sha384"] = compute_sha384_hex(rec_dict)
                        matched_scars.append(rec_dict)

    injection = render_budgeted_injection(results, budget_chars=budget_chars)
    if want_guards and matched_guards:
        guard_lines = [
            f"[guard:{g['guard_id']}] {g['title']}: {g['summary']}".strip()
            for g in matched_guards
        ]
        injection = _append_budgeted_lines(injection, guard_lines, budget_chars)
    if want_scars and matched_scars:
        scar_lines = [
            f"[scar:{s.get('id', s.get('record_id', ''))}] {s.get('summary', s.get('text', ''))}".strip()
            for s in matched_scars
        ]
        injection = _append_budgeted_lines(injection, scar_lines, budget_chars)
    assert len(injection) <= budget_chars

    if args.json:
        loaded_info: dict[str, Any] = {
            "pyramid": loaded_pyramid,
            "graveyard": loaded_graveyard,
            "causal_graveyard": loaded_causal,
            "total": len(graph.records),
        }
        payload: dict[str, Any] = {
            "query": query_text,
            "as_of": args.as_of,
            "hops": hops,
            "budget_chars": budget_chars,
            "injection_chars": len(injection),
            "injection": injection,
            "loaded": loaded_info,
            "results": [hit.to_dict() for hit in results],
        }
        if want_guards:
            loaded_info["compiled_guards"] = len(matched_guards)
            payload["compiled_guards"] = matched_guards
        if want_scars:
            payload["scars"] = matched_scars
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if injection:
        print(injection)
    return 0


def register_memory_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_mem = subparsers.add_parser(
        "memory",
        help="Query unified bi-temporal provenance memory via HippoRAG-2 PPR.",
    )
    mem_sub = p_mem.add_subparsers(dest="memory_command", required=True)

    p_query = mem_sub.add_parser(
        "query",
        help="Run bi-temporal Personalized PageRank recall over active edges.",
    )
    p_query.add_argument(
        "query",
        nargs="+",
        help="Query terms or question for multi-hop PPR recall.",
    )
    p_query.add_argument(
        "--as-of",
        dest="as_of",
        default=None,
        help="Point-in-time ISO-8601 UTC timestamp (default: currently active edges).",
    )
    p_query.add_argument(
        "--hops",
        type=int,
        default=2,
        help="Maximum hop depth for PPR recall (default: 2).",
    )
    p_query.add_argument(
        "--budget-chars",
        dest="budget_chars",
        type=int,
        default=DEFAULT_INJECTION_BUDGET_CHARS,
        help=f"Strict character budget for rendered injection (1..{DEFAULT_INJECTION_BUDGET_CHARS}, default: {DEFAULT_INJECTION_BUDGET_CHARS}).",
    )
    p_query.add_argument(
        "--top-k",
        dest="top_k",
        type=int,
        default=10,
        help="Maximum number of ranked records to return (default: 10).",
    )
    p_query.add_argument(
        "--pyramid",
        default=None,
        help=f"Path to bi-temporal pyramid JSONL (default: {DEFAULT_PYRAMID_PATH}).",
    )
    p_query.add_argument(
        "--graveyard",
        default=None,
        help=f"Path to HarvestedScar graveyard JSONL (default: {DEFAULT_GRAVEYARD_JSONL_PATH}).",
    )
    p_query.add_argument(
        "--causal-graveyard",
        dest="causal_graveyard",
        default=None,
        help=f"Path to CausalGraveyard JSON (default: {DEFAULT_CAUSAL_GRAVEYARD_JSON_PATH}).",
    )
    p_query.add_argument(
        "--repo",
        default=None,
        help="Repository root directory for default .ops/ paths.",
    )
    p_query.add_argument(
        "--scars",
        action="store_true",
        help="Include matching graveyard/causal scar records with SHA-384 provenance.",
    )
    p_query.add_argument(
        "--compiled-guards",
        dest="compiled_guards",
        nargs="?",
        const=DEFAULT_COMPILED_SCAR_GUARDS_RELPATH,
        default=None,
        help=(
            f"Include compiled scar guards (default path: {DEFAULT_COMPILED_SCAR_GUARDS_RELPATH}) "
            "with fail-open loading and SHA-384 provenance."
        ),
    )
    p_query.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output including budgeted injection.",
    )
    p_query.set_defaults(func=cmd_memory_query)
    return p_mem


COMMAND_SPEC = CommandSpec(
    name="memory",
    help="Query unified bi-temporal provenance memory via HippoRAG-2 PPR.",
    register_parser=register_memory_parser,
    handler=None,
    group="memory",
)
