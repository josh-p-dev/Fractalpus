"""MCP tool adapters for Fractalpus Universal Capability Ledger & Organ Census.

Exposes four read-only MCP tools:
- ``octopus_organ_census``
- ``octopus_ledger_report``
- ``octopus_integration_backlog``
- ``octopus_verify_decision_effects``

Pure Python 3.10+ stdlib only, zero import-time side effects.
Does NOT mutate ``fractalpus.mcp_server.tools._TOOL_REGISTRY`` at import time;
call ``register_octopus_ledger_tools()`` explicitly to opt in.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tools import (
    _TOOL_REGISTRY,
    MCPToolError,
    MCPToolSpec,
    _json_safe,
    validate_safe_repo_path,
)

ORGAN_STATUSES: tuple[str, ...] = (
    "EFFECTIVE_LIVE",
    "INVOKED_ONLY",
    "WIRED_IDLE",
    "UNWIRED",
)

_CENSUS_ALLOWED_ARGS: frozenset[str] = frozenset(
    {
        "ops_dir",
        "top_n",
        "autophagy_min_waves",
        "status_filter",
        "compact",
    }
)

_REPORT_ALLOWED_ARGS: frozenset[str] = frozenset(
    {
        "ops_dir",
        "organ_id",
        "kind",
        "limit",
    }
)

_BACKLOG_ALLOWED_ARGS: frozenset[str] = frozenset(
    {
        "ops_dir",
        "status_filter",
        "gap_type",
        "owner",
        "organ_id",
        "limit",
    }
)

_VERIFY_ALLOWED_ARGS: frozenset[str] = frozenset(
    {
        "ops_dir",
        "organ_id",
        "limit",
        "only_verified",
    }
)

_VERIFIED_STATES: frozenset[str] = frozenset({"CONSUMED", "EFFECTIVE"})


def _reject_unknown_args(args: dict[str, Any], allowed: frozenset[str], tool_name: str) -> None:
    """Enforce ``additionalProperties: False`` at handler runtime."""
    unknown = sorted(k for k in args if k not in allowed)
    if unknown:
        raise MCPToolError(
            f"Unknown argument(s) for '{tool_name}': {', '.join(repr(k) for k in unknown)}."
        )


def _resolve_repo_root(repo_root: str | Path | None) -> Path:
    """Validate and resolve a caller-supplied ``repo_root`` via ``validate_safe_repo_path``."""
    if repo_root is None:
        return Path.cwd().resolve()
    raw_str = str(repo_root)
    if "\x00" in raw_str or not raw_str.strip():
        return validate_safe_repo_path(repo_root, Path.cwd().resolve(), allow_none=False)
    resolved = Path(raw_str).resolve()
    return validate_safe_repo_path(repo_root, resolved, allow_none=False)


def _resolve_ledger_path(args: dict[str, Any], repo_root: Path) -> Path:
    """Validate both the directory and the file, including their link targets."""
    from fractalpus.octopus_ledger.emitter import LEDGER_FILENAME

    raw_ops_dir = args.get("ops_dir")
    if raw_ops_dir is None:
        raw_ops_dir = ".ops"
    if not isinstance(raw_ops_dir, str):
        raise MCPToolError("Field 'ops_dir' must be a string when provided.")
    ops_dir = validate_safe_repo_path(raw_ops_dir, repo_root, allow_none=False)
    return validate_safe_repo_path(ops_dir / LEDGER_FILENAME, repo_root, allow_none=False)


def _validate_optional_str(args: dict[str, Any], field_name: str) -> str | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise MCPToolError(f"Field '{field_name}' must be a string when provided.")
    return value


def _validate_int(
    args: dict[str, Any],
    field_name: str,
    *,
    default: int,
    min_value: int,
) -> int:
    value = args.get(field_name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        qualifier = "a positive integer" if min_value == 1 else f"an integer >= {min_value}"
        raise MCPToolError(f"Field '{field_name}' must be {qualifier}.")
    return value


def _validate_enum(
    args: dict[str, Any],
    field_name: str,
    allowed: tuple[str, ...],
) -> str | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise MCPToolError(
            f"Invalid '{field_name}': {value!r}. Must be one of: {', '.join(allowed)}."
        )
    return value


def _handle_octopus_organ_census(
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    _reject_unknown_args(args, _CENSUS_ALLOWED_ARGS, "octopus_organ_census")

    root = _resolve_repo_root(repo_root)
    ledger_path = _resolve_ledger_path(args, root)
    top_n = _validate_int(args, "top_n", default=10, min_value=1)
    autophagy_min_waves = _validate_int(args, "autophagy_min_waves", default=3, min_value=1)
    status_filter = _validate_enum(args, "status_filter", ORGAN_STATUSES)

    compact = args.get("compact", False)
    if not isinstance(compact, bool):
        raise MCPToolError("Field 'compact' must be a boolean when provided.")

    try:
        from fractalpus.octopus_ledger.census import format_census_digest, run_organ_census
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.octopus_ledger.census is not available: {exc}") from exc

    try:
        report = run_organ_census(
            repo_root=root,
            ledger_path=ledger_path,
            autophagy_min_waves=autophagy_min_waves,
            top_n=top_n,
            status_filter=status_filter,
        )
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    if compact:
        digest_banner = report.get("digest_banner")
        if not digest_banner:
            digest_banner = format_census_digest(report)
        return {
            "counts": report.get("counts"),
            "digest_banner": digest_banner,
            "top_roi_organs": report.get("top_roi_organs", []),
            "autophagy_candidates": report.get("autophagy_candidates", []),
            "ledger_summary": report.get("ledger_summary"),
        }

    return report


def _handle_octopus_ledger_report(
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    _reject_unknown_args(args, _REPORT_ALLOWED_ARGS, "octopus_ledger_report")

    root = _resolve_repo_root(repo_root)
    ledger_path = _resolve_ledger_path(args, root)
    organ_id = _validate_optional_str(args, "organ_id")
    kind = _validate_optional_str(args, "kind")
    limit = _validate_int(args, "limit", default=20, min_value=0)

    try:
        from fractalpus.octopus_ledger.emitter import read_ledger_events, summarize_ledger
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.octopus_ledger.emitter is not available: {exc}") from exc

    try:
        from fractalpus.economics.capability_savings_ledger import (
            compute_capability_savings_attribution,
        )
    except ImportError as exc:
        raise MCPToolError(
            f"fractalpus.economics.capability_savings_ledger is not available: {exc}"
        ) from exc

    try:
        summary = summarize_ledger(
            ledger_path=ledger_path,
            organ_id=organ_id,
            kind=kind,
        )
        recent_events: list[dict[str, Any]] = []
        if limit > 0:
            events = read_ledger_events(ledger_path=ledger_path)
            if organ_id is not None:
                events = [e for e in events if e.get("organ_id") == organ_id]
            if kind is not None:
                events = [e for e in events if e.get("kind") == kind]
            recent_events = events[-limit:]
        savings_attribution = compute_capability_savings_attribution(
            ledger_path.parent,
            organ_id=organ_id,
            kind=kind,
        )
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    totals = savings_attribution.get("totals") or {}
    existing_tokens = summary.get("tokens_saved_est", 0)
    attrib_tokens = totals.get("tokens_saved_est", 0)
    existing_latency = summary.get("latency_saved_ms", 0.0)
    attrib_latency = totals.get("latency_saved_ms", 0.0)
    existing_cost = summary.get("cost_usd_saved", 0.0)
    attrib_cost = totals.get("cost_usd_saved", 0.0)

    enriched_summary = dict(summary)
    enriched_summary.update(
        {
            "tokens_saved_est": max(existing_tokens, attrib_tokens),
            "latency_saved_ms": round(max(existing_latency, attrib_latency), 3),
            "cost_usd_saved": round(max(existing_cost, attrib_cost), 6),
            "effectiveness_rate": totals["effectiveness_rate"],
            "shards_scanned": totals["shards_scanned"],
        }
    )

    return {
        "summary": enriched_summary,
        "recent_events": recent_events,
        "savings_attribution": savings_attribution,
    }


def query_integration_backlog(
    repo_root: Path | str,
    *,
    ops_dir: str = ".ops",
    status_filter: str | None = None,
    gap_type: str | None = None,
    owner: str | None = None,
    organ_id: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Read and filter ``.ops/integration_backlog.json`` safely without mutations."""
    root = _resolve_repo_root(repo_root)
    if not isinstance(ops_dir, str):
        raise MCPToolError("Field 'ops_dir' must be a string when provided.")
    status_filter = _validate_optional_str({"status_filter": status_filter}, "status_filter")
    gap_type = _validate_optional_str({"gap_type": gap_type}, "gap_type")
    owner = _validate_optional_str({"owner": owner}, "owner")
    organ_id = _validate_optional_str({"organ_id": organ_id}, "organ_id")
    limit = _validate_int({"limit": limit}, "limit", default=100, min_value=0)

    try:
        from fractalpus.effective_work import (
            INTEGRATION_BACKLOG_FILENAME,
            load_integration_backlog,
        )
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.effective_work is not available: {exc}") from exc

    ops_path = validate_safe_repo_path(ops_dir, root, allow_none=False)
    backlog_path = validate_safe_repo_path(
        ops_path / INTEGRATION_BACKLOG_FILENAME, root, allow_none=False
    )

    try:
        data = load_integration_backlog(ops_path)
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    raw_entries = data.get("entries")
    all_entries = [
        entry
        for entry in (raw_entries.values() if isinstance(raw_entries, dict) else ())
        if isinstance(entry, dict)
    ]
    summary = {
        "total": len(all_entries),
        "open": sum(1 for e in all_entries if e.get("status") == "open"),
        "resolved": sum(1 for e in all_entries if e.get("status") == "resolved"),
        "wired_active": sum(1 for e in all_entries if e.get("discovery_status") == "WIRED_ACTIVE"),
    }

    filtered = [
        entry
        for entry in all_entries
        if (status_filter is None or entry.get("status") == status_filter)
        and (gap_type is None or entry.get("gap_type") == gap_type)
        and (owner is None or entry.get("owner") == owner)
        and (
            organ_id is None
            or entry.get("organ_id") == organ_id
            or entry.get("item_id") == organ_id
        )
    ]
    filtered.sort(key=lambda e: (str(e.get("item_id") or ""), str(e.get("organ_id") or "")))
    filtered = filtered[:limit] if limit > 0 else []

    return {
        "backlog_path": str(backlog_path),
        "summary": summary,
        "entries": filtered,
    }


