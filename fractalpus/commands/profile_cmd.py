"""Cellular CLI commands: ``profile``, ``vitals``, ``metrics``, and ``top``.

Extracted as real, self-contained implementations (no hollow shims delegating
back to ``cli.cmd_*``) from ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
from pathlib import Path
import sys
import time
from typing import Any

from fractalpus.commands import CommandSpec, register_command
from fractalpus.commands._shared import get_cli_module


# ---------------------------------------------------------------------------
# `fractalpus metrics` — Empirical RSI & routing bandit telemetry
# ---------------------------------------------------------------------------


def cmd_metrics(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    if getattr(args, "routing", False):
        routing_mod = cli._load_script_module("routing_bandit")
        if routing_mod is None:
            msg = "Routing bandit module (scripts/routing_bandit.py) is unavailable"
            if getattr(args, "json", False):
                print(json.dumps({"error": msg}))
            else:
                print(f"error: {msg}", file=sys.stderr)
            return 1
        ledger_arg = str(getattr(args, "ledger", "") or "").strip()
        summarize_fn = getattr(routing_mod, "summarize_ledger", None)
        if callable(summarize_fn):
            summary = summarize_fn(ledger_arg or None)
            if getattr(args, "json", False):
                print(json.dumps(summary, indent=2))
            else:
                fmt_fn = getattr(routing_mod, "format_summary_text", None)
                if callable(fmt_fn):
                    print(fmt_fn(summary))
                else:
                    print(json.dumps(summary, indent=2))
            return 0
        forwarded_routing: list[str] = ["summary"]
        if ledger_arg:
            forwarded_routing.extend(["--ledger", ledger_arg])
        if getattr(args, "json", False):
            forwarded_routing.append("--json")
        return cli._dispatch_script_main(
            "routing_bandit",
            forwarded_routing,
            prog_label="fractalpus metrics --routing",
            pass_argv=True,
        )

    rsi_metrics_mod = cli._try_load_rsi_metrics_module()
    main_fn = getattr(rsi_metrics_mod, "main", None) if rsi_metrics_mod is not None else None
    if not callable(main_fn):
        msg = "RSI metrics module (scripts/rsi_metrics.py) is unavailable"
        if getattr(args, "json", False):
            print(json.dumps({"error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    forwarded: list[str] = []
    if args.ops_dir:
        forwarded.extend(["--ops-dir", str(args.ops_dir)])
    if args.json:
        forwarded.append("--json")
    elif args.markdown:
        forwarded.append("--markdown")
    out_path = getattr(args, "out", "")
    if out_path:
        forwarded.extend(["--out", str(out_path)])
    min_samples = getattr(args, "min_samples", None)
    if min_samples is not None:
        forwarded.extend(["--min-samples", str(min_samples)])
    if getattr(args, "self_test", False):
        forwarded.append("--self-test")
    return int(main_fn(forwarded))


def register_metrics_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_metrics = subparsers.add_parser(
        "metrics",
        help="Aggregate empirical cross-wave RSI telemetry from ops artifacts.",
    )
    p_metrics.add_argument(
        "--ops-dir",
        dest="ops_dir",
        default="",
        help="Path to the ops runtime directory (defaults to config paths.ops_runtime_dir if configured).",
    )
    metrics_fmt = p_metrics.add_mutually_exclusive_group()
    metrics_fmt.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    metrics_fmt.add_argument("--markdown", action="store_true", help="Emit Markdown summary report (default).")
    p_metrics.add_argument("--out", default="", help="Optional output file path (written atomically).")
    p_metrics.add_argument(
        "--min-samples",
        dest="min_samples",
        type=int,
        default=None,
        help="Minimum samples forwarded to rsi_metrics.",
    )
    p_metrics.add_argument("--self-test", dest="self_test", action="store_true", help="Run rsi_metrics built-in self-test.")
    p_metrics.add_argument("--routing", action="store_true", help="Show routing_bandit empirical prior ledger summary.")
    p_metrics.add_argument("--ledger", default="", help="Optional path to routing_ledger.jsonl (used with --routing).")
    p_metrics.set_defaults(func=cmd_metrics)
    return p_metrics


# ---------------------------------------------------------------------------
# `fractalpus vitals` — Passthrough to `scripts/org_vitals.py`
# ---------------------------------------------------------------------------


def _dispatch_vitals(forwarded: list[str]) -> int:
    cli = get_cli_module()
    mod = cli._load_script_module("org_vitals")
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print(
            json.dumps({"ok": False, "error": "org_vitals is unavailable (scripts/org_vitals.py not found)"}),
            file=sys.stderr,
        )
        return 1
    try:
        return cli._normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return cli._normalize_exit_code(exc.code)


def cmd_vitals(args: argparse.Namespace) -> int:
    return _dispatch_vitals(list(getattr(args, "vitals_args", []) or []))


def register_vitals_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_vitals = subparsers.add_parser(
        "vitals",
        add_help=False,
        help="Forward commands verbatim to org_vitals.",
    )
    p_vitals.add_argument("vitals_args", nargs=argparse.REMAINDER)
    p_vitals.set_defaults(func=cmd_vitals)
    return p_vitals


# ---------------------------------------------------------------------------
# `fractalpus top` — Pure-Python (<2s) human-first live conversation tree
# ---------------------------------------------------------------------------

_RETIRED_STATUSES: frozenset[str] = frozenset({
    "retired",
    "archived",
    "done",
    "completed",
    "closed",
})


def _parse_iso_utc(raw: str | None) -> _dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.astimezone(_dt.timezone.utc)


def _format_age_short(
    ts_iso: str | None,
    *,
    now_dt: _dt.datetime | None = None,
) -> str:
    """Format elapsed age from an ISO-8601 timestamp as '12s', '4m', '2h', '3d', or '?'."""
    dt = _parse_iso_utc(ts_iso)
    if dt is None:
        return "?"
    ref = now_dt or _dt.datetime.now(_dt.timezone.utc)
    secs = max(0, int((ref - dt).total_seconds()))
    if secs < 60:
        return f"{secs}s"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m"
    hours = mins // 60
    if hours < 48:
        return f"{hours}h"
    days = hours // 24
    return f"{days}d"


def _compute_budget_pill(
    steps: int | None,
    age_hours: float | None,
    budgets: dict[str, Any] | None = None,
) -> str:
    """Compute GREEN/YELLOW/RED shift budget pill without faking unknown steps as 0."""
    b = budgets or {}
    yellow_steps = int(b.get("yellow_steps", 160))
    red_steps = int(b.get("red_steps", 280))
    yellow_age = float(b.get("yellow_age_hours", 4.0))
    red_age = float(b.get("red_age_hours", 8.0))
    if steps is not None:
        if steps >= red_steps:
            return "RED"
        if steps >= yellow_steps:
            return "YELLOW"
    if age_hours is not None:
        if age_hours >= red_age:
            return "RED"
        if age_hours >= yellow_age:
            return "YELLOW"
    return "GREEN"


def _safe_read_json_dict(path: Path) -> dict[str, Any] | None:
    cli = get_cli_module()
    try:
        data = cli._read_json(path)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _merge_node_fields(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    for key, val in incoming.items():
        if val is None or val == "":
            continue
        if key not in target or target[key] in (None, ""):
            target[key] = val


def _ingest_conversation_entry(
    nodes: dict[str, dict[str, Any]],
    entry: dict[str, Any],
    *,
    source_path: Path,
) -> None:
    cid = str(entry.get("conversation_id") or "").strip()
    if not cid:
        return
    node = nodes.setdefault(cid, {"conversation_id": cid})
    level = str(entry.get("level") or entry.get("pcp_level") or "").strip().upper()
    role = str(entry.get("role") or entry.get("pcp_role") or "").strip()
    output_dir_raw = str(entry.get("output_dir") or "").strip()
    if not output_dir_raw:
        done_raw = str(entry.get("done_sentinel") or "").strip()
        if done_raw:
            output_dir_raw = str(Path(done_raw).parent)
    rec: dict[str, Any] = {
        "slot": str(entry.get("slot") or "").strip(),
        "title": str(entry.get("title") or "").strip(),
        "level": level,
        "role": role,
        "parent_conversation_id": str(entry.get("parent_conversation_id") or "").strip(),
        "epic_issue": str(entry.get("epic_issue") or "").strip(),
        "ticket_issue": str(entry.get("ticket_issue") or "").strip(),
        "output_dir": output_dir_raw,
        "done_sentinel": str(entry.get("done_sentinel") or "").strip(),
        "status": str(entry.get("status") or "").strip().lower(),
        "launch_utc": str(entry.get("launch_utc") or entry.get("created_utc") or "").strip(),
        "updated_utc": str(entry.get("updated_utc") or "").strip(),
        "pr_number": entry.get("pr_number"),
        "pr_url": str(entry.get("pr_url") or "").strip(),
        "source": source_path.name,
    }
    _merge_node_fields(node, rec)
    if rec["updated_utc"]:
        prev_u = _parse_iso_utc(node.get("updated_utc"))
        cur_u = _parse_iso_utc(rec["updated_utc"])
        if cur_u and (prev_u is None or cur_u > prev_u):
            node["updated_utc"] = rec["updated_utc"]
    if rec["status"] in _RETIRED_STATUSES:
        node["status"] = rec["status"]


def _collect_top_snapshot(
    ops_dir: Path,
    *,
    manifest_path: Path | None = None,
    include_all: bool = False,
    budgets: dict[str, Any] | None = None,
    now_dt: _dt.datetime | None = None,
) -> dict[str, Any]:
    """Read manifests, shift cards, telemetry, and DONE sentinels in pure Python (<2s)."""
    t0 = time.perf_counter()
    ref_now = now_dt or _dt.datetime.now(_dt.timezone.utc)
    nodes: dict[str, dict[str, Any]] = {}

    if manifest_path is not None:
        mdata = _safe_read_json_dict(manifest_path)
        if mdata:
            convs = mdata.get("conversations")
            if isinstance(convs, list):
                for item in convs:
                    if isinstance(item, dict):
                        _ingest_conversation_entry(nodes, item, source_path=manifest_path)
            elif mdata.get("conversation_id"):
                _ingest_conversation_entry(nodes, mdata, source_path=manifest_path)
    elif ops_dir.is_dir():
        for mpath in sorted(ops_dir.glob("MANIFEST_*.json")):
            if not mpath.is_file():
                continue
            mdata = _safe_read_json_dict(mpath)
            if not mdata:
                continue
            convs = mdata.get("conversations")
            if isinstance(convs, list):
                for item in convs:
                    if isinstance(item, dict):
                        _ingest_conversation_entry(nodes, item, source_path=mpath)
        shifts_dir = ops_dir / "shifts"
        if shifts_dir.is_dir():
            for spath in sorted(shifts_dir.glob("*.json")):
                if not spath.is_file():
                    continue
                sdata = _safe_read_json_dict(spath)
                if sdata and sdata.get("conversation_id"):
                    _ingest_conversation_entry(nodes, sdata, source_path=spath)

    # Enrich each node directly from its output_dir (zero recursive walks, zero subprocesses).
    total_count = 0
    active_count = 0
    retired_count = 0
    result_nodes: list[dict[str, Any]] = []

    for cid, node in nodes.items():
        total_count += 1
        out_dir_str = str(node.get("output_dir") or "").strip()
        done_sentinel_str = str(node.get("done_sentinel") or "").strip()
        done_path: Path | None = None
        if done_sentinel_str:
            cand = Path(done_sentinel_str)
            if cand.is_file():
                done_path = cand
        if done_path is None and out_dir_str:
            cand = Path(out_dir_str) / "DONE.json"
            if cand.is_file():
                done_path = cand

        is_retired = bool(done_path is not None or str(node.get("status") or "").lower() in _RETIRED_STATUSES)
        if done_path is not None:
            ddata = _safe_read_json_dict(done_path)
            if ddata:
                if ddata.get("pr_number") and not node.get("pr_number"):
                    node["pr_number"] = ddata.get("pr_number")
                if ddata.get("pr_url") and not node.get("pr_url"):
                    node["pr_url"] = str(ddata.get("pr_url"))
                if ddata.get("status") and not node.get("status"):
                    node["status"] = str(ddata.get("status")).lower()
            try:
                mtime_iso = _dt.datetime.fromtimestamp(
                    done_path.stat().st_mtime,
                    tz=_dt.timezone.utc,
                ).isoformat().replace("+00:00", "Z")
                if not node.get("updated_utc"):
                    node["updated_utc"] = mtime_iso
            except OSError:
                pass

        # Read manifest_telemetry_<cid>.json if present in output_dir.
        steps: int | None = None
        compactions: int | None = None
        telem_row: dict[str, Any] = {}
        if out_dir_str:
            telem_path = Path(out_dir_str) / f"manifest_telemetry_{cid}.json"
            if telem_path.is_file():
                tdata = _safe_read_json_dict(telem_path)
                if tdata:
                    for trow in tdata.get("conversations") or []:
                        if isinstance(trow, dict) and str(trow.get("conversation_id") or "") == cid:
                            telem_row = trow
                            raw_steps = trow.get("steps")
                            if isinstance(raw_steps, int) and not isinstance(raw_steps, bool):
                                steps = raw_steps
                            raw_comp = trow.get("compactions")
                            if isinstance(raw_comp, int) and not isinstance(raw_comp, bool):
                                compactions = raw_comp
                            break

        ts_ref = str(node.get("updated_utc") or node.get("launch_utc") or "").strip() or None
        dt_ref = _parse_iso_utc(ts_ref)
        age_seconds: int | None = None
        age_hours: float | None = None
        if dt_ref is not None:
            age_seconds = max(0, int((ref_now - dt_ref).total_seconds()))
            age_hours = round(age_seconds / 3600.0, 2)
        age_label = _format_age_short(ts_ref, now_dt=ref_now)
        budget_pill = _compute_budget_pill(steps, age_hours, budgets)

        # Honest liveness state (F-15):
        # generating | waiting | retrying | stalled | done | retired | unknown
        raw_status = str(node.get("status") or "").strip().lower()
        raw_telem_state = str(telem_row.get("state") or telem_row.get("status") or "").strip().lower()
        stall_sec = 900
        if isinstance(budgets, dict):
            raw_stall = budgets.get("stall_seconds")
            if isinstance(raw_stall, (int, float)) and raw_stall > 0:
                stall_sec = int(raw_stall)
        active_window_sec = 120
        has_retry_signal = bool(
            raw_status in ("retrying", "backoff", "rate_limited")
            or raw_telem_state in ("retrying", "backoff", "rate_limited")
            or node.get("retrying")
            or telem_row.get("retrying")
            or telem_row.get("rate_limited")
            or telem_row.get("backpressure")
        )
        has_waiting_signal = bool(
            raw_status in ("waiting", "parked", "idle")
            or raw_telem_state in ("waiting", "parked", "idle")
            or node.get("waiting_on")
            or node.get("watches")
            or node.get("has_active_children")
        )
        if done_path is not None or raw_status == "done":
            honest_status = "done"
        elif is_retired or raw_status in _RETIRED_STATUSES:
            honest_status = "retired"
        elif has_retry_signal:
            honest_status = "retrying"
        elif raw_status in ("generating", "running", "working") or raw_telem_state in ("generating", "running", "working"):
            honest_status = "generating"
        elif has_waiting_signal:
            honest_status = "waiting"
        elif age_seconds is not None and age_seconds > stall_sec:
            honest_status = "stalled"
        elif age_seconds is not None and age_seconds <= active_window_sec:
            honest_status = "generating"
        elif age_seconds is not None:
            honest_status = "waiting"
        else:
            honest_status = "unknown"

        enriched = {
            "conversation_id": cid,
            "short_id": cid[:8],
            "slot": str(node.get("slot") or ""),
            "title": str(node.get("title") or ""),
            "level": str(node.get("level") or "?"),
            "role": str(node.get("role") or "?"),
            "parent_conversation_id": str(node.get("parent_conversation_id") or ""),
            "epic_issue": str(node.get("epic_issue") or ""),
            "ticket_issue": str(node.get("ticket_issue") or ""),
            "pr_number": node.get("pr_number"),
            "pr_url": str(node.get("pr_url") or ""),
            "status": honest_status,
            "retired": is_retired,
            "steps": steps,
            "compactions": compactions,
            "budget": budget_pill,
            "budget_pill": budget_pill,
            "age_seconds": age_seconds,
            "age_label": age_label,
            "last_activity_utc": ts_ref or "",
        }
        if is_retired:
            retired_count += 1
        else:
            active_count += 1
        if include_all or not is_retired:
            result_nodes.append(enriched)

    result_nodes.sort(key=lambda n: (n["level"], n["slot"] or n["short_id"], n["conversation_id"]))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "generated_utc": ref_now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "ops_dir": str(ops_dir),
        "active_only": not include_all,
        "counts": {
            "total": total_count,
            "active": active_count,
            "retired": retired_count,
            "shown": len(result_nodes),
        },
        "nodes": result_nodes,
        "elapsed_ms": elapsed_ms,
    }


def _render_top_tree(snapshot: dict[str, Any]) -> str:
    """Render a human-first ASCII parent->child tree from a top snapshot."""
    nodes: list[dict[str, Any]] = list(snapshot.get("nodes") or [])
    counts = snapshot.get("counts") or {}
    mode_txt = "active-only" if snapshot.get("active_only", True) else "all"
    header = (
        f"Fractalpus Top ({mode_txt}: {counts.get('active', 0)} active, "
        f"{counts.get('retired', 0)} retired, {counts.get('total', 0)} total, "
        f"{snapshot.get('elapsed_ms', 0.0):.1f}ms)"
    )
    if not nodes:
        return f"{header}\n  (no conversations to display)"

    by_id: dict[str, dict[str, Any]] = {str(n["conversation_id"]): n for n in nodes}
    children_map: dict[str, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []
    for n in nodes:
        pid = str(n.get("parent_conversation_id") or "")
        if pid and pid in by_id and pid != n["conversation_id"]:
            children_map.setdefault(pid, []).append(n)
        else:
            roots.append(n)

    def _format_node_line(n: dict[str, Any], prefix: str) -> str:
        name = str(n.get("slot") or n.get("short_id") or "?")
        lvl = str(n.get("level") or "?")
        role = str(n.get("role") or "?")
        issue_bits: list[str] = []
        if n.get("ticket_issue"):
            issue_bits.append(f"#{n['ticket_issue']}")
        elif n.get("epic_issue"):
            issue_bits.append(f"#{n['epic_issue']}")
        if n.get("pr_number"):
            issue_bits.append(f"PR#{n['pr_number']}")
        issue_txt = f" {' '.join(issue_bits)}" if issue_bits else ""
        pill = str(n.get("budget_pill") or "GREEN")
        age = str(n.get("age_label") or "?")
        steps = n.get("steps")
        steps_txt = f" ({steps}st)" if isinstance(steps, int) else ""
        return f"{prefix}{name} [{lvl}/{role}]{issue_txt} [{pill}]{steps_txt} {age}"

    lines = [header]
    visited: set[str] = set()

    def _walk(node: dict[str, Any], indent: str, is_last: bool, is_root: bool) -> None:
        cid = str(node["conversation_id"])
        if cid in visited:
            return
        visited.add(cid)
        if is_root:
            connector = ""
            next_indent = ""
        else:
            connector = "`- " if is_last else "|- "
            next_indent = indent + ("   " if is_last else "|  ")
        lines.append(_format_node_line(node, indent + connector))
        kids = children_map.get(cid) or []
        for idx, child in enumerate(kids):
            _walk(child, next_indent, idx == len(kids) - 1, False)

    for r_idx, root in enumerate(roots):
        _walk(root, "", r_idx == len(roots) - 1, True)
    return "\n".join(lines)


def cmd_top(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    watch_sec = getattr(args, "watch", None)
    if watch_sec is not None and watch_sec <= 0:
        print("error: --watch interval must be > 0 seconds", file=sys.stderr)
        return 2

    ops_arg = str(getattr(args, "ops_dir", "") or "").strip()
    if ops_arg:
        ops_dir = Path(ops_arg).expanduser()
    else:
        eff_cfg = cli._load_effective_config(repo_dir=Path.cwd().resolve())
        cfg_ops = str((eff_cfg.get("paths") or {}).get("ops_runtime_dir") or "").strip()
        ops_dir = Path(cfg_ops).expanduser() if cfg_ops else (Path.cwd().resolve() / ".ops")

    eff_cfg_budgets = cli._load_effective_config(repo_dir=Path.cwd().resolve()).get("shift_budgets") or {}
    manifest_arg = str(getattr(args, "manifest", "") or "").strip()
    manifest_path = Path(manifest_arg).expanduser() if manifest_arg else None
    include_all = bool(getattr(args, "all", False))
    as_json = bool(getattr(args, "json", False))

    def _emit_once() -> None:
        snap = _collect_top_snapshot(
            ops_dir,
            manifest_path=manifest_path,
            include_all=include_all,
            budgets=eff_cfg_budgets if isinstance(eff_cfg_budgets, dict) else {},
        )
        if as_json:
            cli._emit_output(snap, getattr(args, "out", None))
        else:
            cli._emit_output(_render_top_tree(snap), getattr(args, "out", None))

    if watch_sec is None:
        _emit_once()
        return 0

    try:
        while True:
            _emit_once()
            time.sleep(float(watch_sec))
    except KeyboardInterrupt:
        return 0


def register_top_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_top = subparsers.add_parser(
        "top",
        help="Show human-first live ASCII tree of active agent conversations.",
    )
    p_top.add_argument("--ops-dir", dest="ops_dir", default="", help="Path to ops runtime directory.")
    p_top.add_argument("--manifest", default="", help="Optional explicit MANIFEST_*.json path.")
    p_top.add_argument("--watch", type=float, default=None, help="Refresh interval in seconds (> 0).")
    p_top.add_argument("--all", action="store_true", help="Include retired/completed conversations.")
    p_top.add_argument("--json", action="store_true", help="Emit structured JSON snapshot.")
    p_top.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
    p_top.set_defaults(func=cmd_top)
    return p_top


# ---------------------------------------------------------------------------
# `fractalpus profile` — Cognitive trace profiler ledger inspector
# ---------------------------------------------------------------------------


def cmd_profile(args: argparse.Namespace) -> int:
    from fractalpus.cognitive_profiler import CognitiveProfiler, CognitiveTraceLedger, summarize_traces

    ledger_path = Path(args.ledger) if getattr(args, "ledger", None) else Path(".ops/cognitive_traces.jsonl")
    ledger = CognitiveTraceLedger(ledger_path)
    profiler = CognitiveProfiler(ledger=ledger)
    records = ledger.read_all() if hasattr(ledger, "read_all") and ledger_path.exists() else []
    summary = summarize_traces(records)
    payload = {
        "ledger_path": str(ledger_path),
        "record_count": len(records),
        "signatures": len(summary),
        "profiler": type(profiler).__name__,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"profile ledger={ledger_path} records={len(records)} signatures={len(summary)}")
    return 0


def register_profile_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_profile = subparsers.add_parser(
        "profile",
        help="Inspect cognitive trace profiler ledger and spend summaries.",
    )
    p_profile.add_argument("--ledger", default=None, help="Optional cognitive trace ledger JSONL path.")
    p_profile.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_profile.set_defaults(func=cmd_profile)
    return p_profile


# ---------------------------------------------------------------------------
# Command registration & backward-compat exports
# ---------------------------------------------------------------------------

COMMAND_SPEC = CommandSpec(
    name="profile",
    help="Inspect cognitive trace profiler ledger and spend summaries.",
    register_parser=register_profile_parser,
    handler=cmd_profile,
    group="observability",
)

register_command(
    CommandSpec(
        name="vitals",
        help="Forward commands verbatim to org_vitals.",
        register_parser=register_vitals_parser,
        handler=cmd_vitals,
        passthrough=True,
        dispatch=_dispatch_vitals,
        group="observability",
    )
)

register_command(
    CommandSpec(
        name="metrics",
        help="Aggregate empirical cross-wave RSI telemetry from ops artifacts.",
        register_parser=register_metrics_parser,
        handler=cmd_metrics,
        group="observability",
    )
)

register_command(
    CommandSpec(
        name="top",
        help="Show human-first live ASCII tree of active agent conversations.",
        register_parser=register_top_parser,
        handler=cmd_top,
        group="observability",
    )
)

BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    # metrics
    "cmd_metrics",
    # vitals
    "_dispatch_vitals",
    "cmd_vitals",
    # top
    "_RETIRED_STATUSES",
    "_parse_iso_utc",
    "_format_age_short",
    "_compute_budget_pill",
    "_safe_read_json_dict",
    "_merge_node_fields",
    "_ingest_conversation_entry",
    "_collect_top_snapshot",
    "_render_top_tree",
    "cmd_top",
    # profile
    "cmd_profile",
)
