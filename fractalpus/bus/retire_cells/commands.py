"""CLI command entrypoints for retire, rotate, close-wave, rotate-shift, and prune-cards."""

from __future__ import annotations

import argparse
import json
import logging
import pathlib
import sys
from typing import Any

from fractalpus.bus.retire_cells.common import (
    _log_degraded_hook,
    _should_skip_auto_reap,
)
from fractalpus.bus.retire_cells.decision_effect import _emit_bus_decision_effect

_logger = logging.getLogger(__name__)


def _get_org_bus(resolve_org_bus_fn: Any = None) -> Any:
    if resolve_org_bus_fn is not None:
        return resolve_org_bus_fn()
    from fractalpus.bus import resolve_org_bus

    return resolve_org_bus()


def cmd_rotate(args: argparse.Namespace, *, resolve_org_bus_fn: Any = None) -> int:
    if bool(getattr(args, "no_retire", False)):
        from_cid = str(getattr(args, "from_cid", "") or "").strip()
        new_cid = str(getattr(args, "new_cid", "") or "").strip()
        if not from_cid:
            print(
                json.dumps({"ok": False, "error": "Provide --from-cid to rotate."}),
                file=sys.stderr,
                flush=True,
            )
            return 2
        if new_cid and new_cid == from_cid:
            print(
                json.dumps({"ok": False, "error": "new_cid must be distinct from from_cid."}),
                file=sys.stderr,
                flush=True,
            )
            return 2
        result = {
            "ok": True,
            "action": "rotate",
            "dry_run": bool(getattr(args, "dry_run", False)),
            "from_cid": from_cid,
            "new_cid": new_cid,
            "trigger": str(getattr(args, "trigger", "yellow") or "yellow"),
            "handoff_dir": str(getattr(args, "handoff_dir", "") or ""),
            "no_retire": True,
            "retire_skipped": True,
            "reason": "no_retire_flag",
        }
        print(json.dumps(result, indent=2), flush=True)
        return 0
    ob = _get_org_bus(resolve_org_bus_fn)
    try:
        result = ob.org_bus_supervisor.rotate_conversation(
            args.from_cid,
            args.handoff_dir,
            args.trigger,
            new_cid=str(getattr(args, "new_cid", "") or "").strip(),
            exclude_cids=list(getattr(args, "exclude_cid", None) or []),
            archive=bool(getattr(args, "archive", True)),
            recursive=bool(getattr(args, "recursive", True)),
            prefix=str(getattr(args, "prefix", "[SHIFT-ENDED]") or "[SHIFT-ENDED]"),
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
            repo_root=str(getattr(args, "repo_root", "") or ""),
            manifest_path=str(getattr(args, "manifest", "") or ""),
            registry_json=str(getattr(args, "registry_json", "") or ""),
            dry_run=bool(getattr(args, "dry_run", False)),
            call_cs_fn=ob.call_cs,
            resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
            atomic_write_json_fn=ob._atomic_write_json,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    if (
        result.get("ok", False)
        and not bool(getattr(args, "dry_run", False))
        and bool(getattr(args, "archive", True))
        and not _should_skip_auto_reap(args)
    ):
        try:
            ob._best_effort_reap_orphans(
                shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
                repo_root=str(getattr(args, "repo_root", "") or ""),
                dry_run=False,
            )
        except Exception as exc:
            _log_degraded_hook("auto_reap_orphans", exc)
    print(json.dumps(result, indent=2), flush=True)
    return 0 if result.get("ok", False) else 1


def cmd_close_wave(args: argparse.Namespace, *, resolve_org_bus_fn: Any = None) -> int:
    ob = _get_org_bus(resolve_org_bus_fn)
    rc = ob.org_bus_supervisor.cmd_close_wave(
        args,
        snapshot_fn=ob.collect_live_shift_snapshot,
        validate_packet_fn=ob.validate_json_packet,
        call_cs_fn=ob.call_cs,
        load_config_fn=ob.config_loader.load_config,
        resolve_paths_fn=ob.config_loader.resolve_paths,
        resolve_shift_budgets_fn=ob.config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
    )
    if rc == 0 and not bool(getattr(args, "dry_run", False)):
        ob._best_effort_reap_orphans(
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
            repo_root=str(getattr(args, "repo_root", "") or ""),
            dry_run=False,
        )
    if rc == 0 and not bool(getattr(args, "dry_run", False)) and not getattr(args, "_consolidation_ran", False):
        try:
            from fractalpus.bus.close_wave import run_post_wave_consolidation
            args._consolidation_ran = True
            run_post_wave_consolidation(args)
        except ImportError:
            pass
    return rc


def cmd_rotate_shift(args: argparse.Namespace, *, resolve_org_bus_fn: Any = None) -> int:
    ob = _get_org_bus(resolve_org_bus_fn)
    auto_archive = bool(getattr(args, "auto_archive", False))
    no_retire = bool(getattr(args, "no_retire", False))
    archive_arg = getattr(args, "archive", None)
    recursive_arg = getattr(args, "recursive", None)
    if auto_archive and (no_retire or archive_arg is False):
        conflicts = ["--auto-archive"]
        if no_retire:
            conflicts.append("--no-retire")
        if archive_arg is False:
            conflicts.append("--no-archive")
        print(
            json.dumps({
                "error": f"Conflicting flags: {', '.join(conflicts)} cannot be combined.",
                "conflicting_flags": conflicts,
            }),
            file=sys.stderr,
            flush=True,
        )
        return 2
    if archive_arg is None:
        args.archive = True
    if recursive_arg is None:
        args.recursive = False
    rc = ob.org_bus_supervisor.cmd_rotate_shift(
        args,
        normalize_bus_level_fn=ob.normalize_bus_level,
        format_level_display_fn=ob._format_level_display,
        snapshot_fn=ob.collect_live_shift_snapshot,
        validate_packet_fn=ob.validate_json_packet,
        call_cs_fn=ob.call_cs,
        load_config_fn=ob.config_loader.load_config,
        resolve_paths_fn=ob.config_loader.resolve_paths,
        resolve_shift_budgets_fn=ob.config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
    )
    if rc == 0 and not bool(getattr(args, "dry_run", False)):
        ops_dir_raw = str(getattr(args, "ops_dir", "") or "").strip()
        rollup_dir_raw = str(getattr(args, "rollup_dir", "") or "").strip()
        rollup_base: pathlib.Path | str | None = (
            rollup_dir_raw
            if rollup_dir_raw
            else (pathlib.Path(ops_dir_raw) / "memory_rollups" if ops_dir_raw else None)
        )
        shift_id = str(getattr(args, "shift_id", "") or "shift").strip() or "shift"
        intent = str(getattr(args, "intent", "") or "").strip()
        reasons = [str(r) for r in ob._safe_list(getattr(args, "trigger_reason", [])) if str(r).strip()]
        next_moves = [str(m) for m in ob._safe_list(getattr(args, "next_move", [])) if str(m).strip()]
        summary_parts = [f"Rotated shift {shift_id}"]
        if intent:
            summary_parts.append(f"intent={intent}")
        if reasons:
            summary_parts.append(f"reasons={', '.join(reasons)}")
        if next_moves:
            summary_parts.append(f"next={'; '.join(next_moves[:3])}")
        episode_summary = " | ".join(summary_parts)
        try:
            ob.emit_shift_memory_rollup(
                shift_id,
                {
                    "summary": episode_summary,
                    "tags": [
                        "rotate_shift",
                        str(getattr(args, "role_level", "L0") or "L0"),
                        str(getattr(args, "trigger_level", "yellow") or "yellow"),
                    ],
                },
                base_dir=rollup_base,
            )
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            _logger.warning("emit_shift_memory_rollup failed for shift=%s: %s", shift_id, exc)
        _cap_ops_dir = (
            pathlib.Path(ops_dir_raw)
            if ops_dir_raw
            else (pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd())) / ".ops")
        )
        _cap_repo_root = pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd()))
        _cap_invariants = [{"text": episode_summary[:240], "depends_on": []}]
        try:
            from fractalpus.supervisor.lifecycle import collect_board_and_autopilot_health
            _health = collect_board_and_autopilot_health(_cap_ops_dir)
            if isinstance(_health, dict):
                _board = _health.get("board_audit") if isinstance(_health.get("board_audit"), dict) else {}
                _auto = _health.get("autopilot") if isinstance(_health.get("autopilot"), dict) else {}
                _subsystems = _auto.get("active_subsystems") or _auto.get("subsystems")
                _subsystems_str = ",".join(str(s) for s in _subsystems) if isinstance(_subsystems, (list, tuple)) else str(_subsystems or "")
                _cap_invariants.append({
                    "text": (
                        f"board_audit: findings={_board.get('total_findings', _board.get('findings'))} "
                        f"stale_in_progress={_board.get('stale_in_progress')} "
                        f"starved_mega_epics={_board.get('starved_mega_epics')} "
                        f"age_s={_board.get('age_seconds', _board.get('age_s'))} stale={_board.get('stale')}"
                    ),
                    "depends_on": [],
                })
                _cap_invariants.append({
                    "text": (
                        f"autopilot: status={_auto.get('status')} "
                        f"alive={_auto.get('alive')} pid={_auto.get('pid')} "
                        f"subsystems={_subsystems_str} "
                        f"(lights-out default; no manual multi-CoS farms)"
                    ),
                    "depends_on": [],
                })
        except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            _logger.debug("collect_board_and_autopilot_health failed during rotate_shift: %s", exc)
        ob._build_and_save_shift_capsule(
            ops_dir=_cap_ops_dir,
            repo_root=_cap_repo_root,
            scope_id=shift_id,
            wave_id=str(getattr(args, "wave_id", "") or shift_id),
            covered_files=[],
            invariants=_cap_invariants,
            memory_query=intent or shift_id,
        )
        blind_queue = str(getattr(args, "blind_excerpt_queue", "") or "").strip()
        if blind_queue:
            try:
                ob.export_blind_excerpt_packet(
                    episode_summary,
                    queue_path=blind_queue,
                    metadata={
                        "shift_id": shift_id,
                        "role_level": str(getattr(args, "role_level", "L0") or "L0"),
                        "trigger_level": str(getattr(args, "trigger_level", "yellow") or "yellow"),
                    },
                )
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                _logger.warning("export_blind_excerpt_packet failed for shift=%s: %s", shift_id, exc)
    return rc


