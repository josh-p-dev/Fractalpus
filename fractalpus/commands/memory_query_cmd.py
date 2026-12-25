"""Cellular CLI command: ``fractalpus memory query`` (bi-temporal PPR recall).

Drop-in CLI cell registered via :class:`fractalpus.commands.CommandSpec` with
zero edits to ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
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

    injection = render_budgeted_injection(results, budget_chars=budget_chars)
    assert len(injection) <= budget_chars

    if args.json:
        payload: dict[str, Any] = {
            "query": query_text,
            "as_of": args.as_of,
            "hops": hops,
            "budget_chars": budget_chars,
            "injection_chars": len(injection),
            "injection": injection,
            "loaded": {
                "pyramid": loaded_pyramid,
                "graveyard": loaded_graveyard,
                "causal_graveyard": loaded_causal,
                "total": len(graph.records),
            },
            "results": [hit.to_dict() for hit in results],
        }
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
