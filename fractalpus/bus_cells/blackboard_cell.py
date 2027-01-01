"""Blackboard compat wrapper, memory rollups, blind excerpt packets, and CLI subparsers."""

from __future__ import annotations

import os
import time

from ._shared import (
    Any,
    _be_create_blind_excerpt,
    _mr_append_episode,
    _mr_compact_incremental,
    _mr_recall_budgeted,
    get_org_bus,
    graveyard_graph,
    pathlib,
    re,
    threading,
)

# Zero-edit compat mirrors for tests monkeypatching org_bus._BLACKBOARD_* / blackboard_supersede
_BLACKBOARD_LAST_NS = graveyard_graph._BLACKBOARD_LAST_NS
_BLACKBOARD_SEQ = graveyard_graph._BLACKBOARD_SEQ
_BB_COMPAT_LOCK = threading.Lock()


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus_cells.blackboard_cell"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus_cells:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def blackboard_post(*args: Any, **kwargs: Any) -> dict[str, Any]:
    global _BLACKBOARD_LAST_NS, _BLACKBOARD_SEQ
    ob = get_org_bus()
    with _BB_COMPAT_LOCK:
        graveyard_graph._BLACKBOARD_LAST_NS = getattr(ob, "_BLACKBOARD_LAST_NS", _BLACKBOARD_LAST_NS)
        graveyard_graph._BLACKBOARD_SEQ = getattr(ob, "_BLACKBOARD_SEQ", _BLACKBOARD_SEQ)
        orig_sup = graveyard_graph.blackboard_supersede
        cur_sup = getattr(ob, "blackboard_supersede", orig_sup)
        patched = cur_sup is not orig_sup
        if patched:
            graveyard_graph.blackboard_supersede = cur_sup
        try:
            res = graveyard_graph.blackboard_post(*args, **kwargs)
        finally:
            if patched:
                graveyard_graph.blackboard_supersede = orig_sup
            _BLACKBOARD_LAST_NS = graveyard_graph._BLACKBOARD_LAST_NS
            _BLACKBOARD_SEQ = graveyard_graph._BLACKBOARD_SEQ
            if hasattr(ob, "_BLACKBOARD_LAST_NS"):
                ob._BLACKBOARD_LAST_NS = _BLACKBOARD_LAST_NS
            if hasattr(ob, "_BLACKBOARD_SEQ"):
                ob._BLACKBOARD_SEQ = _BLACKBOARD_SEQ
    _emit_cell_decision_effect(
        action="blackboard_post",
        consumer_id="org_bus.blackboard_consumer",
        activation_mechanism="scripts/org_bus.py:blackboard_post",
        before="unposted",
        after="posted",
        receipt_id=str(
            (res if isinstance(res, dict) else {}).get("id")
            or (res if isinstance(res, dict) else {}).get("entry_id")
            or "bb_post"
        ),
        effective=True,
    )
    return res


