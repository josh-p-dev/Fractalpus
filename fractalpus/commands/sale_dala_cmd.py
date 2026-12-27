"""Cellular CLI command: ``fractalpus sale-dala`` (SALE strategy-bid & DALA silence)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.comms.sale_dala_auction import (
    DEFAULT_MAX_BID_TOKENS,
    SaleAuctionConfig,
    StrategyBid,
    filter_board_messages,
    run_sale_auction,
    simulate_swarm_session,
)

ORGAN_ID = "fractalpus.commands.sale_dala_cmd"
CONSUMER_ID = "fractalpus.cli"


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = True,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    detail: dict[str, Any] | None = None,
) -> None:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus sale-dala {phase}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=changed,
            tokens_saved_est=tokens_saved_est,
            cost_usd_saved=cost_usd_saved,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        return None


def _load_json_payload(path_arg: str | None, inline_arg: str | None) -> Any:
    if inline_arg:
        return json.loads(inline_arg)
    if path_arg:
        return json.loads(Path(path_arg).read_text(encoding="utf-8"))
    return []


def _load_list_payload(
    path_arg: str | None,
    inline_arg: str | None,
    key: str,
) -> list[dict[str, Any]]:
    raw = _load_json_payload(path_arg, inline_arg)
    if isinstance(raw, dict) and key in raw:
        raw = raw[key]
    if not isinstance(raw, list):
        raise ValueError(f"{key.capitalize()} payload must be a JSON list or an object with a {key!r} list")
    return raw


def _load_prior_claims(raw: str | None) -> list[str]:
    if not raw:
        return []
    text = raw.strip()
    if not text:
        return []
    if text.startswith("["):
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError("--prior-claims JSON must be a list of strings")
        return [str(item).strip() for item in parsed if str(item).strip()]

    try:
        candidate_path = Path(text)
        if candidate_path.is_file():
            content = candidate_path.read_text(encoding="utf-8").strip()
            if not content:
                return []
            if content.startswith("["):
                parsed = json.loads(content)
                if not isinstance(parsed, list):
                    raise ValueError("--prior-claims file JSON must be a list of strings")
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [line.strip() for line in content.splitlines() if line.strip()]
    except OSError:
        pass

    return [part.strip() for part in text.split(",") if part.strip()]


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _handle_auction(args: argparse.Namespace) -> dict[str, Any]:
    raw_bids = _load_list_payload(
        getattr(args, "bids", None),
        getattr(args, "bids_json", None),
        "bids",
    )
    bids = [StrategyBid.from_dict(item) for item in raw_bids]
    config = SaleAuctionConfig(
        max_bid_tokens=int(getattr(args, "max_bid_tokens", DEFAULT_MAX_BID_TOKENS)),
        task_value_usd=float(getattr(args, "task_value_usd", 1.0)),
        sniper_bypass=bool(getattr(args, "sniper_bypass", False)),
        use_jev=bool(getattr(args, "use_jev", False)),
    )
    result = run_sale_auction(bids, config, consumer_id=ORGAN_ID)
    payload = result.to_dict()
    payload["command"] = "auction"

    winner_id = result.winner.bidder_id if result.winner is not None else "none"
    _emit_cli_activation(
        phase="auction",
        before=f"bids={len(bids)}",
        after=f"winner={winner_id}",
        receipt_id=f"sale-auction:{len(bids)}:{winner_id}",
        changed=result.winner is not None,
        cost_usd_saved=float(result.estimated_savings_usd),
        detail={
            "sniper_bypassed": bool(result.sniper_bypassed),
            "flagship_avoided": bool(result.flagship_avoided),
            "provenance": result.provenance,
        },
    )
    return payload


def _handle_filter_board(args: argparse.Namespace) -> dict[str, Any]:
    raw_messages = _load_list_payload(
        getattr(args, "messages", None),
        getattr(args, "messages_json", None),
        "messages",
    )
    awake_readers = int(getattr(args, "awake_readers", 4))
    reader_token_price = float(getattr(args, "reader_token_price", 0.0005))
    prior_claims = _load_prior_claims(getattr(args, "prior_claims", None))

    filtered = filter_board_messages(
        raw_messages,
        awake_readers=awake_readers,
        reader_context_token_price=reader_token_price,
        prior_claims=prior_claims,
        consumer_id=ORGAN_ID,
    )
    payload = dict(filtered)
    if "results" in payload and isinstance(payload["results"], (list, tuple)):
        payload["results"] = [
            item.to_dict() if hasattr(item, "to_dict") else item
            for item in payload["results"]
        ]
    payload["command"] = "filter-board"

    tokens_saved = max(
        0,
        int(filtered.get("tokens_baseline", 0)) - int(filtered.get("tokens_allowed", 0)),
    )
    tokens_saved_weighted = tokens_saved * max(0, awake_readers)
    _emit_cli_activation(
        phase="filter-board",
        before=f"messages={len(raw_messages)}",
        after=f"allowed={filtered.get('allowed_count', 0)},suppressed={filtered.get('suppressed_count', 0)}",
        receipt_id=f"dala-filter:{len(raw_messages)}:{tokens_saved_weighted}",
        changed=bool(filtered.get("suppressed_count", 0)) or bool(filtered.get("allowed_count", 0)),
        tokens_saved_est=tokens_saved_weighted,
        cost_usd_saved=float(tokens_saved_weighted) * float(reader_token_price),
        detail={
            "awake_readers": awake_readers,
            "exempt_count": int(filtered.get("exempt_count", 0)),
        },
    )
    return payload


def _handle_simulate(args: argparse.Namespace) -> dict[str, Any]:
    workers = int(getattr(args, "workers", 6))
    tasks = int(getattr(args, "tasks", 10))
    seed = int(getattr(args, "seed", 42))

    sim = simulate_swarm_session(
        workers=workers,
        tasks=tasks,
        seed=seed,
        consumer_id=ORGAN_ID,
    )
    payload = dict(sim)
    payload["command"] = "simulate"

    tokens_saved = max(
        0,
        int(sim.get("board_tokens_baseline", 0)) - int(sim.get("board_tokens_filtered", 0)),
    )
    _emit_cli_activation(
        phase="simulate",
        before=f"workers={workers},tasks={tasks},seed={seed}",
        after=f"net_savings_usd={sim.get('net_savings_usd', 0.0)}",
        receipt_id=f"sale-dala-sim:{workers}:{tasks}:{seed}",
        changed=float(sim.get("net_savings_usd", 0.0)) > 0.0,
        tokens_saved_est=tokens_saved,
        cost_usd_saved=max(0.0, float(sim.get("net_savings_usd", 0.0))),
        detail={
            "workers": workers,
            "tasks": tasks,
            "seed": seed,
            "safety_envelopes_dropped": int(sim.get("safety_envelopes_dropped", 0)),
        },
    )
    return payload


def cmd_sale_dala(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "sale_dala_cmd", None) or "simulate"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "auction":
        _emit(_handle_auction(args), as_json=as_json)
        return 0
    if subcmd == "filter-board":
        _emit(_handle_filter_board(args), as_json=as_json)
        return 0
    if subcmd == "simulate":
        _emit(_handle_simulate(args), as_json=as_json)
        return 0

    raise ValueError(f"Unknown sale-dala subcommand: {subcmd!r}")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "sale-dala",
        help="SALE <=150-token strategy-bid pre-dispatch and DALA VCG strategic silence.",
    )
    p_root.set_defaults(func=cmd_sale_dala, sale_dala_cmd="simulate")
    sub = p_root.add_subparsers(dest="sale_dala_cmd")

    p_auction = sub.add_parser(
        "auction",
        help="Run a SALE strategy-bid pre-dispatch auction.",
    )
    p_auction.add_argument("--bids", help="Path to JSON file containing a list or {'bids': [...]}.")
    p_auction.add_argument("--bids-json", help="Inline JSON string containing candidate bids.")
    p_auction.add_argument(
        "--max-bid-tokens",
        type=int,
        default=DEFAULT_MAX_BID_TOKENS,
        help=f"Maximum structured bid token budget (default: {DEFAULT_MAX_BID_TOKENS}).",
    )
    p_auction.add_argument(
        "--task-value-usd",
        type=float,
        default=1.0,
        help="Default task value in USD when bids omit task_value_usd (default: 1.0).",
    )
    p_auction.add_argument(
        "--sniper-bypass",
        action="store_true",
        help="Bypass auction token overhead for 1-hop sniper fast-path dispatch.",
    )
    p_auction.add_argument(
        "--use-jev",
        action="store_true",
        help="Activate hosted jev-1.16.0 scoring if configured; otherwise deterministic_local.",
    )
    p_auction.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_auction.set_defaults(func=cmd_sale_dala, sale_dala_cmd="auction")

    p_filter = sub.add_parser(
        "filter-board",
        help="Apply DALA VCG strategic silence filtering to swarm board messages.",
    )
    p_filter.add_argument(
        "--messages",
        help="Path to JSON file containing a list or {'messages': [...]}.",
    )
    p_filter.add_argument(
        "--messages-json",
        help="Inline JSON string containing board messages.",
    )
    p_filter.add_argument(
        "--awake-readers",
        type=int,
        default=4,
        help="Number of awake board readers incurring context externality (default: 4).",
    )
    p_filter.add_argument(
        "--reader-token-price",
        type=float,
        default=0.0005,
        help="Per-reader per-token context cost in USD (default: 0.0005).",
    )
    p_filter.add_argument(
        "--prior-claims",
        default="",
        help="JSON list, file path (JSON list or lines), or comma-separated prior claims.",
    )
    p_filter.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_filter.set_defaults(func=cmd_sale_dala, sale_dala_cmd="filter-board")

    p_sim = sub.add_parser(
        "simulate",
        help="Run a deterministic multi-worker SALE + DALA swarm simulation.",
    )
    p_sim.add_argument("--workers", type=int, default=6, help="Number of swarm workers (default: 6).")
    p_sim.add_argument("--tasks", type=int, default=10, help="Number of simulated tasks (default: 10).")
    p_sim.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    p_sim.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_sim.set_defaults(func=cmd_sale_dala, sale_dala_cmd="simulate")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="sale-dala",
    help="SALE <=150-token strategy-bid pre-dispatch and DALA VCG strategic silence.",
    register_parser=register_parser,
    handler=cmd_sale_dala,
    group="comms",
)