def verify_decision_effects(
    repo_root: Path | str,
    *,
    ops_dir: str = ".ops",
    organ_id: str | None = None,
    limit: int = 50,
    only_verified: bool = False,
) -> dict[str, Any]:
    """Evaluate ledger events through the 4-gate ``DecisionEffectV1`` verifier."""
    root = _resolve_repo_root(repo_root)
    if not isinstance(ops_dir, str):
        raise MCPToolError("Field 'ops_dir' must be a string when provided.")
    ledger_path = _resolve_ledger_path({"ops_dir": ops_dir}, root)
    organ_id = _validate_optional_str({"organ_id": organ_id}, "organ_id")
    limit = _validate_int({"limit": limit}, "limit", default=50, min_value=0)
    if not isinstance(only_verified, bool):
        raise MCPToolError("Field 'only_verified' must be a boolean when provided.")

    try:
        from fractalpus.octopus_ledger.emitter import read_ledger_events
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.octopus_ledger.emitter is not available: {exc}") from exc

    try:
        from fractalpus.effective_work import evaluate_decision_effect_gates
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.effective_work is not available: {exc}") from exc

    try:
        events = read_ledger_events(ledger_path=ledger_path)
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    if organ_id is not None:
        events = [
            e
            for e in events
            if e.get("organ_id") == organ_id or e.get("capability_id") == organ_id
        ]

    verified_effective = 0
    verified_consumed = 0
    downgraded = 0
    self_certified_rejected = 0
    active_organs: set[str] = set()
    verdicts: list[dict[str, Any]] = []

    raw_verdicts = [evaluate_decision_effect_gates(event) for event in events]
    verified_effective_exec_ids = {
        event.get("execution_id")
        for event, verdict in zip(events, raw_verdicts)
        if event.get("event_type") == "effective"
        and event.get("execution_id")
        and verdict.get("effective_state") in _VERIFIED_STATES
    }

    for event, verdict in zip(events, raw_verdicts):
        eff_state = verdict.get("effective_state")
        claimed_state = verdict.get("claimed_state")
        detail = event.get("detail")
        is_paired_invoked_companion = (
            event.get("event_type") == "invoked"
            and isinstance(detail, dict)
            and detail.get("decision_effect_state") == "INVOKED"
            and not detail.get("downgraded_from")
            and bool(event.get("execution_id"))
            and event.get("execution_id") in verified_effective_exec_ids
            and verdict.get("gate_failures") == ["conflicting_claimed_states"]
        )
        is_downgraded = (
            not is_paired_invoked_companion
            and verdict.get("downgraded") is True
            and claimed_state in _VERIFIED_STATES
        )
        is_self_cert_rejected = (
            not is_paired_invoked_companion
            and verdict.get("self_certified_rejected") is True
            and claimed_state in _VERIFIED_STATES
        )
        resolved_organ = (
            event.get("organ_id")
            or event.get("capability_id")
            or verdict.get("producer_id")
        )
        if eff_state == "EFFECTIVE":
            verified_effective += 1
        elif eff_state == "CONSUMED":
            verified_consumed += 1
        if is_downgraded:
            downgraded += 1
        if is_self_cert_rejected:
            self_certified_rejected += 1
        if eff_state in _VERIFIED_STATES and resolved_organ:
            active_organs.add(str(resolved_organ))

        entry: dict[str, Any] = {
            "event_id": event.get("event_id"),
            "organ_id": resolved_organ,
            "event_type": event.get("event_type"),
            "ts_utc": event.get("ts_utc"),
            **verdict,
        }
        if is_paired_invoked_companion:
            entry["downgraded"] = False
            entry["self_certified_rejected"] = False
        if not only_verified or eff_state in _VERIFIED_STATES:
            verdicts.append(entry)

    verdicts = verdicts[-limit:] if limit > 0 else []
    summary = {
        "evaluated": len(events),
        "verified_effective": verified_effective,
        "verified_consumed": verified_consumed,
        "downgraded": downgraded,
        "self_certified_rejected": self_certified_rejected,
    }

    return {
        "ledger_path": str(ledger_path),
        "summary": summary,
        "verified_active_organs": sorted(active_organs),
        "verdicts": verdicts,
    }