def _cmd_retire(
    args: argparse.Namespace,
    *,
    cmd_retire_fn: Any = None,
    resolve_org_bus_fn: Any = None,
) -> int:
    ops_dir_raw = str(getattr(args, "ops_dir", "") or "").strip()
    repo_root_raw = str(getattr(args, "repo_root", "") or "").strip()
    resolved_repo = pathlib.Path(repo_root_raw) if repo_root_raw else pathlib.Path.cwd()
    ops_dir = pathlib.Path(ops_dir_raw) if ops_dir_raw else (resolved_repo / ".ops")
    dry_run = bool(getattr(args, "dry_run", False))
    target_hint = (
        str(getattr(args, "conversation_id", "") or "").strip()
        or str(getattr(args, "slot", "") or "").strip()
        or str(getattr(args, "manifest", "") or "").strip()
        or ("all_completed" if getattr(args, "all_completed", False) else "batch")
    )
    rc: int = 1
    err_text: str | None = None
    try:
        if cmd_retire_fn is not None:
            rc = cmd_retire_fn(args)
        else:
            from fractalpus.bus.retire_cells.cmd_retire_modes import run_cmd_retire

            rc = run_cmd_retire(args, resolve_org_bus_fn=resolve_org_bus_fn)
        return rc
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        ok = err_text is None and int(rc or 0) == 0 and not dry_run
        after_val = (
            f"error={err_text}"
            if err_text is not None
            else (f"dry_run:rc={rc}" if dry_run else f"rc={rc}")
        )
        detail_payload: dict[str, Any] = {"rc": rc, "target": target_hint, "dry_run": dry_run}
        if err_text is not None:
            detail_payload["error"] = err_text
        _emit_bus_decision_effect(
            organ_id="fractalpus.bus.retire",
            action="retire",
            consumer_id="fractalpus.bus.retire.cmd_retire",
            activation_mechanism="cli_bus_retire",
            before=f"target={target_hint}",
            after=after_val,
            receipt_id=f"retire:{target_hint}:{after_val}",
            effective=ok,
            ops_dir=ops_dir,
            detail=detail_payload,
        )


