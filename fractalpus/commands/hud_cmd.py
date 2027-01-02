"""Drop-in CLI command cell: ``fractalpus hud``.

Self-registers via ``COMMAND_SPEC`` without modifying ``__init__.py``.
Provides a fast, read-only, plain-English live terminal mission control HUD
backed strictly by local ``.ops/`` files with zero blocking network calls.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_HELP = "Display a plain-English live terminal Mission Control HUD."
_ACTIVE_STATUSES = frozenset(
    {"active", "running", "in_progress", "in-progress", "working", "live", "open"}
)
_TERMINAL_STATUSES = frozenset(
    {"done", "completed", "retired", "archived", "closed", "failed", "error", "killed"}
)
_ATTENTION_STATUSES = frozenset({"blocked", "stalled", "stuck", "degraded", "error", "failed"})
_LEDGER_TAIL_BYTES = 512 * 1024


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``hud`` subcommand parser."""
    parser = subparsers.add_parser("hud", help=_HELP, description=_HELP)
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository root directory to inspect (default: current directory).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON HUD payload.",
    )
    parser.set_defaults(func=cmd_hud)
    return parser


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def _load_json_object(path: Path, warnings: list[str]) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        warnings.append(f"Could not read {path.name}: {exc}")
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        warnings.append(f"Corrupt JSON in {path.name}: {exc.msg}")
        return None
    if not isinstance(data, dict):
        warnings.append(f"Expected JSON object in {path.name}, got {type(data).__name__}")
        return None
    return data


def _collect_active_lanes(ops_dir: Path, warnings: list[str]) -> list[dict[str, Any]]:
    shifts_dir = ops_dir / "shifts"
    active_dir = shifts_dir / "active"
    lanes: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    sources: list[tuple[Path, bool]] = []
    if active_dir.is_dir():
        try:
            for p in sorted(active_dir.iterdir()):
                if p.is_file() and p.suffix == ".json" and not p.name.startswith("."):
                    sources.append((p, True))
        except OSError as exc:
            warnings.append(f"Could not list shifts/active directory: {exc}")

    if shifts_dir.is_dir():
        try:
            for p in sorted(shifts_dir.iterdir()):
                if p.is_file() and p.suffix == ".json" and not p.name.startswith("."):
                    sources.append((p, False))
        except OSError as exc:
            warnings.append(f"Could not list shifts directory: {exc}")

    for card_path, from_active_dir in sources:
        data = _load_json_object(card_path, warnings)
        if data is None:
            continue
        raw_status = str(data.get("status", "")).strip().lower()
        if from_active_dir:
            if raw_status in _TERMINAL_STATUSES:
                continue
        elif raw_status not in _ACTIVE_STATUSES:
            continue

        lane_id = str(
            data.get("conversation_id")
            or data.get("lane_id")
            or data.get("id")
            or card_path.stem
        )
        if lane_id in seen_ids:
            continue
        seen_ids.add(lane_id)

        entry: dict[str, Any] = {
            "id": lane_id,
            "role": str(data.get("role") or "worker"),
            "level": str(data.get("level") or ""),
            "status": raw_status or "active",
        }
        if data.get("issue") is not None:
            entry["issue"] = data["issue"]
        if data.get("epic") is not None:
            entry["epic"] = data["epic"]
        lanes.append(entry)

    return lanes


