"""Self-registering cellular CLI command: ``fractalpus stigmergic-board``."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.stigmergic_board import (
    DEFAULT_TTL_SECONDS,
    PrivacyViolationError,
    StigmergicBoard,
)


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--board-dir",
        default=None,
        help="Explicit shared stigmergic board directory (auto-resolves git common dir by default).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "stigmergic-board",
        help="Live cross-worktree stigmergic discovery blackboard (post/recall/supersede/sweep).",
    )
    sub = parser.add_subparsers(dest="stigmergy_action", required=True)

    p_post = sub.add_parser("post", help="Deposit a repel, attract, or claim pheromone.")
    p_post.add_argument("--kind", required=True, choices=["repel", "attract", "claim"])
    p_post.add_argument("--scope", required=True, help="Hierarchical slash-delimited scope key.")
    p_post.add_argument("--summary", required=True, help="Concise discovery summary.")
    p_post.add_argument("--evidence", default=None, help="Optional receipt/commit/test command.")
    p_post.add_argument("--author-cid", default="", help="Author conversation ID.")
    p_post.add_argument("--worktree-id", default="", help="Origin worktree identifier.")
    p_post.add_argument("--ttl", type=float, default=DEFAULT_TTL_SECONDS, help="TTL in seconds.")
    p_post.add_argument("--strength", type=float, default=1.0, help="Initial strength in [0, 1].")
    p_post.add_argument("--tag", action="append", default=[], dest="tags", help="Optional tag.")
    _add_common_flags(p_post)

    p_recall = sub.add_parser("recall", help="Recall active pheromones matching a scope prefix.")
    p_recall.add_argument("--prefix", default="", help="Hierarchical scope prefix to query.")
    p_recall.add_argument("--kind", default=None, choices=["repel", "attract", "claim"])
    p_recall.add_argument("--min-strength", type=float, default=0.05)
    p_recall.add_argument("--reinforce", action="store_true", help="Reinforce recalled hits.")
    p_recall.add_argument("--tag", action="append", default=[], dest="tags", help="Filter by tag.")
    _add_common_flags(p_recall)

    p_sup = sub.add_parser("supersede", help="Mark a pheromone as superseded.")
    p_sup.add_argument("--id", required=True, dest="pheromone_id", help="Pheromone ID to supersede.")
    p_sup.add_argument("--by", default=None, dest="new_id", help="Superseding pheromone ID.")
    _add_common_flags(p_sup)

    p_sweep = sub.add_parser("sweep", help="Prune expired and superseded pheromones.")
    _add_common_flags(p_sweep)

    parser.set_defaults(func=cmd_stigmergy)
    return parser


def cmd_stigmergy(args: argparse.Namespace) -> int:
    board = StigmergicBoard(board_dir=args.board_dir)
    action = args.stigmergy_action
    now = time.time()

    if action == "post":
        try:
            ph = board.post(
                kind=args.kind,
                scope=args.scope,
                summary=args.summary,
                evidence=args.evidence,
                author_cid=args.author_cid,
                worktree_id=args.worktree_id,
                ttl_seconds=args.ttl,
                strength=args.strength,
                tags=args.tags,
            )
        except (PrivacyViolationError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(ph.to_dict(now=now), indent=2))
        else:
            print(f"posted {ph.pheromone_id} [{ph.kind}] {ph.scope}: {ph.summary}")
        return 0

    if action == "recall":
        hits = board.recall(
            prefix=args.prefix,
            kind=args.kind,
            tags=args.tags or None,
            min_strength=args.min_strength,
            now=now,
            reinforce_hits=args.reinforce,
        )
        if args.as_json:
            print(json.dumps([ph.to_dict(now=now) for ph in hits], indent=2))
        else:
            if not hits:
                print("no active pheromones")
            for ph in hits:
                eff = ph.effective_strength(now)
                print(
                    f"{ph.pheromone_id} [{ph.kind}] ({eff:.2f}) {ph.scope} :: {ph.summary}"
                )
        return 0

    if action == "supersede":
        updated = board.supersede(args.pheromone_id, new_id=args.new_id)
        payload = {
            "pheromone_id": args.pheromone_id,
            "superseded": updated,
            "by": args.new_id,
        }
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            status = "superseded" if updated else "not-found-or-already-superseded"
            print(f"{args.pheromone_id}: {status}")
        return 0 if updated else 1

    if action == "sweep":
        removed = board.sweep_expired(now=now)
        payload = {"removed": removed, "board_dir": str(board.board_dir)}
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"swept {removed} expired/superseded pheromones")
        return 0

    print(f"error: unknown stigmergy action {action!r}", file=sys.stderr)
    return 2


COMMAND_SPEC = CommandSpec(
    name="stigmergic-board",
    help="Live cross-worktree stigmergic discovery blackboard.",
    register_parser=register_parser,
    handler=cmd_stigmergy,
    group="coordination",
)
