"""Blackboard compat wrapper, memory rollups, blind excerpt packets, and CLI subparsers."""

from __future__ import annotations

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
            return graveyard_graph.blackboard_post(*args, **kwargs)
        finally:
            if patched:
                graveyard_graph.blackboard_supersede = orig_sup
            _BLACKBOARD_LAST_NS = graveyard_graph._BLACKBOARD_LAST_NS
            _BLACKBOARD_SEQ = graveyard_graph._BLACKBOARD_SEQ
            if hasattr(ob, "_BLACKBOARD_LAST_NS"):
                ob._BLACKBOARD_LAST_NS = _BLACKBOARD_LAST_NS
            if hasattr(ob, "_BLACKBOARD_SEQ"):
                ob._BLACKBOARD_SEQ = _BLACKBOARD_SEQ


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


def recall_shift_memory(
    scope_id: str,
    query: str,
    *,
    max_chars: int = 700,
    limit: int = 5,
    base_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """Recall budgeted memory rollup entries for a shift scope (fail-open returning [])."""
    ob = get_org_bus()
    recall_fn = getattr(ob, "_mr_recall_budgeted", _mr_recall_budgeted)
    if recall_fn is None:
        return []
    try:
        safe_scope = _sanitize_rollup_scope_id(scope_id)
        eff_base = pathlib.Path(base_dir) if (base_dir is not None and str(base_dir).strip()) else (pathlib.Path(".ops") / "memory_rollups")
        return list(
            recall_fn(
                safe_scope,
                query,
                max_chars=max_chars,
                limit=limit,
                base_dir=eff_base,
            )
        )
    except Exception:
        return []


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
    return create_fn(
        excerpt_text,
        queue_path=queue_path,
        review_id=review_id,
        ttl_seconds=ttl_seconds,
        max_chars=max_chars,
        metadata=metadata,
    )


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