def _collect_merged_prs(ops_dir: Path, warnings: list[str]) -> int:
    candidates = [
        ops_dir / "merged_prs.json",
        ops_dir / "live_hud_snapshot.json",
        ops_dir / "release_train_subsystem_state.json",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        data = _load_json_object(path, warnings)
        if data is None:
            continue
        for key in ("merged_prs", "recent_merged_prs", "merged_count", "prs_merged"):
            if key in data:
                val = data[key]
                if isinstance(val, list):
                    return len(val)
                return _safe_int(val, 0)
    return 0


def _read_ledger_lines(path: Path) -> list[str]:
    size = path.stat().st_size
    if size <= _LEDGER_TAIL_BYTES:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    with path.open("rb") as fh:
        fh.seek(size - _LEDGER_TAIL_BYTES)
        chunk = fh.read()
    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines()
    return lines[1:] if len(lines) > 1 else lines


def _collect_savings(ops_dir: Path, warnings: list[str]) -> dict[str, Any]:
    tokens_saved = 0
    usd_saved = 0.0
    cache_hits = 0
    invoked = 0
    effective = 0
    saw_ledger = False

    ledger_path = ops_dir / "capability_ledger.jsonl"
    if ledger_path.is_file():
        saw_ledger = True
        bad_lines = 0
        try:
            lines = _read_ledger_lines(ledger_path)
        except OSError as exc:
            warnings.append(f"Could not read capability_ledger.jsonl: {exc}")
            lines = []

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                bad_lines += 1
                continue
            if not isinstance(rec, dict):
                bad_lines += 1
                continue
            invoked += 1
            if rec.get("effective"):
                effective += 1
            if rec.get("cache_hit") or rec.get("cached"):
                cache_hits += 1
            cache_hits += _safe_int(rec.get("cache_hits"), 0)
            tokens_saved += _safe_int(
                rec.get("tokens_saved", rec.get("saved_tokens", 0)),
                0,
            )
            usd_saved += _safe_float(
                rec.get("usd_saved", rec.get("saved_usd", rec.get("cost_saved_usd", 0.0))),
                0.0,
            )
        if bad_lines:
            warnings.append(f"Skipped {bad_lines} corrupt line(s) in capability_ledger.jsonl")

    savings_json = ops_dir / "savings.json"
    if savings_json.is_file() and not saw_ledger:
        data = _load_json_object(savings_json, warnings)
        if data is not None:
            tokens_saved = _safe_int(data.get("tokens_saved", data.get("saved_tokens", 0)), 0)
            usd_saved = _safe_float(data.get("usd_saved", data.get("saved_usd", 0.0)), 0.0)
            cache_hits = _safe_int(data.get("cache_hits", 0), 0)
            invoked = _safe_int(data.get("invoked", 0), 0)
            effective = _safe_int(data.get("effective", 0), 0)

    return {
        "tokens_saved": tokens_saved,
        "usd_saved": round(usd_saved, 4),
        "cache_hits": cache_hits,
        "invoked": invoked,
        "effective": effective,
    }


def _build_health_hint(
    *,
    ops_exists: bool,
    active_lanes: list[dict[str, Any]],
    warnings: list[str],
) -> str:
    if warnings:
        return (
            f"Degraded local state ({len(warnings)} warning(s)) — "
            "inspect or clean corrupt .ops/ files."
        )
    if not ops_exists:
        return "No .ops/ state found yet — run fractalpus setup or launch a lane to start tracking."
    if any(str(lane.get("status", "")).lower() in _ATTENTION_STATUSES for lane in active_lanes):
        return "One or more lanes need attention — run fractalpus swarm-summary to inspect."
    if active_lanes:
        return f"{len(active_lanes)} active lane(s) running cleanly — no issues detected."
    return "Idle and healthy — no active lanes running right now."


def collect_hud_snapshot(repo_root: str | Path = ".") -> dict[str, Any]:
    """Collect a fast, read-only local Mission Control HUD snapshot."""
    started = time.perf_counter()
    root = Path(repo_root)
    ops_dir = root / ".ops"
    warnings: list[str] = []

    ops_exists = ops_dir.is_dir()
    if ops_exists:
        active_lanes = _collect_active_lanes(ops_dir, warnings)
        merged_prs = _collect_merged_prs(ops_dir, warnings)
        savings = _collect_savings(ops_dir, warnings)
    else:
        warnings.append("No .ops/ directory found at repository root.")
        active_lanes = []
        merged_prs = 0
        savings = {
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "cache_hits": 0,
            "invoked": 0,
            "effective": 0,
        }

    health_hint = _build_health_hint(
        ops_exists=ops_exists,
        active_lanes=active_lanes,
        warnings=warnings,
    )
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)

    payload: dict[str, Any] = {
        "ok": True,
        "active_lanes": active_lanes,
        "merged_prs": merged_prs,
        "savings": savings,
        "health_hint": health_hint,
        "elapsed_ms": elapsed_ms,
    }
    if warnings:
        payload["warnings"] = warnings
    return payload


def render_hud_text(snapshot: dict[str, Any]) -> str:
    """Render a glanceable plain-English terminal HUD from a snapshot dict."""
    lanes = snapshot.get("active_lanes") or []
    savings = snapshot.get("savings") or {}
    warnings = snapshot.get("warnings") or []

    lines = [
        "Fractalpus Mission Control HUD",
        f"  Active lanes: {len(lanes)}",
    ]
    for lane in lanes[:5]:
        lvl = lane.get("level") or "-"
        role = lane.get("role") or "worker"
        status = lane.get("status") or "active"
        lane_id = str(lane.get("id") or "")
        short_id = lane_id[:8] if len(lane_id) > 8 else lane_id
        lines.append(f"    - [{lvl}] {role} ({status}) {short_id}")
    if len(lanes) > 5:
        lines.append(f"    - ... and {len(lanes) - 5} more lane(s)")

    lines.append(f"  Merged PRs (cached): {int(snapshot.get('merged_prs', 0))}")
    lines.append(
        "  Savings: "
        f"{int(savings.get('tokens_saved', 0)):,} tokens | "
        f"${float(savings.get('usd_saved', 0.0)):.4f} | "
        f"{int(savings.get('effective', 0))}/{int(savings.get('invoked', 0))} effective"
    )
    lines.append(f"  Health: {snapshot.get('health_hint', '')}")
    if warnings:
        lines.append(f"  Warnings ({len(warnings)}):")
        for msg in warnings:
            lines.append(f"    ! {msg}")
    lines.append(f"  Latency: {float(snapshot.get('elapsed_ms', 0.0)):.2f} ms")
    return "\n".join(lines)


def cmd_hud(args: argparse.Namespace) -> int:
    """Execute ``fractalpus hud`` and print plain-English or JSON output."""
    repo = getattr(args, "repo", ".")
    snapshot = collect_hud_snapshot(repo)
    if getattr(args, "as_json", False):
        print(json.dumps(snapshot, indent=2))
    else:
        print(render_hud_text(snapshot))
    return 0


COMMAND_SPEC = CommandSpec(
    name="hud",
    help=_HELP,
    register_parser=register_parser,
    handler=cmd_hud,
    group="status",
)
