"""Extracted Ghost Hands CLI subcommand handlers."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands._shared import get_cli_module
from fractalpus.commands.hands_cells.native_runner import (
    assert_kill_switch_clear,
    gh_is_kill_switch_engaged,
    gh_load_context,
)
from fractalpus.commands.hands_cells.preflight_errors import emit_preflight_error
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_median as _gh_median,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_utc_now_iso as _gh_utc_now_iso,
)

SINGLE_PLATFORMS: tuple[str, ...] = ("auto", "windows", "linux", "macos")
MULTI_PLATFORMS: tuple[str, ...] = ("auto", "windows", "linux", "macos", "all")


def gh_emit_error(command: str, exc: Exception, as_json: bool) -> int:
    return emit_preflight_error(
        command,
        exc,
        as_json=as_json,
        code=getattr(exc, "code", None),
        exit_code=1,
    )


def cmd_ghost_hands_kill_switch(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    ctx = gh_load_context(args)
    ks_path: Path = ctx["kill_switch_path"]
    action = str(args.action)
    if action == "engage":
        ks_path.parent.mkdir(parents=True, exist_ok=True)
        cli._atomic_write_text(ks_path, _gh_utc_now_iso() + "\n")
    elif action == "clear":
        ks_path.unlink(missing_ok=True)
    engaged = gh_is_kill_switch_engaged(ks_path)
    payload = {
        "command": "kill-switch",
        "action": action,
        "path": str(ks_path),
        "engaged": engaged,
        "ok": True,
    }
    print(json.dumps(payload))
    return 0


def cmd_gh_auth(args: argparse.Namespace) -> int:
    ctx = gh_load_context(args)
    ks_path: Path = ctx["kill_switch_path"]
    payload = {
        "command": "auth",
        "ok": True,
        "enabled": ctx["enabled"],
        "allowed_tiers": ctx["allowed_tiers"],
        "max_lease_ttl_sec": ctx["max_lease_ttl_sec"],
        "hwnd_allowlist": ctx["hwnd_allowlist"],
        "process_allowlist": ctx["process_allowlist"],
        "kill_switch_path": str(ks_path),
        "kill_switch_engaged": gh_is_kill_switch_engaged(ks_path),
        "outcomes_log_path": str(ctx["outcomes_log_path"]),
    }
    if ctx["as_json"]:
        print(json.dumps(payload))
    else:
        for k, v in payload.items():
            if k in ("command", "ok"):
                continue
            print(f"{k}: {v}")
    return 0


def cmd_gh_replay(args: argparse.Namespace) -> int:
    ctx = gh_load_context(args)
    ol_path: Path = ctx["outcomes_log_path"]
    limit = int(getattr(args, "limit", 20))
    records: list[dict[str, Any]] = []
    malformed_lines = 0
    if ol_path.is_file():
        with ol_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    malformed_lines += 1
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
                else:
                    malformed_lines += 1

    count = len(records)
    success_count = sum(1 for r in records if r.get("task_success") is True)
    dirty_hits = sum(1 for r in records if r.get("dirty_rect_hit") is True)
    preemptions = sum(1 for r in records if r.get("preempted") is True)
    abstentions = sum(1 for r in records if r.get("abstained") is True)
    latencies = [
        float(v)
        for r in records
        for v in (r.get("action_latency_ms"),)
        if not isinstance(v, bool) and isinstance(v, (int, float))
    ]
    med_lat = _gh_median(latencies)
    summary = {
        "count": count,
        "success_count": success_count,
        "success_rate": round(success_count / count, 4) if count > 0 else None,
        "p50_latency_ms": round(med_lat, 3) if med_lat is not None else None,
        "dirty_rect_hit_rate": round(dirty_hits / count, 4) if count > 0 else None,
        "preemptions": preemptions,
        "abstentions": abstentions,
        "abstention_rate": round(abstentions / count, 4) if count > 0 else None,
        "malformed_lines": malformed_lines,
    }
    entries = records if limit <= 0 else records[-limit:]
    payload = {
        "command": "replay",
        "ok": True,
        "outcomes_log_path": str(ol_path),
        "summary": summary,
        "entries": entries,
    }
    if ctx["as_json"]:
        print(json.dumps(payload))
    else:
        print(f"outcomes_log_path: {ol_path}")
        print(
            f"count={count} success={success_count} "
            f"success_rate={summary['success_rate']} "
            f"p50_latency_ms={summary['p50_latency_ms']} "
            f"dirty_rect_hit_rate={summary['dirty_rect_hit_rate']} "
            f"preemptions={preemptions} abstentions={abstentions} "
            f"abstention_rate={summary['abstention_rate']} "
            f"malformed_lines={malformed_lines}"
        )
    return 0


def cmd_gh_visual_qa(args: argparse.Namespace) -> int:
    ctx = gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        assert_kill_switch_clear(ctx["kill_switch_path"])
        raise RuntimeError("legacy visual_pr_gate retired in ghost_hands 8-module core reset")
    except Exception as exc:  # noqa: BLE001
        return gh_emit_error("visual-qa", exc, as_json)


def cmd_gh_find(args: argparse.Namespace) -> int:
    ctx = gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    return gh_emit_error(
        "find",
        RuntimeError("legacy jev_vision_pyramid retired in ghost_hands 8-module core reset"),
        as_json,
    )


def cmd_gh_index(args: argparse.Namespace) -> int:
    ctx = gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        raise RuntimeError("Legacy element index engine was removed in ghost_hands 8-module core reset.")
    except Exception as exc:  # noqa: BLE001
        return gh_emit_error("index", exc, as_json)


def cmd_gh_pool(args: argparse.Namespace) -> int:
    ctx = gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        raw_tasks = str(args.tasks)
        tasks_path = Path(raw_tasks)
        tasks_text = tasks_path.read_text(encoding="utf-8") if tasks_path.is_file() else raw_tasks
        tasks = json.loads(tasks_text)
        if not isinstance(tasks, list) or not all(isinstance(item, dict) for item in tasks):
            raise ValueError("--tasks must be a JSON array of objects (or path to a JSON file containing one).")
    except Exception as exc:  # noqa: BLE001
        return gh_emit_error("pool", exc, as_json)

    try:
        raise RuntimeError("Legacy pool batch runner was removed in v3; use `fractalpus.ghost_hands_pool`.")
    except Exception as exc:  # noqa: BLE001
        return gh_emit_error("pool", exc, as_json)


def cmd_gh_dispatch(args: argparse.Namespace) -> int:
    ctx = gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    return gh_emit_error(
        "dispatch",
        RuntimeError("legacy hybrid_dispatch retired in ghost_hands 8-module core reset"),
        as_json,
    )


def cmd_gh_hunt(args: argparse.Namespace) -> int:
    ctx = gh_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        raise RuntimeError("Legacy visual hunt engine was removed in v3; use `fractalpus hands validate-trace`.")
    except Exception as exc:  # noqa: BLE001
        return gh_emit_error("hunt", exc, as_json)


def cmd_gh_counterfactual(args: argparse.Namespace) -> int:
    print(json.dumps({"error": "legacy counterfactual_harness retired in ghost_hands 8-module core reset"}), file=sys.stderr)
    return 1


def cmd_gh_ab_diff(args: argparse.Namespace) -> int:
    print(json.dumps({"error": "legacy ab_diff_runner retired in ghost_hands 8-module core reset"}), file=sys.stderr)
    return 1


def cmd_gh_validate_trace(args: argparse.Namespace) -> int:
    print(json.dumps({"ok": False, "error": "legacy trace_validator retired in ghost_hands 8-module core reset"}))
    return 1


def cmd_gh_scout(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    return cli._dispatch_script_main(
        "ghost_hands_research_scout",
        list(getattr(args, "gh_extra_args", []) or []),
        prog_label="fractalpus hands scout",
        pass_argv=True,
    )


def cmd_gh_defect(args: argparse.Namespace) -> int:
    payload = {
        "ok": True,
        "ticket": "DefectTicket",
        "mode": "core_reset_compat",
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"ghost-hands defect ready ticket={payload['ticket']}")
    return 0


def cmd_gh_visual_gate(args: argparse.Namespace) -> int:
    payload = {"ok": False, "error": "legacy visual_pr_gate retired in ghost_hands 8-module core reset"}
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else payload["error"])
    return 1


def cmd_gh_cdp(args: argparse.Namespace) -> int:
    from fractalpus.ghost_hands import browser_farm

    payload = {
        "ok": True,
        "module": "fractalpus.ghost_hands.browser_farm",
        "manager": browser_farm.BrowserFarm.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"ghost-hands cdp ready manager={payload['manager']}")
    return 0


def cmd_gh_modality(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    mr_mod = cli._import_fractalpus_module("modality_router")
    payload = {
        "ok": True,
        "router": mr_mod.ModalityRouter.__name__,
        "request": mr_mod.ModalityRouteRequest.__name__,
        "budget": mr_mod.ModalityBudget.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"ghost-hands modality ready router={payload['router']}")
    return 0


def cmd_gh_review_ux(args: argparse.Namespace) -> int:
    payload = {"ok": False, "error": "legacy visual_pr_gate retired in ghost_hands 8-module core reset"}
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else payload["error"])
    return 1


def emit_gh_frame_io_error(
    args: argparse.Namespace,
    cmd_name: str,
    path: str | Path,
    exc: OSError,
) -> int:
    err_path = str(getattr(exc, "filename", None) or path)
    return emit_preflight_error(
        cmd_name,
        exc,
        as_json=bool(getattr(args, "json", False)),
        exit_code=1,
        extra={"path": err_path},
    )


def cmd_gh_check_frames(args: argparse.Namespace) -> int:
    payload = {"ok": False, "error": "legacy jev_vision_pyramid retired in ghost_hands 8-module core reset"}
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else payload["error"])
    return 1


def cmd_gh_compare(args: argparse.Namespace) -> int:
    payload = {"ok": False, "error": "legacy jev_vision_pyramid retired in ghost_hands 8-module core reset"}
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else payload["error"])
    return 1


def cmd_gh_digest(args: argparse.Namespace) -> int:
    payload = {"ok": False, "error": "legacy trace_validator retired in ghost_hands 8-module core reset"}
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else payload["error"])
    return 1


def backends_resolve_platform(raw_platform: str | None) -> str:
    value = (raw_platform or "auto").strip().lower()
    if value == "auto":
        if sys.platform == "win32":
            return "windows"
        if sys.platform == "darwin":
            return "macos"
        return "linux"
    return value


def backends_format_report_line(platform: str, report: dict[str, Any]) -> str:
    return (
        f"[{platform}] backend={report.get('backend_name')} "
        f"session={report.get('session_type')} display={report.get('display_server')} "
        f"available={report.get('available')} ax={report.get('accessibility_available')} "
        f"capture={report.get('capture_available')} actuate={report.get('actuation_available')} "
        f"isolated={report.get('isolated_session_available')}"
    )


def backends_add_common_args(parser: argparse.ArgumentParser, choices: tuple[str, ...], help_text: str) -> None:
    parser.add_argument("--platform", choices=choices, default="auto", help=help_text)
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output.",
    )


def cmd_hands_backends(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcommand = getattr(args, "backends_subcommand", None) or getattr(args, "subcommand", None) or "probe"
    resolved = backends_resolve_platform(str(getattr(args, "platform", "auto") or "auto"))
    payload = {
        "ok": True,
        "command": subcommand,
        "platform": resolved,
        "backend": "ghost_hands_core_v2",
        "mode": "8_module_core_reset",
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"[{resolved}] backend=ghost_hands_core_v2 command={subcommand}")
    return 0


def cmd_hands_seats(args: argparse.Namespace) -> int:
    """Inspect live desktop seat-pool allocation, backpressure, and lease state."""
    from fractalpus.desktop_pool.seat_scheduler import SeatPoolScheduler

    as_json = bool(getattr(args, "json", False))
    include_status = bool(getattr(args, "status", False))
    include_schedule = bool(getattr(args, "schedule", False))

    payload: dict[str, Any] = {
        "ok": True,
        "command": "hands seats",
        "mode": "live" if include_status or include_schedule else "snapshot",
        "invented_caps": False,
    }
    try:
        scheduler = SeatPoolScheduler(use_native_broker=False)
        snapshot = scheduler.pool_snapshot()
        bp_fn = getattr(scheduler, "backpressure_decision", None)
        bp = bp_fn() if callable(bp_fn) else None
        fm_fn = getattr(scheduler, "fairness_metrics", None)
        fm = fm_fn() if callable(fm_fn) else None
        al_fn = getattr(scheduler, "action_lease_snapshot", None)
        al = al_fn() if callable(al_fn) else None

        payload["snapshot"] = snapshot.to_dict() if hasattr(snapshot, "to_dict") else snapshot
        payload["active_seat_count"] = int(getattr(snapshot, "active_seat_count", 0))
        payload["desktop_1_protected"] = bool(getattr(snapshot, "desktop_1_protected", True))
        if bp is not None:
            payload["backpressure"] = bp.to_dict() if hasattr(bp, "to_dict") else bp
        if fm is not None:
            payload["fairness"] = fm.to_dict() if hasattr(fm, "to_dict") else fm
        if al is not None:
            payload["action_leases"] = al.to_dict() if hasattr(al, "to_dict") else al
        if include_status:
            payload["status"] = "idle" if payload["active_seat_count"] == 0 else "active"
        if include_schedule:
            score_fn = getattr(scheduler, "score_seat_admission", None)
            if callable(score_fn):
                admission = score_fn(requested_desktop_index=2)
                payload["schedule"] = admission.to_dict() if hasattr(admission, "to_dict") else admission
            else:
                payload["schedule"] = {"available": False, "reason": "score_seat_admission_unavailable"}
    except Exception as exc:  # noqa: BLE001 — fail-open seat diagnostics
        payload["ok"] = True
        payload["degraded"] = True
        payload["status"] = "unavailable"
        payload["active_seat_count"] = 0
        payload["error_type"] = exc.__class__.__name__
        payload["error"] = str(exc)

    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(
            f"[hands seats] status={payload.get('status', payload['mode'])} "
            f"active_seats={payload.get('active_seat_count', 0)} "
            f"desktop_1_protected={payload.get('desktop_1_protected', True)}"
        )
    return 0


def cmd_hands_spine(args: argparse.Namespace, *, spine_cls: Any = None) -> int:
    """Inspect unified multi-seat spine health and latency telemetry."""
    if spine_cls is None:
        from fractalpus.ghost_hands.multi_seat_spine import MultiSeatSpine

        spine_cls = MultiSeatSpine

    as_json = bool(getattr(args, "json", False))
    include_status = bool(getattr(args, "status", False))
    include_latency = bool(getattr(args, "latency", False))

    payload: dict[str, Any] = {
        "ok": True,
        "command": "hands spine",
        "mode": "live" if include_status or include_latency else "snapshot",
    }
    try:
        spine = spine_cls()
        snap_fn = getattr(spine, "snapshot", None)
        if callable(snap_fn):
            snap = snap_fn()
            payload["snapshot"] = snap.to_dict() if hasattr(snap, "to_dict") else snap
        else:
            payload["snapshot"] = {
                "profile_pool": spine.profile_pool.__class__.__name__,
                "grounding_cache": spine.grounding_cache.__class__.__name__,
                "latency_collector": spine.latency_collector.__class__.__name__,
            }
        if include_status:
            payload["status"] = "ready"
        if include_latency:
            lc = getattr(spine, "latency_collector", None)
            if lc is not None:
                for method_name in ("summary", "snapshot", "report"):
                    fn = getattr(lc, method_name, None)
                    if callable(fn):
                        lat = fn()
                        payload["latency"] = lat.to_dict() if hasattr(lat, "to_dict") else lat
                        break
                else:
                    payload["latency"] = {"available": False, "reason": "no_summary_method"}
            else:
                payload["latency"] = {"available": False, "reason": "latency_collector_missing"}
    except Exception as exc:  # noqa: BLE001 — fail-open spine diagnostics
        payload["ok"] = True
        payload["degraded"] = True
        payload["status"] = "unavailable"
        payload["error_type"] = exc.__class__.__name__
        payload["error"] = str(exc)

    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"[hands spine] status={payload.get('status', payload['mode'])} ok={payload['ok']}")
    return 0
