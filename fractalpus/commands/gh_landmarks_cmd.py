"""Drop-in CLI command cell: ``fractalpus gh-landmarks``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.landmark_graph import (
    JevBoxGrounding,
    NormalizedBBox,
    VisualLandmarkGraph,
)

DEFAULT_STORE_PATH = ".ops/ghost_hands/landmark_graph.json"


def _parse_float_list(raw: str, *, name: str) -> list[float]:
    parts = [item.strip() for item in raw.split(",") if item.strip()]
    if not parts:
        raise ValueError(f"{name} must contain at least one numeric value.")
    values: list[float] = []
    for item in parts:
        try:
            val = float(item)
        except ValueError as exc:
            raise ValueError(f"Invalid float {item!r} in {name}.") from exc
        if not math.isfinite(val):
            raise ValueError(f"Non-finite float {item!r} in {name}.")
        values.append(val)
    return values


def _parse_bbox(raw: str) -> NormalizedBBox:
    vals = _parse_float_list(raw, name="--bbox")
    if len(vals) != 4:
        raise ValueError("--bbox must have exactly 4 comma-separated floats: x,y,w,h.")
    return NormalizedBBox(x=vals[0], y=vals[1], w=vals[2], h=vals[3])


def _parse_id_list(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    ids = [item.strip() for item in raw.split(",") if item.strip()]
    return ids or None


def _emit(payload: dict[str, Any], *, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(summary)


def _emit_error(message: str, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": message}, indent=2))
    else:
        print(f"error: {message}", file=sys.stderr)
    return 1


def _add_shared_options(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    store_default: Any = argparse.SUPPRESS if suppress_defaults else DEFAULT_STORE_PATH
    json_default: Any = argparse.SUPPRESS if suppress_defaults else False
    parser.add_argument(
        "--store",
        default=store_default,
        help=f"Optional JSON store path (default: {DEFAULT_STORE_PATH}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=json_default,
        help="Emit machine-readable JSON output.",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-landmarks",
        help="Manage the cross-seat visual landmark graph and UI topology cache.",
    )
    _add_shared_options(parser, suppress_defaults=False)

    actions = parser.add_subparsers(dest="landmarks_action", required=True)

    # record
    p_record = actions.add_parser("record", help="Record a visual landmark node.")
    _add_shared_options(p_record, suppress_defaults=True)
    p_record.add_argument("--role", required=True, help="App-agnostic semantic role.")
    p_record.add_argument(
        "--bbox",
        required=True,
        help="Comma-separated normalized bbox x,y,w,h in [0,1].",
    )
    p_record.add_argument(
        "--embedding",
        required=True,
        help="Comma-separated embedding vector floats.",
    )
    p_record.add_argument("--frame-hash", required=True, help="Visual frame hash.")
    p_record.add_argument("--seat-id", required=True, help="Recording seat identifier.")
    p_record.add_argument("--landmark-id", default=None, help="Optional explicit landmark ID.")
    p_record.add_argument("--label", default=None, help="Optional JevBoxGrounding label.")
    p_record.add_argument(
        "--confidence",
        type=float,
        default=1.0,
        help="Grounding confidence in [0,1] (default: 1.0).",
    )

    # lookup
    p_lookup = actions.add_parser("lookup", help="Look up matching landmarks across seats.")
    _add_shared_options(p_lookup, suppress_defaults=True)
    p_lookup.add_argument(
        "--embedding",
        required=True,
        help="Comma-separated query embedding vector floats.",
    )
    p_lookup.add_argument("--seat-id", required=True, help="Requesting seat identifier.")
    p_lookup.add_argument("--role", default=None, help="Optional semantic role filter.")
    p_lookup.add_argument(
        "--frame-hash",
        default=None,
        help="Optional expected frame hash filter.",
    )
    p_lookup.add_argument(
        "--metric",
        choices=("cosine", "l2"),
        default="cosine",
        help="Distance/similarity metric (default: cosine).",
    )
    p_lookup.add_argument(
        "--min-similarity",
        type=float,
        default=0.80,
        help="Minimum cosine similarity threshold (default: 0.80).",
    )
    p_lookup.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="Maximum number of hits to return (default: 5).",
    )

    # invalidate
    p_inv = actions.add_parser(
        "invalidate",
        help="Invalidate landmarks on visual delta or frame hash change.",
    )
    _add_shared_options(p_inv, suppress_defaults=True)
    p_inv.add_argument("--old-frame-hash", default=None, help="Previous frame hash.")
    p_inv.add_argument("--new-frame-hash", default=None, help="New frame hash.")
    p_inv.add_argument(
        "--landmark-ids",
        default=None,
        help="Optional comma-separated landmark IDs to invalidate.",
    )
    p_inv.add_argument(
        "--purge",
        action="store_true",
        help="Delete matching landmarks instead of marking them stale.",
    )

    # stats
    p_stats = actions.add_parser("stats", help="Display landmark graph statistics.")
    _add_shared_options(p_stats, suppress_defaults=True)

    # bench
    p_bench = actions.add_parser(
        "bench",
        help="Benchmark cross-seat landmark recording and lookup latency.",
    )
    _add_shared_options(p_bench, suppress_defaults=True)
    p_bench.add_argument(
        "--seats",
        type=int,
        default=50,
        help="Total seats for benchmark (N-1 writers, 1 reader; default: 50).",
    )
    p_bench.add_argument(
        "--dims",
        type=int,
        default=16,
        help="Embedding vector dimensionality (default: 16).",
    )

    parser.set_defaults(func=cmd_gh_landmarks)
    return parser


def _handle_record(args: argparse.Namespace, graph: VisualLandmarkGraph, as_json: bool) -> int:
    bbox = _parse_bbox(args.bbox)
    embedding = _parse_float_list(args.embedding, name="--embedding")
    confidence = float(args.confidence)
    if not math.isfinite(confidence) or not (0.0 <= confidence <= 1.0):
        raise ValueError("--confidence must be a finite float in [0.0, 1.0].")

    grounding: JevBoxGrounding | None = None
    if args.label is not None or confidence != 1.0:
        grounding = JevBoxGrounding(
            label=args.label or "",
            confidence=confidence,
            box=bbox,
        )

    node = graph.record_landmark(
        landmark_id=args.landmark_id,
        role=args.role,
        bbox=bbox,
        embedding=embedding,
        frame_hash=args.frame_hash,
        seat_id=args.seat_id,
        grounding=grounding,
    )
    saved_path = graph.save()
    payload = {
        "ok": True,
        "store": str(saved_path),
        "landmark": node.to_dict(),
    }
    summary = (
        f"recorded landmark {node.landmark_id} "
        f"(role={node.role}, seat={node.seat_id}, frame={node.frame_hash}) -> {saved_path}"
    )
    _emit(payload, as_json=as_json, summary=summary)
    return 0


def _handle_lookup(args: argparse.Namespace, graph: VisualLandmarkGraph, as_json: bool) -> int:
    embedding = _parse_float_list(args.embedding, name="--embedding")
    top_k = int(args.top_k)
    if top_k < 1:
        raise ValueError("--top-k must be >= 1.")

    t0 = time.perf_counter()
    hits = graph.lookup(
        embedding=embedding,
        seat_id=args.seat_id,
        role=args.role,
        expected_frame_hash=args.frame_hash,
        metric=args.metric,
        min_similarity=float(args.min_similarity),
        top_k=top_k,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    lookup_latency_ms = hits[0].lookup_latency_ms if hits else elapsed_ms
    cross_seat_hits = sum(1 for h in hits if h.inherited_from_seat != args.seat_id)

    payload = {
        "ok": True,
        "seat_id": args.seat_id,
        "metric": args.metric,
        "hits": [h.to_dict() for h in hits],
        "hit_count": len(hits),
        "cross_seat_hits": cross_seat_hits,
        "lookup_latency_ms": round(lookup_latency_ms, 4),
        "cost_usd": 0.0,
    }
    summary = (
        f"lookup seat={args.seat_id}: {len(hits)} hit(s) "
        f"(cross_seat={cross_seat_hits}, latency={lookup_latency_ms:.3f}ms, cost_usd=0.0)"
    )
    _emit(payload, as_json=as_json, summary=summary)
    return 0


def _handle_invalidate(args: argparse.Namespace, graph: VisualLandmarkGraph, as_json: bool) -> int:
    landmark_ids = _parse_id_list(args.landmark_ids)
    invalidated = graph.invalidate_on_visual_delta(
        old_frame_hash=args.old_frame_hash,
        new_frame_hash=args.new_frame_hash,
        landmark_ids=landmark_ids,
        purge=bool(args.purge),
    )
    saved_path = graph.save()
    payload = {
        "ok": True,
        "invalidated": invalidated,
        "purge": bool(args.purge),
        "store": str(saved_path),
    }
    summary = (
        f"invalidated {invalidated} landmark(s) "
        f"(purge={bool(args.purge)}) -> {saved_path}"
    )
    _emit(payload, as_json=as_json, summary=summary)
    return 0


def _handle_stats(graph: VisualLandmarkGraph, as_json: bool) -> int:
    stats = graph.stats().to_dict()
    summary = (
        f"landmarks={stats['total_landmarks']} (active={stats['active_landmarks']}, "
        f"stale={stats['stale_landmarks']}), edges={stats['total_edges']}, "
        f"seats={stats['distinct_seats']}, hit_rate={stats['hit_rate']:.2%}, "
        f"avg_lookup_ms={stats['avg_lookup_ms']:.3f}ms"
    )
    _emit(stats, as_json=as_json, summary=summary)
    return 0


def _handle_bench(args: argparse.Namespace, as_json: bool) -> int:
    seats = int(args.seats)
    dims = int(args.dims)
    if seats < 2:
        raise ValueError("--seats must be >= 2.")
    if dims < 1:
        raise ValueError("--dims must be >= 1.")

    bench_graph = VisualLandmarkGraph()
    target_vec = [1.0 if i == 0 else 0.0 for i in range(dims)]
    frame_hash = "bench-frame-v1"

    for seat_idx in range(1, seats):
        vec = [
            1.0 if i == (seat_idx % dims) else 0.0
            for i in range(dims)
        ]
        # Seat 1 records the exact target vector so Seat #N always gets a cross-seat hit.
        if seat_idx == 1:
            vec = target_vec
        bench_graph.record_landmark(
            landmark_id=f"bench-lm-{seat_idx}",
            role="button",
            bbox=NormalizedBBox(x=0.1, y=0.1, w=0.2, h=0.1),
            embedding=vec,
            frame_hash=frame_hash,
            seat_id=f"seat-{seat_idx}",
        )

    reader_seat = f"seat-{seats}"
    t0 = time.perf_counter()
    hits = bench_graph.lookup(
        embedding=target_vec,
        seat_id=reader_seat,
        expected_frame_hash=frame_hash,
        metric="cosine",
        min_similarity=0.80,
        top_k=5,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    lookup_latency_ms = hits[0].lookup_latency_ms if hits else elapsed_ms
    cross_seat_hits = sum(1 for h in hits if h.inherited_from_seat != reader_seat)
    sub_ms = lookup_latency_ms < 1.0

    payload = {
        "ok": True,
        "seats": seats,
        "dims": dims,
        "hits": len(hits),
        "cross_seat_hits": cross_seat_hits,
        "lookup_latency_ms": round(lookup_latency_ms, 4),
        "cost_usd": 0.0,
        "sub_ms": sub_ms,
    }
    summary = (
        f"bench seats={seats} dims={dims}: hits={len(hits)}, "
        f"cross_seat_hits={cross_seat_hits}, lookup_latency_ms={lookup_latency_ms:.3f}ms, "
        f"sub_ms={sub_ms}, cost_usd=0.0"
    )
    _emit(payload, as_json=as_json, summary=summary)
    return 0


def cmd_gh_landmarks(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    store_path = getattr(args, "store", DEFAULT_STORE_PATH)
    action = getattr(args, "landmarks_action", None)

    try:
        if action == "bench":
            return _handle_bench(args, as_json=as_json)

        graph = VisualLandmarkGraph(store_path=store_path)

        if action == "record":
            return _handle_record(args, graph, as_json=as_json)
        if action == "lookup":
            return _handle_lookup(args, graph, as_json=as_json)
        if action == "invalidate":
            return _handle_invalidate(args, graph, as_json=as_json)
        if action == "stats":
            return _handle_stats(graph, as_json=as_json)

        return _emit_error(f"Unknown gh-landmarks subcommand: {action!r}", as_json=as_json)
    except ValueError as exc:
        return _emit_error(str(exc), as_json=as_json)


COMMAND_SPEC = CommandSpec(
    name="gh-landmarks",
    help="Manage the cross-seat visual landmark graph and UI topology cache.",
    register_parser=register_parser,
    handler=cmd_gh_landmarks,
    group="ghost-hands",
)