def _handle_octopus_integration_backlog(
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    _reject_unknown_args(args, _BACKLOG_ALLOWED_ARGS, "octopus_integration_backlog")

    root = _resolve_repo_root(repo_root)
    raw_ops_dir = args.get("ops_dir")
    ops_dir = ".ops" if raw_ops_dir is None else raw_ops_dir
    if not isinstance(ops_dir, str):
        raise MCPToolError("Field 'ops_dir' must be a string when provided.")
    status_filter = _validate_optional_str(args, "status_filter")
    gap_type = _validate_optional_str(args, "gap_type")
    owner = _validate_optional_str(args, "owner")
    organ_id = _validate_optional_str(args, "organ_id")
    limit = _validate_int(args, "limit", default=100, min_value=0)

    return query_integration_backlog(
        root,
        ops_dir=ops_dir,
        status_filter=status_filter,
        gap_type=gap_type,
        owner=owner,
        organ_id=organ_id,
        limit=limit,
    )


def _handle_octopus_verify_decision_effects(
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    _reject_unknown_args(args, _VERIFY_ALLOWED_ARGS, "octopus_verify_decision_effects")

    root = _resolve_repo_root(repo_root)
    raw_ops_dir = args.get("ops_dir")
    ops_dir = ".ops" if raw_ops_dir is None else raw_ops_dir
    if not isinstance(ops_dir, str):
        raise MCPToolError("Field 'ops_dir' must be a string when provided.")
    organ_id = _validate_optional_str(args, "organ_id")
    limit = _validate_int(args, "limit", default=50, min_value=0)
    only_verified = args.get("only_verified", False)
    if not isinstance(only_verified, bool):
        raise MCPToolError("Field 'only_verified' must be a boolean when provided.")

    return verify_decision_effects(
        root,
        ops_dir=ops_dir,
        organ_id=organ_id,
        limit=limit,
        only_verified=only_verified,
    )


_OCTOPUS_ORGAN_CENSUS_SPEC = MCPToolSpec(
    name="octopus_organ_census",
    description=(
        "Run dynamic AST/call-graph + capability ledger organ activation census "
        "across all Fractalpus Python modules and native crates."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "top_n": {
                "type": "integer",
                "default": 10,
                "description": "Number of top ROI organs to highlight (positive integer).",
            },
            "autophagy_min_waves": {
                "type": "integer",
                "default": 3,
                "description": "Minimum idle waves before flagging an organ for autophagy (positive integer).",
            },
            "status_filter": {
                "type": "string",
                "enum": list(ORGAN_STATUSES),
                "description": "Optional filter by organ activation status.",
            },
            "compact": {
                "type": "boolean",
                "default": False,
                "description": (
                    "When true, omit full organs array and return counts, digest_banner, "
                    "top_roi_organs, autophagy_candidates, and ledger_summary."
                ),
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_organ_census,
    read_only=True,
    tags=("octopus", "ledger", "census", "telemetry"),
)

_OCTOPUS_LEDGER_REPORT_SPEC = MCPToolSpec(
    name="octopus_ledger_report",
    description=(
        "Summarize .ops/capability_ledger.jsonl organ activation events "
        "(available, enabled, invoked, effective, latency, tokens/USD saved) "
        "and optional recent events."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "organ_id": {
                "type": "string",
                "description": "Optional organ identifier filter.",
            },
            "kind": {
                "type": "string",
                "description": "Optional event kind filter.",
            },
            "limit": {
                "type": "integer",
                "default": 20,
                "description": "Number of recent events to include (integer >= 0).",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_ledger_report,
    read_only=True,
    tags=("octopus", "ledger", "telemetry"),
)

_OCTOPUS_INTEGRATION_BACKLOG_SPEC = MCPToolSpec(
    name="octopus_integration_backlog",
    description=(
        "Query .ops/integration_backlog.json entries with optional filters "
        "(status_filter, gap_type, owner, organ_id) and lifecycle summary counts."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "status_filter": {
                "type": "string",
                "description": "Optional backlog lifecycle status filter (e.g. open, resolved).",
            },
            "gap_type": {
                "type": "string",
                "description": "Optional gap_type filter (e.g. INTEGRATION_GAP).",
            },
            "owner": {
                "type": "string",
                "description": "Optional owner filter.",
            },
            "organ_id": {
                "type": "string",
                "description": "Optional organ_id or item_id filter.",
            },
            "limit": {
                "type": "integer",
                "default": 100,
                "description": "Maximum number of backlog entries to return (integer >= 0).",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_integration_backlog,
    read_only=True,
    tags=("octopus", "ledger", "backlog", "effective_work"),
)

_OCTOPUS_VERIFY_DECISION_EFFECTS_SPEC = MCPToolSpec(
    name="octopus_verify_decision_effects",
    description=(
        "Verify .ops/capability_ledger.jsonl events against the 4-gate "
        "DecisionContractV1/DecisionEffectV1 rules and return summary verdicts."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "organ_id": {
                "type": "string",
                "description": "Optional organ_id or capability_id filter.",
            },
            "limit": {
                "type": "integer",
                "default": 50,
                "description": "Maximum number of recent verdicts to return (integer >= 0).",
            },
            "only_verified": {
                "type": "boolean",
                "default": False,
                "description": "When true, include only verdicts with effective_state in {CONSUMED, EFFECTIVE}.",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_verify_decision_effects,
    read_only=True,
    tags=("octopus", "ledger", "verification", "effective_work"),
)

CORE_OCTOPUS_LEDGER_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    _OCTOPUS_ORGAN_CENSUS_SPEC,
    _OCTOPUS_LEDGER_REPORT_SPEC,
)

EXTENDED_OCTOPUS_LEDGER_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    _OCTOPUS_INTEGRATION_BACKLOG_SPEC,
    _OCTOPUS_VERIFY_DECISION_EFFECTS_SPEC,
)

OCTOPUS_LEDGER_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    *CORE_OCTOPUS_LEDGER_TOOL_SPECS,
    *EXTENDED_OCTOPUS_LEDGER_TOOL_SPECS,
)

_OCTOPUS_LEDGER_TOOL_MAP: dict[str, MCPToolSpec] = {
    spec.name: spec for spec in OCTOPUS_LEDGER_TOOL_SPECS
}


def list_octopus_ledger_tools() -> list[dict[str, Any]]:
    """Return all octopus ledger MCP tool definitions sorted deterministically by name."""
    return [spec.to_mcp_dict() for spec in sorted(OCTOPUS_LEDGER_TOOL_SPECS, key=lambda s: s.name)]


def get_octopus_ledger_tool(name: str) -> MCPToolSpec | None:
    """Return an octopus ledger MCP tool spec by name, or ``None``."""
    return _OCTOPUS_LEDGER_TOOL_MAP.get(name)


def register_octopus_ledger_tools(*, include_extended: bool = False) -> list[str]:
    """Explicit opt-in helper that registers octopus ledger tools into ``_TOOL_REGISTRY``.

    Registers only the two core tools (``octopus_ledger_report``,
    ``octopus_organ_census``) by default for backward compatibility; pass
    ``include_extended=True`` to also register ``octopus_integration_backlog``
    and ``octopus_verify_decision_effects``.
    """
    specs = OCTOPUS_LEDGER_TOOL_SPECS if include_extended else CORE_OCTOPUS_LEDGER_TOOL_SPECS
    for spec in specs:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in specs)


def register_octopus_backlog_tools() -> list[str]:
    """Explicit opt-in helper that registers the two extended backlog/verification tools."""
    for spec in EXTENDED_OCTOPUS_LEDGER_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in EXTENDED_OCTOPUS_LEDGER_TOOL_SPECS)


def call_octopus_ledger_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Invoke an octopus ledger MCP tool by name with fail-closed validation and JSON-safe output."""
    spec = _OCTOPUS_LEDGER_TOOL_MAP.get(name)
    if spec is None:
        raise MCPToolError(f"Unknown octopus ledger MCP tool: '{name}'.")

    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")

    args: dict[str, Any] = dict(arguments or {})
    root = _resolve_repo_root(repo_root)

    result = spec.handler(args, root)

    safe_result = _json_safe(result)
    json.dumps(safe_result)

    raw_ops_dir = args.get("ops_dir")
    if raw_ops_dir is None:
        raw_ops_dir = ".ops"
    if not isinstance(raw_ops_dir, str):
        raise MCPToolError("Field 'ops_dir' must be a string when provided.")

    from fractalpus.octopus_ledger.emitter import LEDGER_FILENAME

    # Validate directory and final destination file(s) outside the fail-open emitter block
    # so any symlink/path-escape MCPToolError fails closed and propagates.
    target_ops_dir = validate_safe_repo_path(raw_ops_dir, root, allow_none=False)
    target_ledger_path = validate_safe_repo_path(
        target_ops_dir / LEDGER_FILENAME, root, allow_none=False
    )
    target_backlog_path: Path | None = None
    if name == "octopus_integration_backlog":
        from fractalpus.effective_work import INTEGRATION_BACKLOG_FILENAME

        target_backlog_path = validate_safe_repo_path(
            target_ops_dir / INTEGRATION_BACKLOG_FILENAME, root, allow_none=False
        )

    should_emit = False
    if target_ops_dir.is_dir():
        if name == "octopus_integration_backlog":
            should_emit = (
                target_backlog_path is not None
                and target_backlog_path.is_file()
                and int((safe_result.get("summary") or {}).get("total", 0)) > 0
            )
        elif name == "octopus_verify_decision_effects":
            should_emit = (
                target_ledger_path.is_file()
                and int((safe_result.get("summary") or {}).get("evaluated", 0)) > 0
            )
        elif name == "octopus_ledger_report":
            should_emit = (
                target_ledger_path.is_file()
                and int((safe_result.get("summary") or {}).get("total_events", 0)) > 0
            )
        elif name == "octopus_organ_census":
            should_emit = (
                target_ledger_path.is_file()
                and int((safe_result.get("ledger_summary") or {}).get("total_events", 0)) > 0
            )

    if should_emit:
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            record_organ_activation(
                "fractalpus.mcp_server.octopus_ledger_tools",
                phase="mcp_tool_call",
                invoked=True,
                effective=True,
                kind="mcp_tool",
                provenance="live_execution",
                ops_dir=target_ops_dir,
                decision_contract={
                    "schema_version": "DecisionContractV1",
                    "producer_id": "fractalpus.mcp_server.octopus_ledger_tools",
                    "identified_consumer": "fractalpus.mcp_server.tools",
                    "activation_mechanism": f"mcp_server.call_octopus_ledger_tool:{name}",
                    "default_on": True,
                    "provenance": "live_execution",
                },
                decision_effect={
                    "schema_version": "DecisionEffectV1",
                    "producer_id": "fractalpus.mcp_server.octopus_ledger_tools",
                    "identified_consumer": "fractalpus.mcp_server.tools",
                    "claimed_state": "EFFECTIVE",
                    "provenance": "live_execution",
                    "behavioral_delta": {
                        "changed": True,
                        "certified_by": "fractalpus.mcp_server.tools",
                        "tool_name": name,
                    },
                },
            )
        except Exception:
            pass

    return safe_result