def _sanitize_rollup_scope_id(scope_id: str) -> str:
    raw = str(scope_id or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._-")
    if not cleaned or cleaned == ".":
        return "shift"
    cleaned = cleaned.replace("..", "_")
    return cleaned or "shift"


def emit_shift_memory_rollup(
    scope_id: str,
    episode: dict[str, Any],
    *,
    base_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append an episode and incrementally compact it into the O(1) memory rollup."""
    ob = get_org_bus()
    append_fn = getattr(ob, "_mr_append_episode", _mr_append_episode)
    compact_fn = getattr(ob, "_mr_compact_incremental", _mr_compact_incremental)
    if append_fn is None or compact_fn is None:
        return {"available": False, "error": "memory_rollup unavailable"}
    try:
        safe_scope = _sanitize_rollup_scope_id(scope_id)
        eff_base = pathlib.Path(base_dir) if (base_dir is not None and str(base_dir).strip()) else (pathlib.Path(".ops") / "memory_rollups")
        append_fn(safe_scope, episode, base_dir=eff_base)
        comp = compact_fn(safe_scope, base_dir=eff_base)
        _emit_cell_decision_effect(
            action="emit_shift_memory_rollup",
            consumer_id="org_bus.shift_memory_consumer",
            activation_mechanism="scripts/org_bus.py:emit_shift_memory_rollup",
            before="raw_episode",
            after=f"compacted:{safe_scope}",
            receipt_id=f"rollup:{safe_scope}:{comp.get('new_records', 0)}",
            effective=True,
            ops_dir=eff_base.parent if eff_base.name == "memory_rollups" else None,
        )
        return {
            "available": True,
            "scope_id": str(comp.get("scope_id", safe_scope)),
            "bytes_read": int(comp.get("bytes_read", 0)),
            "new_records": int(comp.get("new_records", 0)),
            "byte_offset": int(comp.get("byte_offset", 0)),
            "daily_count": int(comp.get("daily_count", 0)),
            "weekly_count": int(comp.get("weekly_count", 0)),
            "rollup_bytes": int(comp.get("rollup_bytes", 0)),
        }
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def _resolve_bitemporal_ops_dir(
    eff_base: pathlib.Path,
    *,
    explicit_base: bool,
) -> pathlib.Path | None:
    """Resolve the `.ops` directory corresponding to `eff_base` without leaking cwd in tests."""
    markers = (
        "causal_memory.jsonl",
        "graveyard.jsonl",
        "causal_graveyard.json",
        "blackboard_g1.json",
    )
    candidates: list[pathlib.Path] = []
    if eff_base.name == "memory_rollups":
        candidates.append(eff_base.parent)
    candidates.append(eff_base)
    if eff_base.parent not in candidates:
        candidates.append(eff_base.parent)
    if not explicit_base:
        default_ops = pathlib.Path(".ops")
        if default_ops not in candidates:
            candidates.append(default_ops)

    for cand in candidates:
        if not cand.is_dir():
            continue
        if any((cand / m).is_file() for m in markers) or (cand / "research" / "prior_art_pyramid.jsonl").is_file():
            return cand
    return None


def _entry_char_len(entry: dict[str, Any]) -> int:
    for key in ("summary", "text", "message", "content"):
        val = entry.get(key)
        if isinstance(val, str) and val:
            return len(val)
    return len(str(entry))


def _recall_hipporag_shift_entries(
    ops_dir: pathlib.Path,
    scope_id: str,
    query: str,
    *,
    limit: int,
    deadline: float,
) -> list[dict[str, Any]]:
    """Recall HippoRAG-2 PPR bi-temporal entries from causal graph, G-1 blackboard, and pyramid."""
    if limit <= 0 or time.monotonic() >= deadline or not ops_dir.is_dir():
        return []
    try:
        from fractalpus.research.bitemporal_pyramid import BiTemporalHypergraph
    except Exception:
        return []

    graph = BiTemporalHypergraph()

    if (
        (ops_dir / "causal_memory.jsonl").is_file() or (ops_dir / "graveyard.jsonl").is_file()
    ) and time.monotonic() < deadline:
        try:
            from fractalpus.rsi.causal_memory import BiTemporalCausalGraph

            cgraph = BiTemporalCausalGraph(ops_dir)
            for node in cgraph.query(
                kinds=("scar", "antibody", "lesson", "cure"),
                include_superseded=False,
                include_expired=False,
            ):
                graph.add_record(
                    {
                        "record_id": node.node_id,
                        "kind": node.kind,
                        "summary": node.claim,
                        "t_valid": node.valid_from_utc,
                        "t_invalid": node.valid_until_utc,
                        "t_tx_ingested": node.recorded_utc,
                        "parent_record_ids": list(node.causal_parent_ids),
                        "tags": list(node.file_scope),
                    }
                )
        except Exception:
            pass

    bb_g1_path = ops_dir / "blackboard_g1.json"
    if bb_g1_path.is_file() and time.monotonic() < deadline:
        try:
            from fractalpus.blackboard_g1 import StigmergicBlackboard

            bb = StigmergicBlackboard.load(bb_g1_path)
            for entry in bb.query_ranked(k=max(limit * 2, 10)):
                graph.add_record(
                    {
                        "record_id": entry.artifact_id,
                        "kind": entry.kind,
                        "summary": entry.summary,
                        "t_valid": entry.created_at,
                        "t_tx_ingested": entry.created_at,
                        "tags": list(entry.scope_tags),
                    }
                )
        except Exception:
            pass

    gy_g1_path = ops_dir / "causal_graveyard.json"
    if gy_g1_path.is_file() and time.monotonic() < deadline:
        try:
            from fractalpus.blackboard_g1 import CausalGraveyard

            gy = CausalGraveyard.load(gy_g1_path)
            for scar in gy.query_active():
                graph.add_record(scar)
        except Exception:
            pass

    pyramid_path = ops_dir / "research" / "prior_art_pyramid.jsonl"
    if pyramid_path.is_file() and time.monotonic() < deadline:
        try:
            graph.load_jsonl(pyramid_path)
        except Exception:
            pass

    if not graph.records:
        return []

    eff_query = " ".join(part for part in (query, scope_id) if part).strip()
    out: list[dict[str, Any]] = []
    try:
        if eff_query:
            hits = graph.ppr_recall(eff_query, hops=2, top_k=limit)
            for hit in hits:
                rec = hit.record
                out.append(
                    {
                        "id": rec.record_id,
                        "source": "hipporag_ppr",
                        "kind": rec.kind,
                        "summary": " ".join(rec.summary.split()),
                        "score": round(float(hit.score), 6),
                        "hop_distance": int(hit.hop_distance),
                        "t_valid": rec.t_valid,
                        "scope_id": scope_id,
                    }
                )
        else:
            active_recs = graph.active_records()
            active_recs.sort(key=lambda r: (r.t_valid, r.record_id), reverse=True)
            for rec in active_recs[:limit]:
                out.append(
                    {
                        "id": rec.record_id,
                        "source": "hipporag_ppr",
                        "kind": rec.kind,
                        "summary": " ".join(rec.summary.split()),
                        "score": 1.0,
                        "hop_distance": 1,
                        "t_valid": rec.t_valid,
                        "scope_id": scope_id,
                    }
                )
    except Exception:
        return []
    return out


def recall_shift_memory(
    scope_id: str,
    query: str,
    *,
    max_chars: int = 700,
    limit: int = 5,
    base_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """Recall budgeted memory rollup + HippoRAG-2 bi-temporal entries (fail-open returning [])."""
    t0 = time.monotonic()
    deadline = t0 + 0.095
    if max_chars <= 0 or limit <= 0:
        return []

    ob = get_org_bus()
    recall_fn = getattr(ob, "_mr_recall_budgeted", _mr_recall_budgeted)
    safe_scope = _sanitize_rollup_scope_id(scope_id)
    explicit_base = base_dir is not None and bool(str(base_dir).strip())
    eff_base = pathlib.Path(base_dir) if explicit_base else (pathlib.Path(".ops") / "memory_rollups")

    def _finalize(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        final = items[:limit]
        if time.monotonic() < deadline:
            _emit_cell_decision_effect(
                action="recall_shift_memory",
                consumer_id="org_bus.shift_memory_consumer",
                activation_mechanism="scripts/org_bus.py:recall_shift_memory",
                before="empty_context",
                after=f"recalled:{len(final)}",
                receipt_id=f"recall:{safe_scope}:{len(final)}",
                effective=bool(final),
                crashed=False,
                ops_dir=eff_base.parent if eff_base.name == "memory_rollups" else None,
            )
        return final

    results: list[dict[str, Any]] = []
    if recall_fn is not None:
        try:
            results = list(
                recall_fn(
                    safe_scope,
                    query,
                    max_chars=max_chars,
                    limit=limit,
                    base_dir=eff_base,
                )
            )
        except Exception:
            results = []

    if len(results) >= limit or time.monotonic() >= deadline:
        return _finalize(results)

    used_chars = sum(_entry_char_len(r) for r in results if isinstance(r, dict))
    if used_chars >= max_chars:
        return _finalize(results)

    try:
        ops_dir = _resolve_bitemporal_ops_dir(eff_base, explicit_base=explicit_base)
        if ops_dir is None:
            return _finalize(results)
        hippo_entries = _recall_hipporag_shift_entries(
            ops_dir,
            safe_scope,
            query,
            limit=max(1, limit - len(results)),
            deadline=deadline,
        )
    except Exception:
        return _finalize(results)

    seen_ids = {
        str(r.get("id") or r.get("record_id") or r.get("episode_id") or "")
        for r in results
        if isinstance(r, dict)
    }
    seen_ids.discard("")

    for item in hippo_entries:
        if len(results) >= limit or used_chars >= max_chars:
            break
        item_id = str(item.get("id") or "")
        if item_id and item_id in seen_ids:
            continue
        remaining = max_chars - used_chars
        summary = str(item.get("summary") or "")
        if len(summary) > remaining:
            if remaining <= 12:
                break
            item = dict(item)
            item["summary"] = summary[: remaining - 3].rstrip() + "..."
        results.append(item)
        if item_id:
            seen_ids.add(item_id)
        used_chars += len(str(item.get("summary") or ""))

    return _finalize(results)


def export_blind_excerpt_packet(
    excerpt_text: str,
    *,
    queue_path: pathlib.Path | str,
    review_id: str | None = None,
    ttl_seconds: int = 3600,
    max_chars: int = 2000,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Redact and enqueue a blind excerpt packet for review."""
    ob = get_org_bus()
    create_fn = getattr(ob, "_be_create_blind_excerpt", _be_create_blind_excerpt)
    if create_fn is None:
        return {"available": False, "error": "blind_excerpt unavailable"}
    res = create_fn(
        excerpt_text,
        queue_path=queue_path,
        review_id=review_id,
        ttl_seconds=ttl_seconds,
        max_chars=max_chars,
        metadata=metadata,
    )
    _emit_cell_decision_effect(
        action="export_blind_excerpt_packet",
        consumer_id="org_bus.blind_excerpt_consumer",
        activation_mechanism="scripts/org_bus.py:export_blind_excerpt_packet",
        before="raw_excerpt",
        after="redacted_enqueued",
        receipt_id=str((res if isinstance(res, dict) else {}).get("review_id") or "blind_excerpt"),
        effective=bool(isinstance(res, dict) and res.get("available") is not False),
    )
    return res


def verify_durable_inbox_drain(
    *,
    envelope_count: int = 32,
    reader_threads: int = 4,
    batch_size: int | None = 4,
    initial_cursor: int = 0,
    inject_duplicate_enqueues: bool = True,
    simulate_partial_ack_retry: bool = True,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Run durable-inbox drain verification and emit a DecisionEffect receipt."""
    from .durable_inbox_drain_verifier import run_durable_inbox_drain_verifier

    receipt = run_durable_inbox_drain_verifier(
        envelope_count=envelope_count,
        reader_threads=reader_threads,
        batch_size=batch_size,
        initial_cursor=initial_cursor,
        inject_duplicate_enqueues=inject_duplicate_enqueues,
        simulate_partial_ack_retry=simulate_partial_ack_retry,
    )
    _emit_cell_decision_effect(
        action="verify_durable_inbox_drain",
        consumer_id="org_bus.durable_inbox_drain_consumer",
        activation_mechanism="scripts/org_bus.py:verify_durable_inbox_drain",
        before=f"cursor:{receipt.initial_cursor}",
        after=f"cursor:{receipt.final_cursor}",
        receipt_id=receipt.sha384_digest,
        effective=bool(receipt.passed),
        ops_dir=ops_dir,
        detail={
            "enqueued_count": receipt.enqueued_count,
            "drained_count": receipt.drained_count,
            "dropped_count": receipt.dropped_count,
            "double_consumed_count": receipt.double_consumed_count,
            "error_codes": list(receipt.error_codes),
        },
    )
    return receipt.to_dict()


def register_subparser(sub: Any, org_bus_mod: Any) -> None:
    """Register board-post, board-read, board-clear, and blind-excerpt subparsers."""
    VALID_BLACKBOARD_KINDS = org_bus_mod.VALID_BLACKBOARD_KINDS
    VALID_BLACKBOARD_STATUSES = org_bus_mod.VALID_BLACKBOARD_STATUSES
    VALID_GRAVEYARD_TRUST_TIERS = org_bus_mod.VALID_GRAVEYARD_TRUST_TIERS
    _parse_optional_bool = org_bus_mod._parse_optional_bool
    cmd_board_post = org_bus_mod.cmd_board_post
    cmd_board_read = org_bus_mod.cmd_board_read
    cmd_board_clear = org_bus_mod.cmd_board_clear
    cmd_blind_excerpt = org_bus_mod.cmd_blind_excerpt

    # Region B (Issue #25): Blackboard, Safe Worktree Audit & Lifecycle CLIs
    p_bpost = sub.add_parser("board-post", allow_abbrev=False)
    p_bpost.add_argument("--scope", required=True)
    p_bpost.add_argument("--kind", choices=sorted(VALID_BLACKBOARD_KINDS), required=True)
    p_bpost.add_argument("--message", required=True)
    p_bpost.add_argument("--author", default="")
    p_bpost.add_argument("--key", default="")
    p_bpost.add_argument("--tags", default="")
    p_bpost.add_argument("--status", default="", help=f"Optional entry status ({'|'.join(sorted(VALID_BLACKBOARD_STATUSES))})")
    p_bpost.add_argument("--payload-json", default="", help="Optional JSON object dict of typed schema payload fields")
    p_bpost.add_argument("--strict-schema", action="store_true", help="Require typed payload keys for typed blackboard kinds")
    p_bpost.add_argument("--trust-tier", choices=sorted(VALID_GRAVEYARD_TRUST_TIERS), default="", help="Graveyard trust tier (receipt_verified|unverified_note)")
    p_bpost.add_argument("--receipt-verified", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Optional graveyard receipt_verified flag")
    p_bpost.add_argument("--valid-from", default="", help="Optional UTC ISO valid_from timestamp (auto-populated if omitted)")
    p_bpost.add_argument("--invalid-at", default="", help="Optional UTC ISO invalid_at timestamp")
    p_bpost.add_argument("--superseded-by", default="", help="Optional entry ID superseding this entry")
    p_bpost.add_argument("--supersedes", default="", help="Close an existing entry ID in-place (sets invalid_at, superseded_by, status=superseded)")
    p_bpost.add_argument("--ops-dir", default="")
    p_bpost.add_argument("--blackboard-dir", default="")
    p_bpost.set_defaults(func=cmd_board_post)

    p_bread = sub.add_parser("board-read", allow_abbrev=False)
    p_bread.add_argument("--scope", default="")
    p_bread.add_argument("--kind", default="")
    p_bread.add_argument("--type", dest="entry_type", default="", help="Alias for --kind")
    p_bread.add_argument("--status", default="", help=f"Filter by status ({'|'.join(sorted(VALID_BLACKBOARD_STATUSES))})")
    p_bread.add_argument("--key", default="")
    p_bread.add_argument("--since-utc", default="")
    p_bread.add_argument("--limit", type=int, default=0, help="Max most-recent entries to return (sorted oldest-first)")
    p_bread.add_argument("--for-injection", action="store_true", help="Strictly exclude unverified or superseded graveyard entries for auto-injection")
    p_bread.add_argument("--include-superseded", action="store_true", help="Include bi-temporally closed/superseded entries")
    p_bread.add_argument("--ops-dir", default="")
    p_bread.add_argument("--blackboard-dir", default="")
    p_bread.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_bread.set_defaults(func=cmd_board_read)

    p_bclear = sub.add_parser("board-clear", allow_abbrev=False)
    p_bclear.add_argument("--scope", required=True)
    p_bclear.add_argument("--key", default="")
    p_bclear.add_argument("--dry-run", action="store_true")
    p_bclear.add_argument("--ops-dir", default="")
    p_bclear.add_argument("--blackboard-dir", default="")
    p_bclear.set_defaults(func=cmd_board_clear)

    p_be = sub.add_parser("blind-excerpt", allow_abbrev=False, help="Redact and enqueue a blind excerpt review packet")
    p_be.add_argument("--text", default="", help="Raw excerpt text to redact and enqueue")
    p_be.add_argument("--file", default="", help="Optional file path whose text will be redacted and enqueued")
    p_be.add_argument("--queue-path", required=True, help="JSON queue file path for the blind excerpt entry")
    p_be.add_argument("--review-id", default=None, help="Optional explicit review_id")
    p_be.add_argument("--ttl-seconds", type=int, default=3600, help="TTL in seconds before excerpt payload expiry")
    p_be.add_argument("--max-chars", type=int, default=2000, help="Maximum characters retained after redaction")
    p_be.set_defaults(func=cmd_blind_excerpt)
