"""Cellular CLI command: ``fractalpus frontier-bitemporal``.

Provides lazy-loaded CLI access to the Wave-4B #7 (#4070) organs:
- ``fractalpus.belief_dag.bitemporal_ppr``
- ``fractalpus.frontier.joint_sufficiency_aggregator``
- ``fractalpus.frontier.local_private_seats``

CRITICAL: All three organ modules are imported lazily inside handlers so CLI
startup stays fast.
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_bitemporal_cmd"


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _load_json_arg(raw: str | None) -> Any:
    """Cross-OS safe JSON loader for inline JSON or file path.

    Checks ``raw.lstrip().startswith(("{", "["))`` FIRST before touching the
    filesystem, and wraps ``Path(raw).is_file()`` in ``try/except OSError`` so
    long (>300-char) inline JSON payloads never trigger Linux ``ENAMETOOLONG``.
    """
    if raw is None:
        return None
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        return json.loads(raw)
    path = Path(raw)
    try:
        is_file = path.is_file()
    except OSError:
        is_file = False
    if is_file:
        return json.loads(path.read_text(encoding="utf-8"))
    return json.loads(raw)


def _handle_query_as_of(args: argparse.Namespace) -> int:
    from fractalpus.belief_dag.bitemporal_ppr import (
        DEFAULT_PACKET_CHAR_BUDGET,
        BiTemporalCausalMemory,
    )

    payload = _load_json_arg(args.input_json)
    if not isinstance(payload, dict):
        _emit({"ok": False, "error": "input-json must be a JSON object"}, as_json=args.json)
        return 1

    memory = BiTemporalCausalMemory.from_dict(payload)
    event_time = args.event_time or payload.get("event_time")
    tx_time = args.tx_time or payload.get("tx_time")
    if not event_time or not tx_time:
        _emit({"ok": False, "error": "Both --event-time and --tx-time are required"}, as_json=args.json)
        return 1

    char_budget = int(args.char_budget if args.char_budget is not None else DEFAULT_PACKET_CHAR_BUDGET)
    seed_ids = payload.get("seed_ids")
    packet = memory.render_context_packet(
        event_time=event_time,
        tx_time=tx_time,
        seed_ids=seed_ids,
        char_budget=char_budget,
    )
    _emit({"ok": True, "packet": packet.to_dict()}, as_json=args.json)
    return 0


def _handle_pack_evidence(args: argparse.Namespace) -> int:
    from fractalpus.frontier.joint_sufficiency_aggregator import (
        JointSufficiencyAggregator,
    )

    payload = _load_json_arg(args.input_json)
    if not isinstance(payload, dict):
        _emit({"ok": False, "error": "input-json must be a JSON object"}, as_json=args.json)
        return 1

    bundle = JointSufficiencyAggregator.pack_from_dict(
        payload,
        token_budget=args.token_budget,
    )
    _emit({"ok": True, "bundle": bundle.to_dict()}, as_json=args.json)
    return 0


def _handle_audit_seats(args: argparse.Namespace) -> int:
    from fractalpus.frontier.local_private_seats import LocalPrivateSeatAirlock

    raw_payload = args.payload_json or args.input_json
    parsed_payload = _load_json_arg(raw_payload) if raw_payload else None
    outbound_text = ""
    outbound_dict: dict[str, Any] | None = None
    if isinstance(parsed_payload, dict):
        outbound_dict = parsed_payload
        outbound_text = str(parsed_payload.get("outbound_text", ""))
    elif parsed_payload is not None:
        outbound_text = json.dumps(parsed_payload, sort_keys=True)

    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    seats_dir = Path(args.seats_dir) if args.seats_dir else None

    airlock = LocalPrivateSeatAirlock()
    receipt = airlock.audit_outbound(
        repo_root=repo_root,
        seats_dir=seats_dir,
        target_path=args.target_path,
        outbound_text=outbound_text,
        outbound_payload=outbound_dict,
    )
    _emit(receipt.to_dict(), as_json=args.json)
    if args.fail_on_violation and not receipt.ok:
        return 1
    return 0


def _handle_verify(args: argparse.Namespace) -> int:
    from fractalpus.belief_dag.bitemporal_ppr import (
        DEFAULT_PACKET_CHAR_BUDGET,
        BiTemporalCausalMemory,
        BiTemporalClaim,
        BiTemporalEdge,
        ScarTrust,
        VerificationProvenance,
        parse_utc_timestamp,
    )
    from fractalpus.frontier.joint_sufficiency_aggregator import (
        PARTIAL_EVIDENCE_WARNING,
        ContradictionEdge,
        EvidenceItem,
        JointSufficiencyAggregator,
        JointSufficiencyChain,
    )
    from fractalpus.frontier.local_private_seats import (
        DEFAULT_SEATS_REL_DIR,
        LocalPrivateSeatAirlock,
    )

    checks: dict[str, bool] = {}

    # 1. Bi-temporal as_of + 8192-char PPR verification
    mem = BiTemporalCausalMemory()
    mem.add_claim(
        BiTemporalClaim(
            claim_id="c_hist",
            subject="deploy",
            content="Initial rollout belief before retroactive audit.",
            valid_from=parse_utc_timestamp("2026-01-01T00:00:00Z"),
            recorded_at=parse_utc_timestamp("2026-01-02T00:00:00Z"),
            scar_trust=ScarTrust(
                provenance=VerificationProvenance.OBSERVED,
                scar_weight=0.6,
                recency_decay=0.9,
            ),
        )
    )
    mem.supersede_claim(
        "c_hist",
        new_claim_id="c_retro",
        content="Retroactive correction: rollout had a silent retry bug.",
        tx_time="2026-01-10T00:00:00Z",
        scar_trust=ScarTrust(
            provenance=VerificationProvenance.LIVE_VERIFIED,
            scar_weight=1.0,
            recency_decay=1.0,
            evidence_count=3,
        ),
    )
    mem.add_claim(
        BiTemporalClaim(
            claim_id="c_cause",
            subject="retry",
            content="Retry storm caused downstream saturation.",
            valid_from=parse_utc_timestamp("2026-01-01T00:00:00Z"),
            recorded_at=parse_utc_timestamp("2026-01-10T00:00:00Z"),
            scar_trust=ScarTrust(
                provenance=VerificationProvenance.LIVE_VERIFIED,
                scar_weight=0.95,
                recency_decay=1.0,
            ),
        )
    )
    mem.add_edge(
        BiTemporalEdge(
            edge_id="e1",
            source_id="c_retro",
            target_id="c_cause",
            relation="causes",
            weight=1.0,
            valid_from=parse_utc_timestamp("2026-01-01T00:00:00Z"),
            recorded_at=parse_utc_timestamp("2026-01-10T00:00:00Z"),
        )
    )
    snap_early = mem.as_of("2026-01-05T00:00:00Z", "2026-01-05T00:00:00Z")
    snap_late = mem.as_of("2026-01-05T00:00:00Z", "2026-01-15T00:00:00Z")
    packet = mem.render_context_packet(
        event_time="2026-01-05T00:00:00Z",
        tx_time="2026-01-15T00:00:00Z",
        seed_ids=["c_retro"],
        char_budget=DEFAULT_PACKET_CHAR_BUDGET,
    )
    checks["bitemporal_no_future_leak"] = (
        "c_hist" in snap_early.claims
        and "c_retro" not in snap_early.claims
        and "c_retro" in snap_late.claims
        and "c_hist" not in snap_late.claims
    )
    checks["ppr_budget_respected"] = (
        packet.char_count <= DEFAULT_PACKET_CHAR_BUDGET
        and "c_retro" in packet.included_claim_ids
        and "c_cause" in packet.included_claim_ids
    )

    # 2. Multi-hop joint-sufficiency & contradiction preservation verification
    agg = JointSufficiencyAggregator()
    bundle = agg.pack(
        items=[
            EvidenceItem(item_id="e_left", content="Cache hit rate rose 20%", relevance=0.9, tokens=10),
            EvidenceItem(item_id="e_right", content="Cache hit rate fell 15%", relevance=0.85, tokens=10),
            EvidenceItem(item_id="h1", content="Hop 1 schema migration", relevance=0.8, tokens=15),
            EvidenceItem(item_id="h2", content="Hop 2 lock contention", relevance=0.8, tokens=15),
        ],
        chains=[
            JointSufficiencyChain(
                chain_id="chain_mig",
                claim="Migration caused lock contention",
                required_item_ids=("h1", "h2"),
                priority=0.9,
            )
        ],
        contradictions=[
            ContradictionEdge(
                edge_id="contra_cache",
                left_item_id="e_left",
                right_item_id="e_right",
                reason="Conflicting telemetry windows",
            )
        ],
        token_budget=25,
    )
    checks["contradiction_preserved"] = any(
        c.edge_id == "contra_cache" for c in bundle.preserved_contradictions
    )
    checks["incomplete_chain_warned"] = any(
        w.code == PARTIAL_EVIDENCE_WARNING and w.entity_id == "chain_mig"
        for w in bundle.warnings
    )

    # 3. Airgapped local private council seat verification
    airlock = LocalPrivateSeatAirlock()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        seats_dir = tmp_root / DEFAULT_SEATS_REL_DIR
        seats_dir.mkdir(parents=True, exist_ok=True)
        (seats_dir / "skeptic.json").write_text(
            json.dumps(
                {
                    "seat_id": "private_skeptic",
                    "display_name": "Private Skeptic",
                    "system_prompt": "Private internal verification rubric for local council only.",
                }
            ),
            encoding="utf-8",
        )
        ok_receipt = airlock.audit_outbound(
            repo_root=tmp_root,
            target_path=tmp_root / ".ops" / "scratch" / "report.json",
            outbound_text="Clean public-safe summary.",
            tracked_paths=set(),
        )
        blocked_receipt = airlock.audit_outbound(
            repo_root=tmp_root,
            target_path=tmp_root / "docs" / "leaked.md",
            outbound_text="Private internal verification rubric for local council only.",
            tracked_paths={"docs/leaked.md"},
        )
        checks["local_seats_valid_pass"] = ok_receipt.ok and ok_receipt.seats_loaded == 1
        checks["local_seats_fail_closed"] = (not blocked_receipt.ok) and len(blocked_receipt.violations) >= 2

    all_ok = all(checks.values())
    _emit(
        {
            "schema_version": "FrontierBitemporalVerifyV1",
            "ok": all_ok,
            "checks": checks,
        },
        as_json=args.json,
    )
    if args.fail_on_violation and not all_ok:
        return 1
    return 0


def cmd_frontier_bitemporal(args: argparse.Namespace) -> int:
    sub = getattr(args, "fb_cmd", None)
    if sub == "query-as-of":
        return _handle_query_as_of(args)
    if sub == "pack-evidence":
        return _handle_pack_evidence(args)
    if sub == "audit-seats":
        return _handle_audit_seats(args)
    if sub == "verify":
        return _handle_verify(args)
    _emit({"ok": False, "error": f"Unknown subcommand: {sub}"}, as_json=getattr(args, "json", True))
    return 1


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Emit formatted JSON output.")


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-bitemporal",
        help="Bi-Temporal Causal Memory (8192-char PPR), Multi-Hop Joint-Sufficiency & Private Council Airlock",
    )
    sub = p_root.add_subparsers(dest="fb_cmd", required=True)

    p_query = sub.add_parser(
        "query-as-of",
        help="Run a bi-temporal as_of(event_time, tx_time) PPR context packet query.",
    )
    p_query.add_argument("--input-json", required=True, help="Inline JSON payload or path to JSON file.")
    p_query.add_argument("--event-time", default=None, help="ISO-8601 UTC event_time.")
    p_query.add_argument("--tx-time", default=None, help="ISO-8601 UTC transaction time.")
    p_query.add_argument("--char-budget", type=int, default=None, help="Character budget (default 8192).")
    _add_json_flag(p_query)
    p_query.set_defaults(func=cmd_frontier_bitemporal, fb_cmd="query-as-of")

    p_pack = sub.add_parser(
        "pack-evidence",
        help="Pack multi-hop joint-sufficiency evidence while preserving contradictions.",
    )
    p_pack.add_argument("--input-json", required=True, help="Inline JSON payload or path to JSON file.")
    p_pack.add_argument("--token-budget", type=int, default=None, help="Token budget for evidence bundle.")
    _add_json_flag(p_pack)
    p_pack.set_defaults(func=cmd_frontier_bitemporal, fb_cmd="pack-evidence")

    p_audit = sub.add_parser(
        "audit-seats",
        help="Audit repo-local private council seats and outbound targets against the S0 airlock.",
    )
    p_audit.add_argument("--repo-root", default=None, help="Repository root (defaults to cwd).")
    p_audit.add_argument("--seats-dir", default=None, help="Override seats directory (must be inside .ops/local_council_seats).")
    p_audit.add_argument("--target-path", default=None, help="Target output path to audit.")
    p_audit.add_argument("--payload-json", default=None, help="Inline JSON or file path of outbound payload.")
    p_audit.add_argument("--input-json", default=None, help="Alias for --payload-json.")
    p_audit.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any airlock violation is detected.",
    )
    _add_json_flag(p_audit)
    p_audit.set_defaults(func=cmd_frontier_bitemporal, fb_cmd="audit-seats")

    p_verify = sub.add_parser(
        "verify",
        help="Run end-to-end self-verification across all three Wave-4B #7 organs.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if self-verification reports a violation.",
    )
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_bitemporal, fb_cmd="verify")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-bitemporal",
    help="Bi-Temporal Causal Memory (8192-char PPR), Multi-Hop Joint-Sufficiency & Private Council Airlock",
    register_parser=register_parser,
    handler=cmd_frontier_bitemporal,
    group="frontier",
)