def _cmd_prune_cards(args: argparse.Namespace, *, resolve_org_bus_fn: Any = None) -> int:
    ops_dir_raw = str(getattr(args, "ops_dir", "") or "").strip()
    repo_root_raw = str(getattr(args, "repo_root", "") or "").strip()
    resolved_repo = pathlib.Path(repo_root_raw) if repo_root_raw else pathlib.Path.cwd()
    ops_dir = pathlib.Path(ops_dir_raw) if ops_dir_raw else (resolved_repo / ".ops")
    dry_run = bool(getattr(args, "dry_run", False))
    rc: int = 1
    err_text: str | None = None
    try:
        rc = _get_org_bus(resolve_org_bus_fn).cmd_prune_cards(args)
        return rc
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        ok = err_text is None and int(rc or 0) == 0 and not dry_run
        after_val = f"error={err_text}" if err_text is not None else f"rc={rc}"
        detail_payload: dict[str, Any] = {"rc": rc, "dry_run": dry_run}
        if err_text is not None:
            detail_payload["error"] = err_text
        _emit_bus_decision_effect(
            organ_id="fractalpus.bus.retire",
            action="prune_cards",
            consumer_id="fractalpus.bus.retire.cmd_prune_cards",
            activation_mechanism="cli_bus_prune_cards",
            before=f"prune_cards:dry_run={dry_run}",
            after=after_val,
            receipt_id=f"prune_cards:{after_val}:dry_run={dry_run}",
            effective=ok,
            ops_dir=ops_dir,
            detail=detail_payload,
        )
